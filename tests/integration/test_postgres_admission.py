"""Opt-in, disposable PostgreSQL 17 instance. Never uses a supplied database URL."""

import asyncio
import io
import json
import os
import secrets
import subprocess
from collections.abc import AsyncGenerator, Iterator
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from multiprocessing import get_context
from pathlib import Path
from threading import Barrier, Event
from time import sleep
from typing import Any
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL, Engine, create_engine, event, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from apps.api import evaluation_queue as jobs
from apps.api import gridworld_queue as queue
from apps.api import postgres_admission as pg
from apps.api.gridworld_queue import LIMIT
from apps.api.lab_metrics import render_metrics
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.application.checkpoint import EpisodeCheckpoint
from packages.application.gridworld_review import complete_usage
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.environments.gridworld.environment import TASK_NAME
from packages.infrastructure.postgres_episode_store import (
    Lease,
    LostLease,
    PostgresEpisodeStore,
    update_lease,
)
from packages.providers.deepseek import DeepSeekModelProvider, configured_deepseek_model
from packages.providers.gridworld_fake import _SUCCESS_ACTIONS


@pytest.fixture
def database() -> Iterator[Engine]:
    if os.getenv("AGENTLABYRINTH_TEST_ADMISSION") != "1":
        pytest.skip("Set AGENTLABYRINTH_TEST_ADMISSION=1 to run local Docker PostgreSQL")
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True
    ).strip()
    if os.getenv("DOCKER_HOST") or not endpoint.startswith(("npipe://", "unix://")):
        pytest.fail("Local Docker context required")
    password = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-d",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_PASSWORD",
            "postgres:17-alpine",
        ],
        env={**os.environ, "POSTGRES_PASSWORD": password},
        text=True,
    ).strip()
    try:
        port = (
            subprocess.check_output(["docker", "port", container, "5432/tcp"], text=True)
            .strip()
            .split(":")[-1]
        )
        for _ in range(40):
            if (
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        container,
                        "pg_isready",
                        "-q",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        "postgres",
                    ]
                ).returncode
                == 0
            ):
                break
            sleep(0.25)
        else:
            pytest.fail("Temporary PostgreSQL did not start")
        engine = create_engine(
            URL.create(
                "postgresql+psycopg",
                username="postgres",
                password=password,
                host="127.0.0.1",
                port=int(port),
                database="postgres",
            ),
            connect_args={"options": "-c lock_timeout=5000 -c statement_timeout=15000"},
        )
        try:
            yield engine
        finally:
            engine.dispose()
    finally:
        subprocess.run(["docker", "stop", "-t", "5", container], check=True)


def task() -> CreateEpisodeRequest:
    return CreateEpisodeRequest(
        suite="gridworld",
        task_id=TASK_NAME,
        provider="fake",
        model="fake-model",
        scenario="success",
    )


def test_concurrent_admission(database: Engine) -> None:
    barrier = Barrier(8, timeout=15)

    def submit(req: CreateEpisodeRequest) -> str | ValueError:
        barrier.wait()
        pg.initialize(database)
        barrier.wait()
        return pg.submit_batch(database, [req])[0]

    req = task()
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(submit, [req] * 8))
        assert isinstance(ids[0], str) and len(set(ids)) == 1
        conflict, invalid, same = pg.submit_batch(
            database,
            [
                req.model_copy(update={"max_steps": 16}),
                task().model_copy(update={"provider": "deepseek"}),
                req,
            ],
        )
        assert isinstance(conflict, ValueError) and "different configuration" in str(conflict)
        assert isinstance(invalid, ValueError) and "offline" in str(invalid)
        assert same == ids[0]
        assert all(
            isinstance(x, str)
            for x in pg.submit_batch(database, [task() for _ in range(LIMIT - 2)])
        )
        last = list(pool.map(submit, [task() for _ in range(8)]))
        assert sum(isinstance(x, str) for x in last) == 1
        assert sum(isinstance(x, ValueError) and "queue full" in str(x) for x in last) == 7
    database.dispose()
    assert pg.submit_batch(database, [req]) == [ids[0]]
    with database.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM tutorial_jobs").scalar_one() == LIMIT


def test_status_read_leaves_no_open_transaction_or_autocommit_for_next_writer(
    database: Engine,
) -> None:
    pg.initialize(database)
    [key] = pg.submit_batch(database, [task()])
    assert isinstance(key, str)
    states: list[str] = []

    @event.listens_for(database, "after_cursor_execute")
    def observe(conn: Any, cursor: Any, sql: str, *args: object) -> None:
        if sql.startswith("SELECT state FROM tutorial_jobs"):
            states.append(cursor.connection.info.transaction_status.name)

    assert pg.state_of(database, key) == "queued"
    assert pg.state_of(database, str(uuid4())) == "missing"
    assert states == ["IDLE", "IDLE"]
    with database.connect() as db:
        db.execute(
            text("UPDATE tutorial_jobs SET state='running' WHERE episode=:id"), {"id": UUID(key)}
        )
        db.rollback()
    assert pg.state_of(database, key) == "queued"


def test_uncommitted_admission_allows_existing_worker_to_renew(database: Engine) -> None:
    pg.initialize(database)
    [key] = pg.submit_batch(database, [task()])
    assert isinstance(key, str)
    claimed = pg.claim(database, UUID(key))
    assert claimed is not None
    with database.begin() as admission:
        [new] = pg.register(admission, [task()])
        assert isinstance(new, str)
        with database.begin() as worker:
            worker.exec_driver_sql("SET LOCAL lock_timeout = '500ms'")
            update_lease(worker, claimed[0], "running")
    assert pg.queued(database) == [new]


def test_rollback_and_backlog(database: Engine) -> None:
    pg.initialize(database)
    req = task()
    with database.begin() as db:
        db.exec_driver_sql("""ALTER TABLE tutorial_jobs ADD CONSTRAINT test_storage_error
                              CHECK (payload NOT LIKE '%%"max_steps":16%%')""")
    with pytest.raises(IntegrityError):
        pg.submit_batch(database, [req, task().model_copy(update={"max_steps": 16})])
    with database.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM tutorial_jobs").scalar_one() == 0
    episode = pg.submit_batch(database, [req])[0]
    assert isinstance(episode, str)
    with database.begin() as db:
        db.exec_driver_sql(
            "UPDATE tutorial_jobs SET created=clock_timestamp()-interval '31 seconds'"
        )
    old, new = pg.submit_batch(database, [req, task()])
    assert old == episode
    assert isinstance(new, ValueError) and "queue full" in str(new)


def test_dispatch_reconciles_and_only_one_worker_runs(database: Engine) -> None:
    queue.initialize(database)
    req = task()
    key = queue.submit_batch(database, [req])[0]
    assert isinstance(key, str)
    episode = UUID(key)
    broker = Mock()
    broker.xrange.side_effect = [[], [("1-0", {"episode": key})], []]
    for _ in range(3):
        queue.dispatch(database, broker)
    assert broker.xadd.call_count == 2
    broker.xadd.assert_called_with(queue.STREAM, {"episode": key})

    barrier = Barrier(4, timeout=10)

    def compete() -> Lease | None:
        barrier.wait()
        job = pg.claim(database, episode)
        return job[0] if job else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        (lease,) = [x for x in pool.map(lambda _: compete(), range(4)) if x is not None]
    service = Mock()
    assert not queue.process(database, broker, service, episode)
    assert queue.state_of(database, key) == "running"
    pg.interrupt(database, lease)
    assert queue.process(database, broker, service, episode)
    queue.dispatch(database, broker)
    assert broker.xadd.call_count == 2
    assert queue.submit_batch(database, [req]) == [key]
    assert queue.state_of(database, key) == "interrupted"
    service._execute_gridworld_episode.assert_not_called()


def expire(database: Engine, episode: UUID) -> Lease:
    with database.begin() as db:
        row = db.execute(
            text("""UPDATE tutorial_jobs
            SET expires_at=clock_timestamp()-interval '1 second'
            WHERE episode=:id AND state='running' RETURNING owner,generation"""),
            {"id": episode},
        ).one()
    return Lease(episode, row.owner, row.generation)


def offline_service(
    database: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> EpisodeService:
    pg.initialize(database)
    for flag in ("WORKER_LAB", "LAB_POSTGRES", "PG_DISPATCH"):
        monkeypatch.setenv("AGENTLABYRINTH_" + flag, "1")
    with (
        patch(
            "packages.infrastructure.postgres_episode_store.create_engine", return_value=database
        ),
        patch("packages.infrastructure.postgres_episode_store.Path"),
    ):
        store = PostgresEpisodeStore()
    service = EpisodeService(artifacts_dir=tmp_path, episode_store=store)
    return service


def test_slow_redis_preserves_sql_metrics() -> None:
    release = Event()
    client = Mock()
    engine = Mock()
    engine.connect.return_value = connection = MagicMock()
    connection.__enter__.return_value.exec_driver_sql.return_value.mappings.return_value = []

    def stalled(_: list[str]) -> list[str]:
        release.wait(timeout=5)
        return ["1", "0"]

    client.mget.side_effect = stalled

    async def verify() -> None:
        try:
            for _ in range(2):
                payload = await asyncio.wait_for(render_metrics(engine, client), timeout=1.5)
                assert "agentlabyrinth_redis_up 0" in payload
                assert 'agentlabyrinth_queued{queue="judge"} 0' in payload
                assert "agentlabyrinth_redeliveries_total" not in payload
            client.mget.assert_called_once()
        finally:
            release.set()

    asyncio.run(verify())
    assert "agentlabyrinth_redis_up 1" in asyncio.run(render_metrics(engine, client))


def test_lab_metrics_do_not_double_count_or_leak_sources(database: Engine) -> None:
    pg.initialize(database)
    jobs.initialize(database)
    broker = Mock()
    broker.mget.return_value = [None, "2"]
    empty = asyncio.run(render_metrics(database, broker))
    assert 'agentlabyrinth_queued{queue="gridworld"} 0' in empty
    assert 'agentlabyrinth_redeliveries_total{queue="judge"} 2' in empty
    batch = jobs.EvaluationRequest(schema_version="1.0", request_id=uuid4(), kind="batch")
    jobs.submit(database, batch)
    keys = pg.queued(database)
    with database.begin() as db:
        db.exec_driver_sql(
            "UPDATE tutorial_jobs SET created=clock_timestamp()-interval '5 seconds'"
        )
    claim = pg.claim(database, UUID(keys[0]))
    assert claim
    active = asyncio.run(render_metrics(database, broker))
    assert 'agentlabyrinth_queued{queue="gridworld"} 3' in active
    assert 'agentlabyrinth_running{queue="gridworld"} 1' in active
    assert 'agentlabyrinth_queued{queue="judge"} 0' in active
    assert 'agentlabyrinth_finished_total{queue="gridworld"} 0' in active
    pg.interrupt(database, claim[0])
    done = asyncio.run(render_metrics(database, broker))
    data = dict(line.split() for line in done.splitlines() if not line.startswith("#"))
    assert len(data) == 15
    assert float(data['agentlabyrinth_oldest_wait_seconds{queue="gridworld"}']) >= 5
    assert float(data['agentlabyrinth_elapsed_seconds_total{queue="gridworld"}']) >= 5
    assert data['agentlabyrinth_failed_total{queue="gridworld"}'] == "1"
    assert data['agentlabyrinth_finished_total{queue="gridworld"}'] == "1"
    assert all(
        value not in done for value in [*keys, str(batch.request_id), TASK_NAME, "fake-model"]
    )


def test_async_evaluations(
    database: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    monkeypatch.delenv("AGENTLABYRINTH_MODEL_GATE", raising=False)
    jobs.initialize(database)
    batch = jobs.EvaluationRequest(schema_version="1.0", request_id=uuid4(), kind="batch")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: jobs.submit(database, batch), range(4)))
    view = jobs.read(database, service, batch.request_id)
    assert view and view.state == "queued" and len(pg.queued(database)) == 4
    assert len({item.episode_id for item in view.items}) == 4
    broker = Mock()
    first, *rest = view.items
    claimed = pg.claim(database, first.episode_id)
    assert claimed
    pg.interrupt(database, claimed[0])
    for item in rest:
        assert queue.process(database, broker, service, item.episode_id)
    failed = jobs.read(database, service, batch.request_id)
    assert failed and failed.state == "failed" and failed.token_usage is None
    assert [item.success for item in failed.items] == [None, True, True, True]
    assert all(item.token_usage for item in failed.items[1:])
    with patch.object(
        service,
        "get_episode",
        side_effect=[
            ValueError("unreadable"),
            *(service.get_episode(row.episode_id) for row in rest[1:]),
        ],
    ):
        damaged = jobs.read(database, service, batch.request_id)
    assert damaged and damaged.items[1].state == "unavailable"
    assert damaged.items[2:] == failed.items[2:] and damaged.token_usage is None
    source = rest[0].episode_id
    judge = jobs.EvaluationRequest(
        schema_version="1.0", request_id=uuid4(), kind="judge", episode_id=source
    )
    with pytest.raises(ValueError, match="completed"):
        jobs.submit(database, judge.model_copy(update={"episode_id": first.episode_id}))
    with pytest.raises(ValueError, match="different"):
        jobs.submit(database, judge.model_copy(update={"request_id": batch.request_id}))
    jobs.submit(database, judge)
    broker.xrange.side_effect = [[], [("1-0", {"job": str(judge.request_id)})], []]
    for _ in range(3):
        jobs.dispatch(database, broker)
    assert broker.xadd.call_count == 2
    broker.xadd.assert_called_with(jobs.STREAM, {"job": str(judge.request_id)})
    with patch.object(service, "_fake_judge_provider", wraps=service._fake_judge_provider) as make:
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(
                pool.map(
                    lambda _: jobs.run_judge(database, broker, service, judge.request_id), range(3)
                )
            )
        assert make.call_count == 1
    result = jobs.read(database, service, judge.request_id)
    assert result and result.review and result.review.episode_id == source
    assert result.state == "completed" and result.token_usage and result.token_usage.simulated
    jobs.submit(database, judge)
    assert jobs.read(database, service, judge.request_id) == result
    assert jobs.read(database, service, batch.request_id) == failed
    # A dead Judge with an ambiguous outcome is terminal, even on redelivery.
    lost = judge.model_copy(update={"request_id": uuid4()})
    jobs.submit(database, lost)
    with database.begin() as db:
        db.execute(
            text("""UPDATE evaluation_jobs SET state='running',
                   expires_at=clock_timestamp()-interval '1 second' WHERE request=:id"""),
            {"id": lost.request_id},
        )
    jobs.dispatch(database, broker)
    jobs.run_judge(database, broker, service, lost.request_id)
    stopped = jobs.read(database, service, lost.request_id)
    assert stopped and stopped.state == "interrupted" and stopped.token_usage is None
    # If fewer than four slots remain, neither parent nor any child can be committed.
    pg.submit_batch(database, [task() for _ in range(LIMIT - 2)])
    overflow = batch.model_copy(update={"request_id": uuid4()})
    with pytest.raises(ValueError, match="full"):
        jobs.submit(database, overflow)
    assert jobs.read(database, service, overflow.request_id) is None
    assert len(pg.queued(database)) == LIMIT - 2


def test_recover_from_persisted_prefix(
    database: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    store = service._episode_store
    assert isinstance(store, PostgresEpisodeStore)
    broker = Mock()
    broker.pipeline.side_effect = ConnectionError()
    req = task()
    key = pg.submit_batch(database, [req])[0]
    assert isinstance(key, str)
    uid = UUID(key)
    original = store.save_checkpoint
    inserts = 0

    @event.listens_for(database, "after_cursor_execute")
    def count_inserts(conn: Any, cursor: Any, sql: str, *args: object) -> None:
        nonlocal inserts
        if sql.startswith("INSERT INTO episode_records "):
            inserts += 1

    class Crash(BaseException):
        pass

    def crash_at_checkpoint(checkpoint: EpisodeCheckpoint) -> None:
        original(checkpoint)
        if checkpoint.session.budget.model_call_count == 2:
            raise Crash()

    with (
        patch.object(store, "save_checkpoint", side_effect=crash_at_checkpoint),
        pytest.raises(Crash),
    ):
        queue.process(database, broker, service, uid)
    assert inserts == 1  # Later checkpoints skip the duplicate payload insert.
    saved = store.load_checkpoint(uid)
    assert saved.session.budget.model_call_count == 2
    assert not queue.process(database, broker, service, uid)
    old = expire(database, uid)
    assert pg.queued(database) == [key]
    with pytest.raises(LostLease):
        store.save_checkpoint(saved)
    with store.writer(old, Mock()), pytest.raises(LostLease):
        store.save_checkpoint(saved)
    current = pg.claim(database, uid)
    assert current and current[0].generation == old.generation + 1
    replacement = current[0]
    for stale in (
        old,
        Lease(uid, replacement.owner, old.generation),
        Lease(uid, old.owner, replacement.generation),
    ):
        with store.writer(stale, Mock()), pytest.raises(LostLease):
            store.save_checkpoint(saved)
    assert store.load_checkpoint(uid) == saved
    expire(database, uid)
    with patch.object(service, "_execute_gridworld_episode", side_effect=AssertionError) as restart:
        assert queue.process(database, broker, service, uid)
        restart.assert_not_called()
    assert inserts == 1  # A replacement worker must reuse the existing record too.
    result = store.load_completed(uid)
    assert result and result.evaluation.success and result.episode.model_call_count == 8
    assert result.episode.tool_call_count == 8
    assert tuple(result.events[: len(saved.events)]) == tuple(saved.events)
    assert len(set(e.event_id for e in result.events)) == len(result.events)
    assert pg.state_of(database, key) == "completed"
    with store.writer(old, Mock()), pytest.raises(LostLease):
        store.save_completed(result, fake_scenario="success")
    with pytest.raises(LostLease):
        pg.interrupt(database, old)
    assert store.load_completed(uid) == result
    assert queue.process(database, broker, service, uid)

    # After claim but before the first checkpoint there is no safe restart point.
    missing = UUID(str(pg.submit_batch(database, [task()])[0]))
    assert pg.claim(database, missing)
    expire(database, missing)
    assert queue.process(database, broker, service, missing)
    assert pg.state_of(database, str(missing)) == "interrupted"
    assert store.load_completed(missing) is None
    with pytest.raises(FileNotFoundError):
        store.load_checkpoint(missing)

    # A response lost just after commit cannot downgrade a completed job.
    last = UUID(str(pg.submit_batch(database, [task()])[0]))
    save_final = store.save_completed

    def lose_reply(artifact: EpisodeArtifact, *, fake_scenario: str | None = None) -> None:
        save_final(artifact, fake_scenario=fake_scenario)
        raise SQLAlchemyError("commit response lost")

    with patch.object(store, "save_completed", side_effect=lose_reply):
        assert not queue.process(database, broker, service, last)
    assert pg.state_of(database, str(last)) == "completed"
    assert queue.process(database, broker, service, last)
    assert store.load_completed(last) is not None


@pytest.fixture
def trial_broker(database: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    # The parent imports queue before offline_service sets PG_DISPATCH. Match spawned workers.
    monkeypatch.setattr(queue, "STREAM", "tutorial:pg:v1")
    # The database fixture already checks that Docker is local.
    redis = import_module("redis")
    secret = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-d",
            "-p",
            "127.0.0.1::6379",
            "-e",
            "REDIS_PASSWORD",
            "redis:7.4-alpine",
            "sh",
            "-c",
            'exec redis-server --save "" --requirepass "$REDIS_PASSWORD"',
        ],
        env={**os.environ, "REDIS_PASSWORD": secret},
        text=True,
    ).strip()
    try:
        addr = subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True)
        client = redis.Redis(
            host="127.0.0.1",
            port=int(addr.split(":")[-1]),
            password=secret,
            decode_responses=True,
            socket_timeout=3,
            socket_connect_timeout=2,
        )
        for _ in range(40):
            try:
                if client.ping():
                    break
            except redis.ConnectionError:
                sleep(0.25)
        client.xgroup_create(queue.STREAM, queue.GROUP, id="0", mkstream=True)
        yield client
    finally:
        subprocess.run(["docker", "stop", "-t", "3", container], check=True)


def test_priority_write_outage_keeps_registration_and_gate(
    database: Engine, trial_broker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTLABYRINTH_MODEL_GATE", "1")
    req = task()
    seen: list[TraceEvent] = []
    client = trial_broker

    async def run() -> None:
        async with queue.dispatcher(service) as dispatch, asyncio.TaskGroup() as group:
            pending = group.create_task(queue.relay(dispatch, service, req, seen.append))
            [(_, [(msg, fields)])] = await asyncio.to_thread(
                client.xreadgroup, queue.GROUP, "worker", {queue.STREAM: ">"}, count=1, block=3000
            )
            uid = UUID(fields["episode"])
            assert pg.episode_for_request(database, req.request_id) == uid
            with patch.object(client, "eval", wraps=client.eval) as gate:
                assert await asyncio.to_thread(queue.process, database, client, service, uid)
                assert gate.call_count >= 8
            assert client.xack(queue.STREAM, queue.GROUP, msg) == 1
            result = await asyncio.wait_for(pending, timeout=5)
            assert result.evaluation.success and result.episode.model_call_count == 8
            assert list(result.events) == seen

    with (
        patch.object(queue, "broker", return_value=client),
        patch.object(client, "set", side_effect=import_module("redis").ConnectionError) as hint,
    ):
        asyncio.run(run())
        hint.assert_called_once()


@pytest.mark.parametrize("published", [False, True], ids=["before-publish", "lost-reply"])
def test_dispatch_restart_after_registration(
    database: Engine,
    trial_broker: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
) -> None:
    """An empty stream alone is not evidence that a stopped API has drained."""
    pg.initialize(database)
    req = task()
    [key] = queue.submit_batch(database, [req])
    assert isinstance(key, str)
    uid = UUID(key)
    publish = trial_broker.xadd

    def disconnect(stream: str, fields: dict[str, str]) -> None:
        if published:
            publish(stream, fields)
        raise ConnectionError("Lost broker connection")

    with patch.object(trial_broker, "xadd", side_effect=disconnect), pytest.raises(ConnectionError):
        queue.dispatch(database, trial_broker)
    assert trial_broker.xlen(queue.STREAM) == int(published)
    assert trial_broker.xpending(queue.STREAM, queue.GROUP)["pending"] == 0
    assert pg.queued(database) == [key]

    # Reopen the stores and reconcile without a new client submission.
    database.dispose()
    trial_broker.connection_pool.disconnect()
    service = offline_service(database, tmp_path, monkeypatch)
    assert pg.episode_for_request(database, req.request_id) == uid
    queue.dispatch(database, trial_broker)
    queue.dispatch(database, trial_broker)
    [(stream, [(msg, fields)])] = trial_broker.xreadgroup(
        queue.GROUP, "replacement", {queue.STREAM: ">"}, count=2
    )
    assert stream == queue.STREAM and fields == {"episode": key}
    assert queue.process(database, trial_broker, service, uid)
    assert trial_broker.xack(stream, queue.GROUP, msg) == 1
    assert trial_broker.xdel(stream, msg) == 1
    queue.dispatch(database, trial_broker)
    assert not pg.queued(database) and trial_broker.xlen(stream) == 0
    assert trial_broker.xpending(stream, queue.GROUP)["pending"] == 0
    result = service.get_episode(uid)
    assert result and result.evaluation.success and result.episode.model_call_count == 8
    with database.connect() as db:
        assert db.exec_driver_sql("SELECT generation,state FROM tutorial_jobs").one() == (
            1,
            "completed",
        )


def register_trial(database: Engine, req: CreateEpisodeRequest) -> UUID:
    assert isinstance(pg.submit_batch(database, [req])[0], ValueError)
    with database.begin() as db:
        ids = pg.register(db, [req, req], trial_id=req.request_id)
    assert isinstance(ids[0], str) and ids[0] == ids[1]
    return UUID(ids[0])


def run_trial(
    database: Engine,
    client: Any,
    service: EpisodeService,
    req: CreateEpisodeRequest,
    *,
    slow: bool = False,
) -> EpisodeArtifact:
    uid = register_trial(database, req)
    queue.dispatch(database, client)
    queue.dispatch(database, client)
    assert client.xlen(queue.STREAM) == 1
    [(stream, [(msg, payload)])] = client.xreadgroup(
        queue.GROUP, "one", {queue.STREAM: ">"}, count=1
    )
    assert stream == queue.STREAM and payload == {"episode": str(uid)}

    def run() -> bool:
        return queue.process(database, client, service, uid, trial_id=req.request_id)

    async def reconnect() -> EpisodeArtifact:
        first = queue.follow(database, client, service, str(uid))
        assert isinstance(first, AsyncGenerator)
        event = await anext(first)
        await first.aclose()
        assert isinstance(event, TraceEvent)
        assert pg.episode_for_request(database, req.request_id) == uid
        seen = [event]
        async for item in queue.follow(database, client, service, str(uid), after=1):
            if isinstance(item, EpisodeArtifact):
                assert list(item.events) == seen
                return item
            seen.append(item)
        raise AssertionError("Missing saved result")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        if slow:
            for _ in range(100):
                if client.zcard(f"gate:{req.provider}:{req.model}:active"):
                    break
                sleep(0.05)
            else:
                pytest.fail("No model slot")
            assert register_trial(database, req) == uid
            sleep(15.3)
            assert not run()
        result = asyncio.run(reconnect())
        assert future.result()
    assert client.xack(queue.STREAM, queue.GROUP, msg) == 1
    assert run() and service.get_episode(uid) == result
    with database.connect() as db:
        assert db.exec_driver_sql("SELECT generation,state FROM tutorial_jobs").one() == (
            1,
            "completed",
        )
    return result


def test_slow_trial_and_lost_owner(
    database: Engine, trial_broker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    req = queue.trial_request(uuid4())
    monkeypatch.setenv("JDCLOUD_API_KEY", "offline")
    monkeypatch.setenv("JDCLOUD_MODEL", req.model.split("/")[1])
    actions = iter(_SUCCESS_ACTIONS)

    def answer(*args: object) -> dict[str, Any]:
        name, arguments = next(actions)
        if name == "move_up":
            sleep(17)
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "id": uuid4().hex,
                                "function": {"name": name, "arguments": json.dumps(arguments)},
                            }
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }

    with patch.object(DeepSeekModelProvider, "_send_http_request", side_effect=answer) as send:
        result = run_trial(database, trial_broker, service, req, slow=True)
        assert result.evaluation.success and complete_usage(result)
        assert send.call_count == result.episode.model_call_count == 8
        assert result.episode.token_usage.prompt_tokens == 96
        other = queue.trial_request(uuid4())
        uid = register_trial(database, other)
        assert pg.claim(database, uid)
        expire(database, uid)
        assert queue.process(database, trial_broker, service, uid, trial_id=other.request_id)
        assert pg.state_of(database, str(uid)) == "interrupted" and send.call_count == 8


def _exit_during_request(
    url: URL, port: int, password: str, tmp_path: Path, request_id: UUID
) -> None:
    """Lose a real-mode worker at the provider boundary without contacting any model."""
    database = create_engine(url)
    broker = import_module("redis").Redis(
        host="127.0.0.1", port=port, password=password, decode_responses=True
    )
    with pytest.MonkeyPatch.context() as env:
        service = offline_service(database, tmp_path, env)
        [(_, [(_, fields)])] = broker.xreadgroup(queue.GROUP, "first", {queue.STREAM: ">"})
        with patch.object(
            DeepSeekModelProvider, "_send_http_request", side_effect=lambda *_: os._exit(42)
        ):
            queue.process(database, broker, service, UUID(fields["episode"]), trial_id=request_id)


def test_worker_exit_during_trial_never_reissues_request(
    database: Engine, trial_broker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    req = queue.trial_request(uuid4())
    monkeypatch.setenv("JDCLOUD_API_KEY", "offline")
    monkeypatch.setenv("JDCLOUD_MODEL", req.model.split("/")[1])
    uid = register_trial(database, req)
    queue.dispatch(database, trial_broker)
    redis = trial_broker.connection_pool.connection_kwargs
    worker = get_context("spawn").Process(
        target=_exit_during_request,
        args=(database.url, redis["port"], redis["password"], tmp_path, req.request_id),
    )
    worker.start()
    try:
        worker.join(30)
        assert worker.exitcode == 42
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()

    assert pg.state_of(database, str(uid)) == "running"
    assert trial_broker.xpending(queue.STREAM, queue.GROUP)["pending"] == 1
    with patch.object(DeepSeekModelProvider, "_send_http_request") as send:
        assert not queue.process(database, trial_broker, service, uid, trial_id=req.request_id)
        expire(database, uid)
        [(msg, fields)] = trial_broker.xautoclaim(queue.STREAM, queue.GROUP, "next", 0)[1]
        assert fields == {"episode": str(uid)}
        assert queue.process(database, trial_broker, service, uid, trial_id=req.request_id)
        assert trial_broker.xack(queue.STREAM, queue.GROUP, msg) == 1
        assert register_trial(database, req) == uid
        assert pg.state_of(database, str(uid)) == "interrupted"
        assert service.get_episode(uid) is None and not pg.queued(database)
        send.assert_not_called()


def test_trial_stops_on_unknown_usage(
    database: Engine, trial_broker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = offline_service(database, tmp_path, monkeypatch)
    req = queue.trial_request(uuid4())
    monkeypatch.setenv("JDCLOUD_API_KEY", "offline")
    monkeypatch.setenv("JDCLOUD_MODEL", req.model.split("/")[1])
    for response, code in [
        ({"choices": [{"message": {"content": "stop"}}]}, "MISSING_TOKEN_USAGE"),
        (
            HTTPError("https://example.test", 402, "private", MagicMock(), io.BytesIO(b"{}")),
            "INSUFFICIENT_BALANCE",
        ),
    ]:
        uid = register_trial(database, req)
        with patch("urllib.request.urlopen") as send:
            if isinstance(response, HTTPError):
                send.side_effect = response
            else:
                send.return_value.__enter__.return_value.read.return_value = json.dumps(
                    response
                ).encode()
            for _ in range(2):
                assert queue.process(database, trial_broker, service, uid, trial_id=req.request_id)
            result = service.get_episode(uid)
            assert result and not complete_usage(result)
            assert result.episode.detail == "provider_error: " + code
            assert send.call_count == 1 and not result.episode.tool_call_count
        req = queue.trial_request(uuid4())


@pytest.mark.skipif(not os.getenv("AGENTLABYRINTH_LIVE_TRIAL_ID"), reason="No single-run approval")
def test_live_deepseek_trial(
    database: Engine, trial_broker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit paid check only. Consume the one-shot ID before dispatch, even on failure."""
    req = queue.trial_request(UUID(os.environ["AGENTLABYRINTH_LIVE_TRIAL_ID"]))
    assert configured_deepseek_model() == req.model
    service = offline_service(database, tmp_path, monkeypatch)
    out = Path(os.environ["LOCALAPPDATA"]) / "AgentLabyrinth" / "trials" / str(req.request_id)
    out.mkdir(parents=True, exist_ok=False)
    try:
        result = run_trial(database, trial_broker, service, req)
    finally:
        # Preserve a finished run even when the reconnect comparison fails.
        uid = pg.episode_for_request(database, req.request_id)
        saved = service.get_episode(uid) if uid else None
        if saved:
            (out / "episode.json").write_text(saved.model_dump_json(), encoding="utf8")
    episode = result.episode
    print(
        "TRIAL",
        req.request_id,
        episode.episode_id,
        episode.termination_reason,
        episode.detail,
        episode.model_call_count,
        episode.tool_call_count,
        episode.duration_ms,
        len(result.events),
        complete_usage(result),
        episode.token_usage,
    )
    assert 1 <= episode.model_call_count <= 16
    assert complete_usage(result) and not episode.token_usage.simulated
