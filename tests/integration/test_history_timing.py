"""Verify lab-only timing boundaries without a Docker daemon or external providers."""

import asyncio
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest

from apps.api import main
from apps.api.lab_history import HistoryTiming
from apps.api.service import EpisodeService
from packages.infrastructure.sqlite_episode_store import episode_read_timing
from scripts.benchmark_gridworld import run_one
from scripts.benchmark_worker_lab import (
    PHASES,
    STORAGE,
    HistoryTransport,
    check_round,
    history_phases,
    measure,
    wait_for_read,
)


def test_early_timer_wakeup_waits_again_and_preserves_actual_lateness() -> None:
    async def check() -> None:
        with (
            patch("scripts.benchmark_worker_lab.perf_counter", side_effect=[1.0, 1.24, 1.27, 1.3]),
            patch("scripts.benchmark_worker_lab.asyncio.sleep") as sleep,
        ):
            assert await wait_for_read(1.25) == 1.27
            assert await wait_for_read(1.28) == 1.3
            assert sleep.await_count == 2
            assert sleep.await_args_list[0].args == (0.25,)
            assert sleep.await_args_list[1].args[0] == pytest.approx(0.01)

    asyncio.run(check())


def test_timing_does_not_count_worker_wait_as_storage() -> None:
    def empty(_: UUID) -> None:
        db = episode_read_timing.get()
        assert db is not None
        db.entered, db.connected, db.fetched, db.validated = (
            11_000_000,
            11_500_000,
            12_500_000,
            13_000_000,
        )
        return None

    async def read() -> None:
        timing = HistoryTiming(entered=0)
        with patch(
            "apps.api.lab_history.perf_counter_ns",
            side_effect=[1_000_000, 11_000_000, 13_000_000, 16_000_000, 20_000_000],
        ):
            assert await timing.read(empty, uuid4()) is None
            response = httpx.Response(200, headers={"Server-Timing": timing.server_timing()})
            assert history_phases(response) == {
                "dispatch": 1,
                "executor": 10,
                "read": 2,
                "resume": 3,
                "response": 4,
                "acquire": 0.5,
                "fetch": 1,
                "validate": 0.5,
            }

    asyncio.run(read())


@pytest.mark.parametrize("part", ["", "read;dur=-1.000", "read;dur=nan", "extra;dur=1.000"])
def test_incomplete_or_invalid_samples_fail_closed(part: str) -> None:
    header = ", ".join(f"{name};dur=1.000" for name in PHASES + STORAGE if name != "read")
    if part:
        header += ", " + part
    with pytest.raises(RuntimeError, match="history timing"):
        history_phases(httpx.Response(200, headers={"Server-Timing": header}))


def test_failed_read_restores_worker_context() -> None:
    def fail(_: UUID) -> None:
        assert episode_read_timing.get() is not None
        raise ValueError("invalid history")

    async def check() -> None:
        # Run inline to observe the worker's actual context after the exception.
        with patch("apps.api.lab_history.asyncio.to_thread", side_effect=lambda run: run()):
            with pytest.raises(ValueError, match="invalid history"):
                await HistoryTiming().read(fail, uuid4())
        assert episode_read_timing.get() is None

    asyncio.run(check())


def test_nested_intervals_must_fit_the_read_and_be_complete() -> None:
    header = ", ".join(f"{name};dur=1.000" for name in PHASES + STORAGE)
    with pytest.raises(RuntimeError, match="Overlapping"):
        history_phases(httpx.Response(200, headers={"Server-Timing": header}))
    with pytest.raises(RuntimeError, match="Incomplete"):
        history_phases(httpx.Response(200, headers={"Server-Timing": header.rsplit(",", 1)[0]}))


def test_transport_keeps_connect_nested_and_rejects_missing_events() -> None:
    transport = HistoryTransport()
    with pytest.raises(RuntimeError, match="Incomplete"):
        transport.phases(0, 1, 5)
    transport.events = {
        "connection.connect_tcp.started": 0.125,
        "connection.connect_tcp.complete": 0.25,
        "http11.send_request_headers.started": 0.375,
        "http11.send_request_body.complete": 0.5,
        "http11.receive_response_headers.complete": 0.875,
    }
    assert transport.phases(0, 1, 400) == {
        "connect": 125,
        "before_send": 375,
        "send": 125,
        "await_headers": 375,
        "handoff": 125,
        "outside_app": 100,
    }
    with pytest.raises(RuntimeError, match="Invalid HTTP"):
        transport.phases(0, 0.75, 400)
    with pytest.raises(RuntimeError, match="Inconsistent"):
        transport.phases(0, 1, 501)
    with pytest.raises(RuntimeError, match="Ambiguous"):
        asyncio.run(transport.trace("connection.connect_tcp.started", {}))


def test_only_explicit_lab_reads_include_timings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "runs.sqlite3")
    monkeypatch.setitem(main.app.dependency_overrides, main.get_episode_service, lambda: service)
    probe = {"X-Lab-History-Timing": "1"}

    async def check() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://lab"
        ) as client:
            monkeypatch.setenv("AGENTLABYRINTH_WORKER_LAB", "1")
            uid = (await run_one(client, False))[2]
            path = f"/api/v1/episodes/{uid}"
            normal, timed = await asyncio.gather(client.get(path), client.get(path, headers=probe))
            assert "server-timing" not in normal.headers
            assert timed.json()["artifact"] == normal.json()["artifact"]
            assert history_phases(timed).keys() == set(PHASES + STORAGE)
            missing = await client.get(f"/api/v1/episodes/{uuid4()}", headers=probe)
            assert missing.status_code == 404 and "server-timing" not in missing.headers
            monkeypatch.delenv("AGENTLABYRINTH_WORKER_LAB")
            product = await client.get(path, headers=probe)
            assert product.status_code == 200 and "server-timing" not in product.headers

    try:
        asyncio.run(check())
    finally:
        assert service._sqlite_store
        service._sqlite_store.engine.dispose()


def test_diagnostics_never_mix_into_formal_comparison() -> None:
    with pytest.raises(ValueError, match="comparison"):
        asyncio.run(measure(8001, 32, 8, expected="thread", diagnose_history=True))
    with pytest.raises(ValueError, match="comparison"):
        check_round({"api": {}, "thread": {}, "queue": {"history_diagnostics": {}}})


@pytest.mark.parametrize("diagnose", [False, True])
def test_slowest_reads_keep_their_own_server_measurements(diagnose: bool) -> None:
    """The slowest HTTP requests have the shortest storage phase in this fixture."""
    warmup = str(uuid4())
    reads = 0 if diagnose else 1  # Only the probe (read zero) has no simulated latency.
    warmed = False
    clock = 0.0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal reads, clock
        if request.url.path == "/api/v1/meta":
            return httpx.Response(200, headers={"X-Worker-Lab": "thread"})
        assert request.url.path == f"/api/v1/episodes/{warmup}"
        assert request.headers.get("X-Lab-History-Timing") == ("1" if diagnose else None)
        trace = request.extensions.get("trace")
        assert (trace is not None) == (diagnose and reads > 0)
        if trace:
            await trace("http11.send_request_headers.started", {})
            await trace("http11.send_request_body.complete", {})
        # The preflight probe is deliberately excluded from all measured statistics.
        clock += reads
        if trace:
            await trace("http11.receive_response_headers.complete", {})
        timing = ", ".join(
            f"{name};dur={100 - reads if name == 'read' else 1}.000" for name in PHASES
        )
        timing += ", acquire;dur=0.000, fetch;dur=0.000, validate;dur=0.000"
        reads += 1
        artifact = dict(episode=dict(episode_id=warmup), evaluation=dict(success=True))
        headers = {"Server-Timing": timing} if diagnose else {}
        return httpx.Response(200, headers=headers, json={"artifact": artifact})

    async def run(*_: object) -> tuple[float, float, str, float]:
        nonlocal warmed
        if not warmed:
            warmed = True
            return 1, 1, warmup, 0
        async with asyncio.timeout(5):
            while reads < 101:
                await asyncio.sleep(0)
        return 1, 1, str(uuid4()), 0

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test")
    with (
        patch("scripts.benchmark_worker_lab.httpx.AsyncClient", return_value=client),
        patch("scripts.benchmark_worker_lab.run_one", run),
        patch("scripts.benchmark_worker_lab.perf_counter", side_effect=lambda: clock),
    ):
        report = asyncio.run(measure(8001, 1, 1, diagnose_history=diagnose))
    assert reads == 101
    assert report["read_start_lag_min_ms"] >= 0
    assert report["read_late_by_interval_count"] == 99
    assert report["read_start_lag_ms"][1] == 975
    # The 95th read finishes after 1 + ... + 95 seconds, due at 94 * 25 ms.
    assert report["read_from_due_p95_ms"] == 4_560_000 - 94 * 25
    assert report["read_p95_ms"] == 95_000
    if not diagnose:
        assert "history_diagnostics" not in report
        return
    result = report["history_diagnostics"]
    assert result["new_connections"] == 0
    assert result["connect_p95_ms"] is None
    assert result["slowest_five_mean_ms"]["outside_app"] == 97994
    assert result["phase_p95_ms"]["read"] == 94
    assert result["slowest_five_mean_ms"]["read"] == 2
    assert [row["index"] for row in result["samples_ms"]] == list(range(100))
