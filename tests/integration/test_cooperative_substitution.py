"""Integration tests for ADR-062 bidirectional cold-chain substitution negotiation."""

import asyncio
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import JsonValue

from packages.application.cooperative_handoff import run_cooperative, save_run
from packages.application.cooperative_substitution import (
    FakeSubstitutionProvider,
    read_substitution_run,
    replay_substitution,
    run_substitution,
    save_substitution_run,
)
from packages.domain.models import (
    Message,
    ModelConfig,
    ModelResponse,
    TerminationReason,
    TokenUsage,
    ToolCall,
    ToolSchema,
)
from packages.environments.cold_chain_substitution import (
    ColdChainSubstitution,
    available_substitution_tools,
)
from packages.providers.aihubmix import AIHubMixModelProvider
from packages.providers.deepseek import SINGLE_ACTION_PROTOCOL
from scripts.cooperative_handoff import compare_saved_runs, run_deepseek_pair

ScriptFn = Callable[
    [int, dict[str, JsonValue], list[ToolSchema]],
    tuple[str, dict[str, JsonValue]],
]


class _ScriptedProvider:
    """Deterministic scripted provider for testing specific substitution edge cases."""

    def __init__(self, fn: ScriptFn) -> None:
        self._fn = fn
        self.calls = 0

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        self.calls += 1
        facts: dict[str, JsonValue] = {}
        for message in messages:
            if message.role in ("tool", "user") and isinstance(message.content, dict):
                facts.update(message.content)
        name, args = self._fn(self.calls, facts, tools)
        return ModelResponse(
            action=ToolCall(call_id=str(uuid4()), name=name, arguments=args),
            token_usage=TokenUsage(prompt_tokens=30, completion_tokens=15),
        )


def _dump_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Fixture 1: single normal + alternate valid action order
# ---------------------------------------------------------------------------


def test_single_normal_and_alternate_valid_order() -> None:
    normal = asyncio.run(run_substitution("single"))
    assert normal.reason == TerminationReason.SUCCESS
    assert normal.detail == "handoff_committed"
    assert len(normal.turns) == 4
    summary = normal.summary()
    assert summary["messages_delivered"] == 0
    assert summary["illegal_actions"] == 0
    last_fb = normal.turns[-1].feedback
    assert last_fb is not None
    assert last_fb.committed is not None
    assert last_fb.committed.lot_id == "LOT-C"
    assert last_fb.committed.dock_id == "D3"
    assert last_fb.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}

    # Alternate valid order: read_inventory BEFORE read_dispatch
    def alt_order(
        step: int, facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        if step == 1:
            return "read_inventory", {}
        if step == 2:
            return "read_dispatch", {}
        if step == 3:
            return "approve_substitution", {
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": facts["inventory_ref"],
            }
        return "handoff", {
            "lot_id": "LOT-C",
            "dock_id": "D3",
            "dispatch_ref": facts["dispatch_ref"],
            "inventory_ref": facts["inventory_ref"],
            "approval_ref": facts["approval_ref"],
        }

    alternate = asyncio.run(
        run_substitution("single", providers={"single": _ScriptedProvider(alt_order)})
    )
    assert alternate.reason == TerminationReason.SUCCESS
    assert len(alternate.turns) == 4
    assert alternate.turns[0].proposal is not None
    assert alternate.turns[0].proposal.name == "read_inventory"
    assert alternate.turns[1].proposal is not None
    assert alternate.turns[1].proposal.name == "read_dispatch"
    assert alternate.turns[-1].feedback is not None
    assert alternate.turns[-1].feedback.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}


# ---------------------------------------------------------------------------
# Fixture 2: team bidirectional negotiation + early role replay isolation
# ---------------------------------------------------------------------------


def test_team_bidirectional_and_role_replay_isolation() -> None:
    team = asyncio.run(run_substitution("team"))
    assert team.reason == TerminationReason.SUCCESS
    assert team.detail == "handoff_committed"
    assert len(team.turns) == 6
    summary = team.summary()
    assert summary["messages_delivered"] == 3
    assert summary["illegal_actions"] == 0

    deliveries = [
        turn.feedback.delivery
        for turn in team.turns
        if turn.feedback and turn.feedback.delivery is not None
    ]
    assert [(d.kind, d.sender, d.recipient, d.sequence) for d in deliveries] == [
        ("brief", "coordinator", "specialist", 1),
        ("proposal", "specialist", "coordinator", 2),
        ("approval", "coordinator", "specialist", 3),
    ]
    assert team.turns[-1].feedback is not None
    assert team.turns[-1].feedback.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}

    # Early role replay isolation checks
    spec_t2 = replay_substitution(team, "specialist", through_turn=2)
    assert spec_t2["schema_version"] == "1.0"
    assert spec_t2["action_protocol"] == "native-single-tool-v1"
    spec_t2_text = _dump_json(spec_t2)
    assert "LOT-C" in spec_t2_text
    assert "dispatch_ref" not in spec_t2_text
    assert "substitution_rule" not in spec_t2_text

    coord_t3 = replay_substitution(team, "coordinator", through_turn=3)
    coord_t3_text = _dump_json(coord_t3)
    assert "dispatch_ref" in coord_t3_text
    assert "inventory_ref" not in coord_t3_text
    assert "LOT-C" not in coord_t3_text

    spec_t4 = replay_substitution(team, "specialist", through_turn=4)
    spec_t4_text = _dump_json(spec_t4)
    assert "dispatch_ref" in spec_t4_text
    assert "proposal_ref" in spec_t4_text
    assert "approval_ref" not in spec_t4_text

    coord_t4 = replay_substitution(team, "coordinator", through_turn=4)
    coord_t4_text = _dump_json(coord_t4)
    assert "proposal_ref" in coord_t4_text
    assert "LOT-C" in coord_t4_text

    spec_t5 = replay_substitution(team, "specialist", through_turn=5)
    assert "approval_ref" in _dump_json(spec_t5)


# ---------------------------------------------------------------------------
# Fixture 3: missing approval -> APPROVAL_REQUIRED, zero stock change
# ---------------------------------------------------------------------------


def test_missing_approval_rejected_with_zero_stock_change() -> None:
    world = ColdChainSubstitution()
    d_fb = world.apply("single", ToolCall(call_id="1", name="read_dispatch", arguments={}), "e1")
    i_fb = world.apply("single", ToolCall(call_id="2", name="read_inventory", arguments={}), "e2")
    fb = world.apply(
        "single",
        ToolCall(
            call_id="3",
            name="handoff",
            arguments={
                "lot_id": "LOT-C",
                "dock_id": "D3",
                "dispatch_ref": cast(str, d_fb.content["dispatch_ref"]),
                "inventory_ref": cast(str, i_fb.content["inventory_ref"]),
                "approval_ref": "unissued-approval",
            },
        ),
        "e3",
    )
    assert fb.error == "APPROVAL_REQUIRED"
    assert fb.committed is None
    assert world.stock == {"LOT-A": 5, "LOT-C": 4, "LOT-D": 6}


# ---------------------------------------------------------------------------
# Fixture 4: dropped proposal / dropped approval -> team cannot commit
# ---------------------------------------------------------------------------


def test_dropped_proposal_and_dropped_approval_prevent_commit() -> None:
    # Specialist never sends propose_substitution
    def silent_specialist(
        _step: int, _facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        return "read_inventory", {}

    no_proposal = asyncio.run(
        run_substitution(
            "team",
            providers={
                "coordinator": FakeSubstitutionProvider(),
                "specialist": _ScriptedProvider(silent_specialist),
            },
        )
    )
    assert no_proposal.reason == TerminationReason.MAX_STEPS
    assert all(not (t.feedback and t.feedback.committed) for t in no_proposal.turns)

    # Coordinator sends brief, then never calls approve_substitution
    def no_approval_coordinator(
        step: int, facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        if step == 1:
            return "read_dispatch", {}
        if step == 2:
            return "send_dispatch_brief", {"dispatch_ref": facts["dispatch_ref"]}
        return "read_dispatch", {}

    no_approval = asyncio.run(
        run_substitution(
            "team",
            providers={
                "coordinator": _ScriptedProvider(no_approval_coordinator),
                "specialist": FakeSubstitutionProvider(),
            },
        )
    )
    assert no_approval.reason == TerminationReason.MAX_STEPS
    assert all(not (t.feedback and t.feedback.committed) for t in no_approval.turns)


def test_out_of_order_proposal_before_brief_rejected_at_runner_level() -> None:
    """Specialist may read_inventory early, but cannot propose before receiving the brief."""

    def late_brief_coordinator(
        step: int, facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        if step == 1:
            return "read_dispatch", {}
        if step == 2:
            # Delay brief: stay read-only so specialist attempts an out-of-order proposal first.
            return "read_dispatch", {}
        if step == 3:
            # Try approving using any proposal_ref (none should exist) before brief.
            return "approve_substitution", {
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": facts.get("proposal_ref", "missing-proposal"),
            }
        return "read_dispatch", {}

    def eager_specialist(
        step: int, facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        if step == 1:
            return "read_inventory", {}
        if step == 2:
            # Out-of-order proposal before brief is delivered.
            return "propose_substitution", {
                "lot_id": "LOT-C",
                "inventory_ref": facts["inventory_ref"],
            }
        return "read_inventory", {}

    run = asyncio.run(
        run_substitution(
            "team",
            providers={
                "coordinator": _ScriptedProvider(late_brief_coordinator),
                "specialist": _ScriptedProvider(eager_specialist),
            },
        )
    )
    assert run.reason == TerminationReason.MAX_STEPS
    # Round 2: specialist read_inventory succeeds before brief.
    assert run.turns[1].feedback is not None
    assert run.turns[1].feedback.error is None
    # Round 4: specialist out-of-order propose_substitution is rejected with 0 delivery.
    early_proposal = run.turns[3]
    assert early_proposal.actor == "specialist"
    assert early_proposal.proposal is not None
    assert early_proposal.proposal.name == "propose_substitution"
    assert early_proposal.feedback is not None
    assert early_proposal.feedback.error == "DISPATCH_EVIDENCE_REQUIRED"
    assert early_proposal.feedback.delivery is None
    # Round 5: coordinator approve_substitution fails because no proposal was registered.
    early_approve = run.turns[4]
    assert early_approve.feedback is not None
    assert early_approve.feedback.error == "INVALID_REFERENCE"
    assert early_approve.feedback.delivery is None
    # Zero messages delivered and zero stock change across the whole run.
    summary = run.summary()
    assert summary["messages_delivered"] == 0
    assert all(not (t.feedback and t.feedback.committed) for t in run.turns)
    assert all(not (t.feedback and t.feedback.stock_after) for t in run.turns)


def test_repeated_proposal_and_approval_preserve_three_deliveries() -> None:
    def repeat_proposal(
        step: int, facts: dict[str, JsonValue], _tools: list[ToolSchema]
    ) -> tuple[str, dict[str, JsonValue]]:
        if step == 1:
            return "read_inventory", {}
        if step in (2, 3):
            return "propose_substitution", {
                "lot_id": "LOT-C",
                "inventory_ref": facts["inventory_ref"],
            }
        return "handoff", {
            "lot_id": "LOT-C",
            "dock_id": "D3",
            "dispatch_ref": facts["dispatch_ref"],
            "inventory_ref": facts["inventory_ref"],
            "approval_ref": facts["approval_ref"],
        }

    run = asyncio.run(
        run_substitution(
            "team",
            providers={
                "coordinator": FakeSubstitutionProvider(),
                "specialist": _ScriptedProvider(repeat_proposal),
            },
        )
    )
    assert run.reason == TerminationReason.SUCCESS
    deliveries = [
        (turn.feedback.delivery.kind, turn.feedback.delivery.sequence)
        for turn in run.turns
        if turn.feedback and turn.feedback.delivery
    ]
    assert deliveries == [("brief", 1), ("proposal", 2), ("approval", 3)]
    assert run.turns[5].feedback is not None
    assert run.turns[5].feedback.error == "PROPOSAL_ALREADY_SENT"
    assert run.turns[6].feedback is not None
    assert run.turns[6].feedback.error == "APPROVAL_ALREADY_SENT"
    assert run.turns[7].feedback is not None
    assert run.turns[7].feedback.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}


# ---------------------------------------------------------------------------
# Fixture 5: distractor LOT-D (FORBIDDEN_SUBSTITUTION) & expired LOT-A (SHELF_LIFE_EXCEEDED)
# ---------------------------------------------------------------------------


def test_distractor_and_expired_lot_rejected_with_zero_stock_change() -> None:
    world = ColdChainSubstitution()
    world.apply("single", ToolCall(call_id="1", name="read_dispatch", arguments={}), "e1")
    i_fb = world.apply("single", ToolCall(call_id="2", name="read_inventory", arguments={}), "e2")
    inv_ref = cast(str, i_fb.content["inventory_ref"])

    bad_d = world.apply(
        "single",
        ToolCall(
            call_id="3",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-D",
                "quantity": 3,
                "proposal_ref": inv_ref,
            },
        ),
        "e3",
    )
    assert bad_d.error == "FORBIDDEN_SUBSTITUTION"

    bad_a = world.apply(
        "single",
        ToolCall(
            call_id="4",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-A",
                "quantity": 3,
                "proposal_ref": inv_ref,
            },
        ),
        "e4",
    )
    assert bad_a.error == "SHELF_LIFE_EXCEEDED"
    assert world.stock == {"LOT-A": 5, "LOT-C": 4, "LOT-D": 6}


# ---------------------------------------------------------------------------
# Fixture 6: forged / cross-run / mismatched refs -> INVALID_REFERENCE
# ---------------------------------------------------------------------------


def test_forged_and_mismatched_references_rejected() -> None:
    world = ColdChainSubstitution()
    d_fb = world.apply(
        "coordinator", ToolCall(call_id="1", name="read_dispatch", arguments={}), "e1"
    )
    i_fb = world.apply(
        "specialist", ToolCall(call_id="2", name="read_inventory", arguments={}), "e2"
    )
    b_fb = world.apply(
        "coordinator",
        ToolCall(
            call_id="3",
            name="send_dispatch_brief",
            arguments={"dispatch_ref": cast(str, d_fb.content["dispatch_ref"])},
        ),
        "e3",
    )
    assert b_fb.error is None

    # Forged inventory_ref in propose_substitution
    bad_prop = world.apply(
        "specialist",
        ToolCall(
            call_id="4",
            name="propose_substitution",
            arguments={"lot_id": "LOT-C", "inventory_ref": "forged-cross-run-ref"},
        ),
        "e4",
    )
    assert bad_prop.error == "INVALID_REFERENCE"

    # Valid proposal for LOT-C
    inv_ref = cast(str, i_fb.content["inventory_ref"])
    prop_fb = world.apply(
        "specialist",
        ToolCall(
            call_id="5",
            name="propose_substitution",
            arguments={"lot_id": "LOT-C", "inventory_ref": inv_ref},
        ),
        "e5",
    )
    assert prop_fb.error is None
    prop_ref = cast(str, prop_fb.content["proposal_ref"])

    # Coordinator tries approving LOT-D using LOT-C's proposal_ref -> INVALID_REFERENCE
    bad_approve_lot = world.apply(
        "coordinator",
        ToolCall(
            call_id="6",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-D",
                "quantity": 3,
                "proposal_ref": prop_ref,
            },
        ),
        "e6",
    )
    assert bad_approve_lot.error == "INVALID_REFERENCE"

    # Coordinator tries forged proposal_ref -> INVALID_REFERENCE
    bad_approve_ref = world.apply(
        "coordinator",
        ToolCall(
            call_id="7",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": "forged-proposal-ref",
            },
        ),
        "e7",
    )
    assert bad_approve_ref.error == "INVALID_REFERENCE"

    # Valid approval for LOT-C
    app_fb = world.apply(
        "coordinator",
        ToolCall(
            call_id="8",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": prop_ref,
            },
        ),
        "e8",
    )
    assert app_fb.error is None
    app_ref = cast(str, app_fb.content["approval_ref"])
    brief_ref = cast(str, b_fb.content["dispatch_ref"])

    # Specialist tries handoff with forged approval_ref -> INVALID_REFERENCE
    bad_handoff_ref = world.apply(
        "specialist",
        ToolCall(
            call_id="9",
            name="handoff",
            arguments={
                "lot_id": "LOT-C",
                "dock_id": "D3",
                "dispatch_ref": brief_ref,
                "inventory_ref": inv_ref,
                "approval_ref": "forged-approval-ref",
            },
        ),
        "e9",
    )
    assert bad_handoff_ref.error == "INVALID_REFERENCE"

    # Specialist tries handoff for LOT-D using LOT-C's approval_ref -> INVALID_REFERENCE
    bad_handoff_lot = world.apply(
        "specialist",
        ToolCall(
            call_id="10",
            name="handoff",
            arguments={
                "lot_id": "LOT-D",
                "dock_id": "D3",
                "dispatch_ref": brief_ref,
                "inventory_ref": inv_ref,
                "approval_ref": app_ref,
            },
        ),
        "e10",
    )
    assert bad_handoff_lot.error == "INVALID_REFERENCE"
    assert world.stock == {"LOT-A": 5, "LOT-C": 4, "LOT-D": 6}


# ---------------------------------------------------------------------------
# Fixture 7: unauthorized tool (FORBIDDEN_TOOL) & duplicate handoff (ALREADY_COMMITTED)
# ---------------------------------------------------------------------------


def test_forbidden_tool_and_duplicate_handoff() -> None:
    assert {t.name for t in available_substitution_tools("coordinator")} == {
        "read_dispatch",
        "send_dispatch_brief",
        "approve_substitution",
    }
    assert {t.name for t in available_substitution_tools("specialist")} == {
        "read_inventory",
        "propose_substitution",
        "handoff",
    }

    world = ColdChainSubstitution()
    assert (
        world.apply(
            "coordinator", ToolCall(call_id="1", name="read_inventory", arguments={}), "e1"
        ).error
        == "FORBIDDEN_TOOL"
    )
    assert (
        world.apply(
            "specialist",
            ToolCall(
                call_id="2",
                name="approve_substitution",
                arguments={
                    "order_id": "ORD-024",
                    "lot_id": "LOT-C",
                    "quantity": 3,
                    "proposal_ref": "x",
                },
            ),
            "e2",
        ).error
        == "FORBIDDEN_TOOL"
    )

    # Complete a valid single handoff, then attempt a second handoff
    d_fb = world.apply("single", ToolCall(call_id="3", name="read_dispatch", arguments={}), "e3")
    i_fb = world.apply("single", ToolCall(call_id="4", name="read_inventory", arguments={}), "e4")
    a_fb = world.apply(
        "single",
        ToolCall(
            call_id="5",
            name="approve_substitution",
            arguments={
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": cast(str, i_fb.content["inventory_ref"]),
            },
        ),
        "e5",
    )
    handoff_args: dict[str, JsonValue] = {
        "lot_id": "LOT-C",
        "dock_id": "D3",
        "dispatch_ref": cast(str, d_fb.content["dispatch_ref"]),
        "inventory_ref": cast(str, i_fb.content["inventory_ref"]),
        "approval_ref": cast(str, a_fb.content["approval_ref"]),
    }
    first = world.apply(
        "single", ToolCall(call_id="6", name="handoff", arguments=handoff_args), "e6"
    )
    assert first.error is None
    assert first.stock_after == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}

    duplicate = world.apply(
        "single", ToolCall(call_id="7", name="handoff", arguments=handoff_args), "e7"
    )
    assert duplicate.error == "ALREADY_COMMITTED"
    assert world.stock == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}


# ---------------------------------------------------------------------------
# CLI pair / compare / replay + cross-task refusal + tamper detection
# ---------------------------------------------------------------------------


def test_cross_task_comparison_refused_and_tampering_rejected(tmp_path: Path) -> None:
    old_single = save_run(asyncio.run(run_cooperative("single")), tmp_path / "old")
    new_team = save_substitution_run(asyncio.run(run_substitution("team")), tmp_path / "new")
    with pytest.raises(ValueError, match="different frozen settings"):
        compare_saved_runs(old_single, new_team)

    # Tamper saved substitution verdict -> must fail verification
    raw = json.loads(new_team.read_text(encoding="utf-8"))
    raw["reason"] = "FAILED"
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="verdict disagrees"):
        read_substitution_run(tampered)


def test_cli_pair_compare_and_replay_for_substitution(tmp_path: Path) -> None:
    pair_proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "scripts.cooperative_handoff",
            "pair",
            "--task",
            "cold-chain-substitution-001-v1",
            "--artifacts-dir",
            str(tmp_path),
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    pair_out = json.loads(pair_proc.stdout)
    assert pair_out["task"] == "cold-chain-substitution-001-v1"
    assert pair_out["single"]["success"] is True
    assert pair_out["team"]["success"] is True
    assert pair_out["single"]["model_calls"] == 4
    assert pair_out["team"]["model_calls"] == 6
    assert pair_out["team"]["messages_delivered"] == 3
    assert pair_out["team_minus_single"]["model_calls"] == 2
    assert pair_out["team_minus_single"]["messages_delivered"] == 3

    single_path = pair_out["single"]["path"]
    team_path = pair_out["team"]["path"]

    cmp_proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "scripts.cooperative_handoff",
            "compare",
            single_path,
            team_path,
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    cmp_out = json.loads(cmp_proc.stdout)
    assert cmp_out["task"] == "cold-chain-substitution-001-v1"
    assert cmp_out["team_minus_single"]["messages_delivered"] == 3

    rep_proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "scripts.cooperative_handoff",
            "replay",
            team_path,
            "--view",
            "specialist",
            "--through-turn",
            "5",
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    rep_out = json.loads(rep_proc.stdout)
    assert rep_out["task"] == "cold-chain-substitution-001-v1"
    assert rep_out["view"] == "specialist"
    assert rep_out["through_turn"] == 5
    assert "approval_ref" in _dump_json(rep_out)


def test_deepseek_pair_substitution_single_action_json_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "deepseek_sub_pair"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-key")
    seen_roles: list[str] = []

    def respond(
        self: AIHubMixModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        assert api_key == "offline-test-key"
        assert self._base_url == "https://api.deepseek.com"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["response_format"] == {"type": "json_object"}
        assert "tools" not in payload

        messages = payload["messages"]
        system_msg = json.loads(messages[0]["content"])
        role = system_msg["role"]
        assert system_msg["protocol"] == SINGLE_ACTION_PROTOCOL
        allowed = {item["name"] for item in system_msg["allowed_tools"]}
        mode = "single" if role == "single" else "team"
        pending = json.loads((root / f"{mode}-progress.json").read_text(encoding="utf-8"))
        assert pending["pending_request"] == {
            "round": len(pending["confirmed_turns"]) + 1,
            "actor": role,
            "usage": None,
        }
        seen_roles.append(role)

        observations: dict[str, Any] = {}
        called: set[str] = set()
        for message in messages[1:]:
            if message["role"] == "assistant" and message["content"]:
                called.add(json.loads(message["content"])["action"])
            elif message["role"] == "user" and message["content"]:
                observations.update(json.loads(message["content"]))

        arguments: dict[str, Any] = {}
        if "read_dispatch" in allowed and "dispatch_ref" not in observations:
            name = "read_dispatch"
        elif "read_inventory" in allowed and "inventory_ref" not in observations:
            name = "read_inventory"
        elif role == "coordinator" and "send_dispatch_brief" not in called:
            name = "send_dispatch_brief"
            arguments = {"dispatch_ref": observations["dispatch_ref"]}
        elif role == "specialist" and "propose_substitution" not in called:
            name = "propose_substitution"
            arguments = {"lot_id": "LOT-C", "inventory_ref": observations["inventory_ref"]}
        elif "approve_substitution" in allowed and "approval_ref" not in observations:
            name = "approve_substitution"
            arguments = {
                "order_id": "ORD-024",
                "lot_id": "LOT-C",
                "quantity": 3,
                "proposal_ref": (
                    observations["proposal_ref"]
                    if role == "coordinator"
                    else observations["inventory_ref"]
                ),
            }
        else:
            name = "handoff"
            arguments = {
                "lot_id": "LOT-C",
                "dock_id": "D3",
                "dispatch_ref": observations["dispatch_ref"],
                "inventory_ref": observations["inventory_ref"],
                "approval_ref": observations["approval_ref"],
            }

        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"action": name, "arguments": arguments})},
                }
            ],
            "usage": {"prompt_tokens": 520, "completion_tokens": 42},
        }

    monkeypatch.setattr(AIHubMixModelProvider, "_send_http_request", respond)
    report: dict[str, Any] = asyncio.run(
        run_deepseek_pair(root, task_name="cold-chain-substitution-001-v1")
    )
    assert report["task"] == "cold-chain-substitution-001-v1"
    assert report["action_protocol"] == SINGLE_ACTION_PROTOCOL
    assert report["usage_simulated"] is False

    single = read_substitution_run(Path(report["single"]["path"]))
    team = read_substitution_run(Path(report["team"]["path"]))
    assert single.schema_version == "1.2"
    assert team.schema_version == "1.2"
    assert single.reason == TerminationReason.SUCCESS
    assert team.reason == TerminationReason.SUCCESS
    assert len(single.turns) == 4
    assert len(team.turns) == 6
    assert report["team"]["messages_delivered"] == 3
    assert report["team_minus_single"]["model_calls"] == 2
    assert report["team_minus_single"]["messages_delivered"] == 3
    assert len(seen_roles) == 10

    rep = replay_substitution(team, "specialist", through_turn=5)
    assert rep["schema_version"] == "1.2"
    assert rep["action_protocol"] == SINGLE_ACTION_PROTOCOL
    assert "approval_ref" in _dump_json(rep)

    # Cross-protocol compare (1.0 Fake vs 1.2 DeepSeek on same substitution task) must be refused
    fake_single = save_substitution_run(asyncio.run(run_substitution("single")), tmp_path / "fake")
    with pytest.raises(ValueError, match="different frozen settings"):
        compare_saved_runs(fake_single, Path(report["team"]["path"]))
