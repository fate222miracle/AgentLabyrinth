"""Commit a tutorial action locally only after confirming its full prefix over MCP."""

import asyncio
import json
from collections.abc import Sequence
from typing import Literal, cast

from mcp import Client
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from packages.domain.models import Observation, StepResult, TaskSpec, ToolCall
from packages.environments.gridworld.environment import MAX_ACTIONS, TASK_NAME, GridWorldEnvironment
from packages.environments.gridworld.mcp import replay_tutorial

MCP_URL = "http://127.0.0.1:8766/mcp"


class GridWorldMCPUnavailable(ConnectionError):
    """A transport request ended without a usable MCP response."""


class GridWorldMCPMismatch(ValueError):
    """The MCP service disagreed with the pinned rules or response contract."""


class _ConfirmedPrefix(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    schema_version: Literal["1.0"]
    confirmed_actions: list[ToolCall] = Field(max_length=MAX_ACTIONS)


async def _request_preview(actions: Sequence[ToolCall]) -> dict[str, JsonValue]:
    """Use the fixed local service and a bounded request."""
    try:
        async with asyncio.timeout(5), Client(MCP_URL, read_timeout_seconds=5) as client:
            reply = await client.call_tool(
                "gridworld_preview",
                {"actions": [action.model_dump(mode="json") for action in actions]},
            )
    except Exception as exc:
        raise GridWorldMCPUnavailable("GridWorld MCP response was unavailable") from exc
    if reply.is_error or not isinstance(reply.structured_content, dict):
        raise GridWorldMCPMismatch("GridWorld MCP rejected the prefix or returned invalid data")
    return cast(dict[str, JsonValue], reply.structured_content)


class MCPGridWorldEnvironment(GridWorldEnvironment):
    """Keep the confirmed prefix as the only extra recovery state for the fixed tutorial."""

    tool_transport = "mcp"

    def __init__(self) -> None:
        super().__init__()
        self._confirmed_actions: list[ToolCall] = []
        self.remote_tools = tuple(tool.name for tool in self.available_tools())

    def reset(self, task: TaskSpec, seed: int) -> Observation:
        """Freeze the source and seed to the capabilities of the MCP tutorial."""
        if task.name != TASK_NAME or seed != 1:
            raise ValueError("GridWorld MCP requires the fixed tutorial and Seed 1")
        observation = super().reset(task, seed)
        self._confirmed_actions.clear()
        return observation

    def step(self, action: ToolCall, *, timeout_seconds: float | None = None) -> StepResult:
        """Validate candidate state without modifying the current frame, then confirm it via MCP."""
        if self._task_id is None:
            raise RuntimeError("Environment must be reset before step")
        if any(saved.call_id == action.call_id for saved in self._confirmed_actions):
            raise ValueError("GridWorld MCP action ID is already confirmed")
        candidate, _, _ = replay_tutorial(self._confirmed_actions)
        result = candidate.step(action)
        if result.error is not None:
            return result
        prefix = [*self._confirmed_actions, action]

        async def confirm() -> dict[str, JsonValue]:
            try:
                async with asyncio.timeout(timeout_seconds):
                    return await _request_preview(prefix)
            except TimeoutError as exc:
                raise GridWorldMCPUnavailable(
                    "GridWorld MCP request exceeded remaining time"
                ) from exc

        reply = asyncio.run(confirm())
        expected = {"observation": result.observation.content, "done": result.done}
        if json.dumps(reply, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise GridWorldMCPMismatch("GridWorld MCP result differs from the pinned rules")
        super().restore(candidate.snapshot())
        self._confirmed_actions.append(action.model_copy(deep=True))
        return result

    def scoring_state(self) -> dict[str, JsonValue]:
        """Return authoritative rule state for the trusted evaluator only."""
        return super().snapshot()

    def snapshot(self) -> dict[str, JsonValue]:
        """Persist only already confirmed actions. Derive private map state during recovery."""
        return {
            "schema_version": "1.0",
            "confirmed_actions": [
                action.model_dump(mode="json") for action in self._confirmed_actions
            ],
        }

    def restore(self, snapshot: dict[str, JsonValue]) -> None:
        """Rebuild from a bounded prefix without calling MCP or publishing partial state."""
        prefix = _ConfirmedPrefix.model_validate(snapshot).confirmed_actions
        if len({action.call_id for action in prefix}) != len(prefix):
            raise ValueError("GridWorld MCP checkpoint contains duplicate action IDs")
        candidate, _, _ = replay_tutorial(prefix)
        super().restore(candidate.snapshot())
        self._confirmed_actions = prefix
