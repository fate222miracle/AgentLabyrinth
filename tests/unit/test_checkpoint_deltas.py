"""Offline only. A missing or reordered event cannot pass the original frame digest."""

import asyncio
import json

import pytest

from scripts.benchmark_checkpoint_deltas import _frames, _restore, measure


def test_snapshot_interval_and_broken_chains() -> None:
    frames = asyncio.run(_frames())
    full = measure(frames, 1)
    mixed = measure(frames, 5)
    incremental = measure(frames, 10)
    assert full["written_bytes"] == sum(len(frame.encode()) for frame, _ in frames)
    assert incremental["written_bytes"] < mixed["written_bytes"] < full["written_bytes"]
    assert full["max_restore_bytes"] < mixed["max_restore_bytes"] < incremental["max_restore_bytes"]
    with pytest.raises(ValueError, match="Divergent"):
        measure(frames[::-1], 3)

    base = frames[0][0]
    part = json.loads(frames[1][0])
    part["events"] = part["events"][len(json.loads(base)["events"]) :]
    delta = json.dumps(part, ensure_ascii=False)
    assert _restore([base, delta], frames[1][1]) == frames[1][0]
    for chain in ([delta], [base, delta, delta], [delta, base]):
        with pytest.raises(ValueError, match="digest mismatch"):
            _restore(chain, frames[1][1])
