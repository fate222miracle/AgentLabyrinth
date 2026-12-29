"""The opt-in tests use an isolated loopback Redis and unique model keys."""

import asyncio
import os
from importlib import import_module
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api.model_gate import ScheduledProvider
from packages.domain.models import ModelConfig
from packages.domain.ports import ModelProviderError


def test_fail_closed() -> None:
    provider = AsyncMock()
    client = Mock()
    client.eval.side_effect = ConnectionError
    with pytest.raises(ModelProviderError):
        asyncio.run(ScheduledProvider(provider, client, False).generate([], [], ModelConfig()))
    provider.generate.assert_not_called()


def test_shared_admission_and_priority() -> None:
    port = os.getenv("AGENTLABYRINTH_TEST_REDIS_PORT")
    if not port:
        pytest.skip("Set AGENTLABYRINTH_TEST_REDIS_PORT to a disposable Redis port")
    redis = import_module("redis")
    config = ModelConfig(model=str(uuid4()))
    clients = [redis.Redis(host="127.0.0.1", port=int(port), socket_timeout=2) for _ in range(5)]
    order: list[int] = []
    release = asyncio.Event()
    peak = active = 0

    def worker(i: int) -> ScheduledProvider:
        async def call(*_: Any) -> None:
            nonlocal peak, active
            order.append(i)
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
            finally:
                active -= 1

        return ScheduledProvider(AsyncMock(generate=call), clients[i], background=i != 4)

    gates = [worker(i) for i in range(5)]

    async def run() -> None:
        waiting = f"gate:fake:{config.model}:waiting"
        async with asyncio.timeout(7):
            # Occupy both slots. Age task 2 while 3 and 4 arrive later.
            tasks = []
            for i, gate in enumerate(gates):
                tasks.append(asyncio.create_task(gate.generate([], [], config)))
                if i < 2:
                    while len(order) <= i:
                        await asyncio.sleep(0.01)
                else:
                    while clients[0].zcard(waiting) < i - 1:
                        await asyncio.sleep(0.01)
                if i == 2:
                    await asyncio.sleep(1.15)
            release.set()
            await asyncio.gather(*tasks)

    try:
        asyncio.run(run())
        assert peak == 2 and order == [0, 1, 2, 4, 3]
        times = [gates[i].admitted_us for i in order]
        assert all(b - a >= 250_000 for a, b in zip(times, times[1:], strict=False))
        assert clients[0].zcard(f"gate:fake:{config.model}:active") == 0
    finally:
        for client in clients:
            client.close()
