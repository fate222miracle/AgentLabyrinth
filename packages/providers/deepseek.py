"""DeepSeek Chat Completions with native tool or single-action JSON mode."""

import asyncio
import json
import math
import os
from decimal import Decimal
from typing import Any, Literal, NoReturn
from uuid import uuid4

from packages.domain.models import (
    DEEPSEEK_MODEL_IDS,
    EstimatedCost,
    Message,
    ModelConfig,
    ModelResponse,
    TokenUsage,
    ToolCall,
    ToolSchema,
)
from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import AIHubMixModelProvider, inline_schema_refs

DEEPSEEK_MODEL = "deepseek-flash"
JDCLOUD_URL = "https://modelservice.jdcloud.com/v1"


def configured_deepseek_model() -> str | None:
    """Select one gateway. A broken relay configuration must not bill the official key."""
    if os.environ.get("JDCLOUD_API_KEY", "").strip():
        model = "jdcloud/" + os.environ.get("JDCLOUD_MODEL", "").strip()
        url = os.environ.get("JDCLOUD_BASE_URL", JDCLOUD_URL).strip().rstrip("/")
        return model if url == JDCLOUD_URL and model in DEEPSEEK_MODEL_IDS else None
    return DEEPSEEK_MODEL if os.environ.get("DEEPSEEK_API_KEY", "").strip() else None


SINGLE_ACTION_PROTOCOL: Literal["cold-chain-single-action-json-v1"] = (
    "cold-chain-single-action-json-v1"
)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON key")
        obj[key] = value
    return obj


def _reject_non_finite(token: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant: {token}")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite float in action JSON: {token}")
    return value


def parse_single_action_json(raw: str) -> ToolCall:
    """Strictly parse `{"action": "<tool>", "arguments": {...}}` with no extra keys or text."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("Empty JSON action response")
    parsed = json.loads(
        stripped,
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_reject_non_finite,
        parse_float=_parse_finite_float,
    )
    if not isinstance(parsed, dict) or set(parsed.keys()) != {"action", "arguments"}:
        raise ValueError("Action JSON must contain only 'action' and 'arguments'")
    action_name = parsed["action"]
    arguments = parsed["arguments"]
    if not isinstance(action_name, str) or not action_name.strip():
        raise ValueError("Action name must be a non-empty string")
    if not isinstance(arguments, dict):
        raise ValueError("Action arguments must be a JSON object")
    return ToolCall(call_id=f"json-{uuid4()}", name=action_name, arguments=arguments)


class DeepSeekModelProvider(AIHubMixModelProvider):
    provider_name = "deepseek"
    unknown_price_version = "deepseek-official-unverified"

    def __init__(
        self,
        *,
        required_tool: bool = False,
        compact_message_json: bool = False,
        single_action_json: bool = False,
        timeout: float = 30.0,
    ) -> None:
        self._model = configured_deepseek_model() or DEEPSEEK_MODEL
        relay = self._model.startswith("jdcloud/")
        self._key_name = "JDCLOUD_API_KEY" if relay else "DEEPSEEK_API_KEY"
        if relay:
            self.preserve_message_unicode = True
            self.unknown_price_version = "jdcloud-unverified"
        super().__init__(
            base_url=JDCLOUD_URL if relay else "https://api.deepseek.com",
            timeout=timeout,
            compact_message_json=compact_message_json,
        )
        self._required_tool = required_tool
        self._single_action_json = single_action_json

    def _resolve_key(self) -> str:
        if configured_deepseek_model() != self._model:
            raise RuntimeError("DeepSeek gateway unavailable or changed")
        return os.environ[self._key_name].strip()

    def _send_http_request(self, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        request = {**payload, "thinking": {"type": "disabled"}}
        request.pop("parallel_tool_calls", None)
        if not self._single_action_json and self._required_tool and request.get("tools"):
            request["tool_choice"] = "required"
        return super()._send_http_request(request, api_key)

    def _format_single_action_messages(
        self, messages: list[Message], tools: list[ToolSchema]
    ) -> list[dict[str, Any]]:
        tool_specs = [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": inline_schema_refs(tool.parameters),
            }
            for tool in tools
        ]
        formatted: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                base = (
                    msg.content if isinstance(msg.content, dict) else {"instruction": msg.content}
                )
                system_payload: dict[str, Any] = {
                    **base,
                    "protocol": SINGLE_ACTION_PROTOCOL,
                    "response_format": {"action": "<tool_name>", "arguments": {}},
                    "instruction": (
                        "Return exactly one JSON object with only keys 'action' and 'arguments'. "
                        "Select 'action' from allowed_tools and match its parameters schema. "
                        "Do not include markdown, comments, or extra keys."
                    ),
                    "allowed_tools": tool_specs,
                }
                formatted.append(
                    {"role": "system", "content": json.dumps(system_payload, ensure_ascii=False)}
                )
            elif msg.role == "assistant" and msg.tool_calls:
                tc = msg.tool_calls[0]
                formatted.append(
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {"action": tc.name, "arguments": tc.arguments}, ensure_ascii=False
                        ),
                    }
                )
            else:
                role = "user" if msg.role == "tool" else msg.role
                content = (
                    json.dumps(msg.content, ensure_ascii=False)
                    if not isinstance(msg.content, str) and msg.content is not None
                    else (msg.content or "")
                )
                formatted.append({"role": role, "content": content})
        return formatted

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        if config.model != self._model or config.provider != self.provider_name:
            raise ModelProviderError("AUTHENTICATION_FAILED")
        if self._model.startswith("jdcloud/"):
            config = config.model_copy(update={"model": self._model.removeprefix("jdcloud/")})
        if not self._single_action_json:
            return await super().generate(messages, tools, config)

        try:
            api_key = self._resolve_key()
        except RuntimeError:
            raise ModelProviderError("AUTHENTICATION_FAILED") from None

        payload: dict[str, Any] = {
            "model": config.model,
            "messages": self._format_single_action_messages(messages, tools),
            "temperature": config.temperature,
            "response_format": {"type": "json_object"},
        }
        if config.max_tokens is not None:
            payload["max_tokens"] = config.max_tokens

        response_data = await asyncio.to_thread(self._send_http_request, payload, api_key)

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
        finish_reason = choices[0].get("finish_reason")
        if finish_reason == "length":
            reject("OUTPUT_TRUNCATED")
        if finish_reason != "stop":
            reject("INVALID_MODEL_RESPONSE")

        choice_msg = choices[0].get("message", {})
        if not isinstance(choice_msg, dict):
            reject("INVALID_MODEL_RESPONSE")
        if choice_msg.get("tool_calls"):
            reject("INVALID_MODEL_RESPONSE")

        content = choice_msg.get("content")
        if not isinstance(content, str):
            reject("INVALID_MODEL_RESPONSE")
        try:
            action = parse_single_action_json(content)
        except (ValueError, json.JSONDecodeError):
            reject("INVALID_MODEL_RESPONSE")

        if not isinstance(usage_data, dict):
            raise ModelProviderError("MISSING_TOKEN_USAGE")
        if token_usage is None:
            raise ModelProviderError("INVALID_TOKEN_USAGE")

        return ModelResponse(
            schema_version="1.0",
            action=action,
            token_usage=token_usage,
            estimated_cost=EstimatedCost(
                amount=Decimal("0"),
                currency="USD",
                price_table_version=self.unknown_price_version,
                estimated=True,
                is_known=False,
            ),
        )
