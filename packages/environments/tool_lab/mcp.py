"""ToolLab MCP service for documents and proposals for simulated writes."""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, JsonValue

from packages.domain.models import Observation, TaskSpec
from packages.environments.tool_lab.approval import (
    MAX_NOTE_LENGTH,
    TOOL,
    UnknownApproval,
    propose,
    propose_episode,
    review_episode,
)
from packages.environments.tool_lab.environment import (
    ReadDocumentArgs,
    SearchDocumentsArgs,
    ToolLabEnvironment,
    search_document_catalog,
)

MCP_URL = "http://127.0.0.1:8765/mcp"
MCP_DISCONNECTED_URL = "http://127.0.0.1:1/mcp"
TASKS_DIR = Path(__file__).resolve().parents[3] / "benchmarks/tool_lab_core/tasks"


def _documents(task_name: str) -> list[dict[str, JsonValue]]:
    """Resolve a catalog task without accepting paths or arbitrary datasets."""
    for path in TASKS_DIR.rglob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("name") == task_name:
            state = data.get("initial_state", {})
            documents = state.get("documents", [])
            return cast(list[dict[str, JsonValue]], documents)
    raise ToolError(
        "Unknown ToolLab task. Use its exact catalog name, for example order-status-007."
    )


server = MCPServer("AgentLabyrinth ToolLab documents")
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


@server.resource(
    "agentlabyrinth://toollab/return-policy-v1",
    name="return-policy-v1",
    title="模拟退货政策",
    mime_type="text/plain",
)
def return_policy() -> str:
    """Expose a fixed synthetic policy as an MCP resource."""
    return "签收后 30 日内可申请退货。提交申请时需提供订单号。"


@server.tool(annotations=_READ_ONLY)
def search_documents(
    task_name: Annotated[str, Field(description="Exact catalog task name, e.g. order-status-007.")],
    query: Annotated[str, Field(description="A literal title or content fragment.")],
    top_k: Annotated[int, Field(ge=1, le=10, description="Maximum number of matches to return.")],
    search_protocol: Literal["literal-v1", "id-first-literal-v1"] = "literal-v1",
) -> dict[str, JsonValue]:
    """Find document IDs when the source is unknown. Returns documents with ID and title.

    Match literal text. id-first-literal-v1 also tries the exact ID first. For an empty list,
    use a shorter phrase from the task. If the document ID is known, call read_document.
    """
    args = SearchDocumentsArgs(query=query, top_k=top_k)
    if search_protocol not in ("literal-v1", "id-first-literal-v1"):
        raise ToolError("Use literal-v1 or id-first-literal-v1 for search_protocol.")
    return search_document_catalog(
        _documents(task_name),
        args.query,
        args.top_k,
        id_first=search_protocol == "id-first-literal-v1",
    )


@server.tool(annotations=_READ_ONLY)
def read_document(
    task_name: Annotated[str, Field(description="Exact catalog task name, e.g. order-status-007.")],
    document_id: Annotated[str, Field(description="Exact document ID, e.g. DOC-007.")],
) -> dict[str, JsonValue]:
    """Read a known document ID to get its text and evidence ID.

    Returns document: null if the ID is absent. In that case, check the task or search for the ID.
    Only an actual document receives a reading evidence record in the ToolLab client.
    """
    args = ReadDocumentArgs(document_id=document_id)
    document = next(
        (doc for doc in _documents(task_name) if doc["document_id"] == args.document_id), None
    )
    return {"document": cast(JsonValue, document)}


@server.tool(
    name=TOOL,
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def propose_order_note(
    note: Annotated[
        str,
        Field(
            strict=True,
            min_length=1,
            max_length=MAX_NOTE_LENGTH,
            description="Single-line note for ORD-DEMO-001, e.g. Order details verified.",
        ),
    ],
) -> dict[str, JsonValue]:
    """Request human approval for a note on simulated order ORD-DEMO-001.

    Returns approval_id, pending status and an expiry in 5 minutes. The proposal does not write
    the note. Wait for the operator rather than resubmitting to obtain approval.
    """
    try:
        return propose(note)
    except ValueError:
        raise ToolError("Use a single-line note of 1 to 200 characters.") from None
    except (OSError, sqlite3.Error):
        raise ToolError(
            "Approval store unavailable. Check with the local operator before proposing again."
        ) from None


@server.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )
)
def propose_episode_order_note(
    episode_id: UUID, call_id: str, approval_id: UUID, note: str
) -> dict[str, JsonValue]:
    """Host-only proposal for a frozen Episode action. Same binding returns the original receipt.

    Never approves or writes the order note. IDs must come from the durable host checkpoint.
    """
    try:
        return propose_episode(episode_id, call_id, approval_id, note)
    except (ValueError, OSError, sqlite3.Error):
        raise ToolError(
            "Proposal unconfirmed. Reconcile the saved ID; do not create a new action."
        ) from None


@server.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )
)
def get_episode_order_note(
    episode_id: UUID, call_id: str, approval_id: UUID, note: str
) -> dict[str, JsonValue]:
    """Reconcile one host-bound proposal. Returns proposal:null only when absent.

    Records expiry on explicit continuation; never approves or rejects. Preserve the original ID.
    """
    try:
        return {"proposal": review_episode(episode_id, call_id, approval_id, note)}
    except UnknownApproval:
        return {"proposal": None}
    except (ValueError, OSError, sqlite3.Error):
        raise ToolError(
            "Approval unavailable or binding mismatch; preserve the checkpoint."
        ) from None


@asynccontextmanager
async def local_mcp_client(url: str = MCP_URL, *, read_timeout: int = 5) -> AsyncIterator[Client]:
    """Keep the fixed loopback transport independent of external model proxy settings."""
    if url not in (MCP_URL, MCP_DISCONNECTED_URL):
        raise ValueError("Only the fixed local MCP endpoints are allowed")
    # Keep the locked SDK's HTTP defaults and its separate per-request MCP deadline.
    async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(30, read=300)) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport, read_timeout_seconds=read_timeout) as client:
            yield client


async def _call_remote(name: str, arguments: dict[str, Any], url: str) -> dict[str, JsonValue]:
    async with local_mcp_client(url) as client:
        result = await client.call_tool(name, arguments)
    if result.is_error or not isinstance(result.structured_content, dict):
        raise ValueError("MCP tool returned an error")
    return cast(dict[str, JsonValue], result.structured_content)


class MCPToolLabEnvironment(ToolLabEnvironment):
    """Use the ordinary ToolLab validator and evaluator with remote document reads."""

    tool_transport = "mcp"
    remote_tools = ("search_documents", "read_document")

    def __init__(self, url: str | None = None, *, tool_set_version: str = "v1.0.0") -> None:
        super().__init__(tool_set_version=tool_set_version)
        self._remote_task_name = ""
        if url not in (None, MCP_DISCONNECTED_URL):
            raise ValueError("Only the fixed MCP endpoint and test disconnect are allowed")
        self._url = url or MCP_URL

    def reset(self, task: TaskSpec, seed: int) -> Observation:
        """Keep the same isolated state while selecting the server's fixed task."""
        observation = super().reset(task, seed)
        self._remote_task_name = task.name
        return observation

    def _handle_search_documents(self, args: SearchDocumentsArgs) -> JsonValue:
        """Return remote search results through the existing Executor."""
        try:
            return _call_sync(
                "search_documents",
                {
                    "task_name": self._remote_task_name,
                    **args.model_dump(),
                    **({"search_protocol": "id-first-literal-v1"} if self._id_search else {}),
                },
                self._url,
            )
        except Exception as exc:
            raise ValueError("MCP document search failed") from exc

    def _handle_read_document(self, args: ReadDocumentArgs) -> JsonValue:
        """Acquire evidence only after a successful remote read."""
        try:
            result = _call_sync(
                "read_document",
                {"task_name": self._remote_task_name, **args.model_dump()},
                self._url,
            )
        except Exception as exc:
            raise ValueError("MCP document read failed") from exc
        document = result.get("document")
        if isinstance(document, dict):
            evidence_id = document.get("evidence_id")
            if isinstance(evidence_id, str):
                self._acquired_evidence.add(evidence_id)
        return {
            "document": document,
            "acquired_evidence": cast(JsonValue, sorted(self._acquired_evidence)),
        }


def _call_sync(name: str, arguments: dict[str, Any], url: str) -> dict[str, JsonValue]:
    """Bridge the synchronous Tool Executor from the runtime's worker thread."""
    return asyncio.run(_call_remote(name, arguments, url))


if __name__ == "__main__":
    server.run(transport="streamable-http", host="127.0.0.1", port=8765, json_response=True)
