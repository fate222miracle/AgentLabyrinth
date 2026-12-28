"""ADR-064. The optional PostgreSQL backend is restricted to the isolated worker lab."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import UUID

from sqlalchemy import URL, Connection, Row, create_engine, select, text
from sqlalchemy.dialects.postgresql import insert

from packages.application.checkpoint import EpisodeCheckpoint
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.infrastructure.sqlite_episode_store import (
    RelationalEpisodeStore,
    _episode_row,
    _episodes,
    _needs_write,
)


class LostLease(RuntimeError):
    """This writer may no longer change this episode."""


@dataclass(frozen=True)
class Lease:
    episode: UUID
    owner: UUID
    generation: int


LEASE_SECONDS = 15


def update_lease(db: Connection, lease: Lease, state: str) -> None:
    row = db.execute(
        text("""UPDATE tutorial_jobs
            SET state=:state,
                finished_at=CASE WHEN :state='running' THEN NULL ELSE clock_timestamp() END,
                expires_at=CASE WHEN :state='running'
                THEN clock_timestamp()+make_interval(secs=>:seconds) ELSE NULL END
            WHERE episode=:id AND state='running' AND owner=:owner
              AND generation=:generation AND expires_at>clock_timestamp()
            RETURNING episode"""),
        dict(
            id=lease.episode,
            owner=lease.owner,
            generation=lease.generation,
            seconds=LEASE_SECONDS,
            state=state,
        ),
    ).first()
    if row is None:
        raise LostLease("Expired or replaced tutorial lease")


def _insert_new(conn: Connection, **values: str | int | None) -> bool:
    statement = (
        insert(_episodes)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[_episodes.c.episode_id])
        .returning(_episodes.c.episode_id)
    )
    return conn.execute(statement).scalar_one_or_none() is not None


@dataclass
class _Writer:
    lease: Lease
    publish: Callable[[tuple[TraceEvent, ...]], None]
    saved: bool


class PostgresEpisodeStore(RelationalEpisodeStore):
    def __init__(self) -> None:
        if (
            os.getenv("AGENTLABYRINTH_WORKER_LAB") != "1"
            or os.getenv("AGENTLABYRINTH_LAB_POSTGRES") != "1"
        ):
            raise RuntimeError("PostgreSQL requires the offline lab")
        self._dispatch = os.getenv("AGENTLABYRINTH_PG_DISPATCH") == "1"
        self._writer: ContextVar[_Writer | None] = ContextVar("tutorial_writer", default=None)
        password = Path("/run/lab-db/password").read_text(encoding="ascii").strip()
        url = URL.create(
            "postgresql+psycopg",
            username="lab_writer",
            password=password,
            host="labdb",
            database="episodes",
        )
        self.engine = create_engine(
            url,
            pool_size=3,
            max_overflow=0,
            pool_timeout=10,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 5,
                "options": "-c lock_timeout=5000 -c statement_timeout=15000",
            },
        )
        with self.engine.begin() as conn:
            # Serialize first boot when API and workers start together.
            conn.exec_driver_sql("SELECT pg_advisory_xact_lock(650064)")
            _episodes.create(conn, checkfirst=True)

    @contextmanager
    def writer(
        self, lease: Lease, publish: Callable[[tuple[TraceEvent, ...]], None]
    ) -> Iterator[None]:
        # A takeover can only continue from an existing, verified checkpoint.
        token = self._writer.set(_Writer(lease, publish, saved=lease.generation > 1))
        try:
            yield
        finally:
            self._writer.reset(token)

    def _row(self, episode_id: UUID) -> Row[Any] | None:
        # A single snapshot SELECT needs no separate BEGIN/ROLLBACK round trips.
        with self.engine.connect() as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT")
            return _episode_row(conn, episode_id)

    def _save_episode(
        self,
        checked: EpisodeCheckpoint | EpisodeArtifact,
        payload: str,
        digest: str,
        fake_scenario: str | None,
    ) -> None:
        if isinstance(checked, EpisodeCheckpoint):
            episode_id, kind = checked.episode_id, "checkpoint"
        else:
            episode_id, kind = checked.episode.episode_id, "finished"
        key = str(episode_id)
        values: dict[str, str | int] = dict(
            kind=kind, payload=payload, sha256=digest, updated_at_ns=time_ns()
        )
        writer = self._writer.get()
        if self._dispatch and writer is None:
            raise LostLease("Missing tutorial lease")
        if writer and writer.lease.episode != episode_id:
            raise LostLease("Wrong tutorial episode")
        with self.engine.begin() as conn:
            if writer:
                # Lock the job first. Recheck the deadline after any episode-row wait.
                lease = writer.lease
                locked = conn.execute(
                    text("""SELECT 1 FROM tutorial_jobs WHERE episode=:id AND owner=:owner
                            AND generation=:generation AND state='running'
                            AND expires_at>clock_timestamp() FOR UPDATE"""),
                    dict(id=episode_id, owner=lease.owner, generation=lease.generation),
                ).first()
                if locked is None:
                    raise LostLease("Cannot save from a stale tutorial writer")
            if (writer and writer.saved) or not _insert_new(
                conn, episode_id=key, fake_scenario=fake_scenario, **values
            ):
                where = _episodes.c.episode_id == key
                row = conn.execute(select(_episodes).where(where).with_for_update()).one()
                if row.fake_scenario != fake_scenario:
                    raise ValueError("Episode scenario mismatch")
                if _needs_write(row, checked, fake_scenario):
                    conn.execute(_episodes.update().where(where).values(**values))
            if writer:
                update_lease(conn, writer.lease, "completed" if kind == "finished" else "running")
        if writer:
            writer.saved = True
            writer.publish(checked.events)
