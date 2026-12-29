"""Isolated PostgreSQL evaluation jobs. Redis carries IDs only."""

import asyncio
import logging
import os
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Engine, text

from apps.api import postgres_admission as pg
from apps.api.model_gate import ScheduledProvider
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.application.review import EpisodeReviewArtifact, create_judge_review
from packages.domain.models import ModelConfig, TokenUsage
from packages.environments.gridworld.environment import TASK_NAME

STREAM = "tutorial:judges:v1"
PATH = "/api/v1/lab/evaluations"


def enabled() -> bool:
    """Require explicit opt-in on the offline PostgreSQL stack."""
    return all(
        os.getenv("AGENTLABYRINTH_" + flag) == "1"
        for flag in ("WORKER_LAB", "PG_DISPATCH", "LAB_POSTGRES", "EVALUATION_LAB")
    )


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    request_id: UUID
    kind: Literal["batch", "judge"]
    episode_id: UUID | None = None
    scenario: Literal["success", "invalid_json", "provider_error"] = "success"

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if self.kind == "judge" and not self.episode_id:
            raise ValueError("Judge requires one completed tutorial")
        if self.kind == "batch" and (self.episode_id or self.scenario != "success"):
            raise ValueError("Batch runs four fixed offline tutorials")
        return self


class BatchItem(BaseModel):
    episode_id: UUID
    state: str
    success: bool | None = None
    token_usage: TokenUsage | None = None


class EvaluationView(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    request_id: UUID
    kind: Literal["judge", "batch"]
    state: str
    episode_id: UUID | None = None
    review: EpisodeReviewArtifact | None = None
    items: list[BatchItem] = []
    token_usage: TokenUsage | None = None


def initialize(engine: Engine) -> None:
    """Only the isolated stack owns these rows. Batch state is derived from its children."""
    with engine.begin() as db:
        db.exec_driver_sql("SELECT pg_advisory_xact_lock(650066)")
        db.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS evaluation_jobs (
                request uuid PRIMARY KEY,
                kind text NOT NULL CHECK (kind IN ('batch','judge')),
                scenario text NOT NULL,
                episodes uuid[] NOT NULL,
                created timestamptz NOT NULL DEFAULT clock_timestamp(),
                state text,
                expires_at timestamptz,
                review text,
                CHECK ((kind='batch' AND cardinality(episodes)=4 AND state IS NULL)
                    OR (kind='judge' AND cardinality(episodes)=1 AND state IS NOT NULL))
            )
        """)
        db.exec_driver_sql(
            "ALTER TABLE evaluation_jobs ADD COLUMN IF NOT EXISTS finished_at timestamptz"
        )


def submit(engine: Engine, req: EvaluationRequest) -> None:
    """Reserve the entire batch or one Judge job, deduplicating before capacity checks."""
    with engine.connect().execution_options(isolation_level="READ COMMITTED") as db, db.begin():
        db.exec_driver_sql("LOCK TABLE evaluation_jobs IN SHARE ROW EXCLUSIVE MODE")
        old = db.execute(
            text("SELECT kind,scenario,episodes FROM evaluation_jobs WHERE request=:id"),
            {"id": req.request_id},
        ).one_or_none()
        if old:
            if (
                old.kind != req.kind
                or old.scenario != req.scenario
                or (req.episode_id and old.episodes != [req.episode_id])
            ):
                raise ValueError("Request ID already belongs to a different evaluation")
            return
        episodes: list[UUID] = []
        if req.episode_id is not None:
            valid = db.execute(
                text("SELECT 1 FROM tutorial_jobs WHERE episode=:id AND state='completed'"),
                {"id": req.episode_id},
            ).scalar()
            if not valid:
                raise ValueError("Judge requires one completed offline tutorial")
            if (
                db.exec_driver_sql(
                    "SELECT count(*) FROM evaluation_jobs WHERE state='queued'"
                ).scalar_one()
                >= 32
            ):
                raise ValueError("Judge queue full")
            episodes.append(req.episode_id)
        else:
            tasks = [
                CreateEpisodeRequest(
                    suite="gridworld",
                    task_id=TASK_NAME,
                    provider="fake",
                    model="fake-model",
                    scenario="success",
                )
                for _ in range(4)
            ]
            for result in pg.register(db, tasks):
                if isinstance(result, ValueError):
                    raise result
                episodes.append(UUID(result))
        db.execute(
            text("""INSERT INTO evaluation_jobs(request,kind,scenario,episodes,state)
                    VALUES (:id,:kind,:scenario,:episodes,:state)"""),
            dict(
                id=req.request_id,
                kind=req.kind,
                scenario=req.scenario,
                episodes=episodes,
                state="queued" if req.kind == "judge" else None,
            ),
        )


def batch_member(engine: Engine, episode: UUID) -> bool:
    """Batch priority survives Redis loss."""
    with engine.connect() as db:
        return bool(
            db.execute(
                text(
                    "SELECT 1 FROM evaluation_jobs WHERE kind='batch' AND :id=ANY(episodes) LIMIT 1"
                ),
                {"id": episode},
            ).scalar()
        )


def dispatch(engine: Engine, client: Any) -> None:
    """Reconcile lost notifications. Never automatically retry an uncertain Judge call."""
    with engine.begin() as db:
        db.exec_driver_sql("""UPDATE evaluation_jobs
            SET state='interrupted', finished_at=clock_timestamp()
            WHERE state='running' AND expires_at<=clock_timestamp()""")
        queued = (
            db.exec_driver_sql("""SELECT request::text FROM evaluation_jobs
            WHERE state='queued' ORDER BY created""")
            .scalars()
            .all()
        )
    if queued:
        present = {entry.get("job") for _, entry in client.xrange(STREAM)}
        for job_id in queued:
            if job_id not in present:
                client.xadd(STREAM, {"job": job_id})


def run_judge(engine: Engine, client: Any, service: EpisodeService, job_id: UUID) -> None:
    """Execute a single tool-free Fake review, independently of the source score."""
    with engine.begin() as db:
        job = db.execute(
            text("""UPDATE evaluation_jobs SET state='running',
                    expires_at=clock_timestamp()+interval '60 seconds'
                    WHERE request=:id AND kind='judge' AND state='queued'
                    RETURNING episodes[1] AS episode, scenario"""),
            {"id": job_id},
        ).one_or_none()
    if not job:
        return
    review = None
    try:
        source = service.get_episode(job.episode)
        if (
            source is None
            or source.episode.episode_id != job.episode
            or source.task.name != TASK_NAME
        ):
            raise ValueError("Invalid tutorial source")
        provider = service._fake_judge_provider(job.scenario)
        if os.getenv("AGENTLABYRINTH_MODEL_GATE") == "1":
            provider = ScheduledProvider(provider, client, True)
        review = asyncio.run(
            create_judge_review(
                source,
                provider,
                ModelConfig(provider="fake", model="fake-judge-v1"),
                offline_tutorial=True,
            )
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Offline Judge %s stopped: %s", job_id, type(exc).__name__
        )
    with engine.begin() as db:
        db.execute(
            text("""UPDATE evaluation_jobs SET state=:state, review=:review,
            finished_at=clock_timestamp()
            WHERE request=:id AND state='running' AND expires_at>clock_timestamp()"""),
            dict(
                id=job_id,
                state=review.status if review else "interrupted",
                review=review.model_dump_json() if review else None,
            ),
        )


def read(engine: Engine, service: EpisodeService, job_id: UUID) -> EvaluationView | None:
    """Return immutable Judge output or derive batch progress without advancing jobs."""
    with engine.connect() as db:
        job = db.execute(
            text("SELECT * FROM evaluation_jobs WHERE request=:id"), {"id": job_id}
        ).one_or_none()
        if not job:
            return None
        if job.kind == "judge":
            review = EpisodeReviewArtifact.model_validate_json(job.review) if job.review else None
            if review and (review.episode_id != job.episodes[0] or review.status != job.state):
                raise ValueError("Mismatched Judge result")
            return EvaluationView(
                request_id=job_id,
                kind="judge",
                state=job.state,
                episode_id=job.episodes[0],
                review=review,
                token_usage=review.token_usage if review else None,
            )
        states = dict(
            db.execute(
                text("SELECT episode,state FROM tutorial_jobs WHERE episode=ANY(:ids)"),
                {"ids": job.episodes},
            )
            .tuples()
            .all()
        )
    items = []
    for episode_id in job.episodes:
        state = states.get(episode_id, "interrupted")
        source = None
        if state == "completed":
            try:
                source = service.get_episode(episode_id)
            except ValueError:
                # A corrupt item must not hide its siblings or contribute zero tokens.
                logging.getLogger(__name__).warning("Invalid batch episode %s", episode_id)
            if source is None or source.episode.episode_id != episode_id:
                state, source = "unavailable", None
        items.append(
            BatchItem(
                episode_id=episode_id,
                state=state,
                success=source.evaluation.success if source else None,
                token_usage=source.episode.token_usage if source else None,
            )
        )
    if all(item.state == "queued" for item in items):
        state = "queued"
    elif any(item.state in ("queued", "running") for item in items):
        state = "running"
    else:
        state = "completed" if all(item.success for item in items) else "failed"
    usage = [item.token_usage for item in items if item.token_usage is not None]
    total = (
        TokenUsage(
            prompt_tokens=sum(u.prompt_tokens for u in usage),
            completion_tokens=sum(u.completion_tokens for u in usage),
            simulated=True,
        )
        if len(usage) == 4
        else None
    )
    return EvaluationView(
        request_id=job_id, kind="batch", state=state, items=items, token_usage=total
    )
