"""Opt-in browser acceptance routes for the simulated ToolLab approval."""

import asyncio
import sqlite3
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from packages.environments.tool_lab import approval
from packages.environments.tool_lab.mcp import MCP_URL, _call_remote


def require_local_operator(request: Request) -> None:
    if (
        request.client is None
        or request.client.host not in {"127.0.0.1", "::1"}
        or request.headers.get("sec-fetch-site") != "same-origin"
        or (request.method == "POST" and not request.headers.get("origin"))
    ):
        raise HTTPException(403, "请从本机验收页面操作。")


router = APIRouter(
    prefix="/api/v1/approval-preview",
    include_in_schema=False,
    dependencies=[Depends(require_local_operator)],
)


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    note: str = Field(min_length=1, max_length=approval.MAX_NOTE_LENGTH)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["approved", "rejected"]


@router.post("", status_code=201)
async def submit_note(payload: NoteRequest) -> dict[str, JsonValue]:
    try:
        note = approval.normalize_note(payload.note)
    except ValueError:
        raise HTTPException(422, "请输入 1 至 200 个字符的单行备注。") from None

    try:
        reply = await _call_remote(approval.TOOL, {"note": note}, MCP_URL)
        proposal = await asyncio.to_thread(
            approval.review, UUID(str(reply.get("approval_id"))), read_only=True
        )
        if reply.get("status") != "pending" or proposal["note"] != note:
            raise ValueError("MCP proposal does not match the submitted note.")
    except Exception:
        raise HTTPException(503, "MCP 服务未能确认提议，请检查本机验收服务。") from None
    return proposal


@router.get("/{approval_id}")
def saved_proposal(approval_id: UUID) -> dict[str, JsonValue]:
    try:
        return approval.review(approval_id, read_only=True)
    except approval.UnknownApproval:
        raise HTTPException(404, "找不到这条审批提议。") from None
    except (OSError, ValueError, sqlite3.Error):
        raise HTTPException(503, "审批记录暂不可用。") from None


@router.post("/{approval_id}")
def decide(approval_id: UUID, payload: DecisionRequest) -> dict[str, JsonValue]:
    try:
        return approval.review(approval_id, payload.decision)
    except approval.UnknownApproval:
        raise HTTPException(404, "找不到这条审批提议。") from None
    except (OSError, ValueError, sqlite3.Error):
        raise HTTPException(503, "决定未能确认，请先重新读取这条提议。") from None
