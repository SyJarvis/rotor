"""Minimal Chat response framing and completion checks for compatible providers."""

from copy import deepcopy
import json
import logging

from rotor.core.exceptions import UpstreamOverloaded, UpstreamProtocolError, is_overload_error_signal

logger = logging.getLogger(__name__)


_TOKEN_FIELDS = {
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "cached_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
}
_DETAIL_FIELDS = {"prompt_tokens_details", "completion_tokens_details", "input_tokens_details", "output_tokens_details", "cache_creation"}
# Detail objects also carry non-counter provider metadata (commandcode.ai
# sends reasoning_tokens_estimated: true); only well-known counter keys are
# validated, anything else passes through untouched instead of failing.
_DETAIL_COUNT_KEYS = {
    "prompt_tokens", "completion_tokens", "total_tokens",
    "input_tokens", "output_tokens", "cached_tokens",
    "text_tokens", "audio_tokens", "video_tokens", "image_tokens",
    "reasoning_tokens", "accepted_prediction_tokens", "rejected_prediction_tokens",
    "cache_read_tokens", "cache_write_tokens", "cache_creation_input_tokens",
}
# Providers echo native stop reasons (Gemini "STOP"/"safety" via OpenRouter,
# Anthropic "end_turn"/"max_tokens") instead of the Chat finish reasons.
# Map the known ones to their canonical meaning; anything else is invalid.
_FINISH_REASON_ALIASES = {
    "stop": "stop", "eos": "stop", "end_turn": "stop", "stop_sequence": "stop",
    "length": "length", "max_tokens": "length",
    "tool_calls": "tool_calls", "function_call": "function_call",
    "content_filter": "content_filter", "safety": "content_filter",
    "refusal": "content_filter", "recitation": "content_filter",
    "prohibited_content": "content_filter", "blocklist": "content_filter",
    "spii": "content_filter", "image_safety": "content_filter",
}
_FINISH_REASONS = set(_FINISH_REASON_ALIASES.values())
_MESSAGE_FIELDS = {"content", "tool_calls", "function_call", "refusal", "audio", "reasoning_content", "reasoning"}


def _normalize_finish_reason(finish_reason):
    if not isinstance(finish_reason, str):
        return None
    return _FINISH_REASON_ALIASES.get(finish_reason.strip().lower())


def _provider_usage(payload, *, strict=False, upstream_status=None):
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if usage is None:
        return None
    if not isinstance(usage, dict):
        if strict:
            _fail("Invalid Chat token usage", upstream_status=upstream_status)
        return None
    result = {}
    for name, value in usage.items():
        if name in _TOKEN_FIELDS:
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                if strict:
                    _fail("Invalid Chat token usage", upstream_status=upstream_status)
                return None
            result[name] = value
        elif name in _DETAIL_FIELDS:
            if value is None:
                continue
            if not isinstance(value, dict) or any(
                detail in _DETAIL_COUNT_KEYS
                and count is not None
                and (not isinstance(count, int) or isinstance(count, bool) or count < 0)
                for detail, count in value.items()
            ):
                if strict:
                    _fail("Invalid Chat token usage details", upstream_status=upstream_status)
                return None
            result[name] = {detail: count for detail, count in value.items() if count is not None}
    return result if any(name in result for name in _TOKEN_FIELDS) else None


def _fail(message, *, upstream_status=None, payload=None, usage=None):
    error = UpstreamProtocolError(message)
    error.upstream_status = upstream_status
    provider_usage = _provider_usage(payload) if payload is not None else usage
    if provider_usage is not None:
        error.provider_usage = deepcopy(provider_usage)
    raise error


def reject_chat_error(payload, *, upstream_status=None, secret=None):
    if not isinstance(payload, dict):
        _fail("Upstream returned a non-object Chat response", upstream_status=upstream_status)
    if payload.get("error") is not None or payload.get("type") == "error" or payload.get("success") is False:
        error = payload.get("error")
        details = error if isinstance(error, dict) else payload
        kind = details.get("code") if details.get("type") == "error" else details.get("type") or details.get("code")
        kind = str(kind) if kind is not None else None
        message = details.get("message") or details.get("msg")
        if isinstance(error, str):
            message = error
        message = str(message or "Upstream returned a Chat error response")
        if secret:
            message = message.replace(secret, "[redacted]")
            kind = kind.replace(secret, "[redacted]") if kind else kind
        if is_overload_error_signal(kind, message):
            overloaded = UpstreamOverloaded(message, error_type=kind)
            overloaded.upstream_status = upstream_status
            usage = _provider_usage(payload)
            if usage is not None:
                overloaded.provider_usage = usage
            raise overloaded
        _fail(message, upstream_status=upstream_status, payload=payload)


def validate_chat_response(payload, *, expected_choices=None, upstream_status=None, secret=None):
    reject_chat_error(payload, upstream_status=upstream_status, secret=secret)
    _provider_usage(payload, strict=True, upstream_status=upstream_status)
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        _fail("Chat completion has no choices", upstream_status=upstream_status, payload=payload)
    if expected_choices is not None and len(choices) != expected_choices:
        _fail("Chat completion has an unexpected choice count", upstream_status=upstream_status, payload=payload)
    indices = set()
    for position, choice in enumerate(choices):
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            _fail("Invalid Chat completion message", upstream_status=upstream_status, payload=payload)
        message = choice["message"]
        if not _MESSAGE_FIELDS.intersection(message) or ("role" in message and message["role"] != "assistant"):
            _fail("Invalid Chat completion assistant message", upstream_status=upstream_status, payload=payload)
        index = choice.get("index", position)
        if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index in indices:
            _fail("Invalid Chat completion choice index", upstream_status=upstream_status, payload=payload)
        indices.add(index)
        finish_reason = _normalize_finish_reason(choice.get("finish_reason"))
        if finish_reason is None:
            _fail("Chat completion has a missing or unsupported finish reason", upstream_status=upstream_status, payload=payload)
        choice["finish_reason"] = finish_reason
    return payload


def _carries_stream_content(delta):
    """A role-only echo carries no response content.

    OpenRouter's usage tail repeats {"content":"","role":"assistant"} with the
    finish reason after the terminal chunk, and Mercury appends a delta of
    encrypted reasoning_details after it for cross-turn continuation; such
    provider bookkeeping is not response output, so only a real payload makes
    a delta meaningful once a choice has finished.
    """
    return any(
        value not in (None, "", [], {})
        for key, value in delta.items()
        if key != "reasoning_details"
        and not (key == "role" and value == "assistant")
    )


def _describe_error_finish(choice: dict) -> str:
    """Extract human-readable detail from an error-finish choice."""
    parts: list[str] = []
    for key in ("error", "message"):
        value = choice.get(key)
        if isinstance(value, dict):
            for sub in ("message", "msg", "code", "type"):
                sub_value = value.get(sub)
                if isinstance(sub_value, str) and sub_value.strip():
                    parts.append(sub_value.strip())
        elif isinstance(value, str) and value.strip():
            parts.append(value.strip())
    delta = choice.get("delta")
    if isinstance(delta, dict):
        for sub in ("content", "reasoning_content", "reasoning", "text"):
            sub_value = delta.get(sub)
            if isinstance(sub_value, str) and sub_value.strip():
                parts.append(sub_value.strip())
        message = delta.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
    seen: set[str] = set()
    ordered: list[str] = []
    for part in parts:
        if part not in seen:
            seen.add(part)
            ordered.append(part)
    return " | ".join(ordered)[:1000]


class ChatStreamIntegrity:
    def __init__(self, *, expected_choices=None, upstream_status=None, secret=None):
        self.expected_choices = expected_choices
        self.upstream_status = upstream_status
        self.secret = secret
        self.choices = {}
        self.provider_usage = None

    def _fail(self, message):
        _fail(message, upstream_status=self.upstream_status, usage=self.provider_usage)

    def feed(self, chunk):
        try:
            reject_chat_error(chunk, upstream_status=self.upstream_status, secret=self.secret)
        except (UpstreamProtocolError, UpstreamOverloaded) as error:
            if not hasattr(error, "provider_usage") and self.provider_usage is not None:
                error.provider_usage = deepcopy(self.provider_usage)
            raise
        usage = _provider_usage(chunk, strict=True, upstream_status=self.upstream_status)
        if usage is not None:
            self.provider_usage = usage
        choices = chunk.get("choices")
        if choices is None and isinstance(chunk.get("usage"), dict):
            choices = []
        if not isinstance(choices, list):
            self._fail("Invalid Chat stream choices")
        seen = set()
        for choice in choices:
            if not isinstance(choice, dict):
                self._fail("Invalid Chat stream choice")
            index = choice.get("index", 0 if len(choices) == 1 else None)
            if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index in seen:
                self._fail("Invalid Chat stream choice index")
            seen.add(index)
            delta = choice.get("delta")
            if delta is None:
                delta = {}
            if not isinstance(delta, dict):
                self._fail("Invalid Chat stream delta")
            if self.choices.get(index) is not None and _carries_stream_content(delta):
                self._fail("Chat content followed a choice finish reason")
            finish_reason = choice.get("finish_reason")
            if finish_reason in (None, ""):
                # null means "more to come"; the empty string is the same
                # provider noise some gateways emit on trailing chunks.
                if finish_reason == "":
                    choice["finish_reason"] = None
                self.choices.setdefault(index, None)
            else:
                canonical = _normalize_finish_reason(finish_reason)
                if canonical is None:
                    raw = finish_reason.strip().lower() if isinstance(finish_reason, str) else ""
                    if raw == "error":
                        # Some gateways (e.g. commandcode.ai) encode a provider
                        # failure as finish_reason="error" with HTTP 200 instead
                        # of an SSE error event. Surface the embedded detail and
                        # mark it retryable so routing can fail over instead of
                        # returning an opaque 502 with no fallback.
                        detail = _describe_error_finish(choice)
                        if self.secret:
                            try:
                                detail = detail.replace(self.secret, "[redacted]")
                            except Exception:
                                pass
                        try:
                            chunk_preview = json.dumps(chunk, ensure_ascii=False)[:2000]
                            if self.secret:
                                chunk_preview = chunk_preview.replace(self.secret, "[redacted]")
                        except Exception:
                            chunk_preview = repr(choice)[:2000]
                        logger.warning(
                            "Upstream returned error finish reason detail=%r chunk=%s",
                            detail[:500],
                            chunk_preview,
                        )
                        error = UpstreamProtocolError(
                            f"Invalid Chat stream finish reason 'error': {detail[:500] or 'unknown provider error'}"
                        )
                        error.upstream_status = self.upstream_status
                        if self.provider_usage is not None:
                            error.provider_usage = deepcopy(self.provider_usage)
                        # Transient provider failure: allow failover to the
                        # next channel instead of failing the request outright.
                        error.fallback_allowed = True
                        error.retry_same_channel = False
                        raise error
                    self._fail(f"Invalid Chat stream finish reason: {finish_reason!r}")
                # Native stop reasons must not leak to Chat clients.
                choice["finish_reason"] = canonical
                if self.choices.get(index) not in (None, canonical):
                    self._fail("Conflicting Chat stream finish reasons")
                self.choices[index] = canonical

    def finish(self):
        if not self.choices or any(reason is None for reason in self.choices.values()):
            self._fail("Chat stream ended without all choice finish reasons")
        if self.expected_choices is not None and set(self.choices) != set(range(self.expected_choices)):
            self._fail("Chat stream ended with an unexpected choice count")


def _inert_after_done(raw):
    """Trailing frames after [DONE] that carry no response state are provider noise."""
    if raw.strip() == "[DONE]":
        return True
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("error") is not None or payload.get("usage") is not None:
        return False
    return payload.get("choices") in (None, [])


async def iter_chat_sse(response, *, secret=None):
    """Parse raw SSE strictly; completion/empty-retry policy belongs to callers."""
    status = response.status_code
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type != "text/event-stream":
        await response.aread()
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            _fail("Upstream did not return a Chat event stream", upstream_status=status)
        reject_chat_error(payload, upstream_status=status, secret=secret)
        _fail("Upstream did not return a Chat event stream", upstream_status=status, payload=payload)

    data = []
    event_name = None
    done = False

    def decode():
        nonlocal done
        raw = "\n".join(data)
        if done:
            # Provider trailing noise (e.g. opencode-go sends
            # {"choices":[],"cost":"0"} after [DONE]) carries no response
            # state: silently skip it, but anything meaningful after the
            # terminator stays a protocol violation.
            if _inert_after_done(raw):
                return None
            _fail("Chat stream contains data after [DONE]", upstream_status=status)
        if raw.strip() == "[DONE]":
            if event_name == "error":
                _fail("Upstream returned a Chat error event", upstream_status=status)
            done = True
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            _fail("Invalid JSON in Chat event stream", upstream_status=status)
        if event_name == "error":
            envelope = {"type": "error", "error": payload}
            if isinstance(payload, dict):
                envelope["error"] = payload.get("error") or payload
                envelope["usage"] = payload.get("usage")
            reject_chat_error(envelope, upstream_status=status, secret=secret)
        reject_chat_error(payload, upstream_status=status, secret=secret)
        return payload

    async for line in response.aiter_lines():
        if not line:
            if data:
                payload = decode()
                if payload is not None:
                    yield payload
            data, event_name = [], None
        elif not line.startswith(":"):
            field, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if field == "data":
                data.append(value)
            elif field == "event":
                event_name = value
    if data:
        payload = decode()
        if payload is not None:
            yield payload
