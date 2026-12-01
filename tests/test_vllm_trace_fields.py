import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

import rotor.api.v1.chat as chat_endpoint
from rotor.adapters.factory import AdapterFactory
from rotor.schemas.channel import ChannelUpdate
from rotor.schemas.request import ChatCompletionRequest
from tests.test_openai_codex_gateway import invoke, prepare


TRACE = {"vllm_xargs": {"ctxdiag_trace": "a" * 32}, "return_token_ids": True}


@pytest.mark.parametrize("provider", ["openai", "azure", "deepseek", "kimi", "minimax", "moonshot", "zhipu"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fields,extra,expected", [
    (TRACE, {}, TRACE),
    ({}, TRACE, TRACE),
    ({"vllm_xargs": {}, "return_token_ids": False}, TRACE,
     {"vllm_xargs": {}, "return_token_ids": False}),
    ({}, {}, {}),
    ({"vllm_xargs": None, "return_token_ids": None}, {}, {}),
])
def test_trace_options_reach_provider_http_request(provider, stream, fields, extra, expected):
    seen = []

    def upstream(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": []})

    request = ChatCompletionRequest.model_validate({
        "model": "model", "messages": [{"role": "user", "content": "hello"}],
        "stream": stream, "unknown_option": "not forwarded", **deepcopy(fields),
    })
    channel = SimpleNamespace(
        type=provider, protocol="openai", base_url="https://mock.invalid/v1",
        key="test-key", model_mapping={}, extra=deepcopy(extra),
    )

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            response = await AdapterFactory.create_adapter(channel, client).make_request(request)
            await response.aclose()

    asyncio.run(exercise())
    assert len(seen) == 1
    assert {key: seen[0][key] for key in TRACE if key in seen[0]} == expected
    assert "unknown_option" not in seen[0]
    assert channel.extra == extra


@pytest.mark.parametrize("fields", [
    {"vllm_xargs": []}, {"vllm_xargs": "trace"}, {"return_token_ids": "not-a-bool"},
])
def test_invalid_trace_request_types_are_rejected(fields):
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate({
            "model": "model", "messages": [{"role": "user", "content": "hello"}], **fields,
        })


@pytest.mark.parametrize("extra", [
    {"vllm_xargs": []}, {"vllm_xargs": "trace"},
    {"return_token_ids": "true"}, {"return_token_ids": 1},
])
def test_invalid_channel_trace_defaults_are_rejected(extra):
    with pytest.raises(ValidationError):
        ChannelUpdate(extra=extra)


@pytest.mark.parametrize("extra", [TRACE, {"vllm_xargs": {}, "return_token_ids": False},
                                    {"vllm_xargs": None, "return_token_ids": None}])
def test_channel_trace_defaults_preserve_values(extra):
    assert ChannelUpdate(extra=deepcopy(extra)).extra == extra


@pytest.mark.parametrize("stream", [False, True])
def test_chat_endpoint_keeps_upstream_token_ids(monkeypatch, stream):
    env = prepare(monkeypatch)
    channel = SimpleNamespace(
        id=1, name="vllm", type="openai", protocol="openai", enabled=True,
        base_url="https://mock.invalid/v1", key="test-key", models=["model"],
        model_mapping={}, extra={}, priority=1, weight=1,
    )
    monkeypatch.setattr(chat_endpoint, "get_available_channels", AsyncMock(return_value=[channel]))
    seen = []
    tokens = [101, 202, 303]
    choice = {"index": 0, "finish_reason": "stop", "token_ids": tokens}
    payload = {
        "id": "chatcmpl-traced", "object": "chat.completion", "created": 1, "model": "model",
        "prompt_token_ids": [10, 20],
        "choices": [{**choice, "message": {"role": "assistant", "content": "OK"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }
    events = [
        {"id": "chatcmpl-traced", "choices": [{**choice, "finish_reason": None,
         "delta": {"content": "OK"}}]},
        {"id": "chatcmpl-traced", "choices": [{"index": 0, "delta": {},
         "finish_reason": "stop", "token_ids": []}], "usage": payload["usage"]},
    ]

    def upstream(request):
        seen.append(json.loads(request.content))
        if stream:
            wire = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=wire + "data: [DONE]\n\n")
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(chat_endpoint, "AsyncClient", lambda **kwargs:
                        httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    result = asyncio.run(invoke(env, "chat", stream, **TRACE))
    assert len(seen) == 1
    assert seen[0]["vllm_xargs"] == TRACE["vllm_xargs"]
    assert seen[0]["return_token_ids"] is True
    if stream:
        received = [json.loads(line[6:]) for line in result.splitlines()
                    if line.startswith("data: ") and line != "data: [DONE]"]
        assert received == events
    else:
        assert result == payload
