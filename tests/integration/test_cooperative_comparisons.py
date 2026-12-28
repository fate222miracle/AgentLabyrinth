"""Exercise the saved prefixes across real process exits."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from time import sleep
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from apps.api.main import app, get_episode_service
from apps.api.service import EpisodeService
from packages.application.cooperative_handoff import FakeHandoffProvider, run_cooperative
from packages.application.cooperative_substitution import FakeSubstitutionProvider
from packages.domain.models import Message, ModelConfig, ModelResponse, ToolCall, ToolSchema
from packages.infrastructure.cooperative_store import table
from packages.providers.deepseek import DeepSeekModelProvider

HEADERS = {"origin": "http://127.0.0.1:5173", "content-type": "application/json"}
ENDPOINT = "/api/v1/cooperative-comparisons"
START = {"schema_version": "1.0", "task_id": "cold-chain-handoff-001-v1", "provider": "fake"}

EXIT_AT_TURN = """
import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import patch
from apps.api.service import EpisodeService

async def run():
    path, turn, when, *task = sys.argv[1:]
    manager = EpisodeService(database_path=Path(path)).cooperative
    record = manager.store.create(*task)
    print(record.comparison_id, flush=True)
    publish = manager.store.publish
    def stop(before, after):
        at_boundary = len(before.team.turns) < int(turn) == len(after.team.turns)
        if at_boundary and when == "before":
            os._exit(73)
        result = publish(before, after)
        if at_boundary and when == "after":
            os._exit(73)
        return result
    with patch.object(manager.store, "publish", stop):
        await manager._run(record.comparison_id, resume=False)
asyncio.run(run())
"""


@pytest.mark.parametrize(("turn", "when"), [(3, "before"), (3, "after"), (4, "after")])
def test_cooperative_resumes_confirmed_prefix_after_process_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: int, when: str
) -> None:
    db = tmp_path / "team.sqlite3"
    abandoned = subprocess.run(
        [sys.executable, "-c", EXIT_AT_TURN, str(db), str(turn), when],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert abandoned.returncode == 73, abandoned.stderr
    comparison_id = UUID(abandoned.stdout.strip().splitlines()[-1])
    restarted = EpisodeService(database_path=db, artifacts_dir=tmp_path)
    manager = restarted.cooperative
    assert manager is not None
    before = manager.store.load(comparison_id)
    assert len(before.team.turns) == turn - (when == "before")
    assert before.single.reason == "SUCCESS"
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: restarted)
    url = f"{ENDPOINT}/{comparison_id}"
    with TestClient(app) as client:
        assert client.get(url).json()["status"] == "interrupted"
        cutoff = min(len(before.team.turns), 3)
        replay = client.get(f"{url}/runs/team?view=specialist&through_turn={cutoff}")
        assert ("minimum_hours" in replay.text) is (cutoff == 3)
        assert client.get(f"{url}/runs/team?view=single").status_code == 409
        assert manager.store.load(comparison_id) == before
        denied = client.post(f"{url}/resume", json={})
        assert denied.status_code == 403
        result = client.post(f"{url}/resume", headers=HEADERS, json={})
        assert result.status_code == 202
        for _ in range(60):
            settled = client.get(url).json()
            if settled["status"] == "completed":
                break
            sleep(0.02)
        assert settled["status"] == "completed", settled
        assert settled["resumed"] is True
        final = manager.store.load(comparison_id)
        assert final.single == before.single and final.team.run_id == before.team.run_id
        assert final.team.turns[: len(before.team.turns)] == before.team.turns
        assert final.team.active_ms >= before.team.active_ms
        assert settled["team"]["messages_delivered"] == 1
        assert settled["team_minus_single"]["model_calls"] == 1
        assert client.post(f"{url}/resume", headers=HEADERS, json={}).json() == settled
        assert manager.store.load(comparison_id) == final

    assert final.team.turns[-1].feedback is not None
    assert final.team.turns[-1].feedback.stock_after == {"LOT-A": 4, "LOT-B": 2}
    baseline = asyncio.run(run_cooperative("team"))
    team = final.team.result()
    assert team is not None
    assert team.summary() | {"duration_ms": 0} == baseline.summary() | {"duration_ms": 0}
    with pytest.raises(ValueError):
        manager.store.publish(final, final.model_copy(update={"revision": final.revision + 1}))


def test_substitution_restarts_after_approval_without_double_commit(tmp_path: Path) -> None:
    database = tmp_path / "substitution.sqlite3"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            EXIT_AT_TURN,
            str(database),
            "5",
            "after",
            "cold-chain-substitution-001-v1",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 73, result.stderr
    pair_id = UUID(result.stdout.strip().splitlines()[-1])
    manager = EpisodeService(database_path=database, artifacts_dir=tmp_path).cooperative
    assert manager is not None
    before = manager.store.load(pair_id)
    assert before.team.reason is None and len(before.team.turns) == 5
    asyncio.run(manager._run(pair_id, resume=True))
    after = manager.store.load(pair_id)
    assert after.completed and before.team.turns == after.team.turns[:5]
    assert manager.view(after).team["messages_delivered"] == 3
    final = after.team.turns[-1].feedback
    assert final is not None and final.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}


def test_cooperative_rejects_stale_and_reports_unreadable_rows(tmp_path: Path) -> None:
    service = EpisodeService(database_path=tmp_path / "team.sqlite3", artifacts_dir=tmp_path)
    manager = service.cooperative
    assert manager is not None
    record = manager.store.create()
    assert manager.view(record).status == "waiting"
    update = record.model_copy(update={"revision": 2, "resumed": True})
    assert manager.store.publish(record, update) == update
    with pytest.raises(ValueError, match="changed before commit"):
        manager.store.publish(record, update)
    with pytest.raises(ValueError, match="preserve its confirmed prefix"):
        manager.store.publish(
            update,
            update.model_copy(
                update={
                    "revision": 3,
                    "single": record.single.model_copy(update={"run_id": record.team.run_id}),
                    "team": record.team.model_copy(update={"run_id": record.single.run_id}),
                }
            ),
        )
    with manager.store.engine.begin() as connection:
        connection.execute(table.update().values(payload=json.dumps({"revision": 2})))
    with pytest.raises(ValueError, match="hash mismatch"):
        manager.store.load(record.comparison_id)
    assert manager.store.recent() == ([], 1)


def test_start_only_accepts_the_fixed_fake_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = EpisodeService(database_path=tmp_path / "team.sqlite3", artifacts_dir=tmp_path)
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: service)
    with TestClient(app) as client:
        response = client.post(ENDPOINT, headers=HEADERS, json={**START, "provider": "deepseek"})
        assert response.status_code == 422
        assert client.get(ENDPOINT).json()["items"] == []
        response = client.post(ENDPOINT, headers=HEADERS, json=START)
        assert response.status_code == 202
        body = response.json()
        assert len({body["comparison_id"], body["single"]["run_id"], body["team"]["run_id"]}) == 3


@pytest.mark.parametrize("substitution", [True, False])
@pytest.mark.parametrize("model", ["deepseek-flash", "jdcloud/deepseek-v4.1-flash-1214-a"])
def test_web_deepseek_team_only_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, substitution: bool, model: str
) -> None:
    service = EpisodeService(database_path=tmp_path / "team.sqlite3", artifacts_dir=tmp_path)
    manager = service.cooperative
    assert manager is not None
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: service)
    task_id = "cold-chain-substitution-001-v1" if substitution else START["task_id"]
    payload = {"schema_version": "1.1", "task_id": task_id, "provider": "deepseek"}
    actors: list[str] = []
    fixture = FakeSubstitutionProvider() if substitution else FakeHandoffProvider()

    async def generate(
        self: DeepSeekModelProvider,
        messages: list[Message],
        tools: list[ToolSchema],
        config: ModelConfig,
    ) -> ModelResponse:
        record = manager.store.recent()[0][0]
        assert (
            config.model == model == record.model.model and record.pending_round == len(actors) + 1
        )
        actors.append(
            "coordinator" if any(t.name == "read_dispatch" for t in tools) else "specialist"
        )
        response = await fixture.generate(messages, tools, config)
        return response.model_copy(
            update={"token_usage": response.token_usage.model_copy(update={"simulated": False})}
        )

    monkeypatch.setattr(DeepSeekModelProvider, "generate", generate)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with TestClient(app) as client:
        assert client.post(ENDPOINT, json=payload, headers=HEADERS).status_code == 400
        if model.startswith("jdcloud/"):
            monkeypatch.setenv("JDCLOUD_API_KEY", "offline")
            monkeypatch.setenv("JDCLOUD_MODEL", model.removeprefix("jdcloud/"))
        else:
            monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
        created = client.post(ENDPOINT, json=payload, headers=HEADERS)
        assert created.status_code == 202
        url = f"{ENDPOINT}/{created.json()['comparison_id']}"
        for _ in range(100):
            view = client.get(url).json()
            if view["status"] != "running":
                break
            sleep(0.02)
        assert view["team"]["success"] and view["team_only"] and not view["single"]["started"]
        assert actors == ["coordinator", "specialist"] * (3 if substitution else 2)
        assert view["pending_round"] is None and view["team_minus_single"] is None
        assert client.get(url + "/runs/team?view=specialist").json()["schema_version"] == "1.2"
        assert client.get(url + "/runs/single").status_code == 409
        assert client.post(url + "/resume", headers=HEADERS, json={}).status_code == 409


def test_active_cooperative_cannot_be_resumed_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = EpisodeService(database_path=tmp_path / "team.sqlite3", artifacts_dir=tmp_path)
    manager = service.cooperative
    assert manager is not None

    async def park(comparison_id: UUID, *, resume: bool) -> None:
        await asyncio.Future()

    monkeypatch.setattr(manager, "_run", park)
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: service)
    with TestClient(app) as client:
        started = client.post(ENDPOINT, headers=HEADERS, json=START)
        assert started.status_code == 202
        data = started.json()
        assert data["budget"]["max_steps"] == 12 and data["total_token_budget"] == 12_000
        assert data["model"]["model"] == "cold-chain-fake-v1"
        url = f"{ENDPOINT}/{data['comparison_id']}"
        assert client.get(url).json()["status"] == "running"
        assert client.post(f"{url}/resume", headers=HEADERS, json={}).status_code == 409
        assert client.get(url).json()["revision"] == 1


def test_comparison_preserves_failure_and_unknown_token_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = EpisodeService(database_path=tmp_path / "unknown.sqlite3", artifacts_dir=tmp_path)
    manager = service.cooperative
    assert manager is not None
    generate = FakeHandoffProvider.generate

    async def incomplete_usage(
        self: FakeHandoffProvider,
        messages: list[Message],
        tools: list[ToolSchema],
        config: ModelConfig,
    ) -> ModelResponse:
        if any(tool.name == "send_dispatch_brief" for tool in tools):
            return ModelResponse(
                action=ToolCall(call_id="unknown", name="read_dispatch", arguments={})
            )
        return await generate(self, messages, tools, config)

    monkeypatch.setattr(FakeHandoffProvider, "generate", incomplete_usage)
    record = manager.store.create()
    asyncio.run(manager._run(record.comparison_id, resume=False))
    result = manager.view(manager.store.load(record.comparison_id))
    assert result.status == "completed"
    assert result.single["success"] is True
    assert result.team["success"] is False
    assert result.team["detail"] == "MISSING_TOKEN_USAGE"
    assert result.team["usage_complete"] is False
    assert result.team["reported_input_tokens"] is None
    assert result.team_minus_single is not None
    assert result.team_minus_single["reported_input_tokens"] is None
    assert result.team_minus_single["reported_output_tokens"] is None
