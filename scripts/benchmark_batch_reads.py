"""Measure a local GridWorld history refresh after a simulated interruption."""

from datetime import UTC, datetime, timedelta
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import UUID

from sqlalchemy import event

from apps.api.gridworld_batch import V1_MODELS, BatchPlan, BatchRun
from apps.api.service import EpisodeService
from packages.environments.gridworld.environment import GALLERY_TASK_NAME


def fixture(index: int) -> BatchPlan:
    """Every seat was started, but no finished Episode was committed."""
    runs = [
        BatchRun(model=model, episode_id=UUID(int=100 + index * 4 + i), state="started")
        for i, model in enumerate(V1_MODELS)
    ]
    return BatchPlan(
        batch_id=UUID(int=index + 1),
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index),
        task=GALLERY_TASK_NAME,
        task_version="1.0",
        configuration_key="a" * 64,
        seed=1,
        max_steps=24,
        input_threshold=160000,
        output_per_call=2048,
        timeout_ms=330000,
        context_rounds=2,
        runs=(runs[0], runs[1], runs[2], runs[3]),
    )


def measure(service: EpisodeService, batches: int, samples: int = 100) -> None:
    store = service._sqlite_store
    assert store is not None
    queries = 0

    def count_queries(*args: object) -> None:
        nonlocal queries
        queries += 1

    # Keep SQL instrumentation out of the latency samples.
    event.listen(store.engine, "before_cursor_execute", count_queries)
    try:
        result = service.gridworld_batches()
    finally:
        event.remove(store.engine, "before_cursor_execute", count_queries)
    assert len(result.items) == batches and result.skipped_count == 0
    assert all(run.status == "interrupted" for item in result.items for run in item.runs)
    for _ in range(5):
        service.gridworld_batches()
    elapsed = []
    for _ in range(samples):
        start = perf_counter_ns()
        current = service.gridworld_batches()
        elapsed.append((perf_counter_ns() - start) / 1_000_000)
        assert current == result
    p95 = sorted(elapsed)[ceil(samples * 0.95) - 1]
    print(
        f"batches={batches} queries={queries} samples={samples} "
        f"median_ms={median(elapsed):.2f} p95_ms={p95:.2f}"
    )


def main() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        service = EpisodeService(artifacts_dir=root, database_path=root / "isolated.sqlite3")
        assert service._sqlite_store is not None
        try:
            for index in range(20):
                service._save_gridworld_batch(fixture(index))
                if index + 1 in (1, 5, 20):
                    measure(service, index + 1)
        finally:
            service._sqlite_store.engine.dispose()


if __name__ == "__main__":
    main()
