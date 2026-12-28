"""Offline size and recovery experiment. Never change the persisted checkpoint format."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import EpisodeService
from packages.environments.gridworld.environment import TASK_NAME
from packages.infrastructure.sqlite_episode_store import (
    RelationalEpisodeStore,
    _checked_payload,
    _serialized,
)


async def _frames() -> list[tuple[str, str]]:
    # Capture real safety points at the storage boundary without any physical writes.
    store = Mock()
    store.save = RelationalEpisodeStore.save.__get__(store)
    service = EpisodeService(
        artifacts_dir=Path("artifacts/offline-size-probe"), episode_store=store
    )
    request = CreateEpisodeRequest(
        suite="gridworld",
        task_id=TASK_NAME,
        provider="fake",
        model="fake-model",
        scenario="success",
    )
    final = await service._execute_gridworld_episode(request, None)
    points = [call.args[0] for call in store.save_checkpoint.call_args_list]
    if len(points) != 9 or len(final.events) != 59 or not final.evaluation.success:
        raise ValueError("Tutorial changed, check the comparison baseline")
    return [_serialized(frame) for frame in [*points, final]]


def _restore(parts: list[str], digest: str) -> str:
    if not parts:
        raise ValueError("Missing base")
    events = []
    for part in parts:
        frame = json.loads(part)
        events.extend(frame["events"])
    frame["events"] = events
    payload = json.dumps(frame, ensure_ascii=False)
    _checked_payload(payload, digest)
    return payload


def measure(frames: list[tuple[str, str]], interval: int) -> dict[str, int]:
    """Count UTF-8 bytes written and worst-case bytes read at any recovery point."""
    if interval < 1 or not frames:
        raise ValueError("Need frames and a positive snapshot interval")
    previous: list[object] = []
    chain: list[str] = []
    written = largest = 0
    for index, (payload, digest) in enumerate(frames):
        frame = json.loads(payload)
        events = frame["events"]
        if events[: len(previous)] != previous:
            raise ValueError("Divergent trace")
        if index % interval == 0:
            chain.clear()
        else:
            frame["events"] = events[len(previous) :]
        previous = events
        chain.append(json.dumps(frame, ensure_ascii=False))
        written += len(chain[-1].encode())
        largest = max(largest, sum(len(part.encode()) for part in chain))
        if _restore(chain, digest) != payload:
            raise ValueError("Reconstructed payload differs")
    return {"written_bytes": written, "max_restore_bytes": largest, "verified": len(frames)}


async def main() -> None:
    """Compare intervals on identical episodes, including the finished result."""
    for _ in range(5):
        frames = await _frames()
        print(json.dumps({n: measure(frames, n) for n in (1, 3, 5, 10)}))


if __name__ == "__main__":
    asyncio.run(main())
