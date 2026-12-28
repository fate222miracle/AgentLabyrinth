"""PostgreSQL registry for the offline Redis dispatch experiment."""

from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from apps.api.schemas import CreateEpisodeRequest
from packages.infrastructure.postgres_episode_store import LEASE_SECONDS, Lease, update_lease


def initialize(engine: Engine) -> None:
    with engine.connect().execution_options(isolation_level="READ COMMITTED") as db, db.begin():
        db.exec_driver_sql("SELECT pg_advisory_xact_lock(650066)")
        db.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS tutorial_jobs (
                request uuid PRIMARY KEY,
                episode uuid NOT NULL UNIQUE,
                fingerprint text NOT NULL,
                payload text NOT NULL,
                state text NOT NULL DEFAULT 'queued',
                created timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        db.exec_driver_sql("""
            ALTER TABLE tutorial_jobs
                ADD COLUMN IF NOT EXISTS owner uuid,
                ADD COLUMN IF NOT EXISTS generation bigint NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS expires_at timestamptz,
                ADD COLUMN IF NOT EXISTS finished_at timestamptz
        """)


def submit_batch(engine: Engine, requests: list[CreateEpisodeRequest]) -> list[str | ValueError]:
    with engine.connect().execution_options(isolation_level="READ COMMITTED") as db, db.begin():
        return register(db, requests)


def register(
    db: Connection, requests: list[CreateEpisodeRequest], *, trial_id: UUID | None = None
) -> list[str | ValueError]:
    """Register tutorial children inside the caller's transaction."""
    from apps.api.gridworld_queue import LIMIT, admission_identity

    results: list[str | ValueError] = []
    # Serialize admissions without blocking claims or lease renewals. Only register()
    # adds queued rows; concurrent worker updates can only free capacity.
    db.exec_driver_sql("LOCK TABLE tutorial_jobs IN SHARE UPDATE EXCLUSIVE MODE")
    for req in requests:
        try:
            payload, fingerprint = admission_identity(req, trial_id=trial_id)
        except ValueError as exc:
            results.append(exc)
            continue
        old = db.execute(
            text("SELECT fingerprint, episode FROM tutorial_jobs WHERE request=:request"),
            {"request": req.request_id},
        ).one_or_none()
        if old:
            if old.fingerprint != fingerprint:
                results.append(
                    ValueError("Request ID already belongs to a different configuration")
                )
            else:
                results.append(str(old.episode))
            continue
        episode = uuid4()
        inserted = db.execute(
            text("""
                INSERT INTO tutorial_jobs (request, episode, fingerprint, payload)
                SELECT :request, :episode, :fingerprint, :payload
                FROM tutorial_jobs WHERE state='queued'
                HAVING count(*) < :capacity
                    AND (count(*) = 0
                         OR min(created) >= clock_timestamp() - interval '30 seconds')
                RETURNING episode
            """),
            dict(
                request=req.request_id,
                episode=episode,
                fingerprint=fingerprint,
                payload=payload,
                capacity=LIMIT,
            ),
        ).scalar_one_or_none()
        results.append(str(inserted) if inserted else ValueError("Tutorial queue full"))
    return results


def queued(engine: Engine) -> list[str]:
    with engine.connect() as db:
        return list(
            db.exec_driver_sql(
                """SELECT episode::text FROM tutorial_jobs
                   WHERE state='queued' OR (state='running' AND expires_at<=clock_timestamp())
                   ORDER BY created"""
            ).scalars()
        )


def episode_for_request(engine: Engine, request_id: UUID) -> UUID | None:
    """Resolve an existing tutorial request without registering or claiming work."""
    with engine.connect() as db:
        row = db.execute(
            text("SELECT episode FROM tutorial_jobs WHERE request=:request"),
            {"request": request_id},
        ).one_or_none()
        return UUID(str(row.episode)) if row else None


def state_of(engine: Engine, episode: str) -> str:
    # One read-only snapshot does not need separate BEGIN and ROLLBACK round trips.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
        return str(
            db.execute(
                text("SELECT state FROM tutorial_jobs WHERE episode=:id"), {"id": UUID(episode)}
            ).scalar_one_or_none()
            or "missing"
        )


def claim(engine: Engine, episode: UUID) -> tuple[Lease, str, str, str] | None:
    owner = uuid4()
    with engine.begin() as db:
        row = db.execute(
            text("""UPDATE tutorial_jobs SET state='running', owner=:owner,
                       generation=generation+1,
                       expires_at=clock_timestamp()+make_interval(secs=>:seconds)
                    WHERE episode=:id AND (state='queued' OR
                        (state='running' AND expires_at<=clock_timestamp()))
                    RETURNING generation,payload,fingerprint,request"""),
            {"id": episode, "owner": owner, "seconds": LEASE_SECONDS},
        ).one_or_none()
        if row is None:
            return None
        return Lease(episode, owner, row.generation), row.payload, row.fingerprint, str(row.request)


def interrupt(engine: Engine, lease: Lease) -> None:
    with engine.begin() as db:
        update_lease(db, lease, "interrupted")
