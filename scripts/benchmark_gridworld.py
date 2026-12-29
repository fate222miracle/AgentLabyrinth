"""Measure the first GridWorld Fake route with isolated SQLite and a real SSE client."""

import argparse
import asyncio
import json
import os
import socket
from collections.abc import Callable, Sequence
from math import ceil
from pathlib import Path
from statistics import median
from threading import Thread
from time import perf_counter, sleep
from uuid import uuid4

import httpx
import uvicorn
from sqlalchemy import Connection, event

from apps.api.main import app, get_episode_service
from apps.api.schemas import CreateEpisodeRequest
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.environments.gridworld.environment import TASK_NAME
from scripts.course_demo import DemoService


def p95(values: Sequence[float]) -> float:
    return round(sorted(values)[ceil(0.95 * len(values)) - 1], 3)


class MeasuredService(DemoService):
    """Only the isolated benchmark API records timing samples."""

    def start_metrics(self) -> None:
        self.entered: dict[str, float] = {}
        self.begin_ms: list[float] = []
        assert self._sqlite_store is not None
        engine = self._sqlite_store.engine

        @event.listens_for(engine, "before_cursor_execute")
        def before(conn: Connection, cursor: object, sql: str, *args: object) -> None:
            if sql == "BEGIN IMMEDIATE":
                conn.info["benchmark_begin"] = perf_counter()

        @event.listens_for(engine, "after_cursor_execute")
        def after(conn: Connection, cursor: object, sql: str, *args: object) -> None:
            if sql == "BEGIN IMMEDIATE":
                self.begin_ms.append((perf_counter() - conn.info.pop("benchmark_begin")) * 1000)

    async def execute_episode(
        self, req: CreateEpisodeRequest, on_event: Callable[[TraceEvent], None] | None = None
    ) -> EpisodeArtifact:
        if hasattr(self, "entered"):
            self.entered[str(req.request_id)] = perf_counter()
        return await super().execute_episode(req, on_event)


async def run_one(
    client: httpx.AsyncClient, mcp: bool, service: MeasuredService | None = None
) -> tuple[float, float, str, float]:
    key = str(uuid4())
    request = {
        "request_id": key,
        "schema_version": "1.9" if mcp else "1.3",
        "suite": "gridworld",
        "task_id": TASK_NAME,
        "provider": "fake",
        "model": "fake-model",
        "scenario": "success",
        "tool_transport": "mcp" if mcp else "local",
    }
    ids: list[str] = []
    trace_episodes: set[str] = set()
    start = perf_counter()
    first = 0.0
    elapsed = 0.0
    episode_id = ""
    kind = ""
    async with client.stream("POST", "/api/v1/episodes/stream", json=request) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            if not line.startswith("data: "):
                continue
            if elapsed:
                raise RuntimeError("Unexpected SSE data after completion")
            data = json.loads(line[6:])
            if kind == "trace":
                if not ids:
                    first = perf_counter() - start
                ids.append(data["event_id"])
                trace_episodes.add(data["episode_id"])
            elif kind == "complete":
                elapsed = perf_counter() - start
                artifact = data["artifact"]
                episode_id = artifact["episode"]["episode_id"]
                if (
                    data["request_id"] != key
                    or trace_episodes != {episode_id}
                    or len(set(ids)) != len(ids)
                    or not artifact["evaluation"]["success"]
                    or artifact["episode"]["tool_call_count"] != 8
                    or artifact["episode"]["model_call_count"] != 8
                    or ids != [event["event_id"] for event in artifact["events"]]
                    or any(event["episode_id"] != episode_id for event in artifact["events"])
                ):
                    raise RuntimeError("Unexpected route or incomplete Trace")
            else:
                raise RuntimeError(f"Unexpected SSE event: {kind}")
    if not elapsed:
        raise RuntimeError("Stream closed before completion")
    dispatch = service.entered.pop(key) - start if service is not None else 0.0
    return first * 1000, elapsed * 1000, episode_id, dispatch * 1000


async def measure(url: str, args: argparse.Namespace, service: MeasuredService) -> None:
    async with httpx.AsyncClient(base_url=url, timeout=60, trust_env=False) as client:
        _, _, saved_id, _ = await run_one(client, args.mcp)
        slots = asyncio.Semaphore(args.concurrency)
        queue_ms: list[float] = []
        read_ms: list[float] = []
        done = asyncio.Event()

        async def run() -> tuple[float, float, str, float]:
            queued = perf_counter()
            async with slots:
                queue_ms.append((perf_counter() - queued) * 1000)
                return await run_one(client, args.mcp, service if args.diagnostics else None)

        async def read_saved() -> None:
            async with httpx.AsyncClient(base_url=url, timeout=60, trust_env=False) as reader:
                while not done.is_set():
                    started = perf_counter()
                    response = await reader.get(f"/api/v1/episodes/{saved_id}")
                    read_ms.append((perf_counter() - started) * 1000)
                    response.raise_for_status()
                    artifact = response.json()["artifact"]
                    if (
                        artifact["episode"]["episode_id"] != saved_id
                        or not artifact["evaluation"]["success"]
                    ):
                        raise RuntimeError("Saved episode changed during benchmark")
                    try:
                        await asyncio.wait_for(done.wait(), timeout=0.1)
                    except TimeoutError:
                        pass

        if args.diagnostics:
            service.start_metrics()
        start = perf_counter()
        async with asyncio.TaskGroup() as group:
            requests = [group.create_task(run()) for _ in range(args.runs)]
            if args.diagnostics:
                group.create_task(read_saved())
            samples = await asyncio.gather(*requests)
            seconds = perf_counter() - start
            done.set()
    first, duration, ids, dispatch = zip(*samples, strict=True)
    if len(set(ids)) != args.runs or saved_id in ids:
        raise RuntimeError("Benchmark episodes must be distinct")
    result: dict[str, object] = {
        "execution_loop": (
            "dedicated" if os.environ.get("AGENTLABYRINTH_FAKE_GRIDWORLD_THREAD") == "1" else "api"
        ),
        "runs": args.runs,
        "concurrency": args.concurrency,
        "transport": "mcp" if args.mcp else "local",
        "first_trace_median_ms": round(median(first), 1),
        "duration_median_ms": round(median(duration), 1),
        "duration_p95_ms": p95(duration),
        "episodes_per_minute": round(60 * args.runs / seconds, 1),
    }
    if args.diagnostics:
        if not read_ms or not service.begin_ms:
            raise RuntimeError("Missing read or write observations")
        result.update(
            client_queue_p95_ms=p95(queue_ms),
            request_to_execution_p95_ms=p95(dispatch),
            saved_get_count=len(read_ms),
            saved_get_median_ms=round(median(read_ms), 1),
            saved_get_p95_ms=p95(read_ms),
            sqlite_begin_count=len(service.begin_ms),
            sqlite_begin_p95_ms=p95(service.begin_ms),
            sqlite_begin_max_ms=round(max(service.begin_ms), 3),
        )
    print(json.dumps(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Read a saved episode during load and time BEGIN IMMEDIATE",
    )
    parser.add_argument("--mcp", action="store_true", help="Use the local GridWorld MCP on 8766")
    args = parser.parse_args()
    if not 1 <= args.concurrency <= args.runs or args.concurrency > 16:
        parser.error("Set concurrency between 1 and min(16, runs)")
    directory = Path("artifacts/gridworld-benchmark").resolve() / str(uuid4())
    directory.mkdir(parents=True)
    service = MeasuredService(artifacts_dir=directory, database_path=directory / "runs.sqlite3")
    app.dependency_overrides[get_episode_service] = lambda: service
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = perf_counter() + 15
            while not server.started:
                if not thread.is_alive() or perf_counter() > deadline:
                    raise RuntimeError("Benchmark API could not start")
                sleep(0.01)
            asyncio.run(measure(url, args, service))
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            del app.dependency_overrides[get_episode_service]


if __name__ == "__main__":
    main()
