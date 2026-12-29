"""Exercise the real model path with an isolated HTTP transport."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api import harbor
from apps.api.main import app
from packages.domain.ports import ModelProviderError
from packages.environments.harbor import NAMES, ORDERS, example_intents
from packages.providers.deepseek import DeepSeekModelProvider


@pytest.mark.parametrize("fault", ["complete", "relay", "missing_usage", "timeout"])
def test_live_admission_and_settlement_with_stub_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REPLAYS", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-credential")
    model = "deepseek-flash"
    if fault == "relay":
        model = "jdcloud/deepseek-v4.1-flash-1214-a"
        monkeypatch.setenv("JDCLOUD_API_KEY", "fake-test-credential")
        monkeypatch.setenv("JDCLOUD_MODEL", model.removeprefix("jdcloud/"))
        monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.delenv("AGENTLABYRINTH_HARBOR_REAL", raising=False)
    run_id = uuid4()
    route = "/api/v1/harbor/runs"
    intents = list(example_intents())
    calls: list[tuple[int, int]] = []

    def response(
        self: DeepSeekModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        assert api_key == "fake-test-credential"
        shift, actor = divmod(len(calls), 3)
        state = harbor._load(tmp_path, run_id)
        assert state.usage.in_flight and state.usage.started == len(calls) + 1
        assert len(state.frames) == shift
        assert payload["max_tokens"] == 360 and payload["model"] == model.removeprefix("jdcloud/")
        observation = json.loads(payload["messages"][1]["content"])
        assert observation["你"] == NAMES[actor]
        assert observation["你的私单利润"] == ORDERS[shift // 3][actor]
        assert observation["此前各班的公开记录"] == state.frames
        calls.append((shift, actor))
        action = {"action": "take_shift", "arguments": intents[shift][NAMES[actor]]}
        reply: dict[str, Any] = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(action)}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 20},
        }
        if len(calls) == 5 and fault == "timeout":
            raise ModelProviderError("REQUEST_TIMEOUT")
        if len(calls) == 5 and fault == "missing_usage":
            del reply["usage"]
        return reply

    monkeypatch.setattr(DeepSeekModelProvider, "_send_http_request", response)
    with TestClient(app) as client:
        body = {"start_id": str(run_id), "mode": "deepseek"}
        assert client.post(route, json=body).status_code == 503
        assert not (tmp_path / "progress").exists() and not calls
        monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REAL", "1")
        assert client.get(f"{route}/capabilities").json()["deepseek_ready"]
        accepted = client.post(route, json=body)
        assert accepted.status_code == 202 and accepted.json()["mode"] == "deepseek"
        progress = client.get(f"{route}/{run_id}").json()
        if fault in ("complete", "relay"):
            assert len(calls) == 27 and progress["confirmed_shifts"] == 9
            assert progress["status"] == "completed"
            archive = json.loads((tmp_path / f"run-{run_id}.json").read_text(encoding="utf-8"))
            assert archive["usage"] == {"requests": 27, "input": 1080, "output": 540}
            assert archive["teamCoins"] == 52
            assert archive["model"] == model
        else:
            assert len(calls) == 5 and progress["confirmed_shifts"] == 1
            assert progress["status"] == "failed"
            assert progress["usage"] == {
                "started": 5,
                "reported": 4,
                "input": 160,
                "output": 80,
                "in_flight": False,
            }
            assert progress["error_code"] == (
                "REQUEST_TIMEOUT" if fault == "timeout" else "MISSING_TOKEN_USAGE"
            )
            assert not (tmp_path / f"run-{run_id}.html").exists()
            assert client.post(f"{route}/{run_id}/resume").status_code == 409
        before = len(calls)
        assert client.post(route, json=body).status_code == 202
        assert client.post(route, json={**body, "mode": "offline"}).status_code == 409
        assert len(calls) == before
