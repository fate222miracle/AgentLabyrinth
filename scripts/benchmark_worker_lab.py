"""Independent load client for the isolated ADR-065 lab only."""

import argparse
import asyncio
import json
import logging
from itertools import pairwise
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any
from uuid import UUID

import httpx

from scripts.benchmark_gridworld import p95, run_one


def summarize(result_path: Path, log_path: Path) -> dict[str, object]:
    """Join one client run to its API and worker timings on the same Docker host."""
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    rows: dict[str, dict[str, int]] = {key: {} for key in result["ids"]}
    if result["mode"] != "queue" or not rows or len(rows) != result["runs"]:
        raise ValueError("Expected unique queued episodes")
    for line in log_path.read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("LAB_TIMING "):
            continue
        sample = json.loads(line.removeprefix("LAB_TIMING "))
        key = sample.pop("episode")
        if key in rows:
            if rows[key].keys() & sample.keys():
                raise ValueError("Duplicate timing record")
            rows[key].update(sample)
    phases = ("start", "admitted", "received", "claimed", "executed", "stored", "returned")
    samples: dict[str, list[float]] = {}
    for row in rows.values():
        if not row.get("commits") or not set(phases).issubset(row):
            raise ValueError("Missing worker measurements")
        for a, b in pairwise(phases):
            if row[b] < row[a]:
                raise ValueError("Overlapping phase boundaries or clock skew")
            samples.setdefault(f"{a}_to_{b}", []).append((row[b] - row[a]) / 1e6)
        for field in ("lock_ns", "commit_return_ns", "progress_ns"):
            samples.setdefault(field.removesuffix("_ns"), []).append(row[field] / 1e6)
    return {
        "runs": len(rows),
        "ms": {
            name: {"mean": round(mean(values), 3), "p95": p95(values)}
            for name, values in samples.items()
        },
    }


async def measure(
    port: int,
    runs: int,
    concurrency: int,
    *,
    history_port: int | None = None,
    history_ids: tuple[UUID, ...] = (),
    expected: str | None = None,
) -> dict[str, Any]:
    if len(history_ids) > 100 or len(set(history_ids)) != len(history_ids):
        raise ValueError("Expected at most 100 distinct history IDs")
    url = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(base_url=url, timeout=75, trust_env=False) as client:
        meta = await client.get("/api/v1/meta")
        meta.raise_for_status()
        mode = meta.headers.get("x-worker-lab")
        if mode not in {"api", "thread", "direct", "queue"}:
            raise RuntimeError("Target is not the isolated lab")
        if expected is not None and (
            mode != expected
            or (mode == "queue" and meta.headers.get("x-tutorial-reconnect") != "1")
        ):
            raise RuntimeError("Lab mode changed during comparison")
        history = url
        if history_port is not None:
            history = f"http://127.0.0.1:{history_port}"
            reader = await client.get(f"{history}/api/v1/meta")
            reader.raise_for_status()
            if reader.headers.get("x-worker-lab") not in {"api", "thread", "direct", "queue"}:
                raise RuntimeError("History target is not the isolated lab")

        def check_history(response: httpx.Response, expected: str) -> None:
            response.raise_for_status()
            result = response.json()["artifact"]
            if result["episode"]["episode_id"] != expected or not result["evaluation"]["success"]:
                raise RuntimeError("History mismatch")

        # Check the supplied pool on the read target before starting any work.
        targets = tuple(str(uid) for uid in history_ids)
        for uid in targets:
            check_history(await client.get(f"{history}/api/v1/episodes/{uid}"), uid)
        _, _, warmup_id, _ = await run_one(client, False)
        targets = targets or (warmup_id,)
        limit = asyncio.Semaphore(concurrency)
        start = perf_counter()
        reads: list[float] = []
        lag: list[float] = []
        headers: list[float] = []
        bodies: list[float] = []

        async def run() -> tuple[float, float, str, float]:
            async with limit:
                return await run_one(client, False)

        async def read(i: int) -> None:
            # Fixed arrival times, independent of the previous response.
            due = start + i * 0.025
            await asyncio.sleep(max(0, due - perf_counter()))
            saved_id = targets[i % len(targets)]
            before = perf_counter()
            async with client.stream("GET", f"{history}/api/v1/episodes/{saved_id}") as response:
                received = perf_counter()
                await response.aread()
            end = perf_counter()
            # Client scheduling lag precedes the request. Never subtract it from HTTP latency.
            lag.append(1000 * (before - due))
            headers.append(1000 * (received - before))
            bodies.append(1000 * (end - received))
            reads.append(1000 * (end - before))
            check_history(response, saved_id)

        async with asyncio.TaskGroup() as group:
            requests = [group.create_task(run()) for _ in range(runs)]
            for i in range(100):
                group.create_task(read(i))
            results = await asyncio.gather(*requests)
            elapsed = perf_counter() - start
            during = len(reads)
        first, duration, ids, _ = zip(*results, strict=True)
        if (
            len(set(ids)) != runs
            or warmup_id in ids
            or not set(ids).isdisjoint(targets)
            or during != len(reads)
        ):
            raise RuntimeError("Duplicate episode or insufficient overlap; increase --runs")
        return dict(
            mode=mode,
            separate_history=history != url,
            runs=runs,
            concurrency=concurrency,
            episodes_per_minute=round(60 * runs / elapsed, 2),
            first_p95_ms=p95(first),
            finish_p95_ms=p95(duration),
            read_p95_ms=p95(reads),
            read_count=during,
            history_id_count=len(targets),
            read_start_lag_p95_ms=p95(lag),
            read_headers_p95_ms=p95(headers),
            read_body_p95_ms=p95(bodies),
            first_ms=first,
            finish_ms=duration,
            read_ms=reads,
            ids=ids,
        )


def check_round(groups: dict[str, dict[str, Any]]) -> dict[str, bool]:
    """ADR-065 §6: thresholds must hold together in the same round."""
    a, b, q = (groups[k] for k in ("api", "thread", "queue"))
    return {
        "throughput": q["episodes_per_minute"] >= a["episodes_per_minute"]
        and 100 * q["episodes_per_minute"] >= 115 * b["episodes_per_minute"],
        "first": 100 * q["first_p95_ms"] <= 110 * b["first_p95_ms"],
        "finish": 100 * q["finish_p95_ms"] <= 110 * b["finish_p95_ms"],
        "history": 100 * q["read_p95_ms"] <= 110 * b["read_p95_ms"],
        "history_absolute": q["read_p95_ms"] <= 150,
    }


async def compare(ports: list[int]) -> dict[str, Any]:
    """Compare three already running local Fake labs, preserving the first round separately."""
    modes = ("api", "thread", "queue")
    if len(set(ports)) != 3 or any(not 1 <= port <= 65535 for port in ports):
        raise ValueError("Expected three distinct loopback ports")
    targets = dict(zip(modes, ports, strict=True))
    async with httpx.AsyncClient(timeout=75, trust_env=False) as client:
        # Check every destination before creating any data.
        for mode, port in targets.items():
            meta = await client.get(f"http://127.0.0.1:{port}/api/v1/meta")
            meta.raise_for_status()
            if meta.headers.get("x-worker-lab") != mode or (
                mode == "queue" and meta.headers.get("x-tutorial-reconnect") != "1"
            ):
                raise RuntimeError(f"Expected isolated {mode} lab on port {port}")

    pools: dict[str, tuple[UUID, ...]] = {}
    for mode, port in targets.items():
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=75, trust_env=False
        ) as client:
            pools[mode] = tuple([UUID((await run_one(client, False))[2]) for _ in range(10)])

    seen = {str(uid) for pool in pools.values() for uid in pool}
    if len(seen) != 30:
        raise RuntimeError("Reused seed episode")
    reference = None
    rounds: list[dict[str, Any]] = []
    a, b, q = modes
    orders = [(q, a, b), (a, b, q), (b, q, a), (q, a, b), (a, q, b), (b, a, q)]
    for index, order in enumerate(orders):
        groups = {}
        offset = 2 * (index % 5)
        for mode in order:
            pool = pools[mode]
            run = await measure(
                targets[mode], 32, 8, history_ids=pool[offset:] + pool[:offset], expected=mode
            )
            if seen.intersection(run["ids"]):
                raise RuntimeError("Reused measured episode across rounds")
            seen.update(run["ids"])
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{targets[mode]}", timeout=75, trust_env=False
            ) as client:
                for uid in run["ids"]:
                    response = await client.get(f"/api/v1/episodes/{uid}")
                    artifact = response.raise_for_status().json()["artifact"]
                    episode = artifact["episode"]
                    events = artifact["events"]
                    if (
                        episode["episode_id"] != uid
                        or not artifact["evaluation"]["success"]
                        or episode["model_call_count"] != 8
                        or episode["tool_call_count"] != 8
                        or not episode["token_usage"]["simulated"]
                        or len(events) != 59
                        or len({event["event_id"] for event in events}) != 59
                        or any(event["episode_id"] != uid for event in events)
                    ):
                        raise RuntimeError("Invalid saved tutorial episode")
                    outcome = (
                        episode["final_state"],
                        episode["token_usage"],
                        episode["termination_reason"],
                        [event["event_type"] for event in events],
                    )
                    if reference is None:
                        reference = outcome
                    elif reference != outcome:
                        raise RuntimeError("Tutorial outcomes differ")
            groups[mode] = run
        rounds.append({"groups": groups, "checks": check_round(groups)})
    passed = sum(all(row["checks"].values()) for row in rounds[1:])
    return {"initial": rounds[0], "rounds": rounds[1:], "passed_rounds": passed, "met": passed >= 4}


if __name__ == "__main__":
    logging.disable(logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=4175)
    parser.add_argument("--history-port", type=int, help="Optional local lab for history GETs only")
    parser.add_argument(
        "--history-id",
        type=UUID,
        action="append",
        default=[],
        help="Repeat to rotate reads over saved lab episodes. Defaults to the warmup episode.",
    )
    parser.add_argument("--runs", type=int, default=32)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--summarize", nargs=2, type=Path, metavar=("RUN_JSON", "DOCKER_LOG"))
    parser.add_argument(
        "--compare",
        nargs=3,
        type=int,
        metavar=("API", "THREAD", "QUEUE"),
        help="Run 624 isolated Fake episodes on three local ports (32 per group, concurrency 8).",
    )
    options = parser.parse_args()
    if options.compare:
        if (
            options.summarize
            or options.history_port is not None
            or options.history_id
            or options.port != 4175
            or options.runs != 32
            or options.concurrency != 8
        ):
            parser.error("--compare uses fixed settings and cannot be combined with another mode")
        report = asyncio.run(compare(options.compare))
        print(json.dumps(report))
        raise SystemExit(0 if report["met"] else 1)
    if options.summarize:
        print(json.dumps(summarize(*options.summarize), indent=2))
        raise SystemExit(0)
    if not 1 <= options.concurrency <= min(16, options.runs):
        parser.error("Invalid concurrency")
    if options.history_port is not None and not 1 <= options.history_port <= 65535:
        parser.error("Invalid history port")
    result = asyncio.run(
        measure(
            options.port,
            options.runs,
            options.concurrency,
            history_port=options.history_port,
            history_ids=tuple(options.history_id),
        )
    )
    print(json.dumps(result), flush=True)
