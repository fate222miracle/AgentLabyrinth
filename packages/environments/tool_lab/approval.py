"""Isolated approval ledger and operator CLI for one simulated ToolLab write."""

import argparse
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import time
from typing import Literal, cast
from unicodedata import category
from uuid import UUID, uuid4, uuid5

from pydantic import JsonValue

ORDER_ID = "ORD-DEMO-001"
TOOL = "propose_order_note"
RISK = "LOW_RISK_WRITE"


class UnknownApproval(ValueError):
    """The requested proposal does not exist."""


TTL_SECONDS = 300
MAX_NOTE_LENGTH = 200
_DECISIONS: dict[str, Literal["approved", "rejected"]] = {
    "approve": "approved",
    "reject": "rejected",
}
_TABLES = (
    """CREATE TABLE IF NOT EXISTS approvals (
        approval_id TEXT PRIMARY KEY NOT NULL,
        order_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        note TEXT NOT NULL,
        arguments_sha256 TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired'))
    )""",
    """CREATE TABLE IF NOT EXISTS order_notes (
        approval_id TEXT PRIMARY KEY NOT NULL REFERENCES approvals (approval_id),
        order_id TEXT NOT NULL,
        note TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS approval_audit (
        approval_id TEXT PRIMARY KEY NOT NULL REFERENCES approvals (approval_id),
        tool TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        arguments_sha256 TEXT NOT NULL,
        decided_at REAL NOT NULL,
        result TEXT NOT NULL CHECK (result IN ('approved', 'rejected', 'expired'))
    )""",
)


def database_path() -> Path:
    """Select an isolated ledger location from the host's local configuration."""
    directory = os.environ.get("AGENTLABYRINTH_TOOLLAB_APPROVAL_DIR")
    root = Path(directory) if directory else Path(__file__).resolve().parents[3] / "artifacts"
    return root / "toollab-approval.sqlite3"


@contextmanager
def _transaction(
    *, create: bool = False, read_only: bool = False, path: Path | None = None
) -> Iterator[sqlite3.Connection]:
    path = path or database_path()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise UnknownApproval("Unknown approval ID.")
    mode = "ro" if read_only else "rw"
    target = f"{path.resolve().as_uri()}?mode={mode}" if not create else str(path)
    with closing(sqlite3.connect(target, uri=not create, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        if create:
            for statement in _TABLES:
                db.execute(statement)
        yield db


def _argument_hash(note: str) -> str:
    action = {"order_id": ORDER_ID, "tool": TOOL, "risk_level": RISK, "note": note}
    data = json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def normalize_note(note: str) -> str:
    if (
        len(note) > MAX_NOTE_LENGTH
        or not note.strip()
        or any(category(c) in {"Cc", "Cs"} for c in note)
    ):
        raise ValueError("Note must contain 1 to 200 characters without control characters.")
    return note.strip()


def propose(note: str) -> dict[str, JsonValue]:
    """Freeze a validated proposal for the demo order and return its approval ID."""
    note = normalize_note(note)
    approval_id = str(uuid4())
    with _transaction(create=True) as db:
        created_at = time()
        expires_at = created_at + TTL_SECONDS
        db.execute(
            "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
            (approval_id, ORDER_ID, TOOL, RISK, note, _argument_hash(note), created_at, expires_at),
        )
    return {"approval_id": approval_id, "status": "pending", "expires_at": _utc(expires_at)}


def review(
    approval_id: UUID,
    decision: Literal["approved", "rejected"] | None = None,
    *,
    read_only: bool = False,
) -> dict[str, JsonValue]:
    """Read or decide a proposal under one SQLite transaction."""
    if read_only and decision is not None:
        raise ValueError("Cannot decide a proposal in read-only mode.")
    with _transaction(read_only=read_only) as db:
        return _review(db, approval_id, decision, read_only=read_only)


def _review(
    db: sqlite3.Connection,
    approval_id: UUID,
    decision: Literal["approved", "rejected"] | None,
    *,
    read_only: bool,
) -> dict[str, JsonValue]:
    key = str(approval_id)
    row = db.execute("SELECT * FROM approvals WHERE approval_id = ?", (key,)).fetchone()
    if row is None:
        raise UnknownApproval("Unknown approval ID.")
    if (
        row["order_id"] != ORDER_ID
        or row["tool"] != TOOL
        or row["risk_level"] != RISK
        or row["arguments_sha256"] != _argument_hash(row["note"])
    ):
        raise ValueError("Approval proposal failed integrity check.")
    status = row["status"]
    now = time()
    result = "expired" if now >= row["expires_at"] else decision
    if status == "pending" and result is not None and not read_only:
        if result == "approved":
            db.execute("INSERT INTO order_notes VALUES (?, ?, ?)", (key, ORDER_ID, row["note"]))
        db.execute("UPDATE approvals SET status = ? WHERE approval_id = ?", (result, key))
        db.execute(
            "INSERT INTO approval_audit VALUES (?, ?, ?, ?, ?, ?)",
            (key, row["tool"], row["risk_level"], row["arguments_sha256"], now, result),
        )
        status = result
    if status == "pending" and result == "expired":
        status = "expired"
    audit = db.execute("SELECT * FROM approval_audit WHERE approval_id = ?", (key,)).fetchone()
    note = db.execute("SELECT note FROM order_notes WHERE approval_id = ?", (key,)).fetchone()
    return {
        **cast(dict[str, JsonValue], dict(row)),
        "created_at": _utc(row["created_at"]),
        "expires_at": _utc(row["expires_at"]),
        "status": status,
        "written_note": note["note"] if note is not None else None,
        "audit": {
            **cast(dict[str, JsonValue], dict(audit)),
            "decided_at": _utc(audit["decided_at"]),
        }
        if audit is not None
        else None,
    }


# Product bindings live in a separate file; the independent acceptance ledger stays unchanged.
_EPISODE_NAMESPACE = UUID("190e8e15-8e2a-4c7d-8935-a530132379fe")


def episode_database_path() -> Path:
    return database_path().with_name("toollab-episode-approvals.sqlite3")


def episode_binding(episode_id: UUID, call_id: str, note: str) -> dict[str, JsonValue]:
    note = normalize_note(note)
    digest = _argument_hash(note)
    if not call_id or len(call_id) > 200:
        raise ValueError("Invalid call ID")
    return {
        "episode_id": str(episode_id),
        "call_id": call_id,
        "approval_id": str(uuid5(_EPISODE_NAMESPACE, f"{episode_id}:{call_id}:{digest}")),
        "arguments_sha256": digest,
        "note": note,
    }


def _check_binding(db: sqlite3.Connection, binding: dict[str, JsonValue]) -> UUID:
    row = db.execute(
        "SELECT * FROM episode_bindings WHERE approval_id = ?", (binding["approval_id"],)
    ).fetchone()
    if row is None:
        raise UnknownApproval("Unknown episode approval")
    if dict(row) != {
        key: binding[key] for key in ("approval_id", "episode_id", "call_id", "arguments_sha256")
    }:
        raise ValueError("Approval binding mismatch")
    return UUID(str(binding["approval_id"]))


def propose_episode(
    episode_id: UUID, call_id: str, approval_id: UUID, note: str
) -> dict[str, JsonValue]:
    binding = episode_binding(episode_id, call_id, note)
    if str(approval_id) != binding["approval_id"]:
        raise ValueError("Approval ID mismatch")
    with _transaction(create=True, path=episode_database_path()) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS episode_bindings (
            approval_id TEXT PRIMARY KEY REFERENCES approvals(approval_id),
            episode_id TEXT NOT NULL, call_id TEXT NOT NULL, arguments_sha256 TEXT NOT NULL,
            UNIQUE(episode_id, call_id))""")
        existing = db.execute(
            "SELECT 1 FROM approvals WHERE approval_id = ?", (str(approval_id),)
        ).fetchone()
        if existing is None:
            now = time()
            db.execute(
                "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    str(approval_id),
                    ORDER_ID,
                    TOOL,
                    RISK,
                    binding["note"],
                    binding["arguments_sha256"],
                    now,
                    now + TTL_SECONDS,
                ),
            )
            db.execute(
                "INSERT INTO episode_bindings VALUES (?, ?, ?, ?)",
                (str(approval_id), str(episode_id), call_id, binding["arguments_sha256"]),
            )
        _check_binding(db, binding)
        return {**_review(db, approval_id, None, read_only=False), **binding}


def review_episode(
    episode_id: UUID,
    call_id: str,
    approval_id: UUID,
    note: str,
    decision: Literal["approved", "rejected"] | None = None,
    *,
    read_only: bool = False,
) -> dict[str, JsonValue]:
    binding = episode_binding(episode_id, call_id, note)
    if str(approval_id) != binding["approval_id"]:
        raise ValueError("Approval ID mismatch")
    with _transaction(path=episode_database_path(), read_only=read_only) as db:
        _check_binding(db, binding)
        result = _review(db, approval_id, decision, read_only=read_only)
        if (
            result["note"] != binding["note"]
            or result["arguments_sha256"] != binding["arguments_sha256"]
        ):
            raise ValueError("Approval arguments mismatch")
        return {**result, **binding}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("show", "approve", "reject", "audit"))
    parser.add_argument("approval_id", type=UUID)
    args = parser.parse_args()
    try:
        proposal = review(args.approval_id, _DECISIONS.get(args.command))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    except sqlite3.Error:
        parser.exit(1, "Approval store unavailable. Check this ID before deciding again.\n")
    print(
        json.dumps(
            proposal["audit"] if args.command == "audit" else proposal, ensure_ascii=False, indent=2
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
