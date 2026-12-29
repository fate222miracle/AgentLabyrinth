"""Regression checks for the ADR-057 role, budget and replay boundaries."""

import asyncio
import json
from pathlib import Path

import pytest

from packages.application import cooperative_handoff
from packages.application.cooperative_handoff import (
    FakeHandoffProvider,
    read_run,
    replay,
    run_cooperative,
    save_run,
)
from packages.domain.models import (
    Message,
    ModelConfig,
    ModelResponse,
    TokenUsage,
    ToolCall,
    ToolSchema,
)
from packages.environments.cold_chain import ColdChain, Feedback
from scripts.cooperative_handoff import compare_saved_runs

DOCK = {
    "lot_id": "LOT-B",
    "dock_id": "D3",
    "dispatch_ref": "delivered",
    "inventory_ref": "inventory",
}


def proposal(name: str, **arguments: str) -> ToolCall:
    return ToolCall(call_id=name, name=name, arguments={**arguments})


class Recorder(FakeHandoffProvider):
    def __init__(self) -> None:
        self.inputs: list[tuple[list[Message], set[str]]] = []

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        self.inputs.append((messages, {tool.name for tool in tools}))
        return await super().generate(messages, tools, config)


def test_both_modes_commit_once_and_replay_only_reached_role_messages(tmp_path: Path) -> None:
    coordinator, specialist = Recorder(), Recorder()
    solo = asyncio.run(run_cooperative("single"))
    team = asyncio.run(
        run_cooperative("team", providers={"coordinator": coordinator, "specialist": specialist})
    )
    assert solo.budget == team.budget and solo.model == team.model
    assert solo.summary()["success"] is team.summary()["success"] is True
    assert len(solo.turns) == 3 and len(team.turns) == 4
    assert [turn.actor for turn in team.turns] == ["coordinator", "specialist"] * 2
    assert [len(coordinator.inputs), len(specialist.inputs)] == [2, 2]
    assert coordinator.inputs[0][1] == {"read_dispatch", "send_dispatch_brief"}
    assert specialist.inputs[0][1] == {"read_inventory", "handoff"}
    initial = specialist.inputs[0][0]
    assert initial[-1].content == {
        "order_id": "ORD-017",
        "goal": "Complete a compliant handoff for ORD-017.",
    }
    assert "LOT-A" not in repr(coordinator.inputs)
    assert "minimum_hours" not in repr(specialist.inputs[0])
    assert "minimum_hours" in repr(specialist.inputs[1])
    for run in (solo, team):
        effects = [turn.feedback for turn in run.turns if turn.feedback and turn.feedback.committed]
        assert len(effects) == 1 and effects[0].stock_after == {"LOT-A": 4, "LOT-B": 2}
        saved = save_run(run, tmp_path)
        before = saved.read_bytes()
        assert read_run(saved) == run
        assert saved.read_bytes() == before
        with pytest.raises(FileExistsError):
            save_run(run, tmp_path)

    assert team.summary()["messages_delivered"] == 1
    before_send = json.dumps(replay(team, "specialist", 2))
    after_send = json.dumps(replay(team, "specialist", 3))
    assert "minimum_hours" not in before_send and "handoff" not in after_send.split("turns", 1)[1]
    assert "minimum_hours" in after_send and "source_event_id" in after_send
    assert "stock_after" not in json.dumps(replay(team, "coordinator"))
    assert "result" not in replay(team, "observer", 3)
    assert replay(team)["result"] == team.summary()
    with pytest.raises(ValueError, match="did not participate"):
        replay(team, "single")
    with pytest.raises(ValueError, match="cursor"):
        replay(team, "observer", 5)

    saved = tmp_path / str(team.run_id) / "run.json"
    payload = json.loads(saved.read_bytes())
    payload["turns"][2]["feedback"]["delivery"]["source_event_id"] = "forged"
    saved.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="confirmed proposal"):
        read_run(saved)


def test_rejected_actions_and_cross_run_receipts_have_no_inventory_effect() -> None:
    world = ColdChain()
    assert world.apply("coordinator", proposal("read_inventory"), "blocked") == Feedback(
        error="FORBIDDEN_TOOL"
    )
    assert world.apply("specialist", proposal("read_dispatch"), "blocked") == Feedback(
        error="FORBIDDEN_TOOL"
    )
    assert (
        world.apply("coordinator", proposal("read_dispatch", schema_version="1.0"), "bad").error
        == "INVALID_ARGUMENTS"
    )
    world.apply("coordinator", proposal("read_dispatch"), "dispatch")
    world.apply("specialist", proposal("read_inventory"), "inventory")
    assert (
        world.apply("specialist", proposal("handoff", **DOCK), "early").error == "EVIDENCE_REQUIRED"
    )
    assert (
        world.apply(
            "coordinator", proposal("send_dispatch_brief", dispatch_ref="other-run"), "early"
        ).error
        == "DISPATCH_EVIDENCE_REQUIRED"
    )
    first = world.apply(
        "coordinator", proposal("send_dispatch_brief", dispatch_ref="dispatch"), "delivered"
    )
    assert first.delivery is not None and first.delivery.source_event_id == "dispatch"
    assert (
        world.apply(
            "coordinator", proposal("send_dispatch_brief", dispatch_ref="dispatch"), "again"
        ).error
        == "BRIEF_ALREADY_SENT"
    )
    for override, error in [
        ({"lot_id": "LOT-A"}, "LOT_INELIGIBLE"),
        ({"dock_id": "D4"}, "INVALID_DESTINATION_OR_LOT"),
        ({"dispatch_ref": "dispatch"}, "EVIDENCE_REQUIRED"),
        ({"inventory_ref": "other-run"}, "EVIDENCE_REQUIRED"),
    ]:
        assert (
            world.apply("specialist", proposal("handoff", **(DOCK | override)), "reject").error
            == error
        )
        assert world.stock == {"LOT-A": 4, "LOT-B": 5} and world.committed is None

    assert world.apply("specialist", proposal("handoff", **DOCK), "finish").error is None
    assert (
        world.apply("specialist", proposal("handoff", **DOCK), "repeat").error
        == "RUN_ALREADY_COMPLETE"
    )
    assert world.stock == {"LOT-A": 4, "LOT-B": 2}


class FixedResponse:
    def __init__(self, response: ModelResponse) -> None:
        self.response = response
        self.calls = 0

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        self.calls += 1
        assert config.max_tokens == 512
        return self.response


def test_team_budget_counts_rejections_as_attempts_and_never_grants_per_role_limits() -> None:
    coordinator = FixedResponse(
        ModelResponse(
            action=proposal("read_inventory"),
            token_usage=TokenUsage(prompt_tokens=40, completion_tokens=20),
        )
    )
    specialist = FixedResponse(
        ModelResponse(
            action=proposal("read_dispatch"),
            token_usage=TokenUsage(prompt_tokens=40, completion_tokens=20),
        )
    )
    run = asyncio.run(
        run_cooperative("team", providers={"coordinator": coordinator, "specialist": specialist})
    )
    assert coordinator.calls == specialist.calls == 6
    result = run.summary()
    assert result["model_calls"] == result["tool_proposals"] == result["illegal_actions"] == 12
    assert result["termination"] == "MAX_STEPS"


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (TokenUsage(prompt_tokens=12000, completion_tokens=1), "task_token_budget_exceeded"),
        (TokenUsage(completion_tokens=513), "max_output_tokens_exceeded"),
        (None, "MISSING_TOKEN_USAGE"),
    ],
)
def test_budget_and_missing_usage_stop_before_execution(
    usage: TokenUsage | None, expected: str, tmp_path: Path
) -> None:
    action = proposal("read_dispatch")
    response = (
        ModelResponse(action=action, token_usage=usage)
        if usage is not None
        else ModelResponse(action=action)
    )
    provider = FixedResponse(response)
    run = asyncio.run(run_cooperative("single", providers={"single": provider}))
    assert len(run.turns) == provider.calls == 1
    assert run.detail == expected and run.turns[0].feedback is None
    assert run.summary()["usage_complete"] is (usage is not None)
    if usage is None:
        assert run.summary()["reported_input_tokens"] is None
    assert read_run(save_run(run, tmp_path)) == run


def test_exact_token_limit_is_shared_across_roles() -> None:
    coordinator = FixedResponse(
        ModelResponse(
            action=proposal("read_dispatch"), token_usage=TokenUsage(prompt_tokens=11_999)
        )
    )
    specialist = FixedResponse(
        ModelResponse(
            action=proposal("read_inventory"), token_usage=TokenUsage(completion_tokens=1)
        )
    )
    run = asyncio.run(
        run_cooperative("team", providers={"coordinator": coordinator, "specialist": specialist})
    )
    assert coordinator.calls == specialist.calls == 1
    assert run.detail == "task_token_budget_reached"
    assert run.summary()["messages_delivered"] == 0


def test_execution_deadline_stops_inflight_model_and_preserves_unknown_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cooperative_handoff,
        "BUDGET",
        cooperative_handoff.BUDGET.model_copy(update={"max_execution_time_ms": 50}),
    )

    class DelayedProvider(FixedResponse):
        async def generate(
            self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
        ) -> ModelResponse:
            self.calls += 1
            await asyncio.sleep(1)
            return self.response

    provider = DelayedProvider(ModelResponse(action=proposal("read_dispatch")))
    run = asyncio.run(run_cooperative("single", providers={"single": provider}))
    assert provider.calls == len(run.turns) == 1
    assert run.reason.value == "TIME_BUDGET_EXCEEDED"
    assert run.turns[0].proposal is None
    assert run.summary()["usage_complete"] is False


def test_saved_pair_preserves_failed_run_and_unknown_usage(tmp_path: Path) -> None:
    solo = asyncio.run(run_cooperative("single"))
    failed = asyncio.run(
        run_cooperative(
            "team",
            providers={
                "coordinator": FakeHandoffProvider(),
                "specialist": FixedResponse(ModelResponse(action=proposal("read_inventory"))),
            },
        )
    )
    single_path, team_path = save_run(solo, tmp_path), save_run(failed, tmp_path)
    before = (single_path.read_bytes(), team_path.read_bytes())
    result = compare_saved_runs(single_path, team_path)
    assert result["single"] == {
        "run_id": str(solo.run_id),
        "path": str(single_path.resolve()),
        **solo.summary(),
    }
    team, delta = result["team"], result["team_minus_single"]
    assert isinstance(team, dict) and isinstance(delta, dict)
    assert team["success"] is False and team["detail"] == "MISSING_TOKEN_USAGE"
    assert team["reported_input_tokens"] == 40 and team["usage_complete"] is False
    assert delta["reported_input_tokens"] is None and delta["reported_output_tokens"] is None
    assert delta["model_calls"] == -1
    assert (single_path.read_bytes(), team_path.read_bytes()) == before

    with pytest.raises(ValueError, match="single and team"):
        compare_saved_runs(team_path, single_path)
    with pytest.raises(ValueError, match="distinct"):
        compare_saved_runs(single_path, single_path)


@pytest.mark.parametrize(
    ("field", "expected"),
    [("usage", "simulated usage"), ("detail", "terminal detail")],
)
def test_read_run_rejects_mislabeled_offline_evidence(
    tmp_path: Path, field: str, expected: str
) -> None:
    saved = save_run(asyncio.run(run_cooperative("single")), tmp_path)
    payload = json.loads(saved.read_bytes())
    if field == "usage":
        payload["turns"][0]["usage"]["simulated"] = False
    else:
        payload["detail"] = "provider_request_failed"
    saved.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        read_run(saved)
