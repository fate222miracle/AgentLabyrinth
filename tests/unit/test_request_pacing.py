"""Offline checks for cancellation and process-local AIHubMix dispatch order."""

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from typing import Any
from unittest.mock import Mock, patch

import pytest

from packages.domain.models import ModelConfig
from packages.providers import aihubmix
from packages.providers.deepseek import DeepSeekModelProvider


def test_cancelled_head_and_middle_leave_no_unused_intervals() -> None:
    pacer = aihubmix._RequestPacer()
    pacer._next_start = 113.0
    now = 100.0
    delays: list[float] = []
    starts: list[tuple[int, float]] = []
    waiting = asyncio.Event()
    first_sent = asyncio.Event()
    yield_loop = asyncio.sleep

    async def sleep(delay: float) -> None:
        nonlocal now
        delays.append(delay)
        if len(delays) == 1:
            waiting.set()
            await asyncio.Future[None]()
        if len(delays) == 3:
            # Do not advance the simulated clock while the prior worker is starting.
            await first_sent.wait()
        now += delay

    async def run(index: int) -> None:
        loop = asyncio.get_running_loop()

        def post() -> dict[str, Any]:
            starts.append((index, now))
            loop.call_soon_threadsafe(first_sent.set)
            return {}

        await pacer.send(13, post)

    async def exercise() -> None:
        async with asyncio.timeout(5):
            head = asyncio.create_task(run(1))
            await waiting.wait()
            second, middle, last = [asyncio.create_task(run(i)) for i in (2, 3, 4)]
            await yield_loop(0)
            assert len(pacer._waiting) == 4
            for task in (middle, head):
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await asyncio.gather(second, last)

    with (
        patch.object(aihubmix, "monotonic", side_effect=lambda: now),
        patch("asyncio.sleep", new=sleep),
    ):
        asyncio.run(exercise())
    assert starts == [(2, 113), (4, 126)]
    assert delays == [13, 13, 13]
    assert not pacer._waiting


def test_executor_dispatch_after_cancellation_cannot_send_or_consume_slot() -> None:
    pacer = aihubmix._RequestPacer()
    queued = asyncio.Event()
    pending: list[Callable[[], dict[str, Any]]] = []
    post = Mock()

    async def backlogged(dispatch: Callable[[], dict[str, Any]]) -> None:
        pending.append(dispatch)
        queued.set()
        await asyncio.Future[None]()

    async def exercise() -> None:
        async with asyncio.timeout(5):
            with patch("asyncio.to_thread", new=backlogged):
                task = asyncio.create_task(pacer.send(13, post))
                await queued.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            with pytest.raises(asyncio.CancelledError):
                pending[0]()
            await pacer.send(13, lambda: {})

    asyncio.run(exercise())
    post.assert_not_called()
    assert not pacer._waiting


def test_waiting_requests_do_not_starve_other_providers_or_reserve_future_slots() -> None:
    """Use a single HTTP worker so one blocking sleep would exhaust the pool."""
    pacer = aihubmix._RequestPacer()
    next_start = monotonic() + 13
    pacer._next_start = next_start
    queued = aihubmix.AIHubMixModelProvider(api_key="fixture", min_request_interval=13)
    direct = DeepSeekModelProvider()
    result = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }

    async def exercise() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        config = ModelConfig(provider="aihubmix", model="fixture")
        jobs = [asyncio.create_task(queued.generate([], [], config)) for _ in range(32)]
        try:
            await asyncio.sleep(0)
            assert len(pacer._waiting) == len(jobs)
            async with asyncio.timeout(3):
                await direct.generate([], [], ModelConfig(provider="deepseek", model=direct._model))
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    with (
        patch.object(aihubmix, "_request_pacer", pacer),
        patch.object(queued, "_send_http_request") as blocked,
        patch.object(direct, "_resolve_key", return_value="test-only"),
        patch.object(direct, "_send_http_request", return_value=result) as sent,
    ):
        asyncio.run(exercise())
    blocked.assert_not_called()
    sent.assert_called_once()
    assert not pacer._waiting
    assert pacer._next_start == next_start


def test_start_spacing_is_independent_of_response_time_and_cancelled_inflight_work() -> None:
    pacer = aihubmix._RequestPacer()
    started = asyncio.Event()
    release = threading.Event()
    now = 100.0
    calls: list[float] = []

    async def exercise() -> None:
        nonlocal now
        loop = asyncio.get_running_loop()

        def first_post() -> dict[str, Any]:
            calls.append(now)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return {}

        def second_post() -> dict[str, Any]:
            calls.append(now)
            return {}

        async with asyncio.timeout(4):
            first = asyncio.create_task(pacer.send(13, first_post))
            try:
                await started.wait()
                assert pacer._next_start == 113
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                assert pacer._next_start == 113
                now = 113
                await pacer.send(13, second_post)
                assert not release.is_set()
            finally:
                release.set()

    with patch.object(aihubmix, "monotonic", side_effect=lambda: now):
        asyncio.run(exercise())
    assert calls == [100, 113]
    assert pacer._next_start == 126
    assert not pacer._waiting
