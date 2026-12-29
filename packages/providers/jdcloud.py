"""JD Cloud Chat Completions, Responses and Messages routes for explicit single-agent runs."""

import asyncio
import json
import os
from typing import Any

from packages.domain.models import JDCLOUD_MODELS, Message, ModelConfig, ModelResponse, ToolSchema
from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import AIHubMixModelProvider
from packages.providers.deepseek import JDCLOUD_URL


def jdcloud_enabled() -> bool:
    return bool(os.environ.get("JDCLOUD_API_KEY", "").strip()) and (
        os.environ.get("JDCLOUD_BASE_URL", JDCLOUD_URL).strip().rstrip("/") == JDCLOUD_URL
    )


class JDCloudModelProvider(AIHubMixModelProvider):
    provider_name = "jdcloud"
    unknown_price_version = "jdcloud-unverified"

    def __init__(self, *, timeout: float = 60, required_tool: bool = False) -> None:
        super().__init__(base_url=JDCLOUD_URL, timeout=timeout, compact_message_json=True)
        self.required_tool = required_tool

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        if config.provider != "jdcloud" or config.model not in JDCLOUD_MODELS:
            raise ModelProviderError("MODEL_NOT_FOUND")
        if not jdcloud_enabled():
            raise ModelProviderError("AUTHENTICATION_FAILED")
        model = config.model.removeprefix("jdcloud/")
        claude = model.startswith("cl-")
        payload: dict[str, Any] = {"model": model}
        history = self._format_messages(messages)
        schemas = self._format_tools(tools)
        if model.startswith(("qwen-", "GLM-")):
            payload.update(
                messages=history,
                temperature=config.temperature,
                max_tokens=config.max_tokens or 2048,
            )
            if model.startswith("qwen-"):
                payload["enable_thinking"] = False
            else:
                payload["thinking"] = {"type": "disabled"}
            if schemas:
                payload.update(tools=schemas, tool_choice="auto")
            body = await asyncio.to_thread(
                self._send_http_request, payload, os.environ["JDCLOUD_API_KEY"].strip()
            )
            return self._parse_response(body, config)
        definitions = [t["function"] for t in schemas]
        if claude:
            url = "https://modelservice.jdcloud.com/anthropic/v1/messages"
            payload["system"] = "\n".join(m["content"] for m in history if m["role"] == "system")
            payload["messages"] = _messages(history)
            payload["max_tokens"] = config.max_tokens or 2048
            if definitions:
                payload["tools"] = [
                    dict(name=t["name"], description=t["description"], input_schema=t["parameters"])
                    for t in definitions
                ]
                # This route rejects forced tool use.
                payload["tool_choice"] = {
                    "type": "auto",
                    "disable_parallel_tool_use": config.tool_call_mode != "serial",
                }
        else:
            url = JDCLOUD_URL + "/responses"
            payload.update(
                input=_responses(history), store=False, max_output_tokens=config.max_tokens or 2048
            )
            if definitions:
                payload["tools"] = [dict(type="function", strict=False, **t) for t in definitions]
                payload["tool_choice"] = "required" if self.required_tool else "auto"
                payload["parallel_tool_calls"] = config.tool_call_mode == "serial"
        body = await asyncio.to_thread(
            self._post_json,
            payload,
            os.environ["JDCLOUD_API_KEY"].strip(),
            url=url,
            extra_headers={"anthropic-version": "2023-06-01"} if claude else None,
        )
        return self._parse_response(_normalize(body, claude), config)


def _responses(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in history:
        if msg["role"] == "tool":
            items.append(
                dict(
                    type="function_call_output", call_id=msg["tool_call_id"], output=msg["content"]
                )
            )
        else:
            if msg.get("content"):
                items.append({"role": msg["role"], "content": msg["content"]})
            for call in msg.get("tool_calls", []):
                items.append(dict(type="function_call", call_id=call["id"], **call["function"]))
    return items


def _messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in history:
        role = msg["role"]
        if role == "system":
            continue
        blocks: list[dict[str, Any]] = []
        if role == "tool":
            role = "user"
            blocks.append(
                dict(type="tool_result", tool_use_id=msg["tool_call_id"], content=msg["content"])
            )
        elif msg.get("content"):
            blocks.append(dict(type="text", text=msg["content"]))
        for call in msg.get("tool_calls", []):
            fn = call["function"]
            blocks.append(
                dict(
                    type="tool_use",
                    id=call["id"],
                    name=fn["name"],
                    input=json.loads(fn["arguments"]),
                )
            )
        if items and items[-1]["role"] == role:
            items[-1]["content"].extend(blocks)
        else:
            items.append(dict(role=role, content=blocks))
    return items


def _normalize(body: dict[str, Any], claude: bool) -> dict[str, Any]:
    """Reuse the same accounting, tool validation and errors as chat completions."""
    result: dict[str, Any] = {"choices": [{}]}
    usage = body.get("usage")
    if isinstance(usage, dict):
        parts = [usage.get("input_tokens")]
        if claude:
            parts.extend(
                usage.get(key, 0)
                for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
            )
        result["usage"] = {
            "prompt_tokens": sum(parts) if all(type(n) is int and n >= 0 for n in parts) else None,
            "completion_tokens": usage.get("output_tokens"),
        }
    finish = body.get("stop_reason" if claude else "status")
    if finish == "max_tokens" or (
        finish == "incomplete"
        and (body.get("incomplete_details") or {}) == {"reason": "max_output_tokens"}
    ):
        result["choices"][0]["finish_reason"] = "length"
        return result
    if finish not in (("tool_use", "end_turn", "stop_sequence") if claude else ("completed",)):
        return result
    blocks = body.get("content" if claude else "output")
    if not isinstance(blocks, list):
        return result
    texts: list[str] = []
    calls = []
    for block in blocks:
        if not isinstance(block, dict):
            return result
        kind = block.get("type")
        if kind == ("tool_use" if claude else "function_call"):
            args = block.get("input" if claude else "arguments")
            calls.append(
                {
                    "id": block.get("id" if claude else "call_id"),
                    "function": {"name": block.get("name"), "arguments": args},
                }
            )
        elif kind == ("text" if claude else "message"):
            content = [block] if claude else block.get("content")
            if not isinstance(content, list):
                return result
            for part in content:
                if (
                    not isinstance(part, dict)
                    or part.get("type") != ("text" if claude else "output_text")
                    or not isinstance(part.get("text"), str)
                ):
                    return result
                texts.append(part["text"])
        elif kind not in ("reasoning", "thinking", "redacted_thinking"):
            return result
    if (calls or texts) and (not claude or (finish == "tool_use") == bool(calls)):
        result["choices"][0]["message"] = {"tool_calls": calls, "content": "".join(texts)}
    return result
