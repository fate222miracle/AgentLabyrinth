"""Offline native tool envelopes through the real single-run service."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.domain.models import JDCLOUD_MODELS, ModelConfig
from packages.domain.ports import ModelProviderError
from packages.providers.gridworld_fake import _SUCCESS_ACTIONS
from packages.providers.jdcloud import JDCloudModelProvider


@pytest.mark.parametrize("route", JDCLOUD_MODELS)
def test_native_turns(route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "runs.sqlite3")
    monkeypatch.setenv("JDCLOUD_API_KEY", "test-only-jdcloud")
    monkeypatch.delenv("JDCLOUD_BASE_URL", raising=False)
    meta = service.get_meta()
    assert route in {m.id for m in meta.models if m.provider == "jdcloud"}
    assert all(route in (t.allowed_model_ids or []) for t in meta.tasks if t.suite == "gridworld")
    request = CreateEpisodeRequest(
        provider="jdcloud", model=route, suite="gridworld", task_id="key-door-001-v1"
    )
    claude = "/cl-" in route
    chat = route.startswith(("jdcloud/qwen-", "jdcloud/GLM-"))
    replies = []
    for i, (name, args) in enumerate(_SUCCESS_ACTIONS):
        key = f"call_{i}"
        usage = dict(input_tokens=23, output_tokens=6)
        if chat:
            call = dict(
                id=key, type="function", function=dict(name=name, arguments=json.dumps(args))
            )
            replies.append(
                dict(
                    choices=[
                        dict(
                            finish_reason="tool_calls",
                            message=dict(tool_calls=[call], reasoning_content="excluded-data"),
                        )
                    ],
                    usage=dict(prompt_tokens=23, completion_tokens=6),
                )
            )
        elif claude:
            replies.append(
                dict(
                    stop_reason="tool_use",
                    content=[
                        dict(type="thinking", thinking="excluded-data"),
                        dict(type="tool_use", id=key, name=name, input=args),
                    ],
                    usage=dict(input_tokens=23, output_tokens=6, cache_read_input_tokens=4),
                )
            )
        else:
            replies.append(
                dict(
                    status="completed",
                    output=[
                        dict(
                            type="function_call", call_id=key, name=name, arguments=json.dumps(args)
                        )
                    ],
                    usage=usage,
                )
            )
    with patch.object(JDCloudModelProvider, "_post_json", side_effect=replies) as post:
        run = asyncio.run(service.execute_episode(request))
    assert run.evaluation.success
    assert run.episode.token_usage.prompt_tokens == len(replies) * (27 if claude else 23)
    assert service.get_episode(run.episode.episode_id) == run
    assert (
        "excluded-data" not in run.model_dump_json()
        and "test-only-jdcloud" not in run.model_dump_json()
    )
    second = post.call_args_list[1]
    suffix = (
        "/v1/chat/completions" if chat else "/anthropic/v1/messages" if claude else "/v1/responses"
    )
    assert second.kwargs["url"] == "https://modelservice.jdcloud.com" + suffix
    payload = second.args[0]
    assert payload["model"] == route.split("/")[1]
    if chat:
        assert payload["tools"][0]["type"] == "function"
        assert payload["tool_choice"] == "auto"
        assert payload["messages"][-1]["role"] == "tool"
    history = json.dumps(payload["messages" if claude or chat else "input"])
    assert history.count("call_0") == 2 and "excluded-data" not in history
    with pytest.raises(ValueError):
        CreateEpisodeRequest(provider="aihubmix", model=route)
    monkeypatch.setenv("JDCLOUD_BASE_URL", "https://example.invalid")
    assert not any(m.provider == "jdcloud" for m in service.get_meta().models)
    with (
        patch.object(JDCloudModelProvider, "_post_json") as blocked,
        pytest.raises(ModelProviderError),
    ):
        asyncio.run(
            JDCloudModelProvider().generate([], [], ModelConfig(provider="jdcloud", model=route))
        )
    blocked.assert_not_called()


@pytest.mark.parametrize("route", ["jdcloud/gt-6-as-a", "jdcloud/cl-fa-5-1-b"])
def test_jdcloud_rejects_missing_usage_and_accounts_for_truncation(
    route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JDCLOUD_API_KEY", "test-only")
    monkeypatch.delenv("JDCLOUD_BASE_URL", raising=False)
    config = ModelConfig(
        provider="jdcloud", model=route, schema_version="1.1", tool_call_mode="single"
    )
    provider = JDCloudModelProvider()
    if "/cl-" in route:
        text = {"stop_reason": "end_turn", "content": [dict(type="text", text="ok")]}
        short: dict[str, object] = {"stop_reason": "max_tokens"}
    else:
        text = {
            "status": "completed",
            "output": [dict(type="message", content=[dict(type="output_text", text="ok")])],
        }
        short = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
    with (
        patch.object(provider, "_post_json", return_value=text),
        pytest.raises(ModelProviderError, match="MISSING_TOKEN_USAGE"),
    ):
        asyncio.run(provider.generate([], [], config))
    with (
        patch.object(
            provider,
            "_post_json",
            return_value={**short, "usage": {"input_tokens": 11, "output_tokens": 5}},
        ),
        pytest.raises(ModelProviderError, match="OUTPUT_TRUNCATED") as exc,
    ):
        asyncio.run(provider.generate([], [], config))
    assert exc.value.token_usage and exc.value.token_usage.completion_tokens == 5
