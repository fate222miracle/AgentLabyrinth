"""Exercise the lab outbox, replay and conflict guards without a running broker."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID

import httpx
import pytest

from apps.api import gridworld_queue as queue
from apps.api.episode_lock import initialization_lock
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.environments.gridworld.environment import TASK_NAME
from scripts.benchmark_gridworld import run_one
from scripts.benchmark_worker_lab import check_round, compare, measure, summarize


def task() -> CreateEpisodeRequest:
    return CreateEpisodeRequest(
        suite="gridworld",
        task_id=TASK_NAME,
        provider="fake",
        model="fake-model",
        scenario="success",
    )


@pytest.mark.parametrize(
    "fault", ["none", "request", "episode", "saved", "duplicate", "second_result", "late_trace"]
)
def test_benchmark_rejects_misattributed_or_repeated_events(fault: str) -> None:
    def stream(request: httpx.Request) -> httpx.Response:
        event = dict(episode_id="one", event_id="start")
        events = [event, event] if fault == "duplicate" else [event]
        result = dict(
            request_id="other" if fault == "request" else json.loads(request.content)["request_id"],
            artifact=dict(
                evaluation=dict(success=True),
                episode=dict(episode_id="one", tool_call_count=8, model_call_count=8),
                events=[dict(event, episode_id="other")] if fault == "saved" else events,
            ),
        )
        trace = dict(event, episode_id="other") if fault == "episode" else event
        frame = f"event: trace\ndata: {json.dumps(trace)}\n\n"
        end = f"event: complete\ndata: {json.dumps(result)}\n\n"
        extra = {"second_result": end, "late_trace": frame}.get(fault, "")
        return httpx.Response(200, text=frame * len(events) + end + extra)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(stream), base_url="http://test"
        ) as client:
            if fault == "none":
                assert (await run_one(client, False))[2] == "one"
            else:
                with pytest.raises(RuntimeError):
                    await run_one(client, False)

    asyncio.run(exercise())


def test_benchmark_rejects_wrong_history_before_starting_work() -> None:
    uids = (UUID(int=1), UUID(int=2))
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        paths.append(request.url.path)
        if request.url.path == "/api/v1/meta":
            return httpx.Response(200, headers={"x-worker-lab": "queue"})
        # The second GET incorrectly returns the first episode.
        artifact = dict(episode=dict(episode_id=str(uids[0])), evaluation=dict(success=True))
        return httpx.Response(200, json={"artifact": artifact})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test")
    with (
        patch("scripts.benchmark_worker_lab.httpx.AsyncClient", return_value=client),
        pytest.raises(RuntimeError, match="History mismatch"),
    ):
        asyncio.run(measure(4175, 1, 1, history_ids=uids))
    assert paths == ["/api/v1/meta", *(f"/api/v1/episodes/{uid}" for uid in uids)]


def test_comparison_requires_all_targets_in_the_same_round() -> None:
    baseline = dict(episodes_per_minute=100, first_p95_ms=100, finish_p95_ms=100, read_p95_ms=100)
    queue = dict(episodes_per_minute=115, first_p95_ms=110, finish_p95_ms=110, read_p95_ms=110)
    groups = {"api": baseline, "thread": baseline, "queue": queue}
    good = check_round(groups)
    assert all(good.values())
    first = check_round({**groups, "queue": {**queue, "first_p95_ms": 111}})
    history = check_round({**groups, "queue": {**queue, "read_p95_ms": 111}})
    assert not first["first"] and not history["history"]
    assert not check_round({**groups, "queue": {**queue, "read_p95_ms": 151}})["history_absolute"]
    assert not check_round({**groups, "api": {**baseline, "episodes_per_minute": 116}})[
        "throughput"
    ]
    assert not check_round({**groups, "queue": {**queue, "episodes_per_minute": 114}})["throughput"]
    assert not check_round({**groups, "queue": {**queue, "finish_p95_ms": 111}})["finish"]


def test_comparison_checks_all_labs_before_any_post() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        mode = {8001: "api", 8002: "thread", 8003: "queue"}[request.url.port or 0]
        # Even a queue without PostgreSQL dispatch must fail preflight.
        return httpx.Response(200, headers={"x-worker-lab": mode})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with (
        patch("scripts.benchmark_worker_lab.httpx.AsyncClient", return_value=client),
        patch("scripts.benchmark_worker_lab.run_one") as run,
        pytest.raises(RuntimeError, match="isolated queue"),
    ):
        asyncio.run(compare([8001, 8002, 8003]))
    run.assert_not_called()


def test_timing_summary_needs_one_complete_pair_per_measured_episode(tmp_path: Path) -> None:
    run = tmp_path / "run.json"
    log = tmp_path / "docker.log"
    run.write_text(json.dumps({"ids": ["one"], "runs": 1, "mode": "queue"}), encoding="utf8")
    api = dict(episode="one", start=0, admitted=1_000_000, returned=11_000_000)
    worker = dict(
        episode="one",
        received=4_000_000,
        claimed=5_000_000,
        executed=9_000_000,
        stored=10_000_000,
        lock_ns=0,
        commit_return_ns=1_000_000,
        progress_ns=0,
        commits=10,
    )

    def write(*samples: dict[str, object]) -> None:
        log.write_text(
            "".join("LAB_TIMING " + json.dumps(row) + "\n" for row in samples), encoding="utf8"
        )

    write({"episode": "warmup"}, worker, api)
    result = summarize(run, log)
    metrics = result["ms"]
    assert isinstance(metrics, dict) and metrics["admitted_to_received"] == {
        "mean": 3.0,
        "p95": 3.0,
    }
    write(api)
    with pytest.raises(ValueError, match="Missing"):
        summarize(run, log)
    write(api, worker, worker)
    with pytest.raises(ValueError, match="Duplicate"):
        summarize(run, log)


def submit(root: Path, req: CreateEpisodeRequest) -> str:
    result = queue.submit_batch(root, [req])[0]
    if isinstance(result, ValueError):
        raise result
    return result


def test_grouped_admission_is_atomic_and_rejects_conflicts(tmp_path: Path) -> None:
    queue.initialize(tmp_path)
    req = task()
    conflict = req.model_copy(update={"max_steps": 16})

    async def run() -> None:
        pending = queue.Admissions(queue.LIMIT)
        futures: list[asyncio.Future[str]] = []
        for item in (req, conflict, task(), req):
            future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            futures.append(future)
            pending.put_nowait((item, future))
        worker = asyncio.create_task(queue.admit(tmp_path, pending))
        try:
            results = await asyncio.wait_for(asyncio.gather(*futures, return_exceptions=True), 5)
            await asyncio.wait_for(pending.join(), 1)
            assert results[0] == results[3] == submit(tmp_path, req)
            assert isinstance(results[1], ValueError)
            assert isinstance(results[2], str) and results[2] != results[0]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())
    with queue.connect(tmp_path) as db:
        db.execute("""CREATE TRIGGER fail_batch BEFORE INSERT ON jobs
            WHEN (SELECT count(*) FROM jobs) >= 3
            BEGIN SELECT RAISE(ABORT, 'storage failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        queue.submit_batch(tmp_path, [task(), task()])
    with queue.connect(tmp_path) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone() == (2,)


def test_admission_is_bounded_and_replays_only_identical_work(tmp_path: Path) -> None:
    queue.initialize(tmp_path)
    req = task()
    episode = submit(tmp_path, req)
    with pytest.raises(ValueError, match="different configuration"):
        submit(tmp_path, req.model_copy(update={"max_steps": 16}))
    with pytest.raises(ValueError, match="Only the offline"):
        submit(tmp_path, req.model_copy(update={"provider": "deepseek"}))
    for _ in range(queue.LIMIT - 1):
        submit(tmp_path, task())
    with pytest.raises(ValueError, match="queue full"):
        submit(tmp_path, task())
    assert submit(tmp_path, req) == episode


def test_reconcile_lost_delivery_and_final_commit(tmp_path: Path) -> None:
    queue.initialize(tmp_path)
    req = task()
    episode = submit(tmp_path, req)
    broker = Mock()
    broker.xadd.return_value = "1-0"
    broker.xrange.side_effect = [[("1-0", {"episode": episode})], []]
    for _ in range(3):
        queue.dispatch(tmp_path, broker)
    assert broker.xadd.call_count == 2
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "episodes.sqlite3")
    # An event send error cannot invalidate a saved result.
    broker.pipeline.side_effect = ConnectionError()
    try:
        uid = UUID(episode)
        stats = queue.watch_writes(service)
        queue.process(tmp_path, broker, service, uid, stats)
        assert stats["commits"] == 10 and stats["commit_return_ns"] >= 0 and stats["lock_ns"] >= 0
        result = service.get_episode(uid)
        assert (
            result
            and result.evaluation.success
            and queue.state_of(tmp_path, episode) == "completed"
        )

        async def replay(after: int) -> list[TraceEvent | EpisodeArtifact]:
            return [
                item async for item in queue.follow(tmp_path, broker, service, episode, after=after)
            ]

        assert asyncio.run(replay(2)) == [*result.events[2:], result]
        assert asyncio.run(replay(len(result.events))) == [result]
        with pytest.raises(RuntimeError, match="cursor"):
            asyncio.run(replay(len(result.events) + 1))
        broker.xread.assert_not_called()
        with queue.connect(tmp_path) as db:
            db.execute("UPDATE jobs SET state='running' WHERE episode=?", (episode,))
        queue.process(tmp_path, broker, service, uid)
        queue.process(tmp_path, broker, service, uid)
        assert service.get_episode(uid) == result
        assert queue.state_of(tmp_path, episode) == "completed"
    finally:
        assert service._sqlite_store
        service._sqlite_store.engine.dispose()


def test_only_verified_progress_renews_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue.initialize(tmp_path)
    monkeypatch.setattr(queue, "ROOT", tmp_path)
    req = task()
    episode = UUID(submit(tmp_path, req))
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "runs.sqlite3")
    broker = Mock()
    try:
        result = asyncio.run(
            service._execute_gridworld_episode(req, lambda _: None, episode_id=episode)
        )
        assert isinstance(result, EpisodeArtifact)
        first = result.events[0]
        entry = {"seq": "0", "event": first.model_dump_json()}
        wait = MagicMock()
        wait.__aenter__.return_value = Mock(spec=asyncio.Timeout)
        monkeypatch.setattr(asyncio, "timeout", Mock(return_value=wait))
        broker.xread.side_effect = [[], [("events", [("1-0", entry), ("2-0", entry)])]]
        delivered: list[TraceEvent] = []

        async def run() -> None:
            with pytest.raises(RuntimeError, match="Progress stream mismatch"):
                pending = queue.Admissions(queue.LIMIT)
                worker = asyncio.create_task(queue.admit(tmp_path, pending))
                try:
                    await queue.relay(
                        (broker, asyncio.Event(), pending), service, req, delivered.append
                    )
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        asyncio.run(run())
        assert delivered == [first]
        wait.__aenter__.return_value.reschedule.assert_called_once()
    finally:
        assert service._sqlite_store
        service._sqlite_store.engine.dispose()


def test_orphan_without_committed_result_never_restarts(tmp_path: Path) -> None:
    queue.initialize(tmp_path)
    episode = submit(tmp_path, task())
    with queue.connect(tmp_path) as db:
        db.execute("UPDATE jobs SET state='running'")
    service = Mock(spec=EpisodeService)
    service.get_episode.return_value = None
    queue.process(tmp_path, Mock(), service, UUID(episode))
    assert queue.state_of(tmp_path, episode) == "interrupted"
    service._execute_gridworld_episode.assert_not_called()


def test_lab_concurrent_first_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api import gridworld_worker as worker

    monkeypatch.setattr(worker, "DEFAULT_ARTIFACTS_DIR", tmp_path)
    monkeypatch.delenv("AGENTLABYRINTH_LAB_POSTGRES", raising=False)
    root = tmp_path / "worker-lab"
    barrier = Barrier(4, timeout=15)

    def boot(_: int) -> None:
        barrier.wait()
        queue.initialize(root)
        barrier.wait()
        service = worker.lab_service()
        assert service._sqlite_store is not None
        service._sqlite_store.engine.dispose()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(boot, range(4)))
    assert queue.state_of(root, submit(root, task())) == "queued"


def test_startup_lock_bounds_wait_and_releases_after_error(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.init.lock"
    with pytest.raises(ValueError, match="bad schema"), initialization_lock(path):
        with pytest.raises(TimeoutError), initialization_lock(path, timeout=0):
            pytest.fail("Second initializer entered")
        raise ValueError("bad schema")
    with initialization_lock(path, timeout=0):
        assert path.is_file()
