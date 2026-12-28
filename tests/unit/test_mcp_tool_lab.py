"""The remote adapter preserves ToolLab evidence and failure boundaries."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import Client, MCPError
from mcp.types import TextResourceContents

from packages.domain.models import TaskSpec, ToolCall
from packages.environments.tool_lab.mcp import MCPToolLabEnvironment, read_document, server

TASK = TaskSpec.model_validate_json(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/tool_lab_core/tasks/order-status-007.json"
    ).read_text(encoding="utf-8")
)


def test_remote_read_only_acquires_evidence_after_success() -> None:
    """A failed network read cannot create evaluator-visible evidence."""
    environment = MCPToolLabEnvironment()
    environment.reset(TASK, 1)
    action = ToolCall(call_id="read-1", name="read_document", arguments={"document_id": "DOC-007"})
    with patch("packages.environments.tool_lab.mcp._call_sync", side_effect=OSError("offline")):
        failed = environment.step(action)
    assert failed.error is not None and failed.error.code == "TOOL_EXECUTION_ERROR"
    assert environment.snapshot()["acquired_evidence"] == []

    with patch(
        "packages.environments.tool_lab.mcp._call_sync",
        return_value=read_document("order-status-007", "DOC-007"),
    ):
        succeeded = environment.step(action)
    assert succeeded.error is None
    assert environment.snapshot()["acquired_evidence"] == ["document:DOC-007"]


def test_sdk_discovers_and_reads_only_the_fixed_resource() -> None:
    """Resource discovery is explicit and coexists with the existing document tools."""

    async def verify() -> None:
        uri = "agentlabyrinth://toollab/return-policy-v1"
        async with Client(server) as client:
            listing = await client.list_resources()
            assert [str(resource.uri) for resource in listing.resources] == [uri]
            contents = (await client.read_resource(uri)).contents
            assert len(contents) == 1
            content = contents[0]
            assert isinstance(content, TextResourceContents)
            assert str(content.uri) == uri
            assert content.mime_type == "text/plain"
            assert content.text == "签收后 30 日内可申请退货。提交申请时需提供订单号。"
            with pytest.raises(MCPError):
                await client.read_resource("agentlabyrinth://toollab/unknown")
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools.keys() == {
                "search_documents",
                "read_document",
                "propose_order_note",
                "propose_episode_order_note",
                "get_episode_order_note",
            }
            search = tools["search_documents"]
            assert search.annotations is not None and search.annotations.read_only_hint is True
            assert search.input_schema["properties"]["top_k"]["maximum"] == 10
            note = tools["propose_order_note"]
            assert (
                note.description
                and "pending" in note.description
                and "5 minutes" in note.description
            )
            assert note.annotations is not None and note.annotations.read_only_hint is False
            reply = await client.call_tool(
                "read_document", {"task_name": "order-status-007", "document_id": "DOC-007"}
            )
            assert not reply.is_error
            assert reply.structured_content == read_document("order-status-007", "DOC-007")

    asyncio.run(verify())
