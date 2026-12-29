"""Real offline worker boundary, shared storage and failure semantics."""

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.api import gridworld_worker as worker
from apps.api.main import app as api
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.domain.models import TraceEvent
from packages.environments.gridworld.environment import TASK_NAME


def tutorial() -> CreateEpisodeRequest:
    return CreateEpisodeRequest(
        suite="gridworld",
        task_id=TASK_NAME,
        provider="fake",
        model="fake-model",
        scenario="success",
    )


def test_private_worker_accepts_only_the_fixed_offline_tutorial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "DEFAULT_ARTIFACTS_DIR", tmp_path)
    task = tutorial().model_dump(mode="json")
    path = "/internal/v1/tutorial"
    with TestClient(worker.app) as client:
        assert client.post(path, json=task).status_code == 403
        client.headers["X-Lab-Worker"] = "1"
        assert (
            client.post(path, json=task, headers={"Origin": "http://localhost"}).status_code == 403
        )
        for change in (
            {"provider": "deepseek", "model": "deepseek-flash", "scenario": None},
            {"tool_transport": "mcp", "schema_version": "1.9"},
            {"suite": "tool_lab_core", "task_id": "order-status-001"},
            {"task_id": "key-door-002-v1"},
            {"scenario": "max-steps"},
        ):
            assert client.post(path, json={**task, **change}).status_code == 403
        monkeypatch.setattr(worker.app.state, "slots", asyncio.Semaphore(0))
        assert client.post(path, json=task).status_code == 503
        assert not worker.app.state.active


def test_worker_stream_is_identical_to_saved_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "DEFAULT_ARTIFACTS_DIR", tmp_path)
    other = worker.lab_service()
    traces: list[TraceEvent] = []

    async def run() -> None:
        async with (
            worker.lifespan(worker.app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=worker.app), base_url="http://worker"
            ) as client,
        ):
            result = await worker.relay(client, other, tutorial(), traces.append)
            assert result.evaluation.success and result.episode.tool_call_count == 8
            assert list(result.events) == traces
            assert result == other.get_episode(result.episode.episode_id)

    try:
        asyncio.run(run())
    finally:
        assert other._sqlite_store
        other._sqlite_store.engine.dispose()


@pytest.mark.parametrize("body", ["", "failed", "saved unknown"])
def test_unknown_worker_outcome_never_reposts(tmp_path: Path, body: str) -> None:
    task = tutorial()
    calls: list[str] = []

    def send(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(200, headers={"X-Request-ID": str(task.request_id)}, text=body)

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(send), base_url="http://worker"
        ) as client:
            with pytest.raises(RuntimeError, match="Worker"):
                await worker.relay(client, EpisodeService(tmp_path), task, lambda event: None)

    asyncio.run(run())
    assert calls == ["POST"]


def test_direct_worker_cannot_share_default_or_thread_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_GRIDWORLD_WORKER", "1")
    for lab, thread in [("0", "0"), ("1", "1")]:
        monkeypatch.setenv("AGENTLABYRINTH_WORKER_LAB", lab)
        monkeypatch.setenv("AGENTLABYRINTH_FAKE_GRIDWORLD_THREAD", thread)
        with pytest.raises(RuntimeError, match="isolated lab"), TestClient(api):
            pytest.fail("Unexpected startup")
