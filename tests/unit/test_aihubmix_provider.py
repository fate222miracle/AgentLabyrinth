"""Unit tests for AIHubMixModelProvider with mocked HTTP responses."""

import asyncio
import errno
import http.client
import io
import json
import socket
import ssl
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from packages.domain.models import FinalAnswer, Message, ModelConfig, ToolCall, ToolSchema
from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import AIHubMixModelProvider, list_available_model_ids
from packages.providers.deepseek import DeepSeekModelProvider


def test_jdcloud_preserves_unicode_and_all_history_in_model_visible_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = ToolCall(call_id="1", name="search_documents", arguments={"query": "退款申请"})
    history = [
        Message(role="system", content={"constraints": ["核验完整依据", "先阅读再提交"]}),
        Message(role="user", content={"description": "核验退款审批", "case": "REF-926"}),
        Message(role="assistant", tool_calls=(call,)),
        Message(role="tool", tool_call_id="1", content={"title": "支付核对", "ok": True}),
        Message(role="assistant", content={"note": "保留证据"}),
        Message(role="user", content=r'原文 \u4e2d "双引号"'),
    ]
    monkeypatch.delenv("JDCLOUD_API_KEY", raising=False)
    original = DeepSeekModelProvider()._format_messages(history)
    monkeypatch.setenv("JDCLOUD_API_KEY", "jd-test")
    monkeypatch.setenv("JDCLOUD_MODEL", "deepseek-v4.1-flash-1214-a")
    monkeypatch.setenv("JDCLOUD_BASE_URL", "https://modelservice.jdcloud.com/v1")
    encoded = DeepSeekModelProvider()._format_messages(history)
    assert len(encoded) == len(history)
    assert encoded[-1]["content"] == history[-1].content
    for i in (0, 1, 3, 4):
        assert json.loads(encoded[i]["content"]) == history[i].content
        assert len(encoded[i]["content"]) < len(original[i]["content"])
        assert "\\u" not in encoded[i]["content"]
        assert "\\u" in original[i]["content"]
    assert encoded[2]["tool_calls"][0]["function"]["arguments"] == '{"query":"退款申请"}'
    assert encoded[2]["tool_calls"][0]["id"] == encoded[3]["tool_call_id"] == "1"


@pytest.mark.parametrize("operation", ["catalog", "completion"])
@pytest.mark.parametrize(
    "error,category,code,reading",
    [
        (
            urllib.error.URLError(socket.gaierror(1, "private")),
            "DNS_LOOKUP_FAILED",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
        (
            urllib.error.URLError(ssl.SSLCertVerificationError(1, "private")),
            "TLS_CERTIFICATE_ERROR",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
        (
            urllib.error.URLError(ssl.SSLError(1, "private")),
            "TLS_ERROR",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
        (
            urllib.error.URLError(TimeoutError("private")),
            "REQUEST_TIMEOUT",
            "REQUEST_TIMEOUT",
            False,
        ),
        (TimeoutError("private"), "REQUEST_TIMEOUT", "REQUEST_TIMEOUT", True),
        (
            urllib.error.URLError(ConnectionRefusedError("private")),
            "CONNECTION_REFUSED",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
        (
            urllib.error.URLError(OSError(errno.ENETUNREACH, "private")),
            "NETWORK_UNREACHABLE",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
        (
            ConnectionResetError("private"),
            "CONNECTION_INTERRUPTED",
            "NETWORK_CONNECTION_FAILED",
            True,
        ),
        (
            http.client.IncompleteRead(b"private", 8),
            "CONNECTION_INTERRUPTED",
            "NETWORK_CONNECTION_FAILED",
            True,
        ),
        (
            http.client.BadStatusLine("private"),
            "HTTP_PROTOCOL_ERROR",
            "NETWORK_CONNECTION_FAILED",
            True,
        ),
        (
            urllib.error.URLError("private https://user:secret@example.test/?key=secret"),
            "NETWORK_UNKNOWN",
            "NETWORK_CONNECTION_FAILED",
            False,
        ),
    ],
)
def test_network_failures_keep_safe_diagnostics_without_retry_or_fake_usage(
    operation: str,
    error: OSError | http.client.HTTPException,
    category: str,
    code: str,
    reading: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both discovery and inference handle connection and response-read failures consistently."""
    with (
        patch("packages.providers.aihubmix.get_aihubmix_api_key", return_value="secret"),
        patch("urllib.request.urlopen") as opened,
    ):
        if reading:
            opened.return_value.__enter__.return_value.read.side_effect = error
        else:
            opened.side_effect = error
        with pytest.raises(ModelProviderError) as caught:
            if operation == "catalog":
                list_available_model_ids()
            else:
                AIHubMixModelProvider()._send_http_request({"messages": ["private"]}, "secret")
    assert str(caught.value) == code
    assert caught.value.token_usage is None
    assert caught.value.__suppress_context__
    assert opened.call_count == 1
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.__dict__["operation"] == operation
    assert record.__dict__["network_category"] == category
    assert record.exc_info is None
    assert "private" not in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("split", [None, True])
def test_native_reasoning_split_keeps_legacy_requests_and_uses_content_only(
    split: bool | None,
) -> None:
    """Request native separation explicitly; hidden reasoning never becomes an answer."""
    provider = AIHubMixModelProvider(api_key="mock_key", reasoning_split=split)
    response = {
        "choices": [
            {
                "message": {
                    "content": '{"verdict":"pass"}',
                    "reasoning_content": "private fixture: never expose",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    with patch.object(provider, "_send_http_request", return_value=response) as send:
        result = asyncio.run(
            provider.generate(
                [Message(role="user", content="fixture")],
                [],
                ModelConfig(provider="aihubmix", model="coding-minimax-m2.7-free"),
            )
        )
    payload = send.call_args.args[0]
    assert ("reasoning_split" in payload) is (split is not None)
    if split is not None:
        assert payload["reasoning_split"] is True
    assert isinstance(result.action, FinalAnswer)
    assert result.action.text == '{"verdict":"pass"}'


def test_native_split_never_strips_an_unseparated_reply() -> None:
    """An upstream ignoring the option must still fail the Judge's strict JSON check."""
    provider = AIHubMixModelProvider(api_key="mock_key", reasoning_split=True)
    content = '<think>fixture</think>{"verdict":"pass"}'
    with patch.object(
        provider,
        "_send_http_request",
        return_value={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    ):
        result = asyncio.run(
            provider.generate([], [], ModelConfig(provider="aihubmix", model="fixture"))
        )
    assert isinstance(result.action, FinalAnswer) and result.action.text == content


@pytest.fixture
def dummy_tool() -> ToolSchema:
    return ToolSchema(
        name="query_records",
        description="Query database records",
        parameters={
            "type": "object",
            "properties": {"table": {"type": "string"}},
            "required": ["table"],
        },
        version="1.0.0",
        risk_level="READ_ONLY",
    )


def test_aihubmix_parses_single_tool_call(dummy_tool: ToolSchema) -> None:
    """Ensure valid single tool call parses into ToolCall with simulated=False."""
    provider = AIHubMixModelProvider(api_key="mock_key")
    fake_response = {
        "id": "chatcmpl-123",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_abc123",
                            "type": "function",
                            "function": {
                                "name": "query_records",
                                "arguments": '{"table": "orders"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 15},
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response) as send:
        messages = [Message(role="user", content={"target": "orders"})]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        response = asyncio.run(provider.generate(messages, [dummy_tool], config))

        assert send.call_args.args[0]["parallel_tool_calls"] is False
        assert isinstance(response.action, ToolCall)
        assert response.action.call_id == "call_abc123"
        assert response.action.name == "query_records"
        assert response.action.arguments == {"table": "orders"}
        assert response.token_usage.prompt_tokens == 50
        assert response.token_usage.completion_tokens == 15
        assert response.token_usage.simulated is False
        assert response.estimated_cost.is_known is False
        assert response.estimated_cost.price_table_version == "aihubmix-free-unverified"


def test_aihubmix_parses_final_answer() -> None:
    """Ensure message without tool_calls parses into FinalAnswer."""
    provider = AIHubMixModelProvider(api_key="mock_key")
    fake_response = {
        "id": "chatcmpl-456",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Order ORD-001 has been delivered.",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 30, "completion_tokens": 10},
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response):
        messages = [Message(role="user", content="status")]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        response = asyncio.run(provider.generate(messages, [], config))

        assert isinstance(response.action, FinalAnswer)
        assert response.action.text == "Order ORD-001 has been delivered."
        assert response.token_usage.simulated is False


def test_aihubmix_rejects_multiple_tool_calls(dummy_tool: ToolSchema) -> None:
    """M1 contract strictly accepts exactly one tool call proposal."""
    provider = AIHubMixModelProvider(api_key="mock_key")
    fake_response = {
        "id": "chatcmpl-789",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "call_1", "function": {"name": "f1", "arguments": "{}"}},
                        {"id": "call_2", "function": {"name": "f2", "arguments": "{}"}},
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10},
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response):
        messages = [Message(role="user", content="hi")]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        with pytest.raises(ModelProviderError, match="MULTIPLE_TOOL_CALLS"):
            asyncio.run(provider.generate(messages, [dummy_tool], config))


def test_aihubmix_rejects_malformed_json_args_without_leak(dummy_tool: ToolSchema) -> None:
    """Ensure malformed JSON arguments trigger clear error without leaking raw arguments."""
    provider = AIHubMixModelProvider(api_key="mock_key")
    secret_payload = "super_secret_internal_data_12345"
    fake_response = {
        "id": "chatcmpl-bad",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_bad",
                            "function": {
                                "name": "query_records",
                                "arguments": f"{{malformed_json: {secret_payload}",
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10},
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response):
        messages = [Message(role="user", content="hi")]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        with pytest.raises(ModelProviderError) as exc_info:
            asyncio.run(provider.generate(messages, [dummy_tool], config))
        assert "INVALID_TOOL_ARGUMENTS" in str(exc_info.value)
        assert secret_payload not in str(exc_info.value)


def test_aihubmix_rejects_missing_or_invalid_usage(dummy_tool: ToolSchema) -> None:
    """Ensure response lacking token usage is rejected rather than falsely reporting 0 tokens."""
    provider = AIHubMixModelProvider(api_key="mock_key")
    fake_response_no_usage = {
        "id": "chatcmpl-nousage",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
            }
        ],
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response_no_usage):
        messages = [Message(role="user", content="hi")]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        with pytest.raises(ModelProviderError, match="MISSING_TOKEN_USAGE"):
            asyncio.run(provider.generate(messages, [dummy_tool], config))

    fake_response_invalid_usage = {
        "id": "chatcmpl-invusage",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
            }
        ],
        "usage": {"prompt_tokens": "invalid_string"},
    }

    with patch.object(provider, "_send_http_request", return_value=fake_response_invalid_usage):
        messages = [Message(role="user", content="hi")]
        config = ModelConfig(provider="aihubmix", model="coding-kimi-k3-free")
        with pytest.raises(ModelProviderError, match="INVALID_TOKEN_USAGE"):
            asyncio.run(provider.generate(messages, [dummy_tool], config))


def test_aihubmix_http_errors_are_sanitized() -> None:
    """Ensure HTTP errors raise sanitized fixed error codes without secret or body leaks."""
    provider = AIHubMixModelProvider(api_key="secret_test_key_12345")
    secret_body = b'{"error": "sensitive internal trace with secret_test_key_12345"}'

    # Mock HTTP 401
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://aihubmix.com/v1/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=MagicMock(),
            fp=io.BytesIO(secret_body),
        )
        with pytest.raises(RuntimeError) as exc_info:
            provider._send_http_request({}, "secret_test_key_12345")
        assert "AUTHENTICATION_FAILED" in str(exc_info.value)
        assert "secret_test_key_12345" not in str(exc_info.value)

    # Mock HTTP 429
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://aihubmix.com/v1/chat/completions",
            code=429,
            msg="Too Many Requests",
            hdrs=MagicMock(),
            fp=io.BytesIO(secret_body),
        )
        with pytest.raises(RuntimeError) as exc_info:
            provider._send_http_request({}, "secret_test_key_12345")
        assert "RATE_LIMIT_EXCEEDED" in str(exc_info.value)
        assert "secret_test_key_12345" not in str(exc_info.value)

    # Mock HTTP 400 with upstream channel down
    channel_down_body = b'{"error": {"code": "no_available_channel", "message": "channel down"}}'
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://aihubmix.com/v1/chat/completions",
            code=400,
            msg="Bad Request",
            hdrs=MagicMock(),
            fp=io.BytesIO(channel_down_body),
        )
        with pytest.raises(RuntimeError) as exc_info:
            provider._send_http_request({}, "secret_test_key_12345")
        assert "UPSTREAM_CHANNEL_UNAVAILABLE" in str(exc_info.value)
        assert "channel down" not in str(exc_info.value)

    # Mock HTTP 502
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://aihubmix.com/v1/chat/completions",
            code=502,
            msg="Bad Gateway",
            hdrs=MagicMock(),
            fp=io.BytesIO(secret_body),
        )
        with pytest.raises(RuntimeError) as exc_info:
            provider._send_http_request({}, "secret_test_key_12345")
        assert "UPSTREAM_GATEWAY_ERROR" in str(exc_info.value)
        assert "sensitive" not in str(exc_info.value)


def test_interrupted_http_error_body_preserves_known_status() -> None:
    """A truncated error body cannot hide the received gateway status or expose partial bytes."""
    body = MagicMock()
    body.read.side_effect = http.client.IncompleteRead(b"private secret", 8)
    error = urllib.error.HTTPError("https://example.test", 503, "private", MagicMock(), body)
    with patch("urllib.request.urlopen", side_effect=error) as opened:
        with pytest.raises(ModelProviderError) as caught:
            AIHubMixModelProvider()._send_http_request({}, "secret")
    assert str(caught.value) == "UPSTREAM_GATEWAY_ERROR"
    assert caught.value.token_usage is None
    assert opened.call_count == 1


def test_missing_api_key_raises() -> None:
    """Ensure missing or placeholder key raises descriptive error."""
    provider = AIHubMixModelProvider(api_key="")
    with patch("os.environ.get", return_value=""):
        with patch("pathlib.Path.exists", return_value=False):
            with pytest.raises(RuntimeError, match="AIHUBMIX_API_KEY is not configured"):
                provider._resolve_key()


def test_schema_refs_are_expanded_without_coercing_arguments() -> None:
    """Expose object types directly while keeping strict local validation."""
    from packages.environments.tool_lab.environment import QueryRecordsArgs
    from packages.providers.aihubmix import inline_schema_refs

    source = QueryRecordsArgs.model_json_schema()
    expanded = inline_schema_refs(source)
    assert expanded["properties"]["filters"]["type"] == "object"
    assert "$defs" not in expanded
    assert "$defs" in source
    with pytest.raises(ValueError):
        QueryRecordsArgs.model_validate({"table": "orders", "filters": '{"order_id":"x"}'})


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (404, "model_retired", "MODEL_RETIRED"),
        (503, "no_available_channel", "UPSTREAM_CHANNEL_UNAVAILABLE"),
        (404, "anything", "MODEL_NOT_FOUND"),
    ],
)
def test_upstream_code_classification(status: int, code: str, expected: str) -> None:
    """Known codes survive HTTP wrapping without copying private messages."""
    import json

    body = json.dumps({"error": {"code": code, "message": "secret"}}).encode()
    error = urllib.error.HTTPError(
        "https://example.test", status, "error", MagicMock(), io.BytesIO(body)
    )
    with patch("urllib.request.urlopen", side_effect=error):
        with pytest.raises(ModelProviderError) as caught:
            AIHubMixModelProvider()._send_http_request({}, "test-key")
    assert caught.value.code == expected
    assert "secret" not in str(caught.value)


def test_request_pacing_reserves_start_times() -> None:
    """Failures consume one start, shared across instances and separate event loops."""
    from packages.providers import aihubmix

    now = 100.0

    async def advance(delay: float) -> None:
        nonlocal now
        now += delay

    with (
        patch.object(aihubmix, "_request_pacer", aihubmix._RequestPacer()),
        patch.object(aihubmix, "monotonic", side_effect=lambda: now),
        patch("asyncio.sleep", side_effect=advance) as sleep,
        patch("urllib.request.urlopen", side_effect=urllib.error.URLError("private")) as send,
    ):
        for _ in range(2):
            provider = AIHubMixModelProvider(api_key="test-key", min_request_interval=13)
            with pytest.raises(ModelProviderError, match="NETWORK_CONNECTION_FAILED"):
                asyncio.run(provider.generate([], [], ModelConfig(provider="aihubmix", model="m")))
        sleep.assert_awaited_once_with(13)
        assert send.call_count == 2


def test_compact_message_json_preserves_model_visible_values() -> None:
    messages = [
        Message(role="system", content={"goal": "read a: b", "constraints": []}),
        Message(role="user", content={"known_cells": [{"x": 1, "y": 3}], "visible_targets": []}),
        Message(
            role="assistant",
            tool_calls=(ToolCall(name="inspect", call_id="visible", arguments={}),),
        ),
        Message(role="tool", tool_call_id="visible", content={"position": [1, 3], "key": None}),
        Message(role="user", content="keep literal whitespace: a, b"),
    ]
    standard = AIHubMixModelProvider()._format_messages(messages)
    compact = AIHubMixModelProvider(compact_message_json=True)._format_messages(messages)
    for index in (0, 1, 3):
        assert len(compact[index]["content"]) < len(standard[index]["content"])
        assert json.loads(compact[index]["content"]) == json.loads(standard[index]["content"])
        assert {**compact[index], "content": standard[index]["content"]} == standard[index]
    assert compact[2] == standard[2]
    assert compact[4] == standard[4]


def test_jdcloud_routing_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official-test")
    monkeypatch.setenv("JDCLOUD_API_KEY", "relay-test")
    model = "deepseek-v4.1-flash-1214-a"
    monkeypatch.setenv("JDCLOUD_MODEL", model)
    config = ModelConfig(provider="deepseek", model="jdcloud/" + model)
    provider = DeepSeekModelProvider()
    with patch.object(AIHubMixModelProvider, "_send_http_request") as send:
        send.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1},
        }
        response = asyncio.run(provider.generate([], [], config))
        assert send.call_args.args[0]["model"] == model
        assert send.call_args.args[1] == "relay-test"
        assert provider._base_url == "https://modelservice.jdcloud.com/v1"
        assert response.estimated_cost.price_table_version == "jdcloud-unverified"
        official = ModelConfig(provider="deepseek", model="deepseek-flash")
        with pytest.raises(ModelProviderError, match="AUTHENTICATION_FAILED"):
            asyncio.run(provider.generate([], [], official))
        monkeypatch.setenv("JDCLOUD_BASE_URL", "https://example.invalid/v1")
        for client, request in [(provider, config), (DeepSeekModelProvider(), official)]:
            with pytest.raises(ModelProviderError, match="AUTHENTICATION_FAILED"):
                asyncio.run(client.generate([], [], request))
        send.assert_called_once()


def test_deepseek_uses_its_own_key_and_native_tool_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIHUBMIX_API_KEY", "unrelated")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    provider = DeepSeekModelProvider(required_tool=True)
    config = ModelConfig(provider="deepseek", model="deepseek-flash")
    with patch.object(AIHubMixModelProvider, "_send_http_request") as send:
        with pytest.raises(ModelProviderError, match="AUTHENTICATION_FAILED"):
            asyncio.run(provider.generate([], [], config))
        send.assert_not_called()
        monkeypatch.setenv("DEEPSEEK_API_KEY", "direct-test")
        send.return_value = {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "tool_calls": [
                            {
                                "id": "direct-action",
                                "function": {"name": "inspect", "arguments": "{}"},
                            }
                        ]
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 3},
        }
        result = asyncio.run(
            provider.generate(
                [Message(role="user", content={"goal": "inspect"})],
                [
                    ToolSchema(
                        name="inspect",
                        description="Observe current tile",
                        parameters={"type": "object"},
                        version="1.0",
                        risk_level="READ_ONLY",
                    )
                ],
                config,
            )
        )
    payload, key = send.call_args.args
    assert key == "direct-test" and provider._base_url == "https://api.deepseek.com"
    assert payload["tool_choice"] == "required" and payload["thinking"] == {"type": "disabled"}
    assert "parallel_tool_calls" not in payload
    assert isinstance(result.action, ToolCall) and result.action.name == "inspect"
    assert result.estimated_cost.price_table_version == "deepseek-official-unverified"
    assert result.estimated_cost.is_known is False


@pytest.mark.parametrize("body", [b"[]", b"null", b'"unexpected"'])
def test_completion_requires_json_object(body: bytes) -> None:
    provider = AIHubMixModelProvider(api_key="fixture")
    with patch("urllib.request.urlopen") as send:
        send.return_value.__enter__.return_value.read.return_value = body
        with pytest.raises(ModelProviderError, match="INVALID_MODEL_RESPONSE") as caught:
            asyncio.run(provider.generate([], [], ModelConfig(provider="aihubmix", model="test")))
    assert caught.value.token_usage is None
    send.assert_called_once()


@pytest.mark.parametrize("choice", [{}, {"message": {"content": []}}, {"message": {"content": 7}}])
def test_invalid_final_message_keeps_reported_usage(choice: dict[str, object]) -> None:
    provider = AIHubMixModelProvider(api_key="fixture")
    config = ModelConfig(
        schema_version="1.1", tool_call_mode="single", provider="aihubmix", model="test"
    )
    response = {"choices": [choice], "usage": {"prompt_tokens": 8, "completion_tokens": 2}}
    with patch.object(provider, "_send_http_request", return_value=response) as send:
        with pytest.raises(ModelProviderError, match="INVALID_MODEL_RESPONSE") as caught:
            asyncio.run(provider.generate([], [], config))
    assert caught.value.token_usage is not None
    assert (caught.value.token_usage.prompt_tokens, caught.value.token_usage.completion_tokens) == (
        8,
        2,
    )
    send.assert_called_once()
