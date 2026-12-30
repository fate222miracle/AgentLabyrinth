"""Request-local timing for opt-in, isolated tutorial history reads only."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter_ns
from uuid import UUID

from packages.domain.models import EpisodeArtifact
from packages.infrastructure.sqlite_episode_store import EpisodeReadTiming, episode_read_timing


@dataclass(slots=True)
class HistoryTiming:
    entered: int = field(default_factory=perf_counter_ns)
    submitted: int = 0
    started: int = 0
    finished: int = 0
    resumed: int = 0
    storage: EpisodeReadTiming = field(default_factory=EpisodeReadTiming)

    async def read(
        self, load: Callable[[UUID], EpisodeArtifact | None], episode_id: UUID
    ) -> EpisodeArtifact | None:
        def run() -> EpisodeArtifact | None:
            self.started = perf_counter_ns()
            token = episode_read_timing.set(self.storage)
            try:
                return load(episode_id)
            finally:
                episode_read_timing.reset(token)
                self.finished = perf_counter_ns()

        self.submitted = perf_counter_ns()
        result = await asyncio.to_thread(run)
        self.resumed = perf_counter_ns()
        return result

    def server_timing(self) -> str:
        # Response available to the middleware, not yet sent over the wire.
        durations = {
            "dispatch": self.submitted - self.entered,
            "executor": self.started - self.submitted,
            "read": self.finished - self.started,
            "resume": self.resumed - self.finished,
            "response": perf_counter_ns() - self.resumed,
        }
        db = self.storage
        if (
            self.started
            <= db.entered
            <= db.connected
            <= db.fetched
            <= db.validated
            <= self.finished
        ):
            # Subintervals of read. Fetch includes releasing the SQL connection.
            durations.update(
                acquire=db.connected - db.entered,
                fetch=db.fetched - db.connected,
                validate=db.validated - db.fetched,
            )
        return ", ".join(f"{name};dur={ns / 1e6:.3f}" for name, ns in durations.items())
