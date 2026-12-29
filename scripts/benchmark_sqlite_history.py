"""Time SQLite history lookups and GridWorld comparison on fixed offline histories."""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import UUID

from apps.api.schemas import CreateEpisodeRequest
from packages.environments.gridworld.environment import ENVIRONMENT_VERSION, TASK_NAME
from scripts.benchmark_gridworld import MeasuredService, p95


def measure(service: MeasuredService, ids: list[UUID], queries: int) -> dict[str, float]:
    store = service._sqlite_store
    assert store is not None
    recent = ids[-100:][::-1]
    lookup, detail, total, comparison = [], [], [], []
    for i in range(queries + 1):
        start = perf_counter()
        found = store.recent_completed_ids(ENVIRONMENT_VERSION, limit=5)
        listed = perf_counter()
        saved = store.load_completed(found[0])
        loaded = perf_counter()
        response = service.gridworld_comparison()
        end = perf_counter()
        if (
            found != recent[:5]
            or saved is None
            or not saved.evaluation.success
            or response.skipped_count
            or [item.episode_id for item in response.items] != recent
        ):
            raise RuntimeError("History does not match the saved runs")
        if i:
            lookup.append(1000 * (listed - start))
            detail.append(1000 * (loaded - listed))
            total.append(1000 * (loaded - start))
            comparison.append(1000 * (end - loaded))
        else:
            first = 1000 * (end - loaded)
    return {
        "episodes": len(ids),
        "queries": queries,
        "ids_p95_ms": p95(lookup),
        "detail_p95_ms": p95(detail),
        "combined_p95_ms": p95(total),
        "comparison_first_ms": round(first, 3),
        "comparison_p95_ms": p95(comparison),
    }


async def run(sizes: list[int], queries: int) -> None:
    with TemporaryDirectory(prefix="agentlabyrinth-history-") as directory:
        folder = Path(directory)
        service = MeasuredService(artifacts_dir=folder, database_path=folder / "history.sqlite3")
        assert service._sqlite_store is not None
        ids: list[UUID] = []
        try:
            for size in sizes:
                while len(ids) < size:
                    result = await service.execute_episode(
                        CreateEpisodeRequest(
                            suite="gridworld",
                            task_id=TASK_NAME,
                            provider="fake",
                            model="fake-model",
                            scenario="success",
                            tool_transport="local",
                        )
                    )
                    if not result.evaluation.success:
                        raise RuntimeError("Unexpected GridWorld outcome")
                    ids.append(result.episode.episode_id)
                print(json.dumps(measure(service, ids, queries)), flush=True)
        finally:
            service._sqlite_store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[32, 128, 256])
    parser.add_argument("--queries", type=int, default=40)
    args = parser.parse_args()
    if min(args.sizes) < 1 or args.queries < 1 or args.sizes != sorted(set(args.sizes)):
        parser.error("Use increasing positive sizes and a positive query count")
    asyncio.run(run(args.sizes, args.queries))
