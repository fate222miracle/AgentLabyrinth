"""Bounded Prometheus exposition for the local evaluation lab."""

import asyncio
from importlib import import_module
from threading import Lock
from typing import Any

from sqlalchemy import Engine

QUEUES = ("gridworld", "judge")
# The batch parent has no execution of its own. Count its four children exactly once.
_SNAPSHOT = """
WITH jobs AS (
    SELECT 'gridworld' AS queue, state, created, finished_at FROM tutorial_jobs
    UNION ALL
    SELECT 'judge', state, created, finished_at FROM evaluation_jobs WHERE kind='judge'
)
SELECT queue,
    count(*) FILTER (WHERE state='queued') AS queued,
    count(*) FILTER (WHERE state='running') AS running,
    greatest(0, extract(epoch FROM statement_timestamp() -
        min(created) FILTER (WHERE state='queued'))) AS oldest_wait_seconds,
    count(finished_at) AS finished_total,
    count(finished_at) FILTER (WHERE state IN ('failed','interrupted')) AS failed_total,
    coalesce(sum(greatest(0, extract(epoch FROM finished_at-created)))
        FILTER (WHERE finished_at IS NOT NULL), 0) AS elapsed_seconds_total
FROM jobs GROUP BY queue
"""


_probe = Lock()


def _redeliveries(client: Any) -> list[int] | None:
    # Cancelling a to_thread await cannot stop a blocked socket. Allow only one probe.
    if not _probe.acquire(blocking=False):
        return None
    try:
        counts = client.mget(["lab:redeliveries:" + queue for queue in QUEUES])
        return [int(value or 0) for value in counts]
    except (import_module("redis").RedisError, ValueError):
        return None
    finally:
        _probe.release()


def _registry(engine: Engine) -> list[str]:
    with engine.connect() as db:
        rows = {row["queue"]: row for row in db.exec_driver_sql(_SNAPSHOT).mappings()}
    lines: list[str] = []
    for field in (
        "queued",
        "running",
        "oldest_wait_seconds",
        "finished_total",
        "failed_total",
        "elapsed_seconds_total",
    ):
        name = "agentlabyrinth_" + field
        kind = "counter" if field.endswith("_total") else "gauge"
        lines.append(f"# TYPE {name} {kind}")
        for queue in QUEUES:
            value = rows[queue][field] if queue in rows else 0
            lines.append(f'{name}{{queue="{queue}"}} {value}')
    return lines


async def render_metrics(engine: Engine, client: Any) -> str:
    """Keep the Redis probe inside the 1.5 second scrape deadline, independent of SQL."""

    async def probe() -> list[int] | None:
        try:
            return await asyncio.wait_for(asyncio.to_thread(_redeliveries, client), timeout=0.4)
        except TimeoutError:
            return None

    lines, counts = await asyncio.gather(asyncio.to_thread(_registry, engine), probe())
    lines.append("# TYPE agentlabyrinth_redis_up gauge")
    if counts is None:
        lines.append("agentlabyrinth_redis_up 0")
    else:
        lines.append("agentlabyrinth_redis_up 1")
        lines.append("# TYPE agentlabyrinth_redeliveries_total counter")
        for queue, count in zip(QUEUES, counts, strict=True):
            lines.append(f'agentlabyrinth_redeliveries_total{{queue="{queue}"}} {count}')
    return "\n".join(lines) + "\n"
