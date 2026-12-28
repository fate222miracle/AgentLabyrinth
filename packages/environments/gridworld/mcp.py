"""Loopback MCP preview of the fixed GridWorld tutorial."""

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, JsonValue

from packages.domain.models import Observation, TaskSpec, ToolCall
from packages.environments.gridworld.environment import MAX_ACTIONS, GridWorldEnvironment

_TASK_FILE = Path(__file__).resolve().parents[3] / "benchmarks/gridworld/tasks/key-door-001-v1.json"
_TASK = TaskSpec.model_validate_json(_TASK_FILE.read_bytes())
server = MCPServer("AgentLabyrinth GridWorld preview")


@server.tool(
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
)
def gridworld_preview(
    actions: Annotated[
        list[ToolCall],
        Field(max_length=MAX_ACTIONS, description="Ordered action prefix. Use [] to start."),
    ],
) -> dict[str, JsonValue]:
    """Replay up to 16 actions from the tutorial start and return the latest local view.

    Start with actions: []. Append an action such as
    {"call_id":"1","name":"move_up","arguments":{}} to the preceding prefix.
    Moves, inspect and pickup take empty arguments. Use takes the visible adjacent
    door's target_id. A rule rejection appears in observation.action_result with
    accepted: false and a code. Stop appending actions when done is true.
    """
    _, observation, done = replay_tutorial(actions)
    return {"observation": observation.content, "done": done}


def replay_tutorial(
    actions: Sequence[ToolCall],
) -> tuple[GridWorldEnvironment, Observation, bool]:
    """Rebuild the pinned tutorial and return its final private environment and public frame."""
    if len(actions) > MAX_ACTIONS:
        raise ToolError("GridWorld action prefix exceeds the tutorial limit.")
    environment = GridWorldEnvironment()
    observation = environment.reset(_TASK, seed=1)
    done = False
    # ponytail: replay is bounded to the tutorial's 16 actions.
    for index, action in enumerate(actions, start=1):
        if done:
            raise ToolError(
                f"GridWorld is already complete before step {index}. "
                "Keep only the prefix through the action that reached the exit."
            )
        result = environment.step(action)
        if result.error is not None:
            raise ToolError(
                f"Invalid GridWorld action at step {index}. Check name and arguments. "
                "Use {} for moves, inspect and pickup. For use, pass the visible door's target_id."
            )
        observation, done = result.observation, result.done
    return environment, observation, done


if __name__ == "__main__":
    server.run(transport="streamable-http", host="127.0.0.1", port=8766, json_response=True)
