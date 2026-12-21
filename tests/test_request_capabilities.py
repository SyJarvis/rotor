import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

import rotor.api.v1.anthropic as anthropic_endpoint
import rotor.api.v1.chat as chat_endpoint
from rotor.core.exceptions import ChannelException
from rotor.gateway.accounting import AccountingService
from rotor.gateway.capabilities import (
    anthropic_required_capabilities,
    chat_required_capabilities,
)
from rotor.gateway.routing import RoutingEngine
from rotor.schemas.request import AnthropicMessageRequest, ChatCompletionRequest


def _channel(channel_id, protocol, capabilities=None, provider_type="openai"):
    return SimpleNamespace(
        id=channel_id,
        name=f"channel-{channel_id}",
        type=provider_type,
        protocol=protocol,
        priority=10,
        weight=1,
        enabled=True,
        extra={} if capabilities is None else {"capabilities": capabilities},
        model_mapping={},
        base_url="https://provider.example/v1",
        key="test-key",
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"tools": [{"type": "function", "function": {"name": "lookup"}}]}, {"function_call"}),
        ({"messages": [{"role": "assistant", "tool_calls": [{
            "id": "call-1", "function": {"name": "lookup", "arguments": "{}"},
        }]}]}, {"function_call"}),
        ({"messages": [{"role": "tool", "tool_call_id": "call-1", "content": "ok"}]}, {"function_call"}),
        ({"stream": True, "messages": [{"role": "user", "content": [{
            "type": "image_url", "image_url": {"url": "https://image.example/a.png"},
        }]}]}, {"stream", "vision"}),
        ({"max_completion_tokens": 32}, set()),
        ({"parallel_tool_calls": False}, set()),
        ({"response_format": {"type": "text"}}, set()),
        ({"response_format": {"type": "json_object"}}, {"structured_output"}),
        ({"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}}, {"structured_output"}),
        ({"response_format": {"type": "json_object", "extra_vendor": True}}, {"structured_output"}),
        ({"response_format": {"type": "vendor_custom"}}, set()),
        ({"response_format": {"type": "json_schema"}}, set()),
        ({"messages": [{"role": "assistant", "content": "ok", "reasoning_content": "thought"}]}, set()),
        ({"reasoning_effort": "high"}, {"reasoning_effort"}),
    ],
)
def test_chat_request_capabilities(fields, expected):
    request = ChatCompletionRequest.model_validate({
        "model": "model-a", "messages": [{"role": "user", "content": "hello"}], **fields,
    })
    assert chat_required_capabilities(request) == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"tools": [{"name": "lookup", "input_schema": {"type": "object"}}]}, {"function_call"}),
        ({"messages": [{"role": "assistant", "content": [{
            "type": "tool_use", "id": "tool-1", "name": "lookup", "input": {},
        }]}]}, {"function_call"}),
        ({"messages": [{"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "tool-1", "content": "ok",
        }]}]}, {"function_call"}),
        ({"stream": True, "messages": [{"role": "user", "content": [{
            "type": "image", "source": {"type": "url", "url": "https://image.example/a.png"},
        }]}]}, {"stream", "vision"}),
        ({"thinking": {"type": "adaptive"}}, set()),
        ({"top_k": 40, "context_management": {"edits": []}, "output_config": {"effort": "high"}}, set()),
        ({"tool_choice": {"type": "auto", "disable_parallel_tool_use": True}}, set()),
        ({"tools": [{"type": "web_search_20250305", "name": "web_search"}]}, {"function_call"}),
        ({"messages": [{"role": "user", "content": [{
            "type": "document", "source": {"type": "text", "data": "document body"},
        }]}]}, set()),
        ({"messages": [{"role": "assistant", "content": [{
            "type": "thinking", "thinking": "thought", "signature": "sig",
        }]}]}, set()),
        ({"messages": [{"role": "user", "content": [{
            "type": "future_native_block", "payload": "keep me",
        }]}]}, set()),
        ({"messages": [{"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "tool-1", "content": "failed", "is_error": True,
        }]}]}, {"function_call"}),
        ({"messages": [{"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "tool-1", "content": [{
                "type": "image", "source": {"type": "url", "url": "https://image.example/a.png"},
            }],
        }]}]}, {"function_call", "vision"}),
    ],
)
def test_anthropic_request_capabilities(fields, expected):
    request = AnthropicMessageRequest.model_validate({
        "model": "model-a", "max_tokens": 128,
        "messages": [{"role": "user", "content": "hello"}], **fields,
    })
    assert anthropic_required_capabilities(request) == expected


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "openai_responses"])
def test_vision_respects_allow_list_and_lease(protocol):
    channels = [_channel(1, protocol, []), _channel(2, protocol, ["vision"])]
    decision = RoutingEngine().route(
        channels, "model-a", required_capabilities={"vision"}, preferred_channel_id=1,
    )
    assert [channel.id for channel in decision.candidates] == [2]
    assert not decision.lease_used


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_function_calls_respect_explicit_allow_list(protocol):
    channels = [_channel(1, protocol, []), _channel(2, protocol, ["function_call"])]
    decision = RoutingEngine().route(channels, "model-a", required_capabilities={"function_call"})
    assert [channel.id for channel in decision.candidates] == [2]


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "openai_responses"])
def test_missing_allow_list_preserves_compatibility(protocol):
    channel = _channel(1, protocol)
    assert RoutingEngine().route(
        [channel], "model-a", required_capabilities={"stream", "function_call", "vision"},
    ).candidates == [channel]


@pytest.mark.parametrize(
    ("required", "preferred", "expected_ids"),
    [
        ({"openai_chat_native"}, 3, [1]),
        ({"anthropic_native"}, 3, [2]),
        ({"reasoning_effort"}, 2, [1, 3]),
        ({"structured_output"}, 2, [1, 3]),
    ],
)
def test_protocol_guards_precede_protocol_affinity_and_lease(required, preferred, expected_ids):
    channels = [_channel(1, "openai"), _channel(2, "anthropic"), _channel(3, "openai_responses")]
    decision = RoutingEngine(strategy="fallback_order").route(
        channels, "model-a", required_capabilities=required,
        preferred_channel_id=preferred,
    )
    assert [channel.id for channel in decision.candidates] == expected_ids
    assert not decision.lease_used


def _patch_endpoint(monkeypatch, endpoint, channels, *, preferred_channel_id=1, headers=None):
    from rotor.services.session_leases import SessionLeasePreference
    monkeypatch.setattr(endpoint, "get_available_channels", AsyncMock(return_value=channels))
    monkeypatch.setattr(
        endpoint,
        "get_session_lease_preference",
        AsyncMock(return_value=SessionLeasePreference(preferred_channel_id)),
    )
    monkeypatch.setattr(endpoint, "routing_engine", RoutingEngine(strategy="fallback_order"))
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    return Request({
        "type": "http", "method": "POST", "path": "/v1/messages",
        "headers": raw_headers, "client": ("127.0.0.1", 1),
    })


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("capability", ["function_call", "vision"])
def test_endpoint_rejects_unsupported_tools_or_images_before_upstream(monkeypatch, protocol, capability):
    endpoint = chat_endpoint if protocol == "openai" else anthropic_endpoint
    http_request = _patch_endpoint(monkeypatch, endpoint, [_channel(1, protocol, [])])
    create_client = Mock(side_effect=AssertionError("must not create an upstream client"))
    monkeypatch.setattr(endpoint, "AsyncClient", create_client)
    fields = {"model": "model-a", "messages": [{"role": "user", "content": "hello"}]}
    if capability == "function_call":
        if protocol == "openai":
            fields["messages"] = [{"role": "tool", "tool_call_id": "call-1", "content": "ok"}]
        else:
            fields["messages"][0]["content"] = [{"type": "tool_result", "tool_use_id": "call-1", "content": "ok"}]
    else:
        fields["messages"][0]["content"] = [
            {"type": "image_url", "image_url": {"url": "https://image.example/a.png"}}
            if protocol == "openai" else
            {"type": "image", "source": {"type": "url", "url": "https://image.example/a.png"}}
        ]
    request = ChatCompletionRequest.model_validate(fields) if protocol == "openai" else AnthropicMessageRequest.model_validate({**fields, "max_tokens": 128})
    handler = endpoint.chat_completions if protocol == "openai" else endpoint.messages
    with pytest.raises(ChannelException) as captured:
        asyncio.run(handler(request, http_request, Response(), db=SimpleNamespace(), token=SimpleNamespace(id=7)))
    assert captured.value.status_code == 503
    assert capability in captured.value.detail["error"]["message"]
    create_client.assert_not_called()


@pytest.mark.parametrize("has_native_channel", [True, False])
def test_anthropic_extension_fields_prefer_native_or_fallback_to_openai(monkeypatch, has_native_channel):
    channels = [_channel(1, "openai")]
    if has_native_channel:
        channels.append(_channel(2, "anthropic", provider_type="anthropic"))
    http_request = _patch_endpoint(
        monkeypatch,
        anthropic_endpoint,
        channels,
        preferred_channel_id=None,
    )
    seen = []
    anthropic_response = {
        "id": "msg-1", "type": "message", "role": "assistant", "model": "model-a",
        "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
        "usage": {"input_tokens": 4, "output_tokens": 1},
    }
    openai_response = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "model-a",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
    }

    def upstream(request):
        seen.append((request.url.path, dict(request.headers), json.loads(request.content)))
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json=anthropic_response)
        return httpx.Response(200, json=openai_response)

    monkeypatch.setattr(anthropic_endpoint, "AsyncClient", lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    accounting = SimpleNamespace(
        record_routing_decision=Mock(), record_success=AsyncMock(),
        extract_usage=AccountingService().extract_usage,
    )
    monkeypatch.setattr(anthropic_endpoint, "accounting_service", accounting)
    monkeypatch.setattr(anthropic_endpoint, "attempt_recorder", SimpleNamespace(record=AsyncMock()))
    monkeypatch.setattr(anthropic_endpoint, "conversation_store", SimpleNamespace(
        start=AsyncMock(return_value=SimpleNamespace(conversation_id="conv-1")),
        append_routing=AsyncMock(), append_response=AsyncMock(), append_usage=AsyncMock(), finish=AsyncMock(),
    ))
    fields = {
        "model": "model-a", "max_tokens": 128, "thinking": {"type": "adaptive"},
        "messages": [
            {"role": "user", "content": [{"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "the actual document"}}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "the prior thought", "signature": "sig-1"}]},
        ],
    }
    request = AnthropicMessageRequest.model_validate(fields)
    result = asyncio.run(
        anthropic_endpoint.messages(
            request,
            http_request,
            Response(),
            db=SimpleNamespace(commit=AsyncMock()),
            token=SimpleNamespace(id=7),
        )
    )
    assert len(seen) == 1
    path, _, body = seen[0]
    if has_native_channel:
        assert path == "/v1/messages"
        assert result == anthropic_response
        assert body["messages"] == fields["messages"]
        assert body["thinking"] == fields["thinking"]
    else:
        assert path == "/v1/chat/completions"
        assert result["type"] == "message"
        assert result["content"] == [{"type": "text", "text": "ok"}]
        assert "thinking" not in body


@pytest.mark.parametrize("has_native_channel", [False, True])
def test_claude_code_request_routes_to_native_or_falls_back_to_openai(monkeypatch, has_native_channel):
    channels = [_channel(1, "openai")]
    if has_native_channel:
        channels.append(_channel(2, "anthropic", provider_type="anthropic"))
    beta_header = "interleaved-thinking-2025-05-14,context-management-2025-06-27"
    http_request = _patch_endpoint(
        monkeypatch,
        anthropic_endpoint,
        channels,
        preferred_channel_id=None,
        headers={"anthropic-beta": beta_header},
    )
    seen = []
    anthropic_response = {
        "id": "msg-cc-1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": [{"type": "text", "text": "done"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }
    openai_response = {
        "id": "chatcmpl-cc-1",
        "object": "chat.completion",
        "model": "claude-sonnet-4-5",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "done"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }

    def upstream(request):
        seen.append((request.url.path, dict(request.headers), json.loads(request.content)))
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json=anthropic_response)
        return httpx.Response(200, json=openai_response)

    monkeypatch.setattr(
        anthropic_endpoint,
        "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    accounting = SimpleNamespace(
        record_routing_decision=Mock(),
        record_success=AsyncMock(),
        extract_usage=AccountingService().extract_usage,
    )
    monkeypatch.setattr(anthropic_endpoint, "accounting_service", accounting)
    monkeypatch.setattr(anthropic_endpoint, "attempt_recorder", SimpleNamespace(record=AsyncMock()))
    monkeypatch.setattr(anthropic_endpoint, "conversation_store", SimpleNamespace(
        start=AsyncMock(return_value=SimpleNamespace(conversation_id="conv-cc-1")),
        append_routing=AsyncMock(),
        append_response=AsyncMock(),
        append_usage=AsyncMock(),
        finish=AsyncMock(),
    ))

    fields = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 1024,
        "thinking": {"type": "adaptive", "display": "omitted"},
        "context_management": {
            "edits": [{"type": "clear_thinking_20251015", "keep": "all"}],
        },
        "output_config": {"effort": "high"},
        "tools": [
            {
                "name": "Read",
                "description": "Read a file",
                "input_schema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
                "defer_loading": True,
            },
            {
                "type": "web_search_20250305",
                "name": "web_search",
            },
        ],
        "messages": [
            {"role": "user", "content": "Inspect the repository."},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Let me check.", "signature": "sig-cc"},
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "README.md"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "not found", "is_error": True},
                    {"type": "text", "text": "Try another file."},
                ],
            },
        ],
    }
    request = AnthropicMessageRequest.model_validate(fields)
    result = asyncio.run(
        anthropic_endpoint.messages(
            request,
            http_request,
            Response(),
            db=SimpleNamespace(commit=AsyncMock()),
            token=SimpleNamespace(id=7),
        )
    )

    assert len(seen) == 1
    path, headers, body = seen[0]
    if has_native_channel:
        assert path == "/v1/messages"
        assert headers.get("anthropic-beta") == beta_header
        assert body["thinking"] == fields["thinking"]
        assert body["context_management"] == fields["context_management"]
        assert body["output_config"] == fields["output_config"]
        assert body["tools"] == fields["tools"]
        assert result == anthropic_response
    else:
        assert path == "/v1/chat/completions"
        assert "anthropic-beta" not in headers
        assert "thinking" not in body
        assert "context_management" not in body
        assert "output_config" not in body
        assert body["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "Read",
                    "description": "Read a file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        assert result["type"] == "message"
        assert result["content"] == [{"type": "text", "text": "done"}]
        assert result["stop_reason"] == "end_turn"
