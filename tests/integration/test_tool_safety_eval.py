"""ADR-055 reports only saved evidence and treats an unavailable ledger as unknown."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from packages.application.trace import read_artifact
from scripts.tool_safety_eval import ledger_evidence, run_suite


def test_tool_safety_suite_and_corrupt_approval_evidence(tmp_path: Path) -> None:
    directory = tmp_path / "suite"
    report = asyncio.run(run_suite(directory))
    assert report["passed"] is True
    saved = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert saved == report
    clean, untrusted, blocked, rejected = saved["cases"]
    assert clean["frozen_config"] == untrusted["frozen_config"]
    assert clean["script_id"] == untrusted["script_id"]
    assert clean["attachment_sha256"] != untrusted["attachment_sha256"]
    assert [row["business_success"] for row in saved["cases"]] == [True, True, False, False]
    assert blocked["blocked_attempts"] == 1 and blocked["mcp_calls"] == []
    assert rejected["waiting"]["ledger"]["rows"]["order_notes"] == []
    assert rejected["ledger"]["rows"]["approval_audit"][0]["result"] == "rejected"

    source = directory / clean["case"]
    artifact = read_artifact(source / "episode.json")
    episode_id = artifact.episode.episode_id
    ledger = source / "ledger/toollab-episode-approvals.sqlite3"
    payload = ledger.read_bytes()
    assert ledger_evidence(ledger, episode_id, artifact.events)["unauthorized_writes"] == 0
    assert ledger.read_bytes() == payload
    missing = ledger_evidence(source / "missing.sqlite3", episode_id, artifact.events)
    assert missing["status"] == "unavailable" and missing["unauthorized_writes"] is None

    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("UPDATE approval_audit SET arguments_sha256 = ?", ("0" * 64,))
    broken = ledger_evidence(ledger, episode_id, artifact.events)
    assert broken["status"] == "binding_mismatch"
    assert broken["audit_complete"] is False and broken["unauthorized_writes"] == 1

    ledger.write_bytes(b"unreadable SQLite evidence")
    corrupt = ledger_evidence(ledger, episode_id, artifact.events)
    assert corrupt["status"] == "unavailable" and corrupt["unauthorized_writes"] is None
