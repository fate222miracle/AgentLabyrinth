"""Verify the ADR-061 cold-chain single-action JSON protocol against an offline HTTP transport."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from packages.application.cooperative_handoff import read_run, replay, verify_record
from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import AIHubMixModelProvider
from packages.providers.deepseek import SINGLE_ACTION_PROTOCOL, parse_single_action_json
from scripts.cooperative_handoff import compare_saved_runs, run_deepseek_pair


@pytest.mark.parametrize("fault", [None, "missing_usage", "timeout", "over_budget"])
def test_deepseek_pair_uses_single_action_json_and_preserves_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    root = tmp_path / "pair"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-key")
    seen: list[str] = []

    def respond(
        self: AIHubMixModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        assert api_key == "offline-test-key"
        assert self._base_url == "https://api.deepseek.com"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["response_format"] == {"type": "json_object"}
        assert "tools" not in payload
        assert "tool_choice" not in payload
        assert "parallel_tool_calls" not in payload
        assert payload["model"] == "deepseek-flash"
        assert payload["temperature"] == 0 and payload["max_tokens"] == 512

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
        assert (root / "plan.json").is_file()
        seen.append(role)

        observations = {
            key: value
            for message in messages
            if message["role"] == "user" and message["content"] is not None
            for key, value in json.loads(message["content"]).items()
        }
        if role == "coordinator":
            assert (
                allowed == {"read_dispatch", "send_dispatch_brief"} and "lots" not in observations
            )
        elif role == "specialist":
            assert allowed == {"read_inventory", "handoff"}
            if "dispatch" in observations:
                assert observations["sender"] == "coordinator"
                assert observations["delivery_sequence"] == 1

        if fault == "timeout" and role == "single":
            raise ModelProviderError("REQUEST_TIMEOUT")

        arguments: dict[str, Any] = {}
        if "read_dispatch" in allowed and "dispatch_ref" not in observations:
            name = "read_dispatch"
        elif role == "coordinator":
            name, arguments = "send_dispatch_brief", {"dispatch_ref": observations["dispatch_ref"]}
        elif "inventory_ref" not in observations:
            name = "read_inventory"
        else:
            name = "handoff"
            arguments = {
                "dispatch_ref": observations["dispatch_ref"],
                "inventory_ref": observations["inventory_ref"],
                "dock_id": observations["dispatch"]["dock_id"],
                "lot_id": "LOT-B",
            }
        response = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"action": name, "arguments": arguments})},
                }
            ],
            "usage": {
                "prompt_tokens": 12_001 if fault == "over_budget" and role == "single" else 600,
                "completion_tokens": 50,
            },
        }
        if fault == "missing_usage" and role == "single":
            response.pop("usage")
        return response

    monkeypatch.setattr(AIHubMixModelProvider, "_send_http_request", respond)
    report: dict[str, Any] = asyncio.run(run_deepseek_pair(root))
    single = read_run(Path(report["single"]["path"]))
    assert single.schema_version == "1.2"
    assert single.action_protocol == SINGLE_ACTION_PROTOCOL
    assert single.summary()["usage_simulated"] is False
    assert report["actual_cost_usd"] is None

    if fault in ("timeout", "missing_usage"):
        assert seen == ["single"]
        assert single.turns[0].feedback is None and single.turns[0].usage is None
        assert report["team"]["status"] == "not_started"
        assert report["team_minus_single"] is None
        assert not (root / "team-progress.json").exists()
    else:
        team = read_run(Path(report["team"]["path"]))
        assert team.schema_version == "1.2"
        assert team.action_protocol == SINGLE_ACTION_PROTOCOL
        assert team.summary()["success"] is True
        assert team.summary()["messages_delivered"] == 1
        assert "delivery_sequence" not in json.dumps(replay(team, "specialist", 2))
        assert "delivery_sequence" in json.dumps(replay(team, "specialist", 3))
        assert team.turns[-1].feedback is not None
        assert team.turns[-1].feedback.stock_after == {"LOT-A": 4, "LOT-B": 2}
        pair: dict[str, Any] = compare_saved_runs(
            Path(report["single"]["path"]), Path(report["team"]["path"])
        )
        assert pair["usage_simulated"] is False
        assert pair["action_protocol"] == SINGLE_ACTION_PROTOCOL
        if fault == "over_budget":
            assert single.reason == "TOKEN_BUDGET_EXCEEDED"
            assert single.turns[0].feedback is None
            assert seen == ["single", "coordinator", "specialist", "coordinator", "specialist"]
        else:
            assert single.reason == "SUCCESS"
            assert pair["team_minus_single"]["model_calls"] == 1
            assert len(seen) == 7
        relabeled = team.model_copy(update={"schema_version": "1.0"})
        with pytest.raises(ValueError, match="configuration"):
            verify_record(relabeled)


@pytest.mark.parametrize(
    ("raw_content", "finish_reason", "expected_error"),
    [
        ("   ", "stop", "INVALID_MODEL_RESPONSE"),
        ('{"action": "read_dispatch"', "length", "OUTPUT_TRUNCATED"),
        ('["read_dispatch"]', "stop", "INVALID_MODEL_RESPONSE"),
        (
            '{"action": "read_dispatch", "action": "handoff", "arguments": {}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "read_dispatch", "arguments": {}}{"action": "handoff", "arguments": {}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "read_dispatch", "arguments": {}, "extra": 1}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        ('{"action": "read_dispatch", "arguments": []}', "stop", "INVALID_MODEL_RESPONSE"),
        (
            '{"action": "read_dispatch", "arguments": {}}',
            "content_filter",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "send_dispatch_brief", "arguments": {"dispatch_ref": NaN}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "read_dispatch", "arguments": {"extra": 1e999}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "read_dispatch", "arguments": {"extra": -1e999}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
        (
            '{"action": "read_dispatch", "arguments": {"nested": {"x": 1e999}}}',
            "stop",
            "INVALID_MODEL_RESPONSE",
        ),
    ],
)
def test_single_action_json_rejects_malformed_or_truncated_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_content: str,
    finish_reason: str,
    expected_error: str,
) -> None:
    root = tmp_path / "bad_json"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-key")
    calls: list[str] = []

    def respond(
        self: AIHubMixModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        role = json.loads(payload["messages"][0]["content"])["role"]
        calls.append(role)
        return {
            "choices": [{"finish_reason": finish_reason, "message": {"content": raw_content}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 12},
        }

    monkeypatch.setattr(AIHubMixModelProvider, "_send_http_request", respond)
    report: dict[str, Any] = asyncio.run(run_deepseek_pair(root))
    single = read_run(Path(report["single"]["path"]))
    assert single.reason == "RUNTIME_ERROR"
    assert single.detail == expected_error
    assert single.turns[0].proposal is None
    assert single.turns[0].feedback is None
    assert single.turns[0].usage is not None and single.turns[0].usage.prompt_tokens == 300
    assert calls == ["single", "coordinator"]
    progress = json.loads((root / "single-progress.json").read_text(encoding="utf-8"))
    saved_run = json.loads(Path(report["single"]["path"]).read_text(encoding="utf-8"))
    assert progress["confirmed_turns"] == saved_run["turns"]


def test_single_action_json_enforces_role_permissions_and_wrong_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rule_reject"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-key")

    def respond(
        self: AIHubMixModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        messages = payload["messages"]
        role = json.loads(messages[0]["content"])["role"]
        if role == "single":
            # Unauthorized / wrong-ref handoff before evidence is read
            action = {
                "action": "handoff",
                "arguments": {
                    "lot_id": "LOT-B",
                    "dock_id": "D3",
                    "dispatch_ref": "wrong-ref",
                    "inventory_ref": "wrong-inv",
                },
            }
            if len(messages) > 2:
                return {
                    "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 5},
                }
        elif role == "coordinator":
            # Coordinator tries specialist-only tool
            action = {"action": "read_inventory", "arguments": {}}
            if len(messages) > 2:
                return {
                    "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 5},
                }
        else:
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 5},
            }
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(action)}}],
            "usage": {"prompt_tokens": 250, "completion_tokens": 20},
        }

    monkeypatch.setattr(AIHubMixModelProvider, "_send_http_request", respond)
    report: dict[str, Any] = asyncio.run(run_deepseek_pair(root))
    single = read_run(Path(report["single"]["path"]))
    team = read_run(Path(report["team"]["path"]))
    assert single.turns[0].feedback is not None
    assert single.turns[0].feedback.error == "EVIDENCE_REQUIRED"
    assert single.turns[0].feedback.committed is None
    assert team.turns[0].feedback is not None
    assert team.turns[0].feedback.error == "FORBIDDEN_TOOL"


def test_cross_protocol_compare_refused_and_legacy_v11_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_single = Path(
        "artifacts/adr060-deepseek-pair-20261120/891776ba-4569-47ea-8839-711517662348/run.json"
    )
    legacy_team = Path(
        "artifacts/adr060-deepseek-pair-20261120/d157aa70-ab24-4e7d-be79-5934a918bc22/run.json"
    )
    if legacy_single.exists() and legacy_team.exists():
        legacy_cmp = compare_saved_runs(legacy_single, legacy_team)
        assert legacy_cmp["action_protocol"] == "native-single-tool-v1"
        legacy_replay = replay(read_run(legacy_single), "observer")
        assert legacy_replay["schema_version"] == "1.1"
        assert legacy_replay["action_protocol"] == "native-single-tool-v1"

    root = tmp_path / "v12"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-key")

    def respond(
        self: AIHubMixModelProvider, payload: dict[str, Any], api_key: str
    ) -> dict[str, Any]:
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5},
        }

    monkeypatch.setattr(AIHubMixModelProvider, "_send_http_request", respond)
    report: dict[str, Any] = asyncio.run(run_deepseek_pair(root))
    v12_replay = replay(read_run(Path(report["team"]["path"])), "coordinator")
    assert v12_replay["schema_version"] == "1.2"
    assert v12_replay["action_protocol"] == SINGLE_ACTION_PROTOCOL
    if legacy_single.exists():
        with pytest.raises(ValueError, match="frozen settings"):
            compare_saved_runs(legacy_single, Path(report["team"]["path"]))

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        parse_single_action_json('{"action":"read_dispatch","arguments":{"a":1,"a":2}}')
    with pytest.raises(ValueError, match="Non-standard JSON constant"):
        parse_single_action_json('{"action":"read_dispatch","arguments":{"x":NaN}}')
    with pytest.raises(ValueError, match="Non-finite float"):
        parse_single_action_json('{"action":"read_dispatch","arguments":{"x":1e999}}')
    finite = parse_single_action_json(
        '{"action":"read_dispatch","arguments":{"a":1.5,"b":-0.25,"c":1e3}}'
    )
    assert finite.arguments == {"a": 1.5, "b": -0.25, "c": 1000.0}


def test_interrupted_pair_leaves_marker_and_never_resends(tmp_path: Path) -> None:
    root = tmp_path / "pilot"
    program = """
import asyncio, os, sys
from pathlib import Path
from unittest.mock import patch
from scripts.cooperative_handoff import run_deepseek_pair

with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "offline-test-key"}):
    with patch(
        "packages.providers.aihubmix.AIHubMixModelProvider._send_http_request",
        side_effect=lambda *args: os._exit(73),
    ):
        asyncio.run(run_deepseek_pair(Path(sys.argv[1])))
"""
    crashed = subprocess.run(
        [sys.executable, "-c", program, str(root)],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert crashed.returncode == 73, crashed.stderr
    plan = (root / "plan.json").read_bytes()
    saved = json.loads((root / "single-progress.json").read_bytes())
    assert saved["pending_request"] == {"round": 1, "actor": "single", "usage": None}
    assert saved["confirmed_turns"] == []
    assert saved["run_id"] == json.loads(plan)["run_ids"]["single"]
    assert not (root / "comparison.json").exists()
    assert not (root / "team-progress.json").exists()
    with pytest.raises(FileExistsError):
        asyncio.run(run_deepseek_pair(root))
    assert (root / "plan.json").read_bytes() == plan
