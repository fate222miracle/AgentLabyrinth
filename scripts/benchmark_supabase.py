"""Opt-in ADR-066 pilot. Publish only newly generated, finished Fake tutorial runs."""

import argparse
import asyncio
import importlib
import json
import re
import sys
from itertools import batched
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, time_ns
from typing import Any
from uuid import UUID

from sqlalchemy import URL, create_engine, event, select
from sqlalchemy.engine import Engine

from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.application.checkpoint import EpisodeCheckpoint
from packages.domain.models import EpisodeArtifact
from packages.environments.gridworld.environment import TASK_NAME
from packages.infrastructure.postgres_episode_store import PostgresEpisodeStore, _insert_new
from packages.infrastructure.sqlite_episode_store import (
    RelationalEpisodeStore,
    SQLiteEpisodeStore,
    _episodes,
    _needs_write,
    _serialized,
)
from scripts.benchmark_gridworld import p95

SCHEMA = "agentlabyrinth_lab"
CREDENTIAL = "AgentLabyrinth/Supabase/Pilot"
POOLER = re.compile(
    r"postgres(?:ql)?://(postgres\.[a-z0-9]{20}):(?:\[YOUR(?:-DATABASE)?-PASSWORD\]|\[YOUR_PASSWORD\])"
    r"@(aws-\d+-[a-z0-9-]+\.pooler\.supabase\.com):5432/postgres(?:\?sslmode=require)?"
)


def pooler_url(template: str, password: str) -> URL:
    """Use a dashboard placeholder URI only. Never interpret user-provided driver options."""
    match = POOLER.fullmatch(template.strip())
    if not match or not password or "\x00" in password:
        raise ValueError("Expected Supabase Session pooler template and separate password")
    return URL.create(
        "postgresql+psycopg",
        username=match[1],
        password=password,
        host=match[2],
        port=5432,
        database="postgres",
    )


def remember(url: URL) -> None:
    """Save the verified pilot endpoint and password together for this Windows user."""
    importlib.import_module("pywintypes")
    cred = importlib.import_module("win32cred")
    template = f"postgresql://{url.username}:[YOUR-PASSWORD]@{url.host}:5432/postgres"
    if pooler_url(template, str(url.password)) != url:
        raise ValueError("Unexpected pilot endpoint")
    cred.CredWrite(
        {
            "Type": cred.CRED_TYPE_GENERIC,
            "TargetName": CREDENTIAL,
            "UserName": "Supabase pilot",
            "CredentialBlob": json.dumps([template, url.password]),
            "Persist": cred.CRED_PERSIST_LOCAL_MACHINE,
        },
        0,
    )


def saved_url() -> URL:
    """Always use the host stored with the password. Never accept a host override."""
    importlib.import_module("pywintypes")
    cred = importlib.import_module("win32cred")
    item = cred.CredRead(CREDENTIAL, cred.CRED_TYPE_GENERIC, 0)
    uri, password = json.loads(item["CredentialBlob"].decode("utf-16-le"))
    return pooler_url(uri, password)


def cloud_engine(url: URL, ca: Path) -> Engine:
    """Use verified TLS, one connection and no transaction pooling."""
    if not ca.is_file():
        raise ValueError("Download the project CA from Database Settings")
    return create_engine(
        url,
        pool_size=1,
        max_overflow=0,
        hide_parameters=True,
        connect_args={
            "sslmode": "verify-full",
            "sslrootcert": str(ca.resolve()),
            "connect_timeout": 10,
            "prepare_threshold": None,
        },
    )


def diagnose(engine: Engine) -> dict[str, object]:
    """Probe a fresh pilot engine using only SELECTs and generated ASCII padding."""
    report: dict[str, object] = {}
    driver_ms: list[float] = []

    def dial(dialect: Any, record: object, args: Any, params: Any) -> Any:
        started = perf_counter()
        try:
            return dialect.connect(*args, **params)
        finally:
            driver_ms.append(1000 * (perf_counter() - started))

    event.listen(engine, "do_connect", dial)
    phase = "cold"
    try:
        for phase in ("cold", "reuse", "reconnect"):
            if phase == "reconnect":
                engine.dispose()
            driver_ms.clear()
            started = perf_counter()
            with engine.connect() as conn:
                acquired = perf_counter()
                conn.execution_options(isolation_level="AUTOCOMMIT")
                if conn.exec_driver_sql("SELECT 1").scalar_one() != 1:
                    raise ValueError("Unexpected probe response")
                queried = perf_counter()
            report[phase] = {
                "acquire_ms": round(1000 * (acquired - started), 2),
                "driver_ms_within_acquire": round(sum(driver_ms), 2),
                "new_connections": len(driver_ms),
                "query_ms": round(1000 * (queried - acquired), 2),
                "release_ms": round(1000 * (perf_counter() - queried), 2),
            }
        # Compare client-to-server payload costs without touching tables or sending a Trace.
        phase = "payload"
        sizes = (1, 16000, 71000)
        elapsed: dict[int, list[float]] = {n: [] for n in sizes}
        with engine.connect() as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT")
            for i in range(7):
                for size in sizes if i % 2 else sizes[::-1]:
                    padding = "x" * size
                    start = perf_counter()
                    length = conn.exec_driver_sql(
                        "SELECT octet_length(%s::text)", (padding,)
                    ).scalar_one()
                    if length != size:
                        raise ValueError("Unexpected payload length")
                    if i:
                        elapsed[size].append(1000 * (perf_counter() - start))
        report["payload_p50_ms_by_bytes"] = {
            n: round(median(times), 2) for n, times in elapsed.items()
        }
        return report
    except Exception:
        # Do not expose driver errors, connection strings or bound values.
        print("Probe stopped", phase, "driver_ms", round(sum(driver_ms), 2), flush=True)
        raise
    finally:
        event.remove(engine, "do_connect", dial)
        engine.dispose()


class _PilotStore(PostgresEpisodeStore):
    """Keep pilot writes in a separate schema, never fall back to public."""

    def __init__(
        self, engine: Engine, *, read_only: bool = False, existing_only: bool = False
    ) -> None:
        self.engine = engine.execution_options(schema_translate_map={None: SCHEMA})
        self.read_only = read_only
        self.explicit_commit = False
        self.write_timings: list[tuple[float, float]] = []
        if read_only:
            return
        # Most runs open an existing archive. A failed ownership check is never a bootstrap.
        with self.engine.connect() as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT")
            ready = conn.exec_driver_sql(
                "SELECT n.nspowner = current_user::regrole AND c.relowner = current_user::regrole "
                "AND c.relkind = 'r' AND c.relrowsecurity "
                "FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_class c "
                "ON c.relnamespace = n.oid WHERE n.nspname = 'agentlabyrinth_lab' "
                "AND c.relname = 'episode_records'"
            ).scalar_one_or_none()
        if ready is False:
            raise ValueError("Unexpected schema owner, table or missing RLS")
        if ready is True:
            return
        if existing_only:
            raise ValueError("Write comparison requires an existing pilot table")
        with self.engine.begin() as conn:
            conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            conn.exec_driver_sql("SET LOCAL statement_timeout = '15s'")
            conn.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS agentlabyrinth_lab")
            if not conn.exec_driver_sql(
                "SELECT nspowner = current_user::regrole FROM pg_namespace "
                "WHERE nspname = 'agentlabyrinth_lab'"
            ).scalar_one():
                raise ValueError("Unexpected schema owner")
            if conn.exec_driver_sql(
                "SELECT to_regclass('agentlabyrinth_lab.episode_records') IS NULL"
            ).scalar_one():
                _episodes.create(conn)
                conn.exec_driver_sql(
                    "ALTER TABLE agentlabyrinth_lab.episode_records ENABLE ROW LEVEL SECURITY"
                )
            if not conn.exec_driver_sql(
                "SELECT relrowsecurity AND relowner = current_user::regrole AND relkind = 'r' "
                "FROM pg_class WHERE oid = 'agentlabyrinth_lab.episode_records'::regclass"
            ).scalar_one():
                raise ValueError("Unexpected table or missing RLS")

    def _save_episode(
        self,
        checked: EpisodeCheckpoint | EpisodeArtifact,
        payload: str,
        digest: str,
        fake_scenario: str | None,
    ) -> None:
        # This archive never updates a row. Checkpoints stay in the local store.
        if (
            self.read_only
            or not isinstance(checked, EpisodeArtifact)
            or fake_scenario != "success"
            or checked.agent.model.provider != "fake"
            or checked.task.name != TASK_NAME
            or not checked.evaluation.success
        ):
            raise ValueError("Pilot only accepts completed tutorial results")
        key = checked.episode.episode_id
        start = perf_counter()
        with self.engine.connect() as conn:
            acquired = perf_counter()
            if not self.explicit_commit:
                conn.execution_options(isolation_level="AUTOCOMMIT")
            inserted = _insert_new(
                conn,
                episode_id=str(key),
                kind="finished",
                payload=payload,
                sha256=digest,
                fake_scenario=fake_scenario,
                updated_at_ns=time_ns(),
            )
            if self.explicit_commit:
                conn.commit()
            if inserted:
                self.write_timings.append(
                    (1000 * (acquired - start), 1000 * (perf_counter() - acquired))
                )
                return
        # Release the single pooled connection before validating an exact replay.
        row = self._row(key)
        if row is None or row.kind != "finished" or row.fake_scenario != fake_scenario:
            raise ValueError("Unexpected stored pilot record")
        _needs_write(row, checked, fake_scenario)


async def samples(root: Path, *, paired: bool = False) -> list[EpisodeArtifact]:
    """Generate 21 fresh results per arm. Checkpoints stay in temporary SQLite."""
    count = 42 if paired else 21
    service = EpisodeService(artifacts_dir=root, database_path=root / "source.sqlite3")
    request = CreateEpisodeRequest(
        suite="gridworld",
        task_id=TASK_NAME,
        provider="fake",
        model="fake-model",
        scenario="success",
    )
    try:
        runs = [await service._execute_gridworld_episode(request, None) for _ in range(count)]
        if len({r.episode.episode_id for r in runs}) != count or not all(
            r.evaluation.success
            and r.episode.model_call_count == 8
            and r.episode.tool_call_count == 8
            and len(r.events) == 59
            for r in runs
        ):
            raise ValueError("Unexpected tutorial run")
        return runs
    finally:
        if service._sqlite_store is not None:
            service._sqlite_store.engine.dispose()


def _write_stats(writes: list[float], phases: list[tuple[float, float]]) -> dict[str, float]:
    if len(phases) != len(writes):
        raise ValueError("Expected fresh inserts only")
    return {
        "write_p50_ms": round(median(writes), 2),
        "write_p95_ms": p95(writes),
        "write_acquire_p50_ms": round(median(a for a, _ in phases), 2),
        "write_statement_p50_ms": round(median(b for _, b in phases), 2),
        "write_other_p50_ms": round(
            median(w - a - b for w, (a, b) in zip(writes, phases, strict=True)), 2
        ),
    }


def _verify_archive(store: _PilotStore, runs: list[EpisodeArtifact]) -> int:
    """Check exact serialized bytes and digests in bounded groups, ignoring other IDs."""
    queries = 0
    with store.engine.connect() as conn:
        conn.execution_options(isolation_level="AUTOCOMMIT")
        for group in batched(runs, 7):
            expected = {str(r.episode.episode_id): _serialized(r) for r in group}
            rows = conn.execute(select(_episodes).where(_episodes.c.episode_id.in_(list(expected))))
            queries += 1
            for row in rows:
                if (
                    row.kind != "finished"
                    or row.fake_scenario != "success"
                    or expected.pop(row.episode_id, None) != (row.payload, row.sha256)
                ):
                    raise ValueError("Archive mismatch")
            if expected:
                raise ValueError("Missing archive rows")
    return queries


def compare_writes(engine: Engine) -> dict[str, object]:
    """Write exactly one fresh tutorial per arm and pair. Do not retry uncertain writes."""
    confirmed = 0
    totals: dict[bool, list[float]] = {True: [], False: []}
    phases: dict[bool, list[tuple[float, float]]] = {True: [], False: []}
    try:
        with TemporaryDirectory() as directory:
            runs = asyncio.run(samples(Path(directory), paired=True))
        store = _PilotStore(engine, existing_only=True)
        for i, pair in enumerate(batched(runs, 2)):
            order = (False, True) if i % 2 else (True, False)
            for explicit, run in zip(order, pair, strict=True):
                store.explicit_commit = explicit
                start = perf_counter()
                store.save_completed(run, fake_scenario="success")
                elapsed = 1000 * (perf_counter() - start)
                if len(store.write_timings) != confirmed + 1:
                    raise ValueError("Expected fresh insert")
                confirmed += 1
                if i:
                    totals[explicit].append(elapsed)
                    phases[explicit].append(store.write_timings[-1])
        engine.dispose()
        queries = _verify_archive(store, runs)
        before, after = totals[True], totals[False]
        return {
            "verified": confirmed,
            "verification_queries": queries,
            "timed_pairs": len(after),
            "autocommit_faster": sum(a > b for a, b in zip(before, after, strict=True)),
            "transaction": _write_stats(before, phases[True]),
            "autocommit": _write_stats(after, phases[False]),
            "ordered_pairs_ms": [
                [round(a, 2), round(b, 2)] for a, b in zip(before, after, strict=True)
            ],
        }
    except Exception:
        print("Confirmed inserts:", confirmed, "Check the database before any rerun.", flush=True)
        raise
    finally:
        engine.dispose()


def benchmark(
    store: SQLiteEpisodeStore | _PilotStore, runs: list[EpisodeArtifact]
) -> dict[str, object]:
    """Time the same serialized insert and integrity-checked fetch on both engines."""
    writes, reads = [], []
    if isinstance(store, _PilotStore):
        store.write_timings.clear()
    for run in runs:
        start = perf_counter()
        store.save_completed(run, fake_scenario="success")
        written = perf_counter()
        saved = store.load_completed(run.episode.episode_id)
        end = perf_counter()
        if saved != run:
            raise ValueError("Round trip mismatch")
        writes.append(1000 * (written - start))
        reads.append(1000 * (end - written))
    store.engine.dispose()
    start = perf_counter()
    if store.load_completed(runs[-1].episode.episode_id) != runs[-1]:
        raise ValueError("Reconnect mismatch")
    result: dict[str, object] = {
        "count": len(runs) - 1,
        "reconnect_read_ms": round(1000 * (perf_counter() - start), 2),
        "write_p50_ms": round(median(writes[1:]), 2),
        "write_p95_ms": p95(writes[1:]),
        "read_p50_ms": round(median(reads[1:]), 2),
        "read_p95_ms": p95(reads[1:]),
    }
    if isinstance(store, _PilotStore):
        result.update(_write_stats(writes[1:], store.write_timings[1:]))
    return result


def run(engine: Engine | None) -> None:
    """Run a local baseline, optionally followed by an explicit isolated Postgres test."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        runs = asyncio.run(samples(root))
        local = SQLiteEpisodeStore(root / "control.sqlite3")
        try:
            print("SQLite", json.dumps(benchmark(local, runs)), flush=True)
        finally:
            local.engine.dispose()
        if engine is None:
            return
        try:
            started = perf_counter()
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1").scalar_one()
            print("connect_select_ms", round(1000 * (perf_counter() - started), 2), flush=True)
            started = perf_counter()
            pg = _PilotStore(engine)
            print("archive_setup_ms", round(1000 * (perf_counter() - started), 2), flush=True)
            print("PostgreSQL", json.dumps(benchmark(pg, runs)), flush=True)
        finally:
            engine.dispose()


class _TransactionalReader(_PilotStore):
    _row = RelationalEpisodeStore._row


def compare_reads(engine: Engine) -> dict[str, float]:
    """Alternate old and new reads of the same 21 pilot rows. No bootstrap or writes."""
    old = _TransactionalReader(engine, read_only=True)
    new = _PilotStore(engine, read_only=True)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.commit()
            if conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() != "on":
                raise RuntimeError("Read-only session required")
            keys = (
                conn.exec_driver_sql(
                    "SELECT episode_id FROM agentlabyrinth_lab.episode_records "
                    "WHERE kind='finished' AND fake_scenario='success' "
                    "ORDER BY updated_at_ns DESC, episode_id LIMIT 21"
                )
                .scalars()
                .all()
            )
        if len(set(keys)) != 21:
            raise ValueError("Need 21 distinct pilot results")
        timings: dict[_PilotStore, list[float]] = {old: [], new: []}
        for i, key in enumerate(keys):
            pair = []
            for reader in (new, old) if i % 2 else (old, new):
                start = perf_counter()
                result = reader.load_completed(UUID(key))
                elapsed = 1000 * (perf_counter() - start)
                if (
                    result is None
                    or result.agent.model.provider != "fake"
                    or (
                        result.task.name != TASK_NAME
                        or not result.evaluation.success
                        or len(result.events) != 59
                    )
                ):
                    raise ValueError("Unexpected archive result")
                pair.append(result)
                if i:
                    timings[reader].append(elapsed)
            if pair[0] != pair[1]:
                raise ValueError("Read comparison mismatch")
        before, after = timings[old], timings[new]
        return {
            "count": len(after),
            "faster": sum(a > b for a, b in zip(before, after, strict=True)),
            "before_p50_ms": round(median(before), 2),
            "before_p95_ms": p95(before),
            "after_p50_ms": round(median(after), 2),
            "after_p95_ms": p95(after),
        }
    finally:
        engine.dispose()


def main() -> None:
    """No network unless explicitly requested. Never print credentials or driver errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--supabase", action="store_true")
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument("--diagnose", action="store_true", help="SELECT-only connection timings")
    probes.add_argument(
        "--compare-writes", action="store_true", help="Insert 42 NEW Fake runs in existing archive"
    )
    probes.add_argument(
        "--compare-reads", action="store_true", help="Read existing pilot rows only"
    )
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--remember", action="store_true", help="Save after a successful run")
    credentials.add_argument("--saved", action="store_true", help="Use Windows Credential Manager")
    parser.add_argument("--ca", type=Path, help="Project CA certificate from Database Settings")
    args = parser.parse_args()
    if (args.compare_reads or args.compare_writes or args.diagnose) and not args.supabase:
        parser.error("Pilot probes require --supabase")
    if (args.saved or args.remember) and (not args.supabase or sys.platform != "win32"):
        parser.error("Credential Manager requires Windows and --supabase")
    if not args.supabase:
        run(None)
        return
    from getpass import getpass

    if (not args.saved and not sys.stdin.isatty()) or not args.ca or not args.ca.is_file():
        parser.error("Use an interactive terminal and provide --ca PATH to the project CA")
    try:
        if args.saved:
            url = saved_url()
        else:
            uri = getpass("Session pooler URI with the original database password placeholder: ")
            url = pooler_url(uri, getpass("Database password: "))
        engine = cloud_engine(url, args.ca)
        if args.diagnose:
            print("PostgreSQL", json.dumps(diagnose(engine)))
        elif args.compare_reads:
            print("PostgreSQL", json.dumps(compare_reads(engine)))
        elif args.compare_writes:
            print("PostgreSQL", json.dumps(compare_writes(engine)))
        else:
            run(engine)
    except Exception as exc:
        raise SystemExit(f"Pilot failed ({type(exc).__name__}). Check the test database.") from None
    if args.remember:
        try:
            remember(url)
        except Exception:
            raise SystemExit(
                "Pilot completed but credentials were not saved. Do not rerun."
            ) from None


if __name__ == "__main__":
    main()
