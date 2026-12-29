"""Environment-agnostic orchestration; business correctness belongs to Evaluator."""

from collections.abc import Callable
from time import perf_counter
from typing import cast

from packages.application.reference_pricing import official_reference_cost
from packages.application.trace import JsonTraceRecorder, content_hash
from packages.domain.models import (
    GRIDWORLD_ENVIRONMENT_VERSION,
    AgentSpec,
    EpisodeArtifact,
    EpisodeResult,
    EvaluationResult,
    EventType,
    RunConfig,
    TaskSpec,
    TerminationReason,
)
from packages.domain.ports import AgentRuntime, Environment, Evaluator
from packages.runtime.session import (
    CheckpointFailure,
    EpisodeSession,
    EpisodeSuspended,
    ResumableRuntime,
    SessionState,
)


async def run_episode(
    agent: AgentSpec,
    task: TaskSpec,
    config: RunConfig,
    runtime: AgentRuntime,
    environment: Environment,
    evaluator: Evaluator,
    *,
    recorder: JsonTraceRecorder | None = None,
    resume_state: SessionState | None = None,
    save_checkpoint: Callable[[SessionState], None] | None = None,
) -> EpisodeArtifact:
    """Run once, evaluate isolated copies, then append the sole final event."""
    # Freeze provenance before passing copies to extension implementations.
    agent, task, config = (
        agent.model_copy(deep=True),
        task.model_copy(deep=True),
        config.model_copy(deep=True),
    )
    if resume_state is not None and recorder is None:
        raise ValueError("Resume requires the original Trace recorder")
    recorder = recorder or JsonTraceRecorder(config)
    if recorder.run_config != config:
        raise ValueError("Checkpoint RunConfig mismatch")
    started = perf_counter()
    if resume_state is None:
        if recorder.events:
            raise ValueError("New episode must have an empty Trace")
        recorder.record(EventType.EPISODE_STARTED, 0, {"seed": config.seed})
    else:
        history = recorder.events
        if not history:
            raise ValueError("Resume requires an unfinished Trace")
        recorder.record(
            EventType.EPISODE_RESUMED,
            resume_state.budget.step_count,
            {"next_node": resume_state.next_node},
            parent_event_id=history[-1].event_id,
        )
    try:
        if resume_state is not None or save_checkpoint is not None:
            episode = await cast(ResumableRuntime, runtime).run_resumable(
                agent.model_copy(deep=True),
                task.model_copy(deep=True),
                environment,
                recorder,
                resume_state=resume_state,
                save_checkpoint=save_checkpoint,
            )
        else:
            episode = await runtime.run(
                agent.model_copy(deep=True), task.model_copy(deep=True), environment, recorder
            )
        if episode.episode_id != recorder.episode_id:
            raise ValueError("Runtime returned a foreign episode")
        evaluation = evaluator.evaluate(
            task.model_copy(deep=True), episode.model_copy(deep=True), recorder.events
        )
        if episode.termination_reason == TerminationReason.SUCCESS and not evaluation.success:
            episode = episode.model_copy(update={"termination_reason": TerminationReason.FAILED})
            evaluation = evaluation.model_copy(
                update={
                    "metrics": {
                        **evaluation.metrics,
                        "termination_reason": TerminationReason.FAILED.value,
                    }
                }
            )
        if episode.termination_reason != TerminationReason.SUCCESS and evaluation.success:
            evaluation = evaluation.model_copy(
                update={"success": False, "reason": "runtime_failed"}
            )
    except (CheckpointFailure, EpisodeSuspended):
        raise
    except Exception:
        if resume_state is not None or config.tool_transport == "mcp":
            raise
        # Last-resort containment. Runtime must normalize expected failures itself,
        # preserving usage and state. Never copy an unknown exception into Trace.
        events = recorder.events
        episode = EpisodeResult(
            episode_id=recorder.episode_id,
            termination_reason=TerminationReason.RUNTIME_ERROR,
            detail="unhandled_runtime_or_evaluator_error; usage_and_state_incomplete",
            step_count=max((event.step_index for event in events), default=0),
            model_call_count=sum(e.event_type == EventType.MODEL_REQUESTED for e in events),
            tool_call_count=sum(e.event_type == EventType.TOOL_STARTED for e in events),
            duration_ms=int((perf_counter() - started) * 1000),
            final_state={},
        )
        evaluation = EvaluationResult(
            evaluator_version="runner-containment-v1",
            success=False,
            reason="unhandled_runtime_or_evaluator_error",
            metrics={"usage_complete": False},
        )
    events = recorder.events
    if config.environment_version == GRIDWORLD_ENVIRONMENT_VERSION:
        public_state = EpisodeSession.last_recorded_public_state(events)
        episode = episode.model_copy(update={"final_state": public_state or {}})
    final = recorder.record(
        EventType.EPISODE_FINISHED,
        episode.step_count,
        {
            "termination_reason": episode.termination_reason.value,
            "success": evaluation.success,
            "detail": episode.detail,
        },
        parent_event_id=events[-1].event_id,
        duration_ms=int((perf_counter() - started) * 1000),
    )
    responded = sum(event.event_type == EventType.MODEL_RESPONDED for event in events)
    reference_cost = (
        official_reference_cost(agent.model.model, episode.token_usage)
        if agent.model.provider == "aihubmix"
        and episode.model_call_count > 0
        and responded == episode.model_call_count
        and evaluation.metrics.get("usage_complete") is not False
        else None
    )
    return EpisodeArtifact(
        agent=agent,
        task=task,
        run_config=config,
        config_hashes={
            "agent": content_hash(agent),
            "task": content_hash(task),
            "run_config": content_hash(config),
        },
        episode=episode,
        evaluation=evaluation,
        events=(*events, final),
        reference_cost=reference_cost,
    )
