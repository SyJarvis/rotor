from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, Optional
from httpx import AsyncClient, Response, Timeout
from rotor.models.channel import Channel
from rotor.schemas.request import ChatCompletionRequest
from rotor.channels.presets import channel_option, join_api_url, provider_headers
from rotor.core.header_forwarding import select_forwarded_headers


class BaseAdapter(ABC):
    """Base adapter interface for all provider adapters."""

    def __init__(self, channel: Channel, http_client: AsyncClient):
        """
        Initialize the adapter.

        Args:
            channel: Channel configuration
            http_client: HTTP client for making requests
        """
        self.channel = channel
        self.http_client = http_client

    @abstractmethod
    async def get_request_url(self, request: ChatCompletionRequest) -> str:
        """
        Get the target URL for the request.

        Args:
            request: The chat completion request

        Returns:
            The target URL string
        """
        pass

    @abstractmethod
    def setup_request_headers(self, request: ChatCompletionRequest) -> dict[str, str]:
        """
        Set up request headers for the provider.

        Args:
            request: The chat completion request

        Returns:
            Dictionary of headers
        """
        pass

    @abstractmethod
    async def convert_request(self, request: ChatCompletionRequest) -> dict[str, Any]:
        """
        Convert the request to the provider's format.

        Args:
            request: The chat completion request

        Returns:
            Converted request dictionary
        """
        pass

    @abstractmethod
    async def convert_response(self, response: Response, request: ChatCompletionRequest) -> dict[str, Any]:
        """
        Convert the provider response to OpenAI format.

        Args:
            response: The HTTP response from the provider
            request: The original request

        Returns:
            OpenAI-format response dictionary
        """
        pass

    @abstractmethod
    async def stream_convert_response(
        self,
        response: Response,
        request: ChatCompletionRequest
    ) -> AsyncIterator[dict[str, Any]]:
        """
        Convert streaming response chunks to OpenAI format.

        Args:
            response: The HTTP streaming response
            request: The original request

        Yields:
            OpenAI-format response chunks
        """
        pass

    async def make_request(
        self,
        request: ChatCompletionRequest,
        timeout: Optional[float] = None
    ) -> Response:
        """
        Make the HTTP request to the provider.

        Args:
            request: The chat completion request
            timeout: Request timeout in seconds

        Returns:
            The HTTP response
        """
        url = await self.get_request_url(request)
        headers = self.setup_request_headers(request)
        # Channel-opt-in inbound header forwarding. Headers already produced
        # by the channel (authentication, static extra.headers) always win.
        channel_header_names = {name.lower() for name in headers}
        for name, value in select_forwarded_headers(
            self.channel.extra, request.inbound_headers
        ).items():
            if name.lower() not in channel_header_names:
                headers[name] = value
        body = await self.convert_request(request)
        body = self.prepare_request_body(request, body)

        from rotor.config import settings
        read_timeout = timeout or settings.REQUEST_TIMEOUT
        timeout = Timeout(
            connect=settings.CONNECT_TIMEOUT,
            read=read_timeout,
            write=settings.WRITE_TIMEOUT,
            pool=settings.POOL_TIMEOUT,
        )

        if request.stream:
            http_request = self.http_client.build_request(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=timeout,
            )
            response = await self.http_client.send(http_request, stream=True)
            try:
                response.raise_for_status()
            except Exception:
                # Preserve an upstream error body for diagnostics before the
                # streaming response is closed. Accessing response.json/text
                # later would otherwise raise httpx.ResponseNotRead.
                try:
                    await response.aread()
                except Exception:
                    pass
                await response.aclose()
                raise
            return response

        response = await self.http_client.post(
            url,
            headers=headers,
            json=body,
            timeout=timeout,
        )
        response.raise_for_status()
        return response

    def prepare_request_body(
        self,
        request: ChatCompletionRequest,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply protocol-wide options after provider-specific conversion."""
        return body

    def map_model_name(self, model: str) -> str:
        """
        Map user-facing model name to provider model name.

        Args:
            model: User-facing model name

        Returns:
            Provider-specific model name
        """
        mapping = self.channel.model_mapping or {}
        return mapping.get(model, model)

    def build_request_url(self, default_path: str) -> str:
        path = channel_option(
            provider=self.channel.type,
            protocol=self.channel.protocol,
            extra=self.channel.extra,
            name="request_path",
        ) or default_path
        return join_api_url(self.channel.base_url, path, protocol=self.channel.protocol)

    def build_request_headers(self) -> dict[str, str]:
        auth_type = channel_option(
            provider=self.channel.type,
            protocol=self.channel.protocol,
            extra=self.channel.extra,
            name="auth_type",
        )
        return provider_headers(
            key=self.channel.key,
            auth_type=auth_type,
            extra_headers=(self.channel.extra or {}).get("headers"),
        )

class OpenAICompatibleAdapter(BaseAdapter):
    """Base adapter for OpenAI-compatible providers."""

    def prepare_request_body(
        self,
        request: ChatCompletionRequest,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        # Preserve Chat options even when a provider overrides convert_request.
        if request.max_completion_tokens is not None:
            body["max_completion_tokens"] = request.max_completion_tokens
        if request.reasoning_effort is not None:
            body["reasoning_effort"] = request.reasoning_effort
        if request.response_format is not None:
            body["response_format"] = request.response_format
        if request.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = request.parallel_tool_calls
        extra = self.channel.extra or {}
        for name in ("vllm_xargs", "return_token_ids"):
            value = getattr(request, name)
            if value is None:
                value = extra.get(name)
            if value is not None:
                body[name] = value
        if request.stream:
            # Apply this after convert_request so provider adapters that
            # override conversion still request the final usage chunk.
            body.setdefault("stream_options", {"include_usage": True})
        return body

    async def get_request_url(self, request: ChatCompletionRequest) -> str:
        """Get the target URL for OpenAI-compatible endpoints."""
        return self.build_request_url("/chat/completions")

    def setup_request_headers(self, request: ChatCompletionRequest) -> dict[str, str]:
        """Set up headers for OpenAI-compatible requests."""
        return self.build_request_headers()

    async def convert_request(self, request: ChatCompletionRequest) -> dict[str, Any]:
        """Convert request to OpenAI format."""
        mapped_model = self.map_model_name(request.model)

        body = {
            "model": mapped_model,
            "messages": [m.model_dump(exclude_none=True) for m in request.messages],
            "stream": request.stream,
        }
        # Add optional parameters
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.n is not None:
            body["n"] = request.n
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.presence_penalty is not None:
            body["presence_penalty"] = request.presence_penalty
        if request.frequency_penalty is not None:
            body["frequency_penalty"] = request.frequency_penalty
        if request.stop is not None:
            body["stop"] = request.stop
        if request.tools is not None:
            body["tools"] = [t.model_dump(exclude_none=True) for t in request.tools]
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        if request.user is not None:
            body["user"] = request.user

        return body

    async def convert_response(self, response: Response, request: ChatCompletionRequest) -> dict[str, Any]:
        """Convert OpenAI-compatible response."""
        from rotor.adapters.protocol.openai_integrity import validate_chat_response
        from rotor.core.exceptions import UpstreamProtocolError
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            error = UpstreamProtocolError("Upstream returned invalid Chat JSON")
            error.upstream_status = response.status_code
            raise error from None
        return validate_chat_response(payload, upstream_status=response.status_code, secret=self.channel.key)

    async def stream_convert_response(
        self,
        response: Response,
        request: ChatCompletionRequest
    ) -> AsyncIterator[dict[str, Any]]:
        """Convert streaming OpenAI-compatible response."""
        if request.anthropic_payload is not None:
            from rotor.adapters.protocol.anthropic_integrity import iter_anthropic_sse
            async for event in iter_anthropic_sse(response, secret=self.channel.key, allow_done=True):
                yield event
            return
        from rotor.adapters.protocol.openai_integrity import iter_chat_sse
        async for event in iter_chat_sse(response, secret=self.channel.key):
            yield event


class AnthropicCompatibleAdapter(BaseAdapter):
    """Base adapter for Anthropic-compatible providers."""

    async def get_request_url(self, request: ChatCompletionRequest) -> str:
        """Get the target URL for Anthropic-compatible endpoints."""
        return self.build_request_url("/messages")

    def setup_request_headers(self, request: ChatCompletionRequest) -> dict[str, str]:
        """Set up headers for Anthropic-compatible requests."""
        headers = self.build_request_headers()
        # Add accept header for streaming requests
        if request.stream:
            headers["accept"] = "text/event-stream"
        return headers

    @abstractmethod
    async def convert_request(self, request: ChatCompletionRequest) -> dict[str, Any]:
        """Convert OpenAI request to Anthropic format."""
        # This needs protocol conversion
        pass

    @abstractmethod
    async def convert_response(self, response: Response, request: ChatCompletionRequest) -> dict[str, Any]:
        """Convert Anthropic response to OpenAI format."""
        # This needs protocol conversion
        pass
