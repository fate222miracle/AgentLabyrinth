"""Local, atomic episode checkpoints for the currently supported environments."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from packages.application.runner import run_episode
from packages.application.trace import (
    JsonTraceRecorder,
    content_hash,
    read_artifact,
    sanitize,
    write_artifact,
    write_text_atomically,
)
from packages.domain.models import AgentSpec, EpisodeArtifact, RunConfig, TaskSpec, TraceEvent
from packages.domain.ports import AgentRuntime, Environment, Evaluator
from packages.runtime.session import CheckpointFailure, SessionState

CHECKPOINT_ENVIRONMENTS = frozenset(
    {
        "tool-lab-m0-v1",
        "tool-lab-mcp-v1",
        "tool-lab-approval-v1",
        "bfcl-adapted-single-call-v1",
        "gridworld-key-door-v1",
    }
)


class EpisodeCheckpoint(BaseModel):
    """Complete portable state needed to continue one unfinished Episode."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    episode_id: UUID
    agent: AgentSpec
    task: TaskSpec
    run_config: RunConfig
    config_hashes: dict[str, str]
    fake_scenario: str | None = None
    events: tuple[TraceEvent, ...]
    session: SessionState

    def _validate_metadata(self) -> None:
        if self.run_config.environment_version not in CHECKPOINT_ENVIRONMENTS:
            raise ValueError("Checkpoint environment is unsupported")
        expected = {
            "agent": content_hash(self.agent),
            "task": content_hash(self.task),
            "run_config": content_hash(self.run_config),
        }
        if self.config_hashes != expected:
            raise ValueError("Checkpoint provenance mismatch")
        if not self.events or self.events[-1].step_index != self.session.budget.step_count:
            raise ValueError("Checkpoint Trace and budget mismatch")

    def validate_integrity(self) -> None:
        """Check a safety point without rebuilding a live recorder."""
        self._validate_metadata()
        JsonTraceRecorder.validate_history(self.episode_id, self.events)

    def validated_recorder(self) -> JsonTraceRecorder:
        """Restore a recorder with its own independent copy of the checked events."""
        self._validate_metadata()
        return JsonTraceRecorder(self.run_config, self.episode_id, self.events)


class EpisodeStore(Protocol):
    """Persistence port for one authoritative Episode record."""

    def save(
        self,
        state: SessionState,
        agent: AgentSpec,
        task: TaskSpec,
        config: RunConfig,
        recorder: JsonTraceRecorder,
        fake_scenario: str | None = None,
    ) -> None: ...

    def save_checkpoint(self, checkpoint: EpisodeCheckpoint) -> None: ...

    def load_checkpoint(self, episode_id: UUID) -> EpisodeCheckpoint: ...

    def save_completed(
        self, artifact: EpisodeArtifact, *, fake_scenario: str | None = None
    ) -> None: ...

    def load_completed(self, episode_id: UUID) -> EpisodeArtifact | None: ...


def build_checkpoint(
    state: SessionState,
    agent: AgentSpec,
    task: TaskSpec,
    config: RunConfig,
    recorder: JsonTraceRecorder,
    fake_scenario: str | None = None,
) -> EpisodeCheckpoint:
    """Build and validate the portable safety point shared by all adapters."""
    checkpoint = EpisodeCheckpoint(
        episode_id=recorder.episode_id,
        agent=agent,
        task=task,
        run_config=config,
        config_hashes={
            "agent": content_hash(agent),
            "task": content_hash(task),
            "run_config": content_hash(config),
        },
        fake_scenario=fake_scenario,
        events=recorder.events,
        session=state,
    )
    checkpoint.validate_integrity()
    return checkpoint


class CheckpointStore:
    """Write each complete state by replacing one local JSON file atomically."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path(self, episode_id: UUID) -> Path:
        """Resolve a validated UUID below the checkpoint directory."""
        return self.directory / f"{episode_id}.json"

    def save(
        self,
        state: SessionState,
        agent: AgentSpec,
        task: TaskSpec,
        config: RunConfig,
        recorder: JsonTraceRecorder,
        fake_scenario: str | None = None,
    ) -> None:
        """Persist the runtime and matching Trace as one versioned JSON document."""
        checkpoint = build_checkpoint(state, agent, task, config, recorder, fake_scenario)
        self.save_checkpoint(checkpoint)

    def save_checkpoint(self, checkpoint: EpisodeCheckpoint) -> None:
        """Persist one already validated safety point."""
        checkpoint.validate_integrity()
        safe = sanitize(checkpoint.model_dump(mode="json"))
        serialized = json.dumps(safe, ensure_ascii=False, indent=2) + "\n"
        EpisodeCheckpoint.model_validate_json(serialized)
        target = self.path(checkpoint.episode_id)
        write_text_atomically(target, serialized)

    def load(self, episode_id: UUID) -> EpisodeCheckpoint:
        """Fail closed on corrupt or foreign checkpoints."""
        checkpoint = EpisodeCheckpoint.model_validate_json(
            self.path(episode_id).read_text(encoding="utf-8")
        )
        if checkpoint.episode_id != episode_id:
            raise ValueError("Foreign episode checkpoint")
        checkpoint.validate_integrity()
        return checkpoint

    def load_checkpoint(self, episode_id: UUID) -> EpisodeCheckpoint:
        """Implement the shared Episode storage port."""
        return self.load(episode_id)

    def save_completed(
        self, artifact: EpisodeArtifact, *, fake_scenario: str | None = None
    ) -> None:
        """Write the final artifact and retire its superseded safety point."""
        del fake_scenario
        episode_id = artifact.episode.episode_id
        write_artifact(artifact, self.directory.parent / f"{episode_id}.json")
        self.path(episode_id).unlink(missing_ok=True)

    def load_completed(self, episode_id: UUID) -> EpisodeArtifact | None:
        """Read a final artifact and reject conflicting retained safety points."""
        return read_completed_episode(episode_id, self.directory.parent)


async def run_checkpointed_episode(
    agent: AgentSpec,
    task: TaskSpec,
    config: RunConfig,
    runtime: AgentRuntime,
    environment: Environment,
    evaluator: Evaluator,
    artifacts_dir: Path,
    fake_scenario: str | None = None,
    on_event: Callable[[TraceEvent], None] | None = None,
    episode_id: UUID | None = None,
    store: EpisodeStore | None = None,
) -> EpisodeArtifact:
    """Run one supported episode with durable safe points and a final artifact."""
    if config.environment_version not in CHECKPOINT_ENVIRONMENTS:
        raise ValueError("Checkpoint environment is unsupported")
    durable_events = config.tool_transport == "mcp" and on_event is not None
    recorder = JsonTraceRecorder(
        config, episode_id=episode_id, on_event=None if durable_events else on_event
    )
    published = 0

    def publish_saved() -> None:
        nonlocal published
        if durable_events and on_event is not None:
            for event in recorder.events_since(published):
                on_event(event)
                published += 1

    active_store = store or CheckpointStore(artifacts_dir / "checkpoints")

    def save(state: SessionState) -> None:
        active_store.save(state, agent, task, config, recorder, fake_scenario)
        publish_saved()

    artifact = await run_episode(
        agent,
        task,
        config,
        runtime,
        environment,
        evaluator,
        recorder=recorder,
        save_checkpoint=save,
    )
    try:
        active_store.save_completed(artifact, fake_scenario=fake_scenario)
    except Exception as exc:
        if config.tool_transport == "mcp":
            raise CheckpointFailure("Could not persist completed GridWorld MCP episode") from exc
        raise
    publish_saved()
    return artifact


def read_completed_episode(episode_id: UUID, artifacts_dir: Path) -> EpisodeArtifact | None:
    """Reuse complete owned results; reject conflicts with a saved safe point."""
    artifact_path = artifacts_dir / f"{episode_id}.json"
    if not artifact_path.is_file():
        return None
    artifact = read_artifact(artifact_path)
    validate_completed_episode(artifact, episode_id)
    store = CheckpointStore(artifacts_dir / "checkpoints")
    if store.path(episode_id).is_file():
        checkpoint = store.load(episode_id)
        expected = {
            "agent": content_hash(artifact.agent),
            "task": content_hash(artifact.task),
            "run_config": content_hash(artifact.run_config),
        }
        if (
            artifact.agent != checkpoint.agent
            or artifact.task != checkpoint.task
            or artifact.run_config != checkpoint.run_config
            or artifact.config_hashes != expected
            or artifact.config_hashes != checkpoint.config_hashes
        ):
            raise ValueError("Completed episode provenance mismatch")
    return artifact


def validate_completed_episode(artifact: EpisodeArtifact, episode_id: UUID) -> None:
    """Reject foreign, modified, or structurally invalid final Episode payloads."""
    if artifact.episode.episode_id != episode_id or any(
        event.episode_id != episode_id for event in artifact.events
    ):
        raise ValueError("Completed episode ID mismatch")
    expected = {
        "agent": content_hash(artifact.agent),
        "task": content_hash(artifact.task),
        "run_config": content_hash(artifact.run_config),
    }
    if artifact.config_hashes != expected:
        raise ValueError("Completed episode provenance mismatch")
    events = artifact.events
    if (
        not events
        or events[0].event_type.value != "EPISODE_STARTED"
        or events[0].parent_event_id is not None
        or events[-1].event_type.value != "EPISODE_FINISHED"
        or len({event.event_id for event in events}) != len(events)
        or any(event.event_type.value == "EPISODE_FINISHED" for event in events[:-1])
        or any(
            current.parent_event_id != previous.event_id or current.step_index < previous.step_index
            for previous, current in zip(events, events[1:], strict=False)
        )
    ):
        raise ValueError("Completed episode Trace invalid")


async def resume_checkpointed_episode(
    episode_id: UUID,
    runtime: AgentRuntime,
    environment: Environment,
    evaluator: Evaluator,
    artifacts_dir: Path,
    store: EpisodeStore | None = None,
) -> EpisodeArtifact:
    """Continue one unfinished run, or return its existing final artifact."""
    active_store = store or CheckpointStore(artifacts_dir / "checkpoints")
    completed = active_store.load_completed(episode_id)
    if completed is not None:
        return completed
    checkpoint = active_store.load_checkpoint(episode_id)
    recorder = checkpoint.validated_recorder()
    artifact = await run_episode(
        checkpoint.agent,
        checkpoint.task,
        checkpoint.run_config,
        runtime,
        environment,
        evaluator,
        recorder=recorder,
        resume_state=checkpoint.session,
        save_checkpoint=lambda state: active_store.save(
            state,
            checkpoint.agent,
            checkpoint.task,
            checkpoint.run_config,
            recorder,
            checkpoint.fake_scenario,
        ),
    )
    active_store.save_completed(artifact, fake_scenario=checkpoint.fake_scenario)
    return artifact
