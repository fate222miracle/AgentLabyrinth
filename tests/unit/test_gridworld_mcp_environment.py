"""Verify local and MCP frame parity and recovery after losing a pickup response."""

from collections.abc import Sequence
from typing import cast
from unittest.mock import patch

import pytest
from mcp import Client
from pydantic import JsonValue

from packages.domain.models import ToolCall
from packages.environments.gridworld.environment import GridWorldEnvironment
from packages.environments.gridworld.mcp import _TASK, server
from packages.environments.gridworld.mcp_environment import (
    GridWorldMCPMismatch,
    GridWorldMCPUnavailable,
    MCPGridWorldEnvironment,
)


def test_gridworld_mcp_confirms_each_frame_and_recovers_a_lost_reply() -> None:
    local = GridWorldEnvironment()
    remote = MCPGridWorldEnvironment()
    initial = local.reset(_TASK, 1)
    assert remote.reset(_TASK, 1) == initial
    sent: list[list[ToolCall]] = []
    lose_reply = False
    corrupt_reply = False

    async def request(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
        nonlocal lose_reply, corrupt_reply
        sent.append(list(actions))
        async with Client(server) as client:
            reply = await client.call_tool(
                "gridworld_preview",
                {"actions": [action.model_dump(mode="json") for action in actions]},
            )
        payload = reply.structured_content
        assert not reply.is_error and payload is not None
        if lose_reply:
            lose_reply = False
            raise GridWorldMCPUnavailable("Lost after the server replayed pickup")
        if corrupt_reply:
            corrupt_reply = False
            return {**payload, "done": 0}
        return cast(dict[str, JsonValue], payload)

    names = (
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
    with patch("packages.environments.gridworld.mcp_environment._request_preview", request):
        for index, name in enumerate(names, start=1):
            args: dict[str, JsonValue] = {"target_id": "door-amber"} if name == "use" else {}
            action = ToolCall(name=name, call_id=str(index), arguments=args)
            if name == "move_left":
                corrupt_reply = True
                with pytest.raises(GridWorldMCPMismatch):
                    remote.step(action)
                assert remote.public_state() == local.public_state()
            if name == "pickup":
                lose_reply = True
                before = remote.snapshot()
                with pytest.raises(GridWorldMCPUnavailable):
                    remote.step(action)
                assert remote.snapshot() == before
                assert remote.public_state() == local.public_state()
                restored = MCPGridWorldEnvironment()
                restored.reset(_TASK, 1)
                requests_before = len(sent)
                restored.restore(before)
                assert len(sent) == requests_before
                remote = restored
            expected = local.step(action)
            assert remote.step(action) == expected
            assert remote.public_state() == local.public_state()
            assert remote.public_state()["action_count"] == index
            if name == "pickup":
                assert sent[-1] == sent[-2]
                assert remote.public_state()["inventory"] == ["key-amber"]
        assert expected.done
        with pytest.raises(ValueError, match="duplicate action IDs"):
            remote.restore(
                {
                    "schema_version": "1.0",
                    "confirmed_actions": [sent[0][0].model_dump(mode="json")] * 2,
                }
            )
        assert remote.public_state() == local.public_state()
