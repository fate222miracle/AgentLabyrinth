"""AIHubMix ModelProvider implementation for M1 real model execution.

Supports OpenAI-compatible Chat Completions via standard library HTTP.
Ensures strict parameter validation, response mapping, and sanitized error reporting.
"""

import asyncio
import errno
import http.client
import json
import logging
import os
import socket
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import Future
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Any, Literal, NoReturn

from packages.domain.models import (
    EstimatedCost,
    FinalAnswer,
    Message,
    ModelConfig,
    ModelResponse,
    TokenUsage,
    ToolCall,
    ToolCallBatch,
    ToolSchema,
)
from packages.domain.ports import ModelProvider, ModelProviderError

DEFAULT_BASE_URL = "https://aihubmix.com/v1"
DEFAULT_MODEL = "coding-glm-5.3-free"


class _RequestPacer:
    """Process-wide FIFO for spaced starts across provider instances and event loops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: dict[Future[float], None] = {}
        self._next_start = 0.0

    def _leave(self, ticket: Future[float], interval: float | None = None) -> bool:
        """Cancellation and worker dispatch race for the same ticket. Only one wins."""
        with self._lock:
            if ticket not in self._waiting:
                return False
            head = next(iter(self._waiting)) is ticket
            del self._waiting[ticket]
            if interval is not None:
                self._next_start = monotonic() + interval
            if head and self._waiting:
                next(iter(self._waiting)).set_result(self._next_start)
            return True

    async def send(self, interval: float, post: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        ticket: Future[float] = Future()
        with self._lock:
            if not self._waiting:
                ticket.set_result(self._next_start)
            self._waiting[ticket] = None

        def dispatch() -> dict[str, Any]:
            # Start the interval here, even if the thread pool was saturated.
            if not self._leave(ticket, interval):
                raise asyncio.CancelledError
            return post()

        try:
            # Keep ticket completion under the lock even on cancellation.
            ready_at = await asyncio.shield(asyncio.wrap_future(ticket))
            while (delay := ready_at - monotonic()) > 0:
                await asyncio.sleep(delay)
            return await asyncio.to_thread(dispatch)
        finally:
            self._leave(ticket)


_request_pacer = _RequestPacer()


def _transport_failure(
    error: OSError | http.client.HTTPException,
    operation: Literal["catalog", "completion"],
    provider: str = "aihubmix",
) -> ModelProviderError:
    """Log fixed local categories, keeping raw errors out of logs and public artifacts."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        category = "TLS_CERTIFICATE_ERROR"
    elif isinstance(reason, ssl.SSLError):
        category = "TLS_ERROR"
    elif isinstance(reason, socket.gaierror):
        category = "DNS_LOOKUP_FAILED"
    elif isinstance(reason, TimeoutError):
        category = "REQUEST_TIMEOUT"
    elif isinstance(reason, ConnectionRefusedError):
        category = "CONNECTION_REFUSED"
    elif isinstance(reason, (ConnectionError, http.client.IncompleteRead)):
        category = "CONNECTION_INTERRUPTED"
    elif isinstance(reason, http.client.HTTPException):
        category = "HTTP_PROTOCOL_ERROR"
    elif isinstance(reason, OSError) and reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        category = "NETWORK_UNREACHABLE"
    else:
        category = "NETWORK_UNKNOWN"
    logging.getLogger(__name__).warning(
        "provider_network_failure provider=%s operation=%s category=%s",
        provider,
        operation,
        category,
        extra={"provider": provider, "operation": operation, "network_category": category},
    )
    return ModelProviderError(
        "REQUEST_TIMEOUT" if category == "REQUEST_TIMEOUT" else "NETWORK_CONNECTION_FAILED"
    )


def get_aihubmix_api_key() -> str:
    """Safely retrieve AIHubMix API key from environment or project root .env.

    Returns the stripped API key string.
    Raises RuntimeError if key is missing or is still placeholder.
    """
    key = os.environ.get("AIHUBMIX_API_KEY", "").strip()
    if key and key != "your_api_key_here":
        return key

    # Fallback to reading project root .env
    root_dir = Path(__file__).resolve().parents[2]
    env_path = root_dir / ".env"
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() == "AIHUBMIX_API_KEY":
                        val = v.strip().strip("'\"")
                        if val and val != "your_api_key_here":
                            return val
        except Exception:
            pass

    raise RuntimeError(
        "AIHUBMIX_API_KEY is not configured. Please set the environment variable or configure .env"
    )


def list_available_model_ids(timeout: float = 4.0) -> set[str]:
    """Return model IDs visible to the configured API key from the official catalog."""
    req = urllib.request.Request(
        f"{DEFAULT_BASE_URL}/models",
        headers={"Authorization": f"Bearer {get_aihubmix_api_key()}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code == 401:
            code = "AUTHENTICATION_FAILED"
        elif err.code == 429:
            code = "RATE_LIMIT_EXCEEDED"
        elif err.code >= 500:
            code = "UPSTREAM_GATEWAY_ERROR"
        else:
            code = "CLIENT_REQUEST_FAILED"
        raise ModelProviderError(code) from None
    except (OSError, http.client.HTTPException) as err:
        raise _transport_failure(err, "catalog") from None
    except (ValueError, UnicodeError):
        raise ModelProviderError("INVALID_MODEL_RESPONSE") from None

    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise ModelProviderError("INVALID_MODEL_RESPONSE")
    return {
        item["id"] for item in entries if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def inline_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Expand local nonrecursive definitions without coercing model arguments."""

    def expand(value: Any, seen: tuple[str, ...] = ()) -> Any:
        if isinstance(value, list):
            return [expand(item, seen) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            ref = value["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/$defs/") or ref in seen:
                raise ModelProviderError("INVALID_MODEL_RESPONSE")
            name = ref.removeprefix("#/$defs/")
            target = schema.get("$defs", {}).get(name)
            if not isinstance(target, dict):
                raise ModelProviderError("INVALID_MODEL_RESPONSE")
            return expand(
                {**target, **{k: v for k, v in value.items() if k != "$ref"}}, (*seen, ref)
            )
        return {k: expand(v, seen) for k, v in value.items() if k != "$defs"}

    result: dict[str, Any] = expand(schema)
    return result


class AIHubMixModelProvider(ModelProvider):
    """OpenAI-compatible Chat Completions provider for AIHubMix models."""

    provider_name = "aihubmix"
    unknown_price_version = "aihubmix-free-unverified"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        min_request_interval: float = 0.0,
        reasoning_split: bool | None = None,
        compact_message_json: bool = False,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._min_request_interval = min_request_interval
        self._reasoning_split = reasoning_split
        self._compact_message_json = compact_message_json

    def _resolve_key(self) -> str:
        """Resolve API key on demand without persisting in logs or public fields."""
        if self._api_key and self._api_key != "your_api_key_here":
            return self._api_key
        return get_aihubmix_api_key()

    preserve_message_unicode = False

    def _message_json(self, value: object, *, arguments: bool = False) -> str:
        # These JSON strings become model input after the HTTP envelope is decoded.
        if self.preserve_message_unicode:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        compact = self._compact_message_json and not arguments
        return json.dumps(value, separators=(",", ":") if compact else None)

    def _format_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        """Format domain Message list into OpenAI Chat Completions message dicts."""
        formatted: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                formatted.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "call_default",
                        "content": self._message_json(msg.content)
                        if not isinstance(msg.content, str)
                        else msg.content,
                    }
                )
            elif msg.role == "assistant":
                item: dict[str, Any] = {"role": "assistant"}
                if msg.tool_calls:
                    item["content"] = msg.content if isinstance(msg.content, str) else None
                    item["tool_calls"] = [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": self._message_json(tc.arguments, arguments=True)
                                if not isinstance(tc.arguments, str)
                                else tc.arguments,
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                else:
                    item["content"] = (
                        self._message_json(msg.content)
                        if not isinstance(msg.content, str) and msg.content is not None
                        else (msg.content or "")
                    )
                formatted.append(item)
            else:
                formatted.append(
                    {
                        "role": msg.role,
                        "content": self._message_json(msg.content)
                        if not isinstance(msg.content, str)
                        else msg.content,
                    }
                )
        return formatted

    def _format_tools(self, tools: list[ToolSchema]) -> list[dict[str, Any]]:
        """Format domain ToolSchema list into OpenAI tools schema."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": inline_schema_refs(t.parameters),
                },
            }
            for t in tools
        ]

    def _send_http_request(self, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        return self._post_json(payload, api_key, url=f"{self._base_url}/chat/completions")

    def _post_json(
        self,
        payload: dict[str, Any],
        api_key: str,
        *,
        url: str,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute synchronous HTTP POST request with sanitized error handling."""
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "AgentLabyrinth-M1/0.1",
                **(extra_headers or {}),
            },
            method="POST",
        )

        req.add_unredirected_header("Authorization", f"Bearer {api_key}")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                resp_bytes = resp.read()
                body = json.loads(resp_bytes.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ModelProviderError("INVALID_MODEL_RESPONSE")
                return body
        except urllib.error.HTTPError as err:
            upstream_code = None
            try:
                body = json.loads(err.read(65536))
                error = body.get("error", {})
                if isinstance(error, dict):
                    upstream_code = error.get("code")
            except (ValueError, AttributeError, OSError, http.client.HTTPException):
                pass
            # Inspect only known codes, including when upstream wraps them in 5xx.
            if err.code == 401:
                code = "AUTHENTICATION_FAILED"
            elif err.code == 402 and self.provider_name in ("deepseek", "jdcloud"):
                code = "INSUFFICIENT_BALANCE"
            elif err.code == 429:
                code = "RATE_LIMIT_EXCEEDED"
            elif upstream_code == "no_available_channel":
                code = "UPSTREAM_CHANNEL_UNAVAILABLE"
            elif upstream_code == "model_retired":
                code = "MODEL_RETIRED"
            elif err.code == 404:
                code = "MODEL_NOT_FOUND"
            elif err.code >= 500:
                code = "UPSTREAM_GATEWAY_ERROR"
            else:
                code = "CLIENT_REQUEST_FAILED"
            raise ModelProviderError(code) from None
        except (OSError, http.client.HTTPException) as err:
            raise _transport_failure(err, "completion", self.provider_name) from None
        except (ValueError, UnicodeError):
            raise ModelProviderError("INVALID_MODEL_RESPONSE") from None

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        """Request Chat Completions from AIHubMix and map response to ModelResponse."""
        try:
            api_key = self._resolve_key()
        except RuntimeError:
            raise ModelProviderError("AUTHENTICATION_FAILED") from None
        model_id = (
            config.model if config.model and config.model != "fake-orders-v1" else DEFAULT_MODEL
        )

        payload: dict[str, Any] = {
            "model": model_id,
            "messages": self._format_messages(messages),
            "temperature": config.temperature,
        }
        if config.max_tokens is not None:
            payload["max_tokens"] = config.max_tokens
        if self._reasoning_split is not None:
            payload["reasoning_split"] = self._reasoning_split

        if tools:
            payload["tools"] = self._format_tools(tools)
            payload["tool_choice"] = "auto"
            payload["parallel_tool_calls"] = config.tool_call_mode == "serial"

        if self._min_request_interval > 0:
            response_data = await _request_pacer.send(
                self._min_request_interval, lambda: self._send_http_request(payload, api_key)
            )
        else:
            response_data = await asyncio.to_thread(self._send_http_request, payload, api_key)

        return self._parse_response(response_data, config)

    def _parse_response(self, response_data: dict[str, Any], config: ModelConfig) -> ModelResponse:
        usage_data = response_data.get("usage")
        token_usage = None
        if isinstance(usage_data, dict):
            prompt_tokens = usage_data.get("prompt_tokens")
            completion_tokens = usage_data.get("completion_tokens")
            if (
                type(prompt_tokens) is int
                and prompt_tokens >= 0
                and type(completion_tokens) is int
                and completion_tokens >= 0
            ):
                token_usage = TokenUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    simulated=False,
                )

        def reject(code: str) -> NoReturn:
            raise ModelProviderError(
                code, token_usage=token_usage if config.schema_version == "1.1" else None
            )

        choices = response_data.get("choices")
        if not choices or not isinstance(choices, list):
            reject("EMPTY_MODEL_CHOICES")
        if not isinstance(choices[0], dict):
            reject("INVALID_MODEL_RESPONSE")

        if choices[0].get("finish_reason") == "length":
            reject("OUTPUT_TRUNCATED")
        choice_msg = choices[0].get("message")
        if not isinstance(choice_msg, dict):
            reject("INVALID_MODEL_RESPONSE")
        tool_calls = choice_msg.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            reject("INVALID_MODEL_RESPONSE")

        action: ToolCall | FinalAnswer | ToolCallBatch
        if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
            if len(tool_calls) > 1 and config.tool_call_mode != "serial":
                reject("MULTIPLE_TOOL_CALLS")
            if len(tool_calls) > 8:
                reject("TOOL_BATCH_TOO_LARGE")
            calls: list[ToolCall] = []
            for tc in tool_calls:
                if not isinstance(tc, dict) or not isinstance(tc.get("function"), dict):
                    reject("MALFORMED_TOOL_ARGUMENTS")
                call_id = tc.get("id") or "call_unknown"
                if config.schema_version == "1.1" and (
                    not isinstance(tc.get("id"), str) or not tc["id"].strip()
                ):
                    reject("MALFORMED_TOOL_ARGUMENTS")
                func = tc.get("function", {})
                name = func.get("name", "")
                raw_args = func.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    reject("INVALID_TOOL_ARGUMENTS")
                if not isinstance(parsed_args, dict) or not isinstance(name, str) or not name:
                    reject("MALFORMED_TOOL_ARGUMENTS")
                try:
                    calls.append(ToolCall(call_id=call_id, name=name, arguments=parsed_args))
                except ValueError:
                    reject("MALFORMED_TOOL_ARGUMENTS")
            action = calls[0] if len(calls) == 1 else ToolCallBatch(calls=tuple(calls))
        else:
            content = choice_msg.get("content")
            if content is not None and not isinstance(content, str):
                reject("INVALID_MODEL_RESPONSE")
            action = FinalAnswer(text=content or "")

        if not isinstance(usage_data, dict):
            raise ModelProviderError("MISSING_TOKEN_USAGE")
        if token_usage is None:
            raise ModelProviderError("INVALID_TOKEN_USAGE")

        # Cost tracking for AIHubMix free models (unverified free tier)
        estimated_cost = EstimatedCost(
            amount=Decimal("0"),
            currency="USD",
            price_table_version=self.unknown_price_version,
            estimated=True,
            is_known=False,
        )

        return ModelResponse(
            schema_version="1.1" if isinstance(action, ToolCallBatch) else "1.0",
            action=action,
            token_usage=token_usage,
            estimated_cost=estimated_cost,
        )
