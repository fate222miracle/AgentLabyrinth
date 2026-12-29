"""Four fixed decisions per arm. Offline by default. No task data, retries or tool execution."""

import argparse
import asyncio
import json
from importlib import import_module
from time import perf_counter
from typing import Any

from apps.api.model_gate import ScheduledProvider
from packages.domain.models import Message, ModelConfig, TokenUsage, ToolCall, ToolSchema
from packages.domain.ports import ModelProviderError
from packages.providers.deepseek import DeepSeekModelProvider, configured_deepseek_model
from packages.providers.gridworld_fake import GridWorldFakeProvider

MOVES = ("up", "right", "down", "left")


async def measure(client: Any, live: bool, gated: bool) -> None:
    model = configured_deepseek_model() if live else "gridworld-fake-v1"
    if not model or (live and not model.startswith("jdcloud/")):
        raise RuntimeError("A configured JD Cloud DeepSeek route is required")
    config = ModelConfig(
        schema_version="1.1",
        tool_call_mode="single",
        provider="deepseek" if live else "fake",
        model=model,
        max_tokens=128,
    )
    tools = [
        ToolSchema(
            name="move_" + move,
            description="Move " + move,
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            version="1.0.0",
            risk_level="READ_ONLY",
        )
        for move in MOVES
    ]
    origin = perf_counter()

    async def decide(index: int) -> dict[str, object]:
        await asyncio.sleep(index * 0.035)
        target = MOVES[index] if live else ("up", "right", "down", "right")[index]
        messages = [
            Message(
                role="system",
                content="Select one legal move to reach the goal. Use a tool, no text.",
            ),
            Message(role="user", content=f"Goal one square {target}. All other sides are walls."),
        ]
        provider = (
            DeepSeekModelProvider(required_tool=True, timeout=20)
            if live
            else GridWorldFakeProvider(initial_call_count=(0, 1, 3, 1)[index])
        )
        background = index != 2
        gate = ScheduledProvider(provider, client, background) if gated else None
        started = perf_counter()
        status = "ok"
        usage: TokenUsage | None
        try:
            response = await (gate or provider).generate(messages, tools, config)
            usage = response.token_usage
            if (
                not isinstance(response.action, ToolCall)
                or response.action.name != "move_" + target
                or response.action.arguments != {}
            ):
                status = "unexpected_action"
        except ModelProviderError as exc:
            status, usage = exc.code, exc.token_usage
        elapsed = (perf_counter() - started) * 1000
        return dict(
            index=index,
            background=background,
            status=status,
            start_ms=round((started - origin) * 1000, 2),
            wait_ms=round(gate.wait_ms if gate else 0, 2),
            model_ms=round(gate.model_ms if gate else elapsed, 2),
            total_ms=round(elapsed, 2),
            tokens=[usage.prompt_tokens, usage.completion_tokens] if usage else None,
        )

    rows = await asyncio.gather(*(decide(i) for i in range(4)))
    print(
        json.dumps(
            dict(
                gated=gated,
                model=model,
                elapsed_ms=round((perf_counter() - origin) * 1000, 2),
                rows=rows,
            )
        ),
        flush=True,
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-port", required=True, type=int)
    parser.add_argument("--live-jdcloud-8", action="store_true")
    args = parser.parse_args()
    client = import_module("redis").Redis(
        host="127.0.0.1",
        port=args.redis_port,
        socket_timeout=2,
        socket_connect_timeout=2,
        decode_responses=True,
    )
    try:
        client.ping()
        for gated in (False, True):
            await measure(client, args.live_jdcloud_8, gated)
    finally:
        client.close()


if __name__ == "__main__":
    asyncio.run(main())
