"""The GridWorld MCP tool preserves local action and observation semantics."""

import asyncio
from pathlib import Path

from mcp import Client
from mcp.types import TextContent
from pydantic import JsonValue

from packages.domain.models import TaskSpec, ToolCall
from packages.environments.gridworld.environment import MAX_ACTIONS, GridWorldEnvironment
from packages.environments.gridworld.mcp import server

TASK = TaskSpec.model_validate_json(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/gridworld/tasks/key-door-001-v1.json"
    ).read_bytes()
)


def test_sdk_gridworld_preview_matches_local_at_each_action_prefix() -> None:
    """Check a rejected move, a complete route, invalid requests and fresh repeated reads."""

    async def verify() -> None:
        local = GridWorldEnvironment()
        initial = local.reset(TASK, seed=1).content
        prefix: list[JsonValue] = []
        async with Client(server) as client:
            (tool,) = (await client.list_tools()).tools
            assert tool.name == "gridworld_preview"
            assert tool.annotations is not None and tool.annotations.read_only_hint is True
            assert tool.input_schema["properties"]["actions"]["maxItems"] == MAX_ACTIONS
            assert tool.description and "actions: []" in tool.description
            opened = await client.call_tool("gridworld_preview", {"actions": prefix})
            assert not opened.is_error
            assert opened.structured_content == {"observation": initial, "done": False}

            moves = (
                "move_left",
                "move_up",
                "move_right",
                "pickup",
                "move_down",
                "use",
                "move_right",
                "move_right",
                "move_right",
            )
            for index, move in enumerate(moves, start=1):
                arguments: dict[str, JsonValue] = (
                    {"target_id": "door-amber"} if move == "use" else {}
                )
                action = ToolCall(name=move, call_id=str(index), arguments=arguments)
                expected = local.step(action)
                prefix.append(action.model_dump(mode="json"))
                reply = await client.call_tool("gridworld_preview", {"actions": prefix})
                assert not reply.is_error
                assert reply.structured_content == {
                    "observation": expected.observation.content,
                    "done": expected.done,
                }
            assert expected.done
            after_exit = await client.call_tool(
                "gridworld_preview", {"actions": prefix + prefix[:1]}
            )
            assert after_exit.is_error
            assert any(
                isinstance(item, TextContent) and "Keep only the prefix" in item.text
                for item in after_exit.content
            )
            assert (
                await client.call_tool(
                    "gridworld_preview", {"actions": prefix[:1] * (MAX_ACTIONS + 1)}
                )
            ).is_error
            invalid = ToolCall(name="move_up", call_id="bad", arguments={"target_id": "unexpected"})
            invalid_reply = await client.call_tool(
                "gridworld_preview", {"actions": [invalid.model_dump(mode="json")]}
            )
            assert invalid_reply.is_error
            assert any(
                isinstance(item, TextContent) and "step 1" in item.text and "Use {}" in item.text
                for item in invalid_reply.content
            )
            again = await client.call_tool("gridworld_preview", {"actions": []})
            assert again.structured_content == opened.structured_content

    asyncio.run(verify())
