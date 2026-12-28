"""Pipe this self-check into the isolated PostgreSQL worker. Creates one Fake run."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import event

from apps.api.gridworld_worker import lab_service
from apps.api.schemas import CreateEpisodeRequest
from packages.application.checkpoint import EpisodeCheckpoint
from packages.infrastructure.postgres_episode_store import PostgresEpisodeStore


def main() -> None:
    service = lab_service()
    store = service._episode_store
    assert isinstance(store, PostgresEpisodeStore)
    points: list[EpisodeCheckpoint] = []
    request = CreateEpisodeRequest(
        suite="gridworld",
        task_id="key-door-001-v1",
        provider="fake",
        model="fake-model",
        scenario="success",
    )
    with (
        patch.object(store, "save_checkpoint", side_effect=points.append),
        patch.object(store, "save_completed"),
    ):
        result = asyncio.run(service._execute_gridworld_episode(request, None))
    key = result.episode.episode_id
    first, last = points[0], points[len(points) // 2]
    assert first != last and store.load_completed(key) is None
    start = Barrier(2)

    def race() -> None:
        start.wait(timeout=5)
        store.save_checkpoint(first)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(race) for _ in range(2)]
        for future in futures:
            future.result()
    assert store.load_checkpoint(key) == first
    # A previous snapshot read must not leave the next pooled writer in autocommit.
    with store.engine.connect() as conn:
        driver = conn.connection.driver_connection
        assert driver is not None and not driver.autocommit

    def interrupt(*_: object) -> None:
        raise InterruptedError

    event.listen(store.engine, "commit", interrupt)
    try:
        store.save_checkpoint(last)
        raise AssertionError("commit should have failed")
    except InterruptedError:
        pass
    finally:
        event.remove(store.engine, "commit", interrupt)
    assert store.load_checkpoint(key) == first
    store.save_checkpoint(last)
    assert store.load_checkpoint(key) == last
    divergent = last.model_copy(
        update={
            "events": (*last.events[:-1], last.events[-1].model_copy(update={"event_id": uuid4()}))
        }
    )
    divergent.validate_integrity()
    for stale in (first, divergent):
        try:
            store.save_checkpoint(stale)
            raise AssertionError("accepted stale or divergent history")
        except ValueError:
            pass

    # Reconnect and continue through the normal runtime from the middle of the run.
    store.engine.dispose()
    expected_count = result.episode.model_call_count
    result = asyncio.run(service._resume_claimed(store, store.load_checkpoint(key)))
    assert result.events[: len(last.events)] == last.events
    assert result.evaluation.success and result.episode.model_call_count == expected_count
    store.save_completed(result, fake_scenario=first.fake_scenario)
    try:
        store.save_checkpoint(last)
        raise AssertionError("accepted rollback of finished run")
    except ValueError:
        pass
    row = store._row(key)
    assert row is not None
    with patch.object(
        store, "_row", return_value=SimpleNamespace(**{**row._mapping, "sha256": "0" * 64})
    ):
        try:
            store.load_completed(key)
            raise AssertionError("accepted damaged payload")
        except ValueError:
            pass
    store.engine.dispose()
    assert store.load_completed(key) == result
    print("PASS", key, len(points), "checkpoints", len(result.events), "events")


if __name__ == "__main__":
    main()
