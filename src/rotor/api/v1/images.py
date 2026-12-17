"""OpenAI-compatible image generation proxy."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Request, Response
from httpx import AsyncClient, HTTPStatusError, RequestError, Timeout
from rotor.core.http_client import UPSTREAM_LIMITS
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from rotor.application_settings import application_settings
from rotor.channels.presets import channel_option, join_api_url, provider_headers
from rotor.config import settings
from rotor.core.client_session import resolve_client_session
from rotor.core.deps import get_available_channels, get_current_token
from rotor.core.exceptions import (
    ChannelException,
    ChannelsTemporarilyUnavailable,
    classify_error_status,
    format_error_message,
    normalize_upstream_error,
    upstream_error_payload,
)
from rotor.database import async_session_maker, get_db
from rotor.gateway.accounting import AccountingService
from rotor.gateway.provider_facts import (
    extract_capacity_snapshot,
    extract_capacity_snapshot_from_error,
)
from rotor.gateway.attempts import AttemptContext, attempt_recorder
from rotor.gateway.fallback import (
    set_routing_headers,
    should_fallback,
)
from rotor.gateway.routing import routing_engine, session_lease_success_reason
from rotor.services.session_leases import get_session_lease_preference
from rotor.core.user_access import AccountPrincipal, principal_scope_key, reload_principal
from rotor.gateway.streaming import AdmissionStreamingResponse
from rotor.schemas.error import ErrorPhase


logger = logging.getLogger(__name__)
router = APIRouter()
accounting_service = AccountingService()


class ImageGenerationRequest(BaseModel):
    """Stable Images API routing fields while preserving provider extensions."""

    model_config = ConfigDict(extra="allow")

    model: str
    prompt: str
    size: str | None = None
    stream: bool = False
    user: str | None = None

    def provider_payload(self, provider_model: str) -> dict[str, Any]:
        payload = self.model_dump(exclude_none=True)
        payload["model"] = provider_model
        return payload


def image_generation_url(channel) -> str:
    path = (channel.extra or {}).get("images_path") or "/images/generations"
    return join_api_url(channel.base_url, str(path))


def image_generation_headers(channel, *, stream: bool) -> dict[str, str]:
    auth_type = channel_option(
        provider=channel.type,
        protocol=channel.protocol,
        extra=channel.extra,
        name="auth_type",
    )
    headers = provider_headers(
        key=channel.key,
        auth_type=auth_type,
        extra_headers=(channel.extra or {}).get("headers"),
    )
    if stream:
        headers["accept"] = "text/event-stream"
    return headers


def _timeout() -> Timeout:
    return Timeout(
        connect=settings.CONNECT_TIMEOUT,
        read=settings.REQUEST_TIMEOUT,
        write=settings.WRITE_TIMEOUT,
        pool=settings.POOL_TIMEOUT,
    )


async def _record_success(
    db: AsyncSession,
    *,
    token,
    channel,
    request: ImageGenerationRequest,
    response_data: dict[str, Any],
    request_id: str,
    conversation_id: str,
    start_time: float,
    client_ip: str,
    attempt_context: AttemptContext | None = None,
    attempt_latency_ms: int | None = None,
    capacity_snapshot: dict[str, str] | None = None,
    lease_session_id: str | None = None,
    lease_migration_reason: str = "request_success",
    record_attempt: bool = True,
) -> None:
    if attempt_latency_ms is None and attempt_context is not None:
        attempt_latency_ms = attempt_context.elapsed_ms()
    if record_attempt and attempt_context is not None:
        # Join the request transaction: one commit covers the routing
        # decision, this attempt, and usage accounting below.
        await attempt_recorder.record(
            context=attempt_context,
            request_id=request_id,
            channel=channel,
            requested_model=request.model,
            provider_model=(channel.model_mapping or {}).get(
                request.model, request.model
            ),
            request_protocol="openai_images",
            outcome="success",
            db=db,
        )
    await accounting_service.record_success(
        db,
        request_id=request_id,
        conversation_id=conversation_id,
        request_protocol="openai_images",
        token=token,
        channel=channel,
        model=request.model,
        provider_model=(channel.model_mapping or {}).get(request.model, request.model),
        usage=accounting_service.extract_usage(response_data),
        latency_ms=int((time.time() - start_time) * 1000),
        attempt_latency_ms=attempt_latency_ms,
        admission=attempt_context.admission if attempt_context is not None else None,
        client_ip=client_ip,
        capacity_snapshot=capacity_snapshot,
        tariff_at=(
            attempt_context.started_at
            if attempt_context is not None
            else start_time
        ),
        lease_session_id=lease_session_id,
        lease_migration_reason=lease_migration_reason,
    )
    await db.commit()


async def _record_failure(
    db: AsyncSession,
    *,
    token,
    channel,
    model: str,
    error: Exception,
    request_id: str,
    conversation_id: str,
    start_time: float,
    client_ip: str,
    attempt_context: AttemptContext | None = None,
    attempt_latency_ms: int | None = None,
    phase: ErrorPhase = ErrorPhase.PROVIDER_REQUEST,
) -> None:
    if attempt_latency_ms is None and attempt_context is not None:
        attempt_latency_ms = attempt_context.elapsed_ms()
    if (
        attempt_context is not None
        and isinstance(error, (HTTPStatusError, RequestError))
    ):
        await attempt_recorder.record(
            context=attempt_context,
            request_id=request_id,
            channel=channel,
            requested_model=model,
            provider_model=(channel.model_mapping or {}).get(model, model),
            request_protocol="openai_images",
            outcome="failed",
            error=normalize_upstream_error(error, phase=phase),
            db=db,
        )
    await accounting_service.record_failure(
        db,
        request_id=request_id,
        conversation_id=conversation_id,
        request_protocol="openai_images",
        token=token,
        channel=channel,
        model=model,
        error_code=type(error).__name__,
        error_message=format_error_message(error),
        latency_ms=int((time.time() - start_time) * 1000),
        attempt_latency_ms=attempt_latency_ms,
        admission=attempt_context.admission if attempt_context is not None else None,
        client_ip=client_ip,
        provider_response=upstream_error_payload(error),
        capacity_snapshot=extract_capacity_snapshot_from_error(error),
    )
    await db.commit()


def _parse_sse_data(block: str) -> dict[str, Any] | None:
    data = "\n".join(
        line[5:].lstrip()
        for line in block.splitlines()
        if line.startswith("data:")
    )
    if not data or data == "[DONE]":
        return None
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _stream_image_response(
    *,
    upstream,
    http_client: AsyncClient,
    request: ImageGenerationRequest,
    channel,
    token,
    request_id: str,
    conversation_id: str,
    start_time: float,
    client_ip: str,
    attempt_context: AttemptContext | None = None,
    lease_session_id: str | None = None,
    lease_migration_reason: str = "request_success",
) -> AsyncIterator[str]:
    admission = attempt_context.admission if attempt_context is not None else None
    terminal_blocks: list[str] = []
    response_data: dict[str, Any] = {}
    buffer: list[str] = []
    try:
        async for line in upstream.aiter_lines():
            buffer.append(line)
            if line:
                continue
            block = "\n".join(buffer) + "\n"
            buffer.clear()
            event = _parse_sse_data(block)
            if event and event.get("usage"):
                response_data["usage"] = event["usage"]
            if event and event.get("type") == "image_generation.completed":
                terminal_blocks.append(block)
            else:
                yield block

        if buffer:
            yield "\n".join(buffer) + "\n"

        if admission is not None:
            admission.provider_succeeded = bool(terminal_blocks)
        attempt_latency_ms = (
            attempt_context.elapsed_ms() if attempt_context is not None else None
        )
        # AttemptRecorder joins the accounting session used to update token
        # counters, so one commit covers the attempt plus usage rows.
        # record_attempt=False because the attempt was already staged above.
        async with async_session_maker() as stream_db:
            stream_token = await reload_principal(stream_db, token)
            if stream_token is None:
                if isinstance(token, AccountPrincipal):
                    raise RuntimeError(f"Account {token.owner_id} no longer exists")
                raise RuntimeError(f"Token {token.id} no longer exists")
            if attempt_context is not None:
                await attempt_recorder.record(
                    context=attempt_context,
                    request_id=request_id,
                    channel=channel,
                    requested_model=request.model,
                    provider_model=(channel.model_mapping or {}).get(
                        request.model, request.model
                    ),
                    request_protocol="openai_images",
                    outcome="success",
                    db=stream_db,
                )
            await _record_success(
                stream_db,
                token=stream_token,
                channel=channel,
                request=request,
                response_data=response_data,
                request_id=request_id,
                conversation_id=conversation_id,
                start_time=start_time,
                client_ip=client_ip,
                attempt_context=attempt_context,
                attempt_latency_ms=attempt_latency_ms,
                capacity_snapshot=extract_capacity_snapshot(upstream.headers),
                lease_session_id=lease_session_id,
                lease_migration_reason=lease_migration_reason,
                record_attempt=False,
            )
        for block in terminal_blocks:
            yield block
    except Exception as exc:
        if should_fallback(exc):
            routing_engine.mark_failure(request.model, channel, exc)
        logger.exception("Image generation stream failed for request_id=%s", request_id)
        attempt_latency_ms = (
            attempt_context.elapsed_ms() if attempt_context is not None else None
        )
        try:
            async with async_session_maker() as stream_db:
                stream_token = await reload_principal(stream_db, token)
                await _record_failure(
                    stream_db,
                    token=stream_token or token,
                    channel=channel,
                    model=request.model,
                    error=exc,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    start_time=start_time,
                    client_ip=client_ip,
                    attempt_context=attempt_context,
                    attempt_latency_ms=attempt_latency_ms,
                    phase=ErrorPhase.PROVIDER_STREAM,
                )
        except Exception:
            logger.exception("Failed to record image stream failure")
        error_event = {
            "type": "error",
            "error": {"type": type(exc).__name__, "message": format_error_message(exc)},
        }
        yield f"event: error\ndata: {json.dumps(error_event)}\n\n"
    finally:
        if admission is not None:
            admission.engine.release_attempt(admission)
        await upstream.aclose()
        await http_client.aclose()


@router.post("/images/generations", response_model=None)
async def generate_image(
    image_request: ImageGenerationRequest,
    http_request: Request,
    api_response: Response,
    db: AsyncSession = Depends(get_db),
    token=Depends(get_current_token),
):
    channels = await get_available_channels(image_request.model, token, db)
    client_session = resolve_client_session(
        http_request.headers,
        legacy_user_id=image_request.user,
    )
    conversation_id = client_session.session_id or f"image_{uuid.uuid4().hex[:24]}"
    request_id = http_request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex}"
    client_ip = http_request.client.host if http_request.client else "unknown"
    request_origin = getattr(http_request.state, "request_origin", "client")
    agent_run_id = getattr(http_request.state, "agent_run_id", None)
    start_time = time.time()
    required = {"image_generation"}
    if image_request.stream:
        required.add("stream")
    routing_settings = application_settings.get().routing
    lease_session_id = (
        client_session.session_id
        if routing_settings.affinity_enabled
        and routing_settings.session_lease_enabled
        else None
    )
    lease_preference = await get_session_lease_preference(
        db,
        token_id=token.id,
        owner_id=token.owner_id if isinstance(token, AccountPrincipal) else None,
        session_id=lease_session_id,
        logical_model=image_request.model,
        request_protocol="openai_images",
        channels=channels,
        active_native_channel_ids=routing_engine.available_native_channel_ids(
            channels, image_request.model, "openai_images", required
        ),
        reassess_seconds=(
            routing_settings.session_lease_reassess_seconds
            if routing_settings.affinity_enabled and routing_engine.protocol_affinity_enabled else 0
        ),
    )
    affinity_key = (
        client_session.affinity_key(principal_scope_key(token))
        if routing_settings.affinity_enabled
        else None
    )
    affinity_used = affinity_key is not None
    routing_decision = routing_engine.route(
        channels,
        model=image_request.model,
        token=token,
        request_protocol="openai_images",
        required_capabilities=required,
        affinity_key=affinity_key,
        preferred_channel_id=lease_preference.channel_id,
        lease_reassessment_due=lease_preference.reassessment_due,
    )
    candidates = routing_decision.candidates
    # Defer the routing-decision write: it shares the request transaction
    # with usage accounting below (one commit on the hot path).
    # NOTE: intentionally no flush here — the INSERT batches with the
    # final accounting commit.
    accounting_service.record_routing_decision(
        db,
        request_id=request_id,
        token=token,
        model=image_request.model,
        request_protocol="openai_images",
        decision=routing_decision,
        required_capabilities=required,
        affinity_used=affinity_used,
        features={
            "stream": bool(image_request.stream),
            "size": image_request.size,
            **client_session.routing_features(),
        },
    )
    if not candidates:
        if routing_decision.temporarily_unavailable:
            raise ChannelsTemporarilyUnavailable(
                image_request.model, routing_decision.retry_after_seconds,
                plan_limited=routing_decision.plan_limited)
        raise ChannelException(
            f"No compatible image generation channel for model "
            f"'{image_request.model}'",
            status_code=503,
            original_error=f"Required capabilities: {sorted(required)}",
        )

    http_client = AsyncClient(timeout=_timeout(), limits=UPSTREAM_LIMITS)
    streaming_response_returned = False
    last_error: Exception | None = None
    fallback_reason: str | None = None
    try:
        for attempt, channel in enumerate(candidates):
            admission = routing_engine.admit_attempt(image_request.model, channel)
            if admission is None:
                continue
            attempt_context = AttemptContext.start(
                attempt,
                request_origin=request_origin,
                agent_run_id=agent_run_id,
            )
            attempt_context.admission = admission
            try:
                provider_model = (channel.model_mapping or {}).get(
                    image_request.model, image_request.model
                )
                upstream_request = http_client.build_request(
                    "POST",
                    image_generation_url(channel),
                    headers=image_generation_headers(channel, stream=image_request.stream),
                    json=image_request.provider_payload(provider_model),
                )
                upstream = await http_client.send(
                    upstream_request,
                    stream=image_request.stream,
                )
                try:
                    upstream.raise_for_status()
                except Exception:
                    if image_request.stream:
                        await upstream.aread()
                    await upstream.aclose()
                    raise

                if image_request.stream:
                    # Commit the staged routing-decision row before releasing
                    # the session: streaming accounting runs on a fresh
                    # session after the body completes, and close() would
                    # otherwise roll the staged row back.
                    await db.commit()
                    await db.close()
                    response = AdmissionStreamingResponse(
                        _stream_image_response(
                            upstream=upstream,
                            http_client=http_client,
                            request=image_request,
                            channel=channel,
                            token=token,
                            request_id=request_id,
                            conversation_id=conversation_id,
                            start_time=start_time,
                            client_ip=client_ip,
                            attempt_context=attempt_context,
                            lease_session_id=lease_session_id,
                            lease_migration_reason=session_lease_success_reason(
                                routing_decision, attempt, channel=channel, request_protocol="openai_images"
                            ),
                        ),
                        admission=admission,
                        close_callbacks=(upstream.aclose, http_client.aclose),
                        media_type="text/event-stream",
                    )
                    set_routing_headers(response, channel, image_request.model, attempt > 0, fallback_reason=fallback_reason)
                    # Ownership of http_client transfers to the streaming
                    # generator, which closes it in its own finally block.
                    streaming_response_returned = True
                    return response

                response_data = upstream.json()
                admission.provider_succeeded = response_data.get("error") is None
                await upstream.aclose()
                await _record_success(
                    db,
                    token=token,
                    channel=channel,
                    request=image_request,
                    response_data=response_data,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    start_time=start_time,
                    client_ip=client_ip,
                    attempt_context=attempt_context,
                    capacity_snapshot=extract_capacity_snapshot(upstream.headers),
                    lease_session_id=lease_session_id,
                    lease_migration_reason=session_lease_success_reason(
                        routing_decision, attempt, channel=channel, request_protocol="openai_images"
                    ),
                )
                set_routing_headers(api_response, channel, image_request.model, attempt > 0, fallback_reason=fallback_reason)
                return response_data
            except (HTTPStatusError, RequestError) as exc:
                last_error = exc
                if fallback_reason is None:
                    fallback_reason = (
                        f"{channel.name if (channel.name or '').isascii() else f'channel-{channel.id}'}: "
                        f"{normalize_upstream_error(exc).code}"
                    )
                if should_fallback(exc):
                    routing_engine.mark_failure(image_request.model, channel, exc)
                await _record_failure(
                    db,
                    token=token,
                    channel=channel,
                    model=image_request.model,
                    error=exc,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    start_time=start_time,
                    client_ip=client_ip,
                    attempt_context=attempt_context,
                )
                if should_fallback(exc):
                    continue
                raise ChannelException(
                    f"Image generation failed for model '{image_request.model}'",
                    status_code=classify_error_status(exc),
                    original_error=format_error_message(exc),
                ) from exc
            finally:
                if not streaming_response_returned:
                    admission.engine.release_attempt(admission)

        if last_error is None:
            wait, plan_limited = routing_engine.cooldown_outlook(image_request.model, candidates)
            raise ChannelsTemporarilyUnavailable(image_request.model, wait, plan_limited=plan_limited)
        raise ChannelException(
            f"All image generation channels failed for model '{image_request.model}'",
            status_code=classify_error_status(last_error),
            original_error=format_error_message(last_error),
        )
    finally:
        # Close the client unless a streaming response took ownership of it.
        # The finally also covers paths where _record_failure itself raises,
        # which previously leaked the client.
        if not streaming_response_returned:
            await http_client.aclose()
