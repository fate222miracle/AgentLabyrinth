"""GridWorld MCP product parity, persistence failures, and explicit recovery."""

import asyncio
import json
import multiprocessing
from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from pydantic import JsonValue

from apps.api.main import app, get_episode_service
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.application.gridworld_review import comparison_key
from packages.domain.models import EpisodeArtifact, EventType, ToolCall, TraceEvent
from packages.environments.gridworld import mcp, mcp_environment
from packages.infrastructure.sqlite_episode_store import SQLiteEpisodeStore
from packages.runtime.session import CheckpointFailure, SessionState


@pytest.fixture
def api(tmp_path: Path) -> Generator[tuple[TestClient, EpisodeService], None, None]:
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "episode.sqlite3")
    app.dependency_overrides[get_episode_service] = lambda: service
    try:
        with TestClient(app) as client:
            yield client, service
    finally:
        del app.dependency_overrides[get_episode_service]


def request(scenario: str = "success") -> dict[str, str]:
    return {
        "schema_version": "1.9",
        "provider": "fake",
        "model": "fake-model",
        "scenario": scenario,
        "task_id": "key-door-001-v1",
        "suite": "gridworld",
        "tool_transport": "mcp",
    }


async def memory_preview(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
    async with Client(mcp.server) as client:
        reply = await client.call_tool(
            "gridworld_preview", {"actions": [action.model_dump(mode="json") for action in actions]}
        )
    assert not reply.is_error and isinstance(reply.structured_content, dict)
    return {**reply.structured_content}


def sse(text: str, kind: str) -> list[dict[str, Any]]:
    return [
        json.loads(block.split("data: ", 1)[1])
        for block in text.split("\n\n")
        if block.startswith(f"event: {kind}\n")
    ]


def assert_parity(local: EpisodeArtifact, remote: EpisodeArtifact) -> None:
    public = (
        EventType.OBSERVATION_CREATED,
        EventType.TOOL_SUCCEEDED,
        EventType.ENVIRONMENT_UPDATED,
    )

    def projection(artifact: EpisodeArtifact) -> list[tuple[EventType, dict[str, JsonValue]]]:
        return [
            (
                event.event_type,
                {
                    key: value
                    for key, value in event.payload.items()
                    if event.event_type != EventType.ENVIRONMENT_UPDATED or key != "call_id"
                },
            )
            for event in artifact.events
            if event.event_type in public
        ]

    assert projection(local) == projection(remote)
    assert local.evaluation == remote.evaluation
    assert local.episode.token_usage == remote.episode.token_usage
    assert local.episode.model_call_count == remote.episode.model_call_count
    assert local.episode.tool_call_count == remote.episode.tool_call_count
    assert local.episode.final_state == remote.episode.final_state
    assert local.config_hashes["agent"] == remote.config_hashes["agent"]
    assert local.config_hashes["task"] == remote.config_hashes["task"]
    assert "tool_transport" not in local.run_config.model_dump()
    assert comparison_key(local) != comparison_key(remote)


@pytest.mark.parametrize("scenario", ["success", "illegal-action", "max-steps"])
def test_sse_gridworld_mcp_and_local_parity(
    api: tuple[TestClient, EpisodeService], monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    client, _ = api
    monkeypatch.setattr(mcp_environment, "_request_preview", memory_preview)
    body = request(scenario)
    assert client.post("/api/v1/episodes", json=body).status_code == 422
    assert (
        client.post("/api/v1/episodes/stream", json={**body, "schema_version": "1.8"}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/episodes/stream", json={**body, "task_id": "key-door-002-v1"}
        ).status_code
        == 422
    )
    assert (
        client.post("/api/v1/episodes/stream", json={**body, "provider": "aihubmix"}).status_code
        == 422
    )
    local_response = client.post(
        "/api/v1/episodes", json={**body, "schema_version": "1.3", "tool_transport": "local"}
    )
    response = client.post("/api/v1/episodes/stream", json=body)
    assert response.status_code == 200
    assert not sse(response.text, "error"), sse(response.text, "error")
    (completion,) = sse(response.text, "complete")
    local = EpisodeArtifact.model_validate_json(json.dumps(local_response.json()["artifact"]))
    remote = EpisodeArtifact.model_validate_json(json.dumps(completion["artifact"]))
    assert_parity(local, remote)
    assert [event["event_id"] for event in sse(response.text, "trace")] == [
        str(event.event_id) for event in remote.events
    ]
    assert (
        client.get(f"/api/v1/episodes/{remote.episode.episode_id}/execution").json()["status"]
        == "completed"
    )


def test_dedicated_fake_stream_keeps_reads_live_during_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_FAKE_GRIDWORLD_THREAD", "1")
    monkeypatch.setattr(mcp_environment, "_request_preview", memory_preview)
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "runs.sqlite3")
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: service)
    save = service._episode_store.save
    saving, release = Event(), Event()

    def blocked_save(*args: Any, **kwargs: Any) -> None:
        saving.set()
        assert release.wait(10)
        save(*args, **kwargs)

    monkeypatch.setattr(service._episode_store, "save", blocked_save)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        stream = pool.submit(client.post, "/api/v1/episodes/stream", json=request())
        try:
            assert saving.wait(5)
            read = pool.submit(client.get, "/api/v1/episodes/resumable")
            assert read.result(timeout=4).json() == []
        finally:
            release.set()
        response = stream.result(timeout=20)
        (complete,) = sse(response.text, "complete")
        artifact = complete["artifact"]
        assert artifact["evaluation"]["success"]
        assert sse(response.text, "trace") == artifact["events"]
        owner = client.app_state["gridworld_loop"]
    assert owner.is_closed()


def _hold_at_third_step(root: Path, database: Path | None, channel: Any) -> None:
    service = EpisodeService(artifacts_dir=root, database_path=database)

    def stop_at_checkpoint(event: TraceEvent) -> None:
        if event.event_type == EventType.ENVIRONMENT_UPDATED and event.step_index == 3:
            channel.send(event.episode_id)
            Event().wait(60)
            raise TimeoutError("Expected the parent to stop this worker")

    with patch.object(mcp_environment, "_request_preview", memory_preview):
        asyncio.run(
            service.execute_episode(
                CreateEpisodeRequest.model_validate(request()), stop_at_checkpoint
            )
        )


@pytest.mark.parametrize("sqlite", [True, False], ids=["sqlite", "legacy-json"])
def test_mcp_exclusive_across_processes_and_release_on_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sqlite: bool
) -> None:
    database = tmp_path / "episode.sqlite3" if sqlite else None
    observer = EpisodeService(artifacts_dir=tmp_path, database_path=database)
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: observer)
    client = TestClient(app)
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_hold_at_third_step, args=(tmp_path, database, writer))
    worker.start()
    writer.close()
    try:
        assert reader.poll(40)
        key = reader.recv()
        url = f"/api/v1/episodes/{key}"
        late = EpisodeService(
            artifacts_dir=tmp_path / "other" if sqlite else tmp_path, database_path=database
        )
        view = client.get(url + "/execution").json()
        assert view["status"] == "running"
        assert key not in late.resumable_episode_ids()
        with patch.object(observer, "resumable_episode_ids", return_value=[key]):
            with patch.object(mcp_environment, "_request_preview") as send:
                assert client.post(url + "/resume").status_code == 400
                send.assert_not_called()
    finally:
        reader.close()
        worker.terminate()
        worker.join(10)
    assert not worker.is_alive()
    assert client.get(url + "/execution").json()["status"] == "interrupted"
    assert key in observer.resumable_episode_ids()

    async def checked_preview(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        assert key not in late.resumable_episode_ids()
        return await memory_preview(actions)

    monkeypatch.setattr(mcp_environment, "_request_preview", checked_preview)
    result = client.post(url + "/resume").json()["artifact"]
    assert result["events"][: len(view["events"])] == view["events"]
    assert result["evaluation"]["success"]
    assert result["episode"]["model_call_count"] == result["episode"]["tool_call_count"] == 8
    assert [
        event["payload"]["state"]["action_count"]
        for event in result["events"]
        if event["event_type"] == "ENVIRONMENT_UPDATED"
    ] == list(range(1, 9))


def test_lost_pickup_resume_after_restart_and_service_still_disconnected(
    api: tuple[TestClient, EpisodeService], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, service = api
    calls: list[tuple[str, ...]] = []
    offline = True

    async def transport(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        calls.append(tuple(action.call_id for action in actions))
        reply = await memory_preview(actions)
        if actions[-1].name == "pickup" and offline:
            raise mcp_environment.GridWorldMCPUnavailable("Lost after MCP confirmed the prefix")
        return reply

    monkeypatch.setattr(mcp_environment, "_request_preview", transport)
    result = client.post("/api/v1/episodes/stream", json=request("illegal-action"))
    (stopped,) = sse(result.text, "interrupted")
    episode_id = stopped["episode_id"]
    assert stopped["reason"] == "GRIDWORLD_MCP_UNAVAILABLE"
    assert not sse(result.text, "complete")
    view_url = f"/api/v1/episodes/{episode_id}/execution"
    resume_url = f"/api/v1/episodes/{episode_id}/resume"
    view = client.get(view_url).json()
    assert view["status"] == "interrupted" and view["artifact"] is None
    assert [
        event["payload"]["state"]["action_count"]
        for event in view["events"]
        if event["event_type"] == "ENVIRONMENT_UPDATED"
    ] == [1, 2, 3]
    assert client.get(f"/api/v1/episodes/{episode_id}").status_code == 404
    assert episode_id in client.get("/api/v1/episodes/resumable").json()
    assert len(calls) == 4

    restarted = EpisodeService(
        artifacts_dir=service.artifacts_dir, database_path=service.artifacts_dir / "episode.sqlite3"
    )
    app.dependency_overrides[get_episode_service] = lambda: restarted
    assert client.get(view_url).json() == view and len(calls) == 4
    still_offline = client.post(resume_url)
    assert still_offline.status_code == 409
    assert still_offline.json()["error_code"] == "GRIDWORLD_MCP_UNAVAILABLE"
    assert calls[3] == calls[4]
    offline = False
    resumed = client.post(resume_url)
    assert resumed.status_code == 200
    artifact = resumed.json()["artifact"]
    assert artifact["episode"]["episode_id"] == episode_id
    assert artifact["evaluation"]["success"] is True
    assert artifact["episode"]["model_call_count"] == artifact["episode"]["tool_call_count"] == 9
    assert calls[3] == calls[4] == calls[5]
    assert client.post(resume_url).json()["artifact"] == artifact
    assert client.get(view_url).json()["status"] == "completed"
    assert len(calls) == 11


def test_mcp_attempt_limit_and_wrong_reply(
    api: tuple[TestClient, EpisodeService], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api
    calls = 0

    async def transport(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        nonlocal calls
        calls += 1
        raise mcp_environment.GridWorldMCPUnavailable("Offline")

    monkeypatch.setattr(mcp_environment, "_request_preview", transport)
    (stopped,) = sse(client.post("/api/v1/episodes/stream", json=request()).text, "interrupted")
    resume_url = f"/api/v1/episodes/{stopped['episode_id']}/resume"
    assert client.post(resume_url).status_code == 409
    exhausted = client.post(resume_url).json()["artifact"]
    assert exhausted["episode"]["detail"] == "gridworld_mcp_attempts_exhausted"
    assert exhausted["episode"]["model_call_count"] == exhausted["episode"]["tool_call_count"] == 1
    assert exhausted["episode"]["final_state"]["action_count"] == 0 and calls == 3

    async def wrong_reply(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        return {"observation": {}, "done": True}

    monkeypatch.setattr(mcp_environment, "_request_preview", wrong_reply)
    (finished,) = sse(client.post("/api/v1/episodes/stream", json=request()).text, "complete")
    assert finished["artifact"]["episode"]["detail"] == "gridworld_mcp_reply_mismatch"
    assert finished["artifact"]["episode"]["final_state"]["action_count"] == 0


@pytest.mark.parametrize("fault_at", ["intent", "confirmation", "completion"])
def test_checkpoint_failure_does_not_publish_unconfirmed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault_at: str
) -> None:
    db_path = tmp_path / "episodes.sqlite3"
    service = EpisodeService(artifacts_dir=tmp_path, database_path=db_path)
    calls: list[tuple[str, ...]] = []

    async def transport(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        calls.append(tuple(action.call_id for action in actions))
        return await memory_preview(actions)

    monkeypatch.setattr(mcp_environment, "_request_preview", transport)
    store = service._episode_store
    assert isinstance(store, SQLiteEpisodeStore)
    original = store.save

    def fault(state: SessionState, *args: Any, **kwargs: Any) -> None:
        if fault_at == "intent" and state.pending_gridworld_action is not None:
            raise OSError("Intent write failed")
        if (
            fault_at == "confirmation"
            and state.next_node == "model"
            and state.budget.tool_call_count == 1
        ):
            raise OSError("Confirmation write failed")
        original(state, *args, **kwargs)

    observed: list[TraceEvent] = []
    complete = store.save_completed

    def finish(*args: Any, **kwargs: Any) -> None:
        if fault_at == "completion":
            raise OSError("Completion write failed")
        complete(*args, **kwargs)

    with (
        patch.object(store, "save", fault),
        patch.object(store, "save_completed", finish),
        pytest.raises(CheckpointFailure),
    ):
        asyncio.run(
            service.execute_episode(CreateEpisodeRequest.model_validate(request()), observed.append)
        )
    assert len(calls) == {"intent": 0, "confirmation": 1, "completion": 8}[fault_at]
    assert not any(event.event_type == EventType.EPISODE_FINISHED for event in observed)
    if fault_at != "completion":
        assert not any(event.event_type == EventType.ENVIRONMENT_UPDATED for event in observed)
    (episode_id,) = service.resumable_episode_ids()
    assert episode_id == observed[0].episode_id

    restarted = EpisodeService(artifacts_dir=tmp_path, database_path=db_path)
    final = asyncio.run(restarted.resume_episode(UUID(str(episode_id))))
    assert final.evaluation.success and final.episode.episode_id == episode_id
    assert final.episode.model_call_count == final.episode.tool_call_count == 8
    if fault_at == "confirmation":
        assert calls[0] == calls[1]
    if fault_at == "completion":
        assert len(calls) == 8
