"""Isolated Redis Streams lab with isolated SQLite or PostgreSQL dispatch."""

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from time import perf_counter_ns as monotonic_ns
from time import sleep, time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from apps.api import evaluation_queue as evaluations
from apps.api import postgres_admission as pg
from apps.api.episode_lock import claim_episode, initialization_lock
from apps.api.gridworld_worker import eligible, lab_service
from apps.api.model_gate import ScheduledProvider
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import DEFAULT_ARTIFACTS_DIR, EpisodeService
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.domain.ports import ModelProvider
from packages.environments.gridworld.environment import TASK_NAME
from packages.infrastructure.postgres_episode_store import (
    Lease,
    LostLease,
    PostgresEpisodeStore,
    update_lease,
)
from packages.runtime.session import CheckpointFailure

ROOT = DEFAULT_ARTIFACTS_DIR / "worker-lab"
STREAM = "tutorial:pg:v1" if os.getenv("AGENTLABYRINTH_PG_DISPATCH") == "1" else "tutorial:v1"
GROUP = "players"
LIMIT = 32
LOG = logging.getLogger(__name__)


def watch_writes(service: EpisodeService) -> dict[str, int]:
    """One episode at a time per lab process. Times include SQLite's durable commit."""
    from sqlalchemy import Connection, event

    from packages.infrastructure.sqlite_episode_store import RelationalEpisodeStore

    store = service._episode_store
    assert isinstance(store, RelationalEpisodeStore)
    stats: dict[str, int] = {}

    @event.listens_for(store.engine, "before_cursor_execute")
    def before(conn: Connection, cursor: object, sql: str, *args: object) -> None:
        if sql == "BEGIN IMMEDIATE" or sql.endswith(" FOR UPDATE"):
            conn.info["lock_start"] = monotonic_ns()

    @event.listens_for(store.engine, "after_cursor_execute")
    def after(conn: Connection, cursor: object, sql: str, *args: object) -> None:
        if sql == "BEGIN IMMEDIATE" or sql.endswith(" FOR UPDATE"):
            stats["lock_ns"] = (
                stats.get("lock_ns", 0) + monotonic_ns() - conn.info.pop("lock_start")
            )

    @event.listens_for(store.engine, "commit")
    def commit(conn: Connection) -> None:
        conn.info["commit_start"] = monotonic_ns()

    @event.listens_for(store.engine, "checkin")
    def checkin(dbapi: object, record: Any) -> None:
        start = record.info.pop("commit_start", None)
        if start is not None:
            stats["commits"] = stats.get("commits", 0) + 1
            stats["commit_return_ns"] = stats.get("commit_return_ns", 0) + monotonic_ns() - start

    return stats


def timing(episode: str, **fields: int) -> None:
    # Only the lab runs this module. Diagnostic output must never change task state.
    with suppress(OSError):
        print("LAB_TIMING", json.dumps({"episode": episode, **fields}), flush=True)


def broker() -> Any:
    # The worker extra is absent in the normal API and in offline unit tests.
    redis = import_module("redis")
    return redis.Redis(
        host="queue",
        decode_responses=True,
        socket_timeout=3,
        socket_connect_timeout=2,
        max_connections=48,
    )


@contextmanager
def connect(root: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(root / "dispatch.sqlite3", timeout=5)
    try:
        with db:
            yield db
    finally:
        db.close()


def registry(service: EpisodeService) -> Path | Engine:
    if os.getenv("AGENTLABYRINTH_PG_DISPATCH") != "1":
        return ROOT

    store = service._episode_store
    if not isinstance(store, PostgresEpisodeStore):
        raise RuntimeError("PostgreSQL dispatch requires the isolated PostgreSQL store")
    return store.engine


def initialize(root: Path | Engine) -> None:
    if isinstance(root, Engine):
        pg.initialize(root)
        if evaluations.enabled():
            evaluations.initialize(root)
        return
    with initialization_lock(root / "dispatch.init.lock"), connect(root) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            request TEXT PRIMARY KEY, episode TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL,
            payload TEXT NOT NULL, state TEXT NOT NULL, message TEXT, created REAL NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS dispatch_state ON jobs(state,created)")


def trial_request(request_id: UUID) -> CreateEpisodeRequest:
    # Only the isolated harness passes this ID. No HTTP field or global enable flag.
    return CreateEpisodeRequest(
        request_id=request_id,
        suite="gridworld",
        task_id=TASK_NAME,
        provider="deepseek",
        model="jdcloud/deepseek-v4.1-flash-1214-a",
    )


def admission_identity(
    req: CreateEpisodeRequest, *, trial_id: UUID | None = None
) -> tuple[str, str]:
    allowed = req == trial_request(trial_id) if trial_id is not None else eligible(req)
    if not allowed:
        raise ValueError("Only the offline tutorial is allowed")
    payload = req.model_dump_json()
    return payload, sha256(payload.encode()).hexdigest()


def submit(db: sqlite3.Connection, req: CreateEpisodeRequest) -> str:
    payload, fingerprint = admission_identity(req)
    old = db.execute(
        "SELECT fingerprint,episode FROM jobs WHERE request=?", (str(req.request_id),)
    ).fetchone()
    if old:
        if old[0] != fingerprint:
            raise ValueError("Request ID already belongs to a different configuration")
        return str(old[1])
    count, oldest = db.execute(
        "SELECT count(*),min(created) FROM jobs WHERE state='queued'"
    ).fetchone()
    if count >= LIMIT or (oldest and time() - oldest > 30):
        raise ValueError("Tutorial queue full")
    episode = str(uuid4())
    db.execute(
        "INSERT INTO jobs VALUES(?,?,?,?,'queued',NULL,?)",
        (str(req.request_id), episode, fingerprint, payload, time()),
    )
    return episode


def submit_batch(
    root: Path | Engine, requests: list[CreateEpisodeRequest]
) -> list[str | ValueError]:
    if isinstance(root, Engine):
        return pg.submit_batch(root, requests)
    # Validation failures are per request. Storage failures roll back the entire batch.
    results: list[str | ValueError] = []
    with connect(root) as db:
        db.execute("BEGIN IMMEDIATE")
        for req in requests:
            try:
                results.append(submit(db, req))
            except ValueError as exc:
                results.append(exc)
    return results


Admissions = asyncio.Queue[tuple[CreateEpisodeRequest, asyncio.Future[str]]]


async def admit(root: Path | Engine, pending: Admissions) -> None:
    while True:
        batch = [await pending.get()]
        # Only group requests already waiting. No timer on the single-request path.
        while len(batch) < LIMIT and not pending.empty():
            batch.append(pending.get_nowait())
        try:
            results = await asyncio.to_thread(submit_batch, root, [r for r, _ in batch])
        except Exception as exc:
            for _, future in batch:
                if not future.done():
                    future.set_exception(exc)
            continue
        finally:
            for _ in batch:
                pending.task_done()
        for (_, future), result in zip(batch, results, strict=True):
            if not future.done():
                if isinstance(result, ValueError):
                    future.set_exception(result)
                else:
                    future.set_result(result)


def dispatch(root: Path | Engine, client: Any) -> None:
    if isinstance(root, Engine):
        queued = pg.queued(root)
        if queued:
            # The bounded tutorial stream removes acknowledged entries. Claim is atomic
            # even when two pumps publish the same ID or a publish reply is lost.
            present = {fields.get("episode") for _, fields in client.xrange(STREAM)}
            for episode in queued:
                if episode not in present:
                    client.xadd(STREAM, {"episode": episode})
        if evaluations.enabled():
            evaluations.dispatch(root, client)
        return
    # The job row is also the outbox. Reconcile broker loss; a duplicate is safe.
    with connect(root) as db:
        jobs = db.execute("""SELECT episode,message FROM jobs
            WHERE state IN ('queued','running') ORDER BY created""").fetchall()
    sent: list[tuple[str, str]] = []
    for episode, message in jobs:
        if message:
            present = client.xrange(STREAM, min=message, max=message)
            if present and present[0][1].get("episode") == episode:
                continue
        sent.append((client.xadd(STREAM, {"episode": episode}), episode))
    if sent:
        with connect(root) as db:
            db.executemany("UPDATE jobs SET message=? WHERE episode=?", sent)


@asynccontextmanager
async def dispatcher(service: EpisodeService) -> AsyncIterator[Any]:
    root = registry(service)
    await asyncio.to_thread(initialize, root)
    client = broker()
    wake = asyncio.Event()

    async def pump() -> None:
        while True:
            wake.clear()
            try:
                await asyncio.to_thread(dispatch, root, client)
            except Exception as exc:
                LOG.warning("Dispatch unavailable: %s", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=1)

    # Keep WAL open between short operations. Otherwise the last close checkpoints each time.
    with connect(root) if isinstance(root, Path) else nullcontext() as anchor:
        if anchor is not None:
            anchor.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
        pending = Admissions(LIMIT)
        tasks = (asyncio.create_task(pump()), asyncio.create_task(admit(root, pending)))
        try:
            yield client, wake, pending
        finally:
            # Resolve submissions before stopping the writer. Durable rows can be redispatched.
            await pending.join()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            client.close()


def state_of(root: Path | Engine, episode: str) -> str:
    if isinstance(root, Engine):
        return pg.state_of(root, episode)
    with connect(root) as db:
        return str(db.execute("SELECT state FROM jobs WHERE episode=?", (episode,)).fetchone()[0])


async def relay(
    queue: Any,
    service: EpisodeService,
    req: CreateEpisodeRequest,
    publish: Callable[[TraceEvent], None],
    *,
    background: bool = False,
) -> EpisodeArtifact:
    start_ns = monotonic_ns()
    root = registry(service)
    client, wake, pending = queue
    if isinstance(root, Engine) and os.getenv("AGENTLABYRINTH_MODEL_GATE") == "1":
        # Priority is a scheduling hint, never part of the model input or score.
        try:
            await asyncio.to_thread(
                client.set, f"priority:{req.request_id}", int(background), nx=True, ex=600
            )
        except import_module("redis").RedisError as exc:
            # Admit durably even without the hint. Workers still enforce the shared gate.
            LOG.warning("Priority hint unavailable: %s", type(exc).__name__)
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    try:
        pending.put_nowait((req, future))
    except asyncio.QueueFull as exc:
        raise ValueError("Tutorial queue full") from exc
    episode = await future
    admitted_ns = monotonic_ns()
    wake.set()
    async for item in follow(
        root, client, service, episode, max_ms=req.max_execution_time_ms or 300_000
    ):
        if isinstance(item, EpisodeArtifact):
            timing(episode, start=start_ns, admitted=admitted_ns, returned=monotonic_ns())
            return item
        publish(item)
    raise RuntimeError("Missing worker result")


async def follow(
    root: Path | Engine,
    client: Any,
    service: EpisodeService,
    episode: str,
    *,
    after: int = 0,
    max_ms: int = 300_000,
) -> AsyncIterator[TraceEvent | EpisodeArtifact]:
    """Verify the whole prefix, yielding only events after the reader's cursor."""
    stream = f"events:{episode}"
    seen: list[TraceEvent] = []
    cursor = "0-0"
    state = await asyncio.to_thread(state_of, root, episode)
    # Only verified progress renews the idle deadline. Keep the tutorial's global cap.
    loop = asyncio.get_running_loop()
    idle = 65
    deadline = loop.time() + idle + max_ms / 1000
    async with asyncio.timeout(idle) as waiting:
        while True:
            if state == "completed":
                result = await asyncio.to_thread(service.get_episode, UUID(episode))
                if not result or list(result.events[: len(seen)]) != seen:
                    raise RuntimeError("Mismatched worker result")
                if after > len(result.events) or str(result.episode.episode_id) != episode:
                    raise RuntimeError("Invalid replay cursor or episode")
                for event in result.events[max(after, len(seen)) :]:
                    yield event
                break
            if state == "interrupted":
                raise RuntimeError("Interrupted tutorial")
            try:
                batches = await asyncio.to_thread(client.xread, {stream: cursor}, block=500)
            except import_module("redis").RedisError:
                # A lost progress stream cannot justify submitting another task.
                await asyncio.sleep(0.5)
                batches = []
            if not batches:
                state = await asyncio.to_thread(state_of, root, episode)
            for _, batch in batches:
                for msg_id, data in batch:
                    cursor = msg_id
                    if "state" in data:
                        state = await asyncio.to_thread(state_of, root, episode)
                    if "event" in data:
                        event = TraceEvent.model_validate_json(data["event"])
                        if str(event.episode_id) != episode or int(data["seq"]) != len(seen):
                            raise RuntimeError("Progress stream mismatch")
                        seen.append(event)
                        waiting.reschedule(min(deadline, loop.time() + idle))
                        if len(seen) > after:
                            yield event
    yield result


def process(
    root: Path | Engine,
    client: Any,
    service: EpisodeService,
    episode: UUID,
    stats: dict[str, int] | None = None,
    *,
    trial_id: UUID | None = None,
) -> bool:
    """Return whether to acknowledge. A live PostgreSQL owner keeps its pending entry."""
    received = monotonic_ns()
    key = str(episode)
    lease: Lease | None = None
    if isinstance(root, Engine):
        job = pg.claim(root, episode)
        if job is None:
            return pg.state_of(root, key) != "running"
        lease, payload, fingerprint, request = job
        state = "queued" if lease.generation == 1 else "running"
    else:
        with connect(root) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,payload,fingerprint,request FROM jobs WHERE episode=?", (key,)
            ).fetchone()
            if not row or row[0] not in ("queued", "running"):
                return True
            state, payload, fingerprint, request = row
            db.execute("UPDATE jobs SET state='running' WHERE episode=?", (key,))
    claimed = monotonic_ns()
    stream = f"events:{key}"
    seq = 0
    streaming = True
    pending: list[dict[str, str]] = []

    progress_ns = 0

    def flush() -> None:
        nonlocal streaming, progress_ns
        if not streaming:
            return
        before = monotonic_ns()
        try:
            with client.pipeline() as pipe:
                for entry in pending:
                    pipe.xadd(stream, entry)
                pipe.expire(stream, 120).execute()
                pending.clear()
        except Exception:
            # The persisted artifact can supply any missing suffix. Never redo a move.
            streaming = False
        finally:
            progress_ns += monotonic_ns() - before

    def emit(event: TraceEvent) -> None:
        nonlocal seq
        pending.append({"seq": str(seq), "event": event.model_dump_json()})
        seq += 1
        # Keep first paint immediate, then batch events belonging to one action.
        if event.event_type in ("EPISODE_STARTED", "ENVIRONMENT_UPDATED", "EPISODE_FINISHED"):
            flush()

    def publish_saved(events: tuple[TraceEvent, ...]) -> None:
        # On takeover the relay already has an arbitrary prefix. It fills the suffix
        # from the committed artifact instead of publishing duplicate sequence numbers.
        if state == "queued":
            for event in events[seq:]:
                emit(event)

    terminal = "interrupted"
    try:
        req = CreateEpisodeRequest.model_validate_json(payload)
        admission_identity(req, trial_id=trial_id)
        if trial_id is not None and (not lease or lease.generation != 1):
            # External calls have no upstream idempotency guarantee. Never replay a claim.
            raise RuntimeError("Uncertain real request, manual reconciliation required")
        if str(req.request_id) != request or sha256(payload.encode()).hexdigest() != fingerprint:
            raise RuntimeError("Invalid dispatch data")
        if lease:
            store = service._episode_store
            if not isinstance(store, PostgresEpisodeStore) or store.engine is not root:
                raise RuntimeError("Unmatched dispatch store")
            schedule = None
            if trial_id is not None or os.getenv("AGENTLABYRINTH_MODEL_GATE") == "1":
                background = client.get(f"priority:{request}") == "1" or (
                    evaluations.enabled() and evaluations.batch_member(root, episode)
                )

                def renew() -> None:
                    assert lease is not None
                    with store.engine.begin() as db:
                        update_lease(db, lease, "running")

                def wrap(provider: ModelProvider) -> ModelProvider:
                    return ScheduledProvider(
                        provider, client, background, renew=renew if trial_id is not None else None
                    )

                schedule = wrap
            with store.writer(lease, publish_saved):
                if state == "queued":
                    asyncio.run(
                        service._execute_gridworld_episode(
                            req, None, episode_id=episode, schedule=schedule
                        )
                    )
                else:
                    checkpoint = store.load_checkpoint(episode)
                    task = service._get_gridworld_task(req.task_id)
                    if (
                        checkpoint.task != task
                        or checkpoint.agent != service._gridworld_agent(max_actions=task.max_steps)
                        or checkpoint.run_config != service._gridworld_run_config()
                        or checkpoint.fake_scenario != (req.scenario or "success")
                    ):
                        raise ValueError("Unsafe tutorial checkpoint")
                    asyncio.run(service._resume_claimed(store, checkpoint, schedule=schedule))
            terminal = "completed"
        else:
            if state == "queued":
                asyncio.run(service._execute_gridworld_episode(req, emit, episode_id=episode))
            if service.get_episode(episode) is not None:
                terminal = "completed"
    except Exception as exc:
        LOG.warning("Tutorial %s interrupted: %s", key, type(exc).__name__)
        if lease and isinstance(exc, (LostLease, SQLAlchemyError, CheckpointFailure)):
            # A lost commit response is ambiguous. Only a later read can resolve it.
            return False
    executed = monotonic_ns()
    if isinstance(root, Engine):
        if terminal == "interrupted":
            assert lease is not None
            try:
                pg.interrupt(root, lease)
            except LostLease:
                return False
    else:
        with connect(root) as db:
            db.execute(
                "UPDATE jobs SET state=? WHERE episode=? AND state='running'", (terminal, key)
            )
    stored = monotonic_ns()
    pending.append({"state": terminal})
    flush()
    if stats is not None and state == "queued" and terminal == "completed":
        timing(
            key,
            received=received,
            claimed=claimed,
            executed=executed,
            stored=stored,
            progress_ns=progress_ns,
            **stats,
        )
    return True


def consume() -> None:
    if os.environ.get("AGENTLABYRINTH_WORKER_LAB") != "1":
        raise RuntimeError("Redis execution requires the isolated lab")
    service = lab_service()
    root = registry(service)
    initialize(root)
    judge = os.getenv("AGENTLABYRINTH_JUDGE_WORKER") == "1"
    if judge and (not evaluations.enabled() or not isinstance(root, Engine)):
        raise RuntimeError("Judge requires isolated PostgreSQL evaluations")
    stream = evaluations.STREAM if judge else STREAM
    field = "job" if judge else "episode"
    stats = {} if judge else watch_writes(service)
    client = broker()
    count_redelivery = evaluations.enabled() and os.getenv("AGENTLABYRINTH_MONITORING") == "1"
    name = str(uuid4())
    redis_error = import_module("redis").RedisError
    while True:
        try:
            try:
                client.xgroup_create(stream, GROUP, id="0", mkstream=True)
            except redis_error as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            while True:
                pending = client.xautoclaim(stream, GROUP, name, 10000, "0-0", count=1)[1]
                if pending and count_redelivery:
                    # Losing a metric must never change delivery or acknowledgement.
                    with suppress(redis_error):
                        client.incr("lab:redeliveries:" + ("judge" if judge else "gridworld"))
                if not pending:
                    items = client.xreadgroup(GROUP, name, {stream: ">"}, count=1, block=1000)
                    if not items:
                        continue
                    pending = items[0][1]
                msg, data = pending[0]
                try:
                    job_id = UUID(data.get(field, ""))
                except ValueError:
                    LOG.warning("Rejected invalid queue ID")
                    client.xack(stream, GROUP, msg)
                    client.xdel(stream, msg)
                    continue
                stats.clear()
                if judge:
                    assert isinstance(root, Engine)
                    evaluations.run_judge(root, client, service, job_id)
                elif isinstance(root, Engine):
                    if not process(root, client, service, job_id, stats):
                        continue
                else:
                    try:
                        with claim_episode(root / "owners" / f"{job_id}.lock"):
                            process(root, client, service, job_id, stats)
                    except ValueError:
                        continue
                with client.pipeline() as pipe:
                    pipe.xack(stream, GROUP, msg).xdel(stream, msg).execute()
        except SQLAlchemyError as exc:
            LOG.warning("PostgreSQL dispatch unavailable: %s", type(exc).__name__)
            sleep(1)
        except sqlite3.OperationalError as exc:
            LOG.warning(
                "Pending tutorial storage error: %s", getattr(exc, "sqlite_errorname", "unknown")
            )
            sleep(1)
        except redis_error:
            LOG.warning("Redis unavailable, reconnecting")
            sleep(1)


if __name__ == "__main__":
    consume()
