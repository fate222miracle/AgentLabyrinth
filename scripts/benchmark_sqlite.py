"""Compare shared and per-process SQLite files under the same offline GridWorld load."""

import argparse
import asyncio
import json
import sqlite3
from concurrent.futures import ProcessPoolExecutor, wait
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter, process_time
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import Connection, event
from sqlalchemy.pool import ConnectionPoolEntry

from apps.api.schemas import CreateEpisodeRequest
from packages.environments.gridworld.environment import ENVIRONMENT_VERSION, TASK_NAME
from packages.infrastructure.sqlite_episode_store import SQLiteEpisodeStore
from scripts.benchmark_gridworld import MeasuredService, p95

_gate: Barrier


def _initialize(gate: Barrier) -> None:
    global _gate
    _gate = gate


class Sample(NamedTuple):
    start: float
    end: float
    ids: list[UUID]
    run_ms: list[float]
    read_ms: list[float]
    begin_ms: list[float]
    write_ms: list[float]
    cpu_s: float


def _worker(path: Path, count: int) -> Sample:
    service = MeasuredService(artifacts_dir=path.parent, database_path=path)
    assert service._sqlite_store is not None
    ids: list[UUID] = []
    runs: list[float] = []
    reads: list[float] = []

    write_ms: list[float] = []

    @event.listens_for(service._sqlite_store.engine, "after_cursor_execute")
    def acquired(conn: Connection, cursor: object, sql: str, *args: object) -> None:
        if sql == "BEGIN IMMEDIATE":
            conn.info["acquired_at"] = perf_counter()

    @event.listens_for(service._sqlite_store.engine, "checkin")
    def returned(dbapi: object, entry: ConnectionPoolEntry) -> None:
        # Includes commit and pool return, not just SQL execution.
        since = entry.info.pop("acquired_at", None)
        if since is not None:
            write_ms.append(1000 * (perf_counter() - since))

    async def run() -> Sample:
        start = cpu = 0.0
        for i in range(count + 1):
            request = CreateEpisodeRequest(
                suite="gridworld",
                task_id=TASK_NAME,
                provider="fake",
                model="fake-model",
                scenario="success",
                tool_transport="local",
            )
            if i == 1:
                write_ms.clear()
                service.start_metrics()
                _gate.wait(timeout=90)
                cpu = process_time()
                start = perf_counter()
            before = perf_counter()
            result = await service.execute_episode(request)
            saved = perf_counter()
            key = result.episode.episode_id
            restored = service.get_episode(key)
            read = perf_counter()
            if (
                restored != result
                or not result.evaluation.success
                or result.episode.tool_call_count != 8
                or result.episode.model_call_count != 8
            ):
                raise RuntimeError("Unexpected route or inconsistent stored episode")
            if i:
                ids.append(key)
                runs.append(1000 * (saved - before))
                reads.append(1000 * (read - saved))
        return Sample(
            start,
            perf_counter(),
            ids,
            runs,
            reads,
            service.begin_ms,
            write_ms,
            process_time() - cpu,
        )

    try:
        return asyncio.run(run())
    finally:
        service._sqlite_store.engine.dispose()


def measure(
    pool: ProcessPoolExecutor, workers: int, runs: int, shared: bool, history: bool
) -> dict[str, object]:
    with TemporaryDirectory(prefix="agentlabyrinth-sqlite-") as folder:
        paths = [Path(folder) / f"{0 if shared else i}.sqlite3" for i in range(workers)]
        # Migrate before spawning writers. Each process opens its own engine.
        for path in set(paths):
            SQLiteEpisodeStore(path).engine.dispose()
        reader = SQLiteEpisodeStore(paths[0]) if history else None
        queries: list[tuple[float, float]] = []
        futures = [pool.submit(_worker, path, runs // workers) for path in paths]
        try:
            if reader is not None:
                while wait(futures, timeout=0.1).not_done:
                    before = perf_counter()
                    ids = reader.recent_completed_ids(ENVIRONMENT_VERSION, limit=5)
                    if ids:
                        saved = reader.load_completed(ids[0])
                        if saved is None or not saved.evaluation.success:
                            raise RuntimeError("Incomplete history")
                        queries.append((before, perf_counter()))
        finally:
            if reader is not None:
                reader.engine.dispose()
            wait(futures)
        samples = [f.result() for f in futures]
        if len({key for sample in samples for key in sample.ids}) != runs:
            raise RuntimeError("Measured episode IDs are not unique")
        start, end = min(s.start for s in samples), max(s.end for s in samples)
        duration = end - start
        history_ms = [1000 * (b - a) for a, b in queries if start <= a <= b <= end]
        if history and not history_ms:
            raise RuntimeError("No history queries during timed writes, increase --runs")
        writes = [ms for s in samples for ms in s.write_ms]
        begins = [ms for s in samples for ms in s.begin_ms]
        times = [ms for s in samples for ms in s.run_ms]
        reads = [ms for s in samples for ms in s.read_ms]
        if (
            len(writes) != len(begins)
            or len(begins) != 10 * runs
            or len(times) != runs
            or len(reads) != runs
        ):
            raise RuntimeError("Incomplete timing samples")
        return {
            "sqlite": sqlite3.sqlite_version,
            "workers": workers,
            "shared": shared,
            "runs": runs,
            "episodes_per_second": round(runs / duration, 2),
            "episode_p95_ms": p95(times),
            "read_p95_ms": p95(reads),
            "write_p95_ms": p95(writes),
            "worker_cpu_ms_per_episode": round(1000 * sum(s.cpu_s for s in samples) / runs, 2),
            "history_count": len(history_ms),
            "history_p95_ms": p95(history_ms) if history_ms else None,
            "begin_count": len(begins),
            "begin_p95_ms": p95(begins),
            "begin_max_ms": round(max(begins), 3),
            "begin_pct_of_episode_time": round(100 * sum(begins) / sum(times), 2),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--runs", type=int, default=32, help="Timed episodes per layout")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--shared-only", action="store_true")
    parser.add_argument(
        "--history", action="store_true", help="Poll history on the shared database"
    )
    args = parser.parse_args()
    if (
        args.runs < 1
        or args.rounds < 1
        or any(not 1 <= w <= 16 or args.runs % w for w in args.workers)
    ):
        parser.error("Use positive runs and rounds. Each worker count (1-16) must divide runs.")
    ctx = get_context("spawn")
    for workers in args.workers:
        with ProcessPoolExecutor(
            workers, mp_context=ctx, initializer=_initialize, initargs=(ctx.Barrier(workers),)
        ) as pool:
            for i in range(args.rounds):
                order = [True, False] if i % 2 == 0 else [False, True]
                for shared in [True] if workers == 1 or args.shared_only or args.history else order:
                    result = measure(pool, workers, args.runs, shared, args.history)
                    print(json.dumps({"round": i + 1, **result}), flush=True)


if __name__ == "__main__":
    main()
