"""Shared model admission for the isolated worker lab."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from time import perf_counter
from typing import Any
from uuid import uuid4

from packages.domain.models import Message, ModelConfig, ModelResponse, ToolSchema
from packages.domain.ports import ModelProvider, ModelProviderError

# Redis TIME orders contenders across machines. A one-second head start lets
# interactive work pass recent background arrivals, never an older backlog.
_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1]*1000000 + t[2]
local id = ARGV[1]
local waiting, heartbeat, active, last = unpack(KEYS)
for _,dead in ipairs(redis.call('ZRANGEBYSCORE', heartbeat, '-inf', now)) do
  redis.call('ZREM', waiting, dead)
end
redis.call('ZREMRANGEBYSCORE', heartbeat, '-inf', now)
redis.call('ZREMRANGEBYSCORE', active, '-inf', now)
redis.call('ZADD', waiting, 'NX', now-tonumber(ARGV[2]), id)
redis.call('ZADD', heartbeat, now+2000000, id)
redis.call('EXPIRE', waiting, 5)
redis.call('EXPIRE', heartbeat, 5)
local next_start = tonumber(redis.call('GET', last) or '0')+250000
if redis.call('ZRANGE', waiting, 0, 0)[1] ~= id or redis.call('ZCARD', active) >= 2
   or now < next_start then return 0 end
redis.call('ZREM', waiting, id)
redis.call('ZREM', heartbeat, id)
redis.call('ZADD', active, now+60000000, id)
redis.call('EXPIRE', active, 61)
redis.call('SET', last, now, 'EX', 2)
return now
"""


class ScheduledProvider:
    """One admission per decision, including decisions after a Fake checkpoint."""

    def __init__(
        self,
        provider: ModelProvider,
        client: Any,
        background: bool,
        *,
        renew: Callable[[], None] | None = None,
    ) -> None:
        self.renew = renew
        self.provider = provider
        self.client = client
        self.background = background
        self.admitted_us = 0
        self.wait_ms = 0.0
        self.model_ms = 0.0

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        token = uuid4().hex
        base = f"gate:{config.provider}:{config.model}:"
        keys = [base + kind for kind in ("waiting", "heartbeat", "active", "last")]

        def acquire() -> int:
            bonus = 0 if self.background else 1_000_000
            return int(self.client.eval(_ACQUIRE, len(keys), *keys, token, bonus))

        start = perf_counter()
        self.admitted_us = 0
        self.model_ms = 0.0
        try:
            async with asyncio.timeout(8):
                while not self.admitted_us:
                    self.admitted_us = await asyncio.to_thread(acquire)
                    if not self.admitted_us:
                        await asyncio.sleep(0.05)
        except TimeoutError:
            raise ModelProviderError("RATE_LIMIT_EXCEEDED") from None
        except Exception:
            raise ModelProviderError("PROVIDER_ERROR") from None
        finally:
            self.wait_ms = (perf_counter() - start) * 1000

        began = perf_counter()
        cancelled = False
        try:
            if self.renew is None:
                return await self.provider.generate(messages, tools, config)
            # Recheck ownership after waiting for a slot, before starting external I/O.
            await asyncio.to_thread(self.renew)
            call = asyncio.create_task(self.provider.generate(messages, tools, config))
            try:
                while not (await asyncio.wait({call}, timeout=5))[0]:
                    await asyncio.to_thread(self.renew)
                return call.result()
            finally:
                if not call.done():
                    cancelled = True
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
        except asyncio.CancelledError:
            # A cancelled caller may leave blocking HTTP running. Keep the slot until expiry.
            cancelled = True
            raise
        finally:
            self.model_ms = (perf_counter() - began) * 1000
            if not cancelled:
                try:
                    await asyncio.to_thread(self.client.zrem, keys[2], token)
                except Exception:
                    logging.getLogger(__name__).warning("Slot will expire without early release")
            with suppress(OSError):
                print(
                    "LAB_MODEL",
                    self.admitted_us,
                    int(self.background),
                    round(self.wait_ms, 2),
                    round(self.model_ms, 2),
                    flush=True,
                )
