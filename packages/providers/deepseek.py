"""Direct DeepSeek Chat Completions with native tools."""

import os
from typing import Any

from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import AIHubMixModelProvider

DEEPSEEK_MODEL = "deepseek-flash"
JDCLOUD_MODEL = "deepseek-v4.1-flash-1214-a"
JDCLOUD_BASE_URL = "https://modelservice.jdcloud.com/v1"


def jdcloud_configured() -> bool:
    """Only accept the approved deployment, never a client-supplied endpoint."""
    return (
        bool(os.environ.get("JDCLOUD_API_KEY", "").strip())
        and os.environ.get("JDCLOUD_MODEL", "").strip() == JDCLOUD_MODEL
        and os.environ.get("JDCLOUD_BASE_URL", "").strip().rstrip("/") == JDCLOUD_BASE_URL
    )


class DeepSeekModelProvider(AIHubMixModelProvider):
    endpoint = "https://api.deepseek.com"
    provider_name = "deepseek"
    unknown_price_version = "deepseek-official-unverified"

    def __init__(
        self,
        *,
        required_tool: bool = False,
        compact_message_json: bool = False,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(
            base_url=self.endpoint,
            timeout=timeout,
            compact_message_json=compact_message_json,
        )
        self._required_tool = required_tool

    def _resolve_key(self) -> str:
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY is not configured")
        return key

    def _send_http_request(self, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        request = {**payload, "thinking": {"type": "disabled"}}
        request.pop("parallel_tool_calls", None)
        if self._required_tool and request.get("tools"):
            request["tool_choice"] = "required"
        return super()._send_http_request(request, api_key)


class JDCloudModelProvider(DeepSeekModelProvider):
    """Use JD Cloud credentials exclusively for the configured DeepSeek deployment."""

    endpoint = JDCLOUD_BASE_URL
    provider_name = "jdcloud"
    unknown_price_version = "jdcloud-unverified"
    preserve_message_unicode = True

    def _resolve_key(self) -> str:
        if not jdcloud_configured():
            raise RuntimeError("JD Cloud deployment is not configured")
        return os.environ["JDCLOUD_API_KEY"].strip()

    def _send_http_request(self, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        if payload.get("model") != JDCLOUD_MODEL:
            raise ModelProviderError("MODEL_NOT_FOUND")
        return super()._send_http_request(payload, api_key)
