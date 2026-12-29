"""Upstream catalog discovery must not block unrelated local API work."""

import asyncio
import json
import threading
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest

from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.domain.ports import ModelProviderError
from packages.providers.aihubmix import list_available_model_ids


def test_slow_catalog_check_leaves_event_loop_responsive(tmp_path: Path) -> None:
    """A real-model preflight waits off-loop, while an unrelated coroutine runs."""
    service = EpisodeService(artifacts_dir=tmp_path, live_model_catalog=True)
    entered = threading.Event()
    release = threading.Event()

    def slow_catalog() -> set[str]:
        entered.set()
        release.wait(timeout=1)
        return set()

    async def exercise() -> None:
        task = asyncio.create_task(
            service.execute_episode(
                CreateEpisodeRequest(provider="aihubmix", model="coding-glm-5.3-free")
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            started = monotonic()
            await asyncio.sleep(0.01)
            assert monotonic() - started < 0.2
            assert not task.done()
        finally:
            release.set()
        try:
            await task
        except ValueError as exc:
            assert "not visible" in str(exc)
        else:
            raise AssertionError("Unlisted model should be rejected before provider creation")

    with patch("apps.api.service.list_available_model_ids", side_effect=slow_catalog):
        asyncio.run(exercise())


def test_simultaneous_catalog_reads_use_one_upstream_lookup(tmp_path: Path) -> None:
    """Parallel metadata reads share one cached lookup, then return the same models."""
    service = EpisodeService(artifacts_dir=tmp_path, live_model_catalog=True)
    with patch(
        "apps.api.service.list_available_model_ids", return_value={"coding-glm-5.3-free"}
    ) as lookup:

        async def exercise() -> None:
            left, right = await asyncio.gather(
                asyncio.to_thread(service.get_meta), asyncio.to_thread(service.get_meta)
            )
            assert left.models == right.models

        asyncio.run(exercise())
    lookup.assert_called_once()


def test_catalog_failure_cache_expires_and_logs_no_exception_details(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A transient failure recovers after 30 seconds without leaking private errors."""
    service = EpisodeService(artifacts_dir=tmp_path, live_model_catalog=True)
    with (
        patch("apps.api.service.monotonic", side_effect=[100, 110, 131]),
        patch(
            "apps.api.service.list_available_model_ids",
            side_effect=[TimeoutError("private credential-like detail"), {"coding-glm-5.3-free"}],
        ) as lookup,
    ):
        assert service.get_meta().model_catalog_status == "unavailable"
        assert service.get_meta().model_catalog_status == "unavailable"
        recovered = service.get_meta()
    assert recovered.model_catalog_status == "live"
    assert any(model.id == "coding-glm-5.3-free" for model in recovered.models)
    assert lookup.call_count == 2
    assert "TimeoutError" in caplog.text
    assert "private credential-like detail" not in caplog.text


def test_catalog_timeout_has_sanitized_provider_code() -> None:
    """Use the same timeout code as model requests, with no upstream error text."""
    with (
        patch("packages.providers.aihubmix.get_aihubmix_api_key", return_value="test-only"),
        patch("urllib.request.urlopen", side_effect=TimeoutError("private detail")),
    ):
        with pytest.raises(ModelProviderError, match="REQUEST_TIMEOUT") as failure:
            list_available_model_ids()
    assert "private detail" not in str(failure.value)


@pytest.mark.parametrize("live", [False, True])
def test_bad_catalog_rows_do_not_hide_good_models_or_grant_exceptions(
    tmp_path: Path, live: bool, caplog: pytest.LogCaptureFixture
) -> None:
    models = tmp_path / "models.json"
    models.write_text(
        json.dumps(
            {
                "default_model": "bad-free",
                "models": [
                    {"id": "fake", "provider": "fake", "name": "Fake"},
                    None,
                    {"id": "bad-free", "provider": "aihubmix", "allow_catalog_missing": True},
                    {"id": "last-free", "provider": "aihubmix", "name": "Last"},
                ],
            }
        )
    )
    service = EpisodeService(artifacts_dir=tmp_path, models_path=models, live_model_catalog=live)
    with patch("apps.api.service.list_available_model_ids", return_value={"last-free"}) as lookup:
        meta = service.get_meta()
    assert lookup.call_count == int(live)
    assert "local_models" in meta.catalog_issues
    assert {"fake", "last-free"} <= {m.id for m in meta.models}
    assert meta.default_model in {m.id for m in meta.models}
    assert "bad-free" not in {m.id for m in meta.models}
    assert service._configured_model_ids() == {"last-free"}
    assert not service._configured_model_ids(catalog_optional=True)
    assert "bad-free" not in caplog.text


def test_missing_optional_suite_keeps_other_tasks_and_recovers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = EpisodeService(artifacts_dir=tmp_path)
    with patch.object(service.bfcl_java, "tasks", side_effect=[[], KeyError("private detail"), []]):
        normal = service.get_meta()
        partial = service.get_meta()
        recovered = service.get_meta()
    assert partial.catalog_issues == [*normal.catalog_issues, "bfcl_java_adapted"]
    assert partial.tasks == [t for t in normal.tasks if t.suite != "bfcl_java_adapted"]
    assert "bfcl_java_adapted" in caplog.text and "private detail" not in caplog.text
    assert recovered.tasks == normal.tasks
    assert recovered.catalog_issues == normal.catalog_issues
    assert "bfcl_java_adapted" not in recovered.catalog_issues


def test_broken_local_catalog_never_hides_offline_or_grants_configured_access(
    tmp_path: Path,
) -> None:
    models = tmp_path / "models.json"
    models.write_text('{"models": null}')
    service = EpisodeService(artifacts_dir=tmp_path, models_path=models, live_model_catalog=True)
    with patch("apps.api.service.list_available_model_ids", return_value=set()):
        meta = service.get_meta()
    assert "local_models" in meta.catalog_issues
    assert meta.default_model == "fake"
    assert any(m.id == "fake" and m.provider == "fake" for m in meta.models)
    assert not service._configured_model_ids()


def test_metadata_reports_independent_sources_without_private_details(tmp_path: Path) -> None:
    service = EpisodeService(artifacts_dir=tmp_path, models_path=tmp_path / "private.json")
    with (
        patch.object(service.bfcl, "tasks", side_effect=FileNotFoundError("private detail")),
        patch.object(service.bfcl_java, "tasks", side_effect=ValueError("private detail")),
    ):
        meta = service.get_meta()
    assert meta.catalog_issues == ["local_models", "bfcl_adapted", "bfcl_java_adapted"]
    assert meta.model_catalog_status == "static"
    assert "private detail" not in meta.model_dump_json()
    assert "private.json" not in meta.model_dump_json()
    assert meta.default_task in {task.id for task in meta.tasks}
