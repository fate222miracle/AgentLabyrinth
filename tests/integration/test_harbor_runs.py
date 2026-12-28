"""Exercise the local offline runner through its API and on-disk checkpoints."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api import harbor
from apps.api.main import app
from packages.environments.harbor import NAMES, Voyage, example_intents


def test_offline_launch_is_idempotent_and_publishes_a_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REPLAYS", str(tmp_path))
    monkeypatch.setattr(harbor, "sleep", lambda _: None)
    run_id = uuid4()
    route = "/api/v1/harbor/runs"
    with TestClient(app) as client:
        response = client.post(route, json={"start_id": str(run_id), "mode": "offline"})
        assert response.status_code == 202
        assert response.json()["status"] == "queued"
        archive = tmp_path / f"run-{run_id}.html"
        before = archive.stat().st_mtime_ns
        again = client.post(route, json={"start_id": str(run_id), "mode": "offline"})
        assert again.status_code == 202
        read = client.get(f"{route}/{run_id}").json()
        assert len(read["public_frames"]) == 9
        assert read["public_frames"][0]["events"][0]["name"] == "尤诺"
        assert "orders" not in read and "owner" not in read
        assert again.json() == {key: value for key, value in read.items() if key != "public_frames"}
        assert again.json()["confirmed_shifts"] == 9
        assert archive.stat().st_mtime_ns == before
        assert (
            client.post(route, json={"start_id": str(uuid4()), "mode": "real"}).status_code == 422
        )
        assert client.get(f"{route}/{uuid4()}").status_code == 404


def test_failed_and_interrupted_runs_retain_confirmed_shifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REPLAYS", str(tmp_path))
    attempts = 0

    def fail_third(_: float) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            raise RuntimeError("simulated interruption before settlement")

    monkeypatch.setattr(harbor, "sleep", fail_third)
    run_id = uuid4()
    route = "/api/v1/harbor/runs"
    with TestClient(app) as client:
        assert (
            client.post(route, json={"start_id": str(run_id), "mode": "offline"}).status_code == 202
        )
        failed = client.get(f"{route}/{run_id}").json()
        assert failed["status"] == "failed" and failed["confirmed_shifts"] == 2
        assert not (tmp_path / f"run-{run_id}.json").exists()
        orphan = harbor._load(tmp_path, run_id)
        orphan.status, orphan.owner = "running", uuid4()
        harbor._save(tmp_path, orphan)
        read = client.get(f"{route}/{run_id}").json()
        assert read["status"] == "interrupted"
        assert read["confirmed_shifts"] == 2 and read["last_notices"] == failed["last_notices"]
        assert len(read["public_frames"]) == 2
        assert attempts == 3
        archive_list = client.get(route).json()
        assert [item["id"] for item in archive_list["runs"]] == [str(run_id)]
        assert (tmp_path / "progress" / f"{run_id}.json").is_file()
        queued = client.post(f"{route}/{run_id}/resume")
        assert queued.status_code == 202
        assert queued.json()["status"] == "queued" and queued.json()["confirmed_shifts"] == 2
        completed = client.get(f"{route}/{run_id}").json()
        assert completed["status"] == "completed" and completed["confirmed_shifts"] == 9
        assert harbor._load(tmp_path, run_id).frames[:2] == orphan.frames
        saved = json.loads((tmp_path / f"run-{run_id}.json").read_text(encoding="utf-8"))
        assert saved["teamCoins"] == 52 and all(ship["delivered"] for ship in saved["shipments"])
        assert client.post(f"{route}/{run_id}/resume").json() == {
            key: value for key, value in completed.items() if key != "public_frames"
        }
        assert client.get(route).json()["runs"] == []
        assert attempts == 10


def test_resume_leaves_unverifiable_saved_frames_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REPLAYS", str(tmp_path))
    run_id = uuid4()
    harbor._save(
        tmp_path,
        harbor.HarborSnapshot(
            id=run_id, owner=uuid4(), status="running", frames=[{"notices": ["不一致的快照"]}]
        ),
    )
    route = "/api/v1/harbor/runs"
    checkpoint = tmp_path / "progress" / f"{run_id}.json"
    before = checkpoint.read_bytes()
    corrupt = uuid4()
    (checkpoint.parent / f"{corrupt}.json").write_text("{", encoding="utf-8")
    with TestClient(app) as client:
        listing = client.get(route).json()
        assert listing["unreadable_count"] == 1
        assert len(listing["runs"]) == 1
        assert client.post(f"{route}/{run_id}/resume").status_code == 409
        assert checkpoint.read_bytes() == before
        assert not (tmp_path / f"run-{run_id}.json").exists()


@pytest.mark.parametrize("extension", ["html", "json"])
def test_new_run_preserves_partial_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_HARBOR_REPLAYS", str(tmp_path))
    run_id = uuid4()
    archive = tmp_path / f"run-{run_id}.{extension}"
    archive.write_bytes(b"original")
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/harbor/runs", json={"start_id": str(run_id), "mode": "offline"}
        )
    assert response.status_code == 409
    assert archive.read_bytes() == b"original"
    assert not harbor._checkpoint(tmp_path, run_id).exists()


def test_archive_preserves_dialogue_with_angle_bracket(tmp_path: Path) -> None:
    voyage = Voyage()
    dialogue = "1 < 2"
    for shift, intent in enumerate(example_intents()):
        if shift == 0:
            intent[NAMES[0]]["say"] = dialogue
        voyage.settle(shift, intent)
    state = harbor.HarborSnapshot(id=uuid4(), owner=uuid4())
    harbor._publish(tmp_path, state, voyage, "<!--REPLAY-->")
    encoded = (tmp_path / f"run-{state.id}.html").read_text(encoding="utf-8")
    assert r"1 \u003c 2" in encoded
    assert json.loads(encoded)["frames"][0]["events"][0]["say"] == dialogue
