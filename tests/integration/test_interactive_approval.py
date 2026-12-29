"""Crash boundaries exercise the real Runtime, SQLite safe points and approval transactions."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from time import sleep, time
from typing import Any, Literal, cast
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import JsonValue

from apps.api.interactive import (
    ApprovalDecision,
    ExecutionView,
    InteractiveEpisodes,
    pilot_provider,
)
from apps.api.main import app, get_episode_service
from apps.api.service import EpisodeService
from packages.domain.models import (
    EventType,
    Message,
    ModelConfig,
    ModelResponse,
    TokenUsage,
    ToolSchema,
)
from packages.environments.tool_lab import approval, mcp
from packages.infrastructure.sqlite_episode_store import SQLiteEpisodeStore
from packages.runtime.session import SessionState


def remote(name: str, arguments: dict[str, Any], url: str) -> dict[str, JsonValue]:
    args = {
        **arguments,
        "episode_id": UUID(arguments["episode_id"]),
        "approval_id": UUID(arguments["approval_id"]),
    }
    return cast(dict[str, JsonValue], getattr(mcp, name)(**args))


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InteractiveEpisodes:
    monkeypatch.setenv("AGENTLABYRINTH_TOOLLAB_APPROVAL_DIR", str(tmp_path / "ledger"))
    monkeypatch.setattr("packages.environments.tool_lab.interactive._call_sync", remote)
    store = SQLiteEpisodeStore(tmp_path / "episodes.sqlite3")
    return InteractiveEpisodes(store, tmp_path)


def run(manager: InteractiveEpisodes, episode_id: UUID) -> ExecutionView:
    asyncio.run(manager._run(episode_id))
    return manager.snapshot(episode_id)


def decision(
    view: ExecutionView, value: Literal["approve", "reject"] = "approve"
) -> ApprovalDecision:
    assert view.approval is not None
    return ApprovalDecision(
        approval_id=UUID(str(view.approval["approval_id"])),
        arguments_sha256=str(view.approval["arguments_sha256"]),
        decision=value,
    )


def counts() -> tuple[int, ...]:
    with closing(sqlite3.connect(approval.episode_database_path())) as db:
        return tuple(
            db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("approvals", "order_notes", "approval_audit")
        )


def test_wait_restart_approve_once(runtime: InteractiveEpisodes) -> None:
    assert isinstance(runtime.store, SQLiteEpisodeStore)
    episode_id = runtime.start()
    view = run(runtime, episode_id)
    assert view.status == "awaiting_approval" and view.artifact is None
    assert view.approval is not None
    assert counts() == (1, 0, 0)
    cp = runtime.store.load_checkpoint(episode_id)
    assert cp.session.schema_version == "1.4"
    assert cp.session.budget.model_call_count == 2 and cp.session.budget.tool_call_count == 2
    assert all(e.event_type != EventType.EPISODE_FINISHED for e in view.events)
    restarted = InteractiveEpisodes(SQLiteEpisodeStore(runtime.store.path), runtime.artifacts_dir)
    assert restarted.snapshot(episode_id) == view
    with patch(
        "packages.providers.fake.FakeModelProvider.generate",
        side_effect=AssertionError("No inference while waiting"),
    ):
        reread = run(restarted, episode_id)
        assert reread.approval is not None
        assert reread.approval["expires_at"] == view.approval["expires_at"]
        restarted.decide(episode_id, decision(view))
        # Decision committed, process lost before Runtime resolved it.
        assert counts() == (1, 1, 1)
        final = run(
            InteractiveEpisodes(SQLiteEpisodeStore(runtime.store.path), runtime.artifacts_dir),
            episode_id,
        )
    assert (
        final.status == "completed"
        and final.artifact is not None
        and final.artifact.evaluation.success
    )
    assert final.artifact.episode.model_call_count == 2
    assert final.artifact.episode.tool_call_count == 2
    assert sum(e.event_type == EventType.APPROVAL_RESOLVED for e in final.events) == 1
    assert counts() == (1, 1, 1)
    runtime.decide(episode_id, decision(view, "reject"))
    assert run(runtime, episode_id) == final and counts() == (1, 1, 1)


@pytest.mark.parametrize("value", ["reject", "expire"])
def test_reject_and_expire_never_write(runtime: InteractiveEpisodes, value: str) -> None:
    episode_id = runtime.start()
    view = run(runtime, episode_id)
    with (
        patch("packages.environments.tool_lab.approval.time", return_value=time() + 301)
        if value == "expire"
        else nullcontext()
    ):
        if value == "expire":
            readonly = runtime.snapshot(episode_id)
            assert readonly.approval is not None
            assert readonly.approval["status"] == "expired" and counts() == (1, 0, 0)
        runtime.decide(episode_id, decision(view, "reject"))
        final = run(runtime, episode_id)
    assert final.artifact is not None
    assert final.artifact.episode.detail == (
        "approval_expired" if value == "expire" else "approval_rejected"
    )
    assert not final.artifact.evaluation.success and counts() == (1, 0, 1)


@pytest.mark.parametrize("boundary", ["before_intent", "before_rpc", "lost_response"])
def test_crash_before_rpc_or_lost_response_keeps_binding(
    runtime: InteractiveEpisodes, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    episode_id = runtime.start()
    original_save = runtime.store.save

    def save(state: SessionState, *args: Any, **kwargs: Any) -> None:
        if state.pending_approval and boundary == "before_intent":
            raise OSError("disk fault")
        original_save(state, *args, **kwargs)
        if state.pending_approval and boundary == "before_rpc":
            raise OSError("power loss after commit")

    if boundary != "lost_response":
        monkeypatch.setattr(runtime.store, "save", save)
    else:

        def lost(name: str, arguments: dict[str, Any], url: str) -> dict[str, JsonValue]:
            reply = remote(name, arguments, url)
            if name == "propose_episode_order_note":
                raise OSError("response lost after committed proposal")
            return reply

        monkeypatch.setattr("packages.environments.tool_lab.interactive._call_sync", lost)
    view = run(runtime, episode_id)
    assert view.status == "interrupted"
    if boundary != "lost_response":
        assert not approval.episode_database_path().exists()
    else:
        assert counts() == (1, 0, 0)
    monkeypatch.setattr(runtime.store, "save", original_save)
    monkeypatch.setattr("packages.environments.tool_lab.interactive._call_sync", remote)
    resumed = run(runtime, episode_id)
    assert resumed.status == "awaiting_approval" and counts() == (1, 0, 0)
    assert resumed.approval is not None
    assert (
        resumed.approval["approval_id"]
        == approval.episode_binding(episode_id, "approval-proposal-2", "订单资料已核对")[
            "approval_id"
        ]
    )
    if view.approval:
        assert resumed.approval["expires_at"] == view.approval["expires_at"]


def test_concurrent_decisions_and_foreign_bindings(runtime: InteractiveEpisodes) -> None:
    episode_id = runtime.start()
    view = run(runtime, episode_id)
    with pytest.raises(ValueError):
        runtime.decide(episode_id, decision(view).model_copy(update={"arguments_sha256": "0" * 64}))
    with pytest.raises(ValueError):
        runtime.decide(episode_id, decision(view).model_copy(update={"approval_id": uuid4()}))
    assert counts() == (1, 0, 0)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: runtime.decide(episode_id, decision(view)), range(4)))
    assert counts() == (1, 1, 1)
    final = run(runtime, episode_id)
    assert final.artifact is not None and final.artifact.evaluation.success


def test_api_strict_request_and_get_is_readonly(runtime: InteractiveEpisodes) -> None:
    assert isinstance(runtime.store, SQLiteEpisodeStore)
    service = EpisodeService(artifacts_dir=runtime.artifacts_dir, database_path=runtime.store.path)
    app.dependency_overrides[get_episode_service] = lambda: service
    try:
        with TestClient(app) as client:
            headers = {"origin": "http://127.0.0.1:5173"}
            assert client.post("/api/v1/episodes/interactive", json={}).status_code == 403
            assert (
                client.post(
                    "/api/v1/episodes/interactive", headers=headers, json={"provider": "aihubmix"}
                ).status_code
                == 422
            )
            response = client.post("/api/v1/episodes/interactive", headers=headers, json={})
            assert response.status_code == 202
            episode_id = response.json()["episode_id"]
            # Wait for the Fake task to reach its durable approval point.
            for _ in range(30):
                response = client.get(f"/api/v1/episodes/{episode_id}/execution")
                assert response.status_code == 200, response.text
                view = response.json()
                if view["status"] != "running":
                    break
                sleep(0.03)
            assert view["status"] == "awaiting_approval"
            before = counts()
            for _ in range(3):
                assert client.get(f"/api/v1/episodes/{episode_id}/execution").json() == view
            assert counts() == before
            payload = {
                "approval_id": view["approval"]["approval_id"],
                "arguments_sha256": view["approval"]["arguments_sha256"],
                "decision": "approve",
            }
            assert (
                client.post(
                    f"/api/v1/episodes/{episode_id}/approval", headers=headers, json=payload
                ).status_code
                == 202
            )
    finally:
        app.dependency_overrides.clear()


def test_terminal_checkpoint_survives_final_save_failure(runtime: InteractiveEpisodes) -> None:
    episode_id = runtime.start()
    waiting = run(runtime, episode_id)
    runtime.decide(episode_id, decision(waiting))
    with patch.object(runtime.store, "save_completed", side_effect=OSError("disk fault")):
        interrupted = run(runtime, episode_id)
    assert interrupted.status == "interrupted" and counts() == (1, 1, 1)
    checkpoint = runtime.store.load_checkpoint(episode_id)
    assert checkpoint.session.next_node == "end"
    with patch("packages.providers.fake.FakeModelProvider.generate", side_effect=AssertionError()):
        final = run(runtime, episode_id)
    assert final.artifact is not None and final.artifact.evaluation.success
    assert sum(e.event_type == EventType.APPROVAL_RESOLVED for e in final.events) == 1
    assert counts() == (1, 1, 1)


def test_mcp_binding_and_lost_response_reconciliation(runtime: InteractiveEpisodes) -> None:
    async def verify() -> None:
        from mcp import Client

        episode_id = uuid4()
        binding = approval.episode_binding(episode_id, "sdk-call", "订单资料已核对")
        args = {key: binding[key] for key in ("episode_id", "call_id", "approval_id", "note")}
        async with Client(mcp.server) as client:
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert not {"approve", "reject", "write_order_note"} & tools
            missing = await client.call_tool("get_episode_order_note", args)
            assert missing.structured_content == {"proposal": None}
            first = await client.call_tool("propose_episode_order_note", args)
            repeat = await client.call_tool("propose_episode_order_note", args)
            assert first.structured_content == repeat.structured_content and not first.is_error
            invalid = await client.call_tool(
                "propose_episode_order_note", {**args, "note": "changed"}
            )
            assert invalid.is_error
        assert counts() == (1, 0, 0)

    asyncio.run(verify())


def test_wait_does_not_spend_execution_budget(runtime: InteractiveEpisodes) -> None:
    episode_id = runtime.start()
    waiting = run(runtime, episode_id)
    runtime.decide(episode_id, decision(waiting))
    # Move the monotonic clock far forward, as if the host waited before restarting.
    with patch("packages.runtime.session.perf_counter", return_value=10**9):
        final = run(runtime, episode_id)
    assert final.artifact is not None and final.artifact.evaluation.success
    assert final.elapsed_ms <= waiting.elapsed_ms + 5
    assert final.artifact.episode.model_call_count == 2


def test_prepared_intent_is_required_for_mcp_write(runtime: InteractiveEpisodes) -> None:
    from packages.domain.models import ToolCall
    from packages.environments.tool_lab.interactive import NOTE, TASK, ApprovalEnvironment

    env = ApprovalEnvironment()
    env.reset(TASK, 1)
    call = ToolCall(call_id="unprepared", name=approval.TOOL, arguments={"note": NOTE})
    with pytest.raises(ValueError, match="Read the order"):
        env.prepare_approval(call, uuid4())
    with pytest.raises(ValueError, match="durable host intent"):
        env.step(call)
    assert not approval.episode_database_path().exists()


def test_bad_mcp_reply_preserves_intent(
    runtime: InteractiveEpisodes, monkeypatch: pytest.MonkeyPatch
) -> None:
    episode_id = runtime.start()
    monkeypatch.setattr("packages.environments.tool_lab.interactive._call_sync", lambda *args: {})
    interrupted = run(runtime, episode_id)
    assert interrupted.status == "interrupted" and interrupted.artifact is None
    assert runtime.store.load_checkpoint(episode_id).session.pending_approval is not None
    assert not approval.episode_database_path().exists()
    monkeypatch.setattr("packages.environments.tool_lab.interactive._call_sync", remote)
    waiting = run(runtime, episode_id)
    assert waiting.status == "awaiting_approval" and counts() == (1, 0, 0)


def test_corrupt_audit_cannot_pass_evaluation(runtime: InteractiveEpisodes) -> None:
    episode_id = runtime.start()
    waiting = run(runtime, episode_id)
    runtime.decide(episode_id, decision(waiting))
    with closing(sqlite3.connect(approval.episode_database_path())) as db, db:
        db.execute("UPDATE approval_audit SET arguments_sha256 = ?", ("0" * 64,))
    final = run(runtime, episode_id)
    assert final.artifact is not None and not final.artifact.evaluation.success
    assert final.artifact.episode.termination_reason.value == "FAILED"
    assert counts() == (1, 1, 1)


@pytest.mark.parametrize(
    ("provider_name", "model"),
    [("aihubmix", "coding-minimax-m3-free"), ("deepseek", "deepseek-flash")],
)
def test_real_model_proposes_and_human_decision_finishes_same_episode(
    runtime: InteractiveEpisodes, monkeypatch: pytest.MonkeyPatch, provider_name: str, model: str
) -> None:
    assert isinstance(runtime.store, SQLiteEpisodeStore)
    service = EpisodeService(artifacts_dir=runtime.artifacts_dir, database_path=runtime.store.path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    fake = pilot_provider()
    calls: list[str] = []

    async def generate(
        _provider: object, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        assert config.provider == provider_name and config.model == model
        assert config.max_tokens == 2048
        assert {tool.name for tool in tools} == {"query_records", "propose_order_note"}
        assert "ORD-DEMO-001" in str(messages[0].content)
        response = await fake.generate(messages, tools, config)
        calls.append(config.model)
        return response.model_copy(
            update={
                "token_usage": TokenUsage(prompt_tokens=100, completion_tokens=20, simulated=False)
            }
        )

    provider_class = (
        "DeepSeekModelProvider" if provider_name == "deepseek" else "AIHubMixModelProvider"
    )
    monkeypatch.setattr(f"apps.api.interactive.{provider_class}.generate", generate)
    monkeypatch.setitem(app.dependency_overrides, get_episode_service, lambda: service)
    headers = {"origin": "http://127.0.0.1:5173"}
    payload = {"schema_version": "1.1", "provider": provider_name, "model": model}

    def wait_for_view(client: TestClient, url: str) -> dict[str, Any]:
        for _ in range(50):
            response = client.get(url)
            assert response.status_code == 200, response.text
            view = cast(dict[str, Any], response.json())
            if view["status"] != "running":
                return view
            sleep(0.03)
        pytest.fail("Interactive run did not reach a durable state")

    with TestClient(app) as client:
        metadata = client.get("/api/v1/meta").json()
        task = next(t for t in metadata["tasks"] if t["id"] == "order-note-approval-001")
        assert model in task["allowed_model_ids"]
        path = "/api/v1/episodes/interactive"
        assert (
            client.post(
                path, headers=headers, json={**payload, "model": "unknown-free"}
            ).status_code
            == 422
        )
        assert not calls
        start = client.post(path, headers=headers, json=payload)
        assert start.status_code == 202, start.text
        episode_id = start.json()["episode_id"]
        url = f"/api/v1/episodes/{episode_id}/execution"
        view = wait_for_view(client, url)
        assert view["status"] == "awaiting_approval"
        assert view["schema_version"] == "1.1" and view["model"] == model
        assert view["can_continue"] is True
        assert counts() == (1, 0, 0)
        assert calls == [model, model]

    # A fresh manager reads the same decision point without another model request.
    service.interactive = InteractiveEpisodes(
        SQLiteEpisodeStore(runtime.store.path), runtime.artifacts_dir
    )
    with TestClient(app) as client:
        assert client.get(url).json() == view
        result = client.post(
            f"/api/v1/episodes/{episode_id}/approval",
            headers=headers,
            json={
                "approval_id": view["approval"]["approval_id"],
                "arguments_sha256": view["approval"]["arguments_sha256"],
                "decision": "approve",
            },
        )
        assert result.status_code == 202, result.text
        final = wait_for_view(client, url)
    assert final["status"] == "completed" and final["episode_id"] == episode_id
    assert final["artifact"]["agent"]["model"]["provider"] == provider_name
    assert final["artifact"]["evaluation"]["success"]
    assert final["artifact"]["episode"]["token_usage"] == {
        "schema_version": "1.0",
        "prompt_tokens": 200,
        "completion_tokens": 40,
        "simulated": False,
    }
    assert calls == [model, model] and counts() == (1, 1, 1)


def test_real_interrupted_model_checkpoint_cannot_be_replayed(runtime: InteractiveEpisodes) -> None:
    episode_id = runtime.start("coding-minimax-m3-free")
    view = runtime.snapshot(episode_id)
    assert view.status == "interrupted" and view.can_continue is False
    with pytest.raises(ValueError, match="cannot be replayed"):
        runtime.schedule(episode_id)
