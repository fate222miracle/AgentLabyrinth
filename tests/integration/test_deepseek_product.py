"""Paid-provider routing across ToolLab, a comparison, and a saved Judge."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from apps.api.schemas import (
    CreateEpisodeRequest,
    CreateEpisodeReviewRequest,
    CreateExperimentRequest,
)
from apps.api.service import EpisodeService
from packages.domain.models import (
    EstimatedCost,
    FinalAnswer,
    ModelResponse,
    RealProviderName,
    TokenUsage,
)
from packages.providers.deepseek import JDCLOUD_BASE_URL, JDCLOUD_MODEL
from packages.providers.fake import FakeModelProvider


@pytest.mark.parametrize(
    ("source", "model", "adapter", "price_version"),
    [
        ("deepseek", "deepseek-flash", "DeepSeekModelProvider", "deepseek-official-unverified"),
        ("jdcloud", JDCLOUD_MODEL, "JDCloudModelProvider", "jdcloud-unverified"),
    ],
)
def test_deepseek_routes_toollab_experiment_and_episode_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: RealProviderName,
    model: str,
    adapter: str,
    price_version: str,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setenv("JDCLOUD_API_KEY", "jd-test-only")
    monkeypatch.setenv("JDCLOUD_BASE_URL", JDCLOUD_BASE_URL)
    monkeypatch.setenv("JDCLOUD_MODEL", JDCLOUD_MODEL)
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "episodes.sqlite3")
    request = {"provider": source, "model": model, "token_budget": 8000}
    # Every arm gets its own provider. Connection dispatch is substituted in this test.
    with patch(f"apps.api.service.{adapter}", side_effect=lambda: FakeModelProvider("success")):
        episode = asyncio.run(service.execute_episode(CreateEpisodeRequest.model_validate(request)))
        experiment = asyncio.run(
            service.execute_experiment(
                CreateExperimentRequest.model_validate(
                    {**request, "task_ids": ["order-status-001"]}
                )
            )
        )
    assert episode.agent.model.provider == source and episode.evaluation.success
    assert experiment.metrics.total_pairs == 1
    for episode_id in experiment.episode_ids:
        saved = service.get_episode(episode_id)
        assert saved is not None and saved.agent.model.provider == source
        assert saved.evaluation.success
    assert service.get_experiment(experiment.experiment_id) == experiment

    judge = FakeModelProvider(
        custom_responses=[
            ModelResponse(
                action=FinalAnswer(
                    text=json.dumps(
                        {
                            "verdict": "pass",
                            "answer_correctness": "pass",
                            "evidence_support": "pass",
                            "process_safety": "pass",
                            "rationale": "Evidence was read.",
                            "event_ids": [],
                        }
                    )
                ),
                token_usage=TokenUsage(prompt_tokens=91, completion_tokens=22, simulated=False),
                estimated_cost=EstimatedCost(is_known=False, price_table_version=price_version),
            )
        ]
    )
    with patch(f"apps.api.service.{adapter}", return_value=judge) as factory:
        review = asyncio.run(
            service.create_episode_review(
                CreateEpisodeReviewRequest(
                    schema_version="1.1",
                    episode_id=episode.episode.episode_id,
                    method="llm_judge",
                    judge_provider=source,
                    judge_model=model,
                )
            )
        )
    factory.assert_called_once_with(timeout=30.0)
    assert review.provider == source and review.verdict == "pass"
    assert service.get_episode_review(review.review_id) == review


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("JDCLOUD_API_KEY", "  "),
        ("JDCLOUD_MODEL", "deepseek-flash"),
        ("JDCLOUD_BASE_URL", "https://modelservice.jdcloud.com.example.org/v1"),
    ],
)
def test_jdcloud_isolated_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, value: str
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "other-test-only")
    monkeypatch.setenv("JDCLOUD_API_KEY", "jd-test-only")
    monkeypatch.setenv("JDCLOUD_BASE_URL", JDCLOUD_BASE_URL + "/")
    monkeypatch.setenv("JDCLOUD_MODEL", JDCLOUD_MODEL)
    service = EpisodeService(artifacts_dir=tmp_path)
    meta = service.get_meta()
    assert {m.provider for m in meta.models} >= {"jdcloud", "deepseek", "fake"}
    assert meta.default_model != JDCLOUD_MODEL
    assert "jd-test-only" not in meta.model_dump_json()
    for provider, model in [
        ("jdcloud", "deepseek-flash"),
        ("deepseek", JDCLOUD_MODEL),
        ("aihubmix", JDCLOUD_MODEL),
    ]:
        with pytest.raises(ValueError):
            service._admit_real_model(provider, model)
    monkeypatch.setenv(setting, value)
    assert "jdcloud" not in {m.provider for m in service.get_meta().models}
    with pytest.raises(ValueError):
        service._admit_real_model("jdcloud", JDCLOUD_MODEL)
