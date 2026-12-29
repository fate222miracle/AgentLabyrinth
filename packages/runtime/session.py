"""Framework-independent episode operations shared by both runtime schedulers."""

import asyncio
import json
from collections.abc import Callable
from time import perf_counter
from typing import Literal, Protocol, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
)

from packages.domain.models import (
    GRIDWORLD_ACTION_PROMPT_VERSION,
    GRIDWORLD_ENVIRONMENT_VERSION,
    GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION,
    GRIDWORLD_GALLERY_STRUCTURED_PROMPT_VERSION,
    GRIDWORLD_GALLERY_TEXT_PROMPT_VERSION,
    AgentSpec,
    ContextPolicy,
    EpisodeResult,
    EstimatedCost,
    EventType,
    FinalAnswer,
    Message,
    PlanItem,
    ReflectionNote,
    TaskSpec,
    TerminationReason,
    TokenUsage,
    ToolCall,
    ToolCallBatch,
    ToolSchema,
    TraceEvent,
    validate_plan,
)
from packages.domain.ports import (
    Environment,
    ModelProvider,
    ModelProviderError,
    ToolValidator,
    TraceRecorder,
)
from packages.environments.gridworld.mcp_environment import MCPGridWorldEnvironment
from packages.runtime.context import ContextHistoryError, _json_bytes, project_context
from packages.runtime.handwritten.budget import BudgetState, BudgetTracker
from packages.tools.registry import DefaultToolValidator, ToolRegistry, ValidationResult

NextNode = Literal["model", "reflect", "validate", "execute", "approval", "gridworld_mcp", "end"]

PLANNING_TOOL = "update_plan"
REFLECTION_KEY = "_agentlabyrinth_reflection"
GRIDWORLD_STRUCTURED_PROMPTS = {
    GRIDWORLD_GALLERY_STRUCTURED_PROMPT_VERSION,
    GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION,
}


def _unique_action_fields(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON action field")
    return fields


def _structured_gridworld_action(text: str, call_id: str) -> ToolCall | None:
    try:
        fields = json.loads(text, object_pairs_hook=_unique_action_fields)
        if not isinstance(fields, dict) or set(fields) != {"name", "arguments"}:
            return None
        return ToolCall.model_validate({"call_id": call_id, **fields}, strict=True)
    except (ValueError, RecursionError):
        return None


class PendingApproval(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    action: ToolCall
    binding: dict[str, JsonValue]
    phase: Literal["preparing", "waiting"] = "preparing"
    expires_at: str | None = None


class PendingGridWorldAction(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    action: ToolCall
    attempts: int = Field(default=0, ge=0, le=3)


class SessionState(BaseModel):
    """Portable state saved only at a model boundary or after termination."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    schema_version: Literal["1.0", "1.1", "1.2", "1.3", "1.4", "1.5"] = "1.0"
    next_node: Literal["model", "reflect", "execute", "approval", "gridworld_mcp", "end"]
    pending_gridworld_action: PendingGridWorldAction | None = None
    pending_approval: PendingApproval | None = None
    pending_calls: tuple[ToolCall, ...] = ()
    messages: tuple[Message, ...]
    seen_call_ids: tuple[str, ...]
    retried: bool
    budget: BudgetState
    last_state: dict[str, JsonValue]
    termination_reason: TerminationReason
    detail: str
    elapsed_ms: int = Field(ge=0)
    plan: tuple[PlanItem, ...] = ()
    reflection_used: bool = False
    reflection_sources: tuple[UUID, ...] = ()
    reflection_note: ReflectionNote | None = None
    reflection_overlay_pending: bool = False

    @model_validator(mode="after")
    def validate_pending(self) -> "SessionState":
        """Bind batch and plan revisions to their additive safe points."""
        pending_mcp = self.pending_gridworld_action
        if (pending_mcp is not None) != (self.next_node == "gridworld_mcp"):
            raise ValueError("GridWorld MCP safe point must carry its pending action")
        if pending_mcp is not None and (
            self.schema_version != "1.5" or self.pending_calls or self.pending_approval is not None
        ):
            raise ValueError("GridWorld MCP requires isolated SessionState 1.5")
        if self.pending_approval is not None and (
            (self.pending_approval.phase == "waiting")
            != (self.pending_approval.expires_at is not None)
        ):
            raise ValueError("Confirmed approval requires its fixed deadline")
        if (self.pending_approval is not None) != (self.next_node == "approval"):
            raise ValueError("Approval safe point must carry its pending action")
        if self.pending_approval is not None and (
            self.schema_version != "1.4" or self.pending_calls
        ):
            raise ValueError("Approval requires isolated SessionState 1.4")
        if self.schema_version == "1.4" and (self.plan or self.reflection_used):
            raise ValueError("Approval pilot does not support planning or reflection")
        if (self.pending_calls or self.next_node == "execute") and self.schema_version not in (
            "1.1",
            "1.2",
        ):
            raise ValueError("Pending batch requires SessionState schema 1.1")
        if self.plan and self.schema_version not in ("1.2", "1.3"):
            raise ValueError("Saved plan requires SessionState schema 1.2")
        if self.plan:
            validate_plan(self.plan)
        if self.next_node == "execute" and not self.pending_calls:
            raise ValueError("Execute checkpoint requires pending calls")
        if self.next_node == "model" and self.pending_calls:
            raise ValueError("Incomplete batch cannot call model")
        reflection_state = bool(
            self.reflection_used
            or self.reflection_sources
            or self.reflection_note
            or self.reflection_overlay_pending
            or self.next_node == "reflect"
        )
        if reflection_state and self.schema_version != "1.3":
            raise ValueError("Saved reflection requires SessionState schema 1.3")
        if self.next_node == "reflect" and len(self.reflection_sources) != 2:
            raise ValueError("Reflection checkpoint requires two source events")
        if self.reflection_overlay_pending and self.reflection_note is None:
            raise ValueError("Reflection overlay requires a validated note")
        if self.reflection_note is not None and not self.reflection_used:
            raise ValueError("Reflection note must be marked consumed")
        return self

    @model_serializer(mode="wrap")
    def serialize_state(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        """Keep original single-action and batch safe points unchanged."""
        result: dict[str, object] = handler(self)
        if self.schema_version != "1.4":
            result.pop("pending_approval", None)
        if self.schema_version != "1.5":
            result.pop("pending_gridworld_action", None)
        if self.schema_version == "1.0":
            result.pop("pending_calls", None)
        if not self.plan:
            result.pop("plan", None)
        if self.schema_version != "1.3":
            for key in (
                "reflection_used",
                "reflection_sources",
                "reflection_note",
                "reflection_overlay_pending",
            ):
                result.pop(key, None)
        return result


class CheckpointFailure(RuntimeError):
    """A failed durable write must abort instead of yielding a false completed run."""


class EpisodeSuspended(RuntimeError):
    """A durably saved wait, never a final runtime failure."""

    def __init__(self, state: SessionState) -> None:
        self.state = state
        super().__init__("Episode awaiting explicit continuation")


class ResumableRuntime(Protocol):
    """Opt-in continuation surface; the original Runtime Port stays compatible."""

    async def run_resumable(
        self,
        agent: AgentSpec,
        task: TaskSpec,
        environment: Environment,
        recorder: TraceRecorder,
        *,
        resume_state: SessionState | None = None,
        save_checkpoint: Callable[[SessionState], None] | None = None,
    ) -> EpisodeResult: ...


class EpisodeSession:
    """Own one episode's mutable state; operations never schedule their next call."""

    def __init__(
        self,
        agent: AgentSpec,
        task: TaskSpec,
        environment: Environment,
        recorder: TraceRecorder,
        provider: ModelProvider,
        validator: ToolValidator | None,
    ) -> None:
        self.started = perf_counter()
        self.agent, self.task = agent, task
        self.environment, self.recorder, self.provider = environment, recorder, provider
        self.is_gridworld = recorder.run_config.environment_version == GRIDWORLD_ENVIRONMENT_VERSION
        self.gridworld_mcp = recorder.run_config.tool_transport == "mcp"
        self.gridworld_text_correction_limit = 0
        if self.is_gridworld and agent.model.provider == "aihubmix":
            self.gridworld_text_correction_limit = {
                GRIDWORLD_ACTION_PROMPT_VERSION: 1,
                GRIDWORLD_GALLERY_TEXT_PROMPT_VERSION: 3,
                GRIDWORLD_GALLERY_STRUCTURED_PROMPT_VERSION: 3,
                GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION: 3,
            }.get(agent.prompt_version, 0)
        simulated = agent.model.provider == "fake"
        self.unknown_price_version = (
            "jdcloud-unverified"
            if agent.model.provider in ("deepseek", "jdcloud")
            and agent.model.model.startswith("jdcloud/")
            else "deepseek-official-unverified"
            if agent.model.provider == "deepseek"
            else "aihubmix-free-unverified"
        )
        self.budget = BudgetTracker(
            agent.budget,
            task,
            is_simulated=simulated,
            price_table_version="fake-zero-v1" if simulated else self.unknown_price_version,
            stop_at_token_limit=self.is_gridworld,
        )
        self.messages: list[Message] = []
        self.plan: tuple[PlanItem, ...] = ()
        self.planning_enabled = agent.planning is not None
        self.reflection_enabled = agent.reflection is not None
        self.reflection_used = False
        self.reflection_sources: tuple[UUID, ...] = ()
        self.reflection_note: ReflectionNote | None = None
        self.reflection_overlay_pending = False
        self._last_success: tuple[str, str, tuple[str, ...], UUID] | None = None
        self.action: ToolCall | None = None
        self.batch_calls: tuple[ToolCall, ...] = ()
        self.pending_gridworld_action: PendingGridWorldAction | None = None
        self.pending_approval: PendingApproval | None = None
        self.saved_state: SessionState | None = None
        self.pending_calls: list[ToolCall] = []
        self.seen_call_ids: set[str] = set()
        self.retried = False
        self.last_state: dict[str, JsonValue] = {}
        self.public_state_snapshot: dict[str, JsonValue] = {}
        self.termination_reason = TerminationReason.FAILED
        self.detail = "loop_terminated_without_submission"
        events = recorder.events
        self.parent_event_id = events[-1].event_id if events else None

        env_validator = getattr(environment, "_validator", None)
        env_registry = getattr(environment, "_registry", None)
        self.validator = validator
        if self.validator is None:
            if isinstance(env_validator, DefaultToolValidator):
                self.validator = env_validator
            elif isinstance(env_registry, ToolRegistry):
                self.validator = DefaultToolValidator(env_registry)

    def record(
        self,
        event_type: EventType,
        payload: dict[str, JsonValue],
        *,
        token_usage: TokenUsage | None = None,
        estimated_cost: EstimatedCost | None = None,
    ) -> TraceEvent:
        """Append one canonical event linked to the preceding event."""
        event = self.recorder.record(
            event_type,
            self.budget.step_count,
            payload,
            parent_event_id=self.parent_event_id,
            token_usage=token_usage,
            estimated_cost=estimated_cost,
        )
        self.parent_event_id = event.event_id
        return event

    def checkpoint(self, next_node: NextNode, save: Callable[[SessionState], None] | None) -> None:
        """Persist only after a complete observation or tool/model outcome."""
        if save is None or (
            next_node not in ("model", "end", "approval", "gridworld_mcp")
            and next_node != "reflect"
            and not (next_node == "execute" and self.pending_calls)
        ):
            return
        state = SessionState(
            schema_version=(
                "1.5"
                if self.gridworld_mcp
                else "1.4"
                if self.pending_approval
                else "1.3"
                if self.reflection_enabled
                else "1.2"
                if self.plan
                else "1.1"
                if self.pending_calls
                else "1.0"
            ),
            next_node=next_node,
            pending_gridworld_action=self.pending_gridworld_action,
            pending_approval=self.pending_approval,
            pending_calls=tuple(self.pending_calls),
            messages=tuple(self.messages),
            seen_call_ids=tuple(sorted(self.seen_call_ids)),
            retried=self.retried,
            budget=self.budget.snapshot(),
            last_state=self.last_state,
            termination_reason=self.termination_reason,
            detail=self.detail,
            elapsed_ms=int((perf_counter() - self.started) * 1000),
            plan=self.plan,
            reflection_used=self.reflection_used,
            reflection_sources=self.reflection_sources,
            reflection_note=self.reflection_note,
            reflection_overlay_pending=self.reflection_overlay_pending,
        )
        try:
            save(state)
            self.saved_state = state
        except Exception as exc:
            raise CheckpointFailure("Could not persist episode checkpoint") from exc

    def restore(self, state: SessionState) -> NextNode:
        """Restore the environment and counters before scheduling any new action."""
        if state.plan and not self.planning_enabled:
            raise ValueError("Saved plan requires a planning agent")
        if state.schema_version == "1.3" and not self.reflection_enabled:
            raise ValueError("Saved reflection requires a reflection agent")
        if self.gridworld_mcp != (state.schema_version == "1.5"):
            raise ValueError("GridWorld MCP checkpoint revision does not match its transport")
        self._restore_plan(state)
        self.environment.reset(self.task, self.recorder.run_config.seed)
        self.environment.restore(state.last_state)
        restored_private = self._validated_state(self.environment.snapshot())
        if restored_private != state.last_state:
            raise ValueError("Environment checkpoint mismatch")
        restored_public = self._validated_state(self.environment.public_state())
        if self.is_gridworld:
            recorded_public = self.last_recorded_public_state(self.recorder.events)
            if recorded_public is not None and restored_public != recorded_public:
                raise ValueError("Restored public state differs from the saved Trace prefix")
        self.budget.restore(state.budget)
        self.messages = list(state.messages)
        self.plan = tuple(state.plan)
        self.reflection_used = state.reflection_used
        self.reflection_sources = state.reflection_sources
        self.reflection_note = state.reflection_note
        self.reflection_overlay_pending = state.reflection_overlay_pending
        self.seen_call_ids = set(state.seen_call_ids)
        if len(self.seen_call_ids) != len(state.seen_call_ids):
            raise ValueError("Duplicate tool call ID in checkpoint")
        self.retried = state.retried
        self.pending_gridworld_action = state.pending_gridworld_action
        if self.gridworld_mcp:
            self._restore_gridworld_mcp(state)
        self.pending_approval = state.pending_approval
        if self.pending_approval is not None:
            self.action = self.pending_approval.action
            expected = self.environment.prepare_approval(self.action, self.recorder.episode_id)  # type: ignore[attr-defined]
            if expected != self.pending_approval.binding:
                raise ValueError("Saved approval binding mismatch")
        self.pending_calls = list(state.pending_calls)
        if self.pending_calls and state.next_node == "execute":
            self._restore_batch(state)
        self.last_state = restored_private
        self.public_state_snapshot = restored_public
        self.termination_reason = state.termination_reason
        self.detail = state.detail
        self.started = perf_counter() - state.elapsed_ms / 1000
        events = self.recorder.events
        self.parent_event_id = events[-1].event_id if events else None
        self._restore_reflection()
        return state.next_node

    def _restore_gridworld_mcp(self, state: SessionState) -> None:
        """Check the confirmed prefix and pending call against the persisted Trace."""
        events = self.recorder.events
        proposals = {
            event.payload.get("call_id"): event.payload
            for event in events
            if event.event_type == EventType.TOOL_CALL_PROPOSED
            and isinstance(event.payload.get("call_id"), str)
        }
        confirmed: list[JsonValue] = []
        for event in events:
            if event.event_type != EventType.TOOL_SUCCEEDED:
                continue
            call_id = event.payload.get("call_id")
            proposal = proposals.get(call_id) if isinstance(call_id, str) else None
            if proposal is None:
                raise ValueError("GridWorld MCP confirmation has no proposal")
            confirmed.append(
                ToolCall(
                    call_id=str(call_id),
                    name=str(proposal["name"]),
                    arguments=self._validated_state(proposal["arguments"]),
                ).model_dump(mode="json")
            )
        if confirmed != state.last_state.get("confirmed_actions"):
            raise ValueError("GridWorld MCP confirmed actions differ from Trace")

        pending = state.pending_gridworld_action
        if pending is None:
            return
        action = pending.action
        matching = [event for event in events if event.payload.get("call_id") == action.call_id]
        attempts = [
            event.payload
            for event in matching
            if event.event_type == EventType.GRIDWORLD_MCP_ATTEMPT
        ]
        if (
            proposals.get(action.call_id)
            != {"call_id": action.call_id, "name": action.name, "arguments": action.arguments}
            or action.call_id not in self.seen_call_ids
            or self._inspect(action).error_code is not None
            or sum(event.event_type == EventType.TOOL_STARTED for event in matching) != 1
            or any(event.event_type == EventType.TOOL_SUCCEEDED for event in matching)
            or state.budget.tool_call_count != len(confirmed) + 1
            or attempts
            != [
                {"call_id": action.call_id, "attempt": attempt, "confirmed_actions": len(confirmed)}
                for attempt in range(1, pending.attempts + 1)
            ]
        ):
            raise ValueError("GridWorld MCP pending action differs from Trace")
        self.action = action

    @staticmethod
    def last_recorded_public_state(events: tuple[TraceEvent, ...]) -> dict[str, JsonValue] | None:
        """Find the latest persisted public environment projection in the Trace."""
        for event in reversed(events):
            candidate: object | None = None
            if event.event_type == EventType.ENVIRONMENT_UPDATED:
                candidate = event.payload.get("state")
            elif event.event_type == EventType.OBSERVATION_CREATED:
                candidate = event.payload.get("initial_state")
            if isinstance(candidate, dict):
                return EpisodeSession._validated_state(candidate)
        return None

    @staticmethod
    def _validated_state(state: object) -> dict[str, JsonValue]:
        """Validate a state projection before using it at a persistence boundary."""
        return TypeAdapter(dict[str, JsonValue]).validate_python(state, strict=True)

    def _restore_reflection(self) -> None:
        """Validate saved reflection state and reconstruct the last progress candidate."""
        reflection_events = [
            event
            for event in self.recorder.events
            if event.event_type in (EventType.REFLECTION_PRODUCED, EventType.REFLECTION_REJECTED)
        ]
        produced = [
            event
            for event in reflection_events
            if event.event_type == EventType.REFLECTION_PRODUCED
        ]
        if len(reflection_events) > 1:
            raise ValueError("Reflection may be produced only once")
        if self.reflection_used != bool(reflection_events):
            raise ValueError("Saved reflection consumption does not match Trace")
        if self.reflection_note is not None:
            if len(produced) != 1:
                raise ValueError("Saved reflection note lacks a Trace source")
            payload = produced[0].payload
            if (
                payload.get("diagnosis") != self.reflection_note.diagnosis
                or payload.get("revised_goal") != self.reflection_note.revised_goal
            ):
                raise ValueError("Saved reflection note does not match Trace")
        event_ids = {event.event_id for event in self.recorder.events}
        if any(source not in event_ids for source in self.reflection_sources):
            raise ValueError("Saved reflection source is missing")
        self._last_success = self._latest_success_candidate()

    def _latest_success_candidate(self) -> tuple[str, str, tuple[str, ...], UUID] | None:
        proposals: dict[str, dict[str, JsonValue]] = {}
        latest: tuple[str, str, tuple[str, ...], UUID] | None = None
        for event in self.recorder.events:
            call_id = str(event.payload.get("call_id", ""))
            if event.event_type == EventType.TOOL_CALL_PROPOSED:
                proposals[call_id] = event.payload
            elif event.event_type == EventType.TOOL_SUCCEEDED and call_id in proposals:
                proposed = proposals[call_id]
                observation = event.payload.get("observation")
                if not isinstance(observation, dict):
                    continue
                result = observation.get("result")
                evidence = result.get("acquired_evidence") if isinstance(result, dict) else None
                latest = (
                    json.dumps(
                        {"name": proposed.get("name"), "arguments": proposed.get("arguments")},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    json.dumps(observation, sort_keys=True, separators=(",", ":")),
                    tuple(str(item) for item in evidence) if isinstance(evidence, list) else (),
                    event.event_id,
                )
        return latest

    def _restore_plan(self, state: SessionState) -> None:
        """Bind persisted declarations to earlier validated, successful tool feedback."""
        latest: tuple[PlanItem, ...] = ()
        proposals: dict[str, ToolCall] = {}
        started: set[str] = set()
        succeeded: dict[str, tuple[PlanItem, ...]] = {}
        applied: set[str] = set()
        for event in self.recorder.events:
            call_id = str(event.payload.get("call_id", ""))
            if event.event_type == EventType.TOOL_CALL_PROPOSED:
                if event.payload.get("name") == PLANNING_TOOL:
                    arguments = event.payload.get("arguments")
                    if not isinstance(arguments, dict):
                        raise ValueError("Saved plan arguments are malformed")
                    proposals[call_id] = ToolCall(
                        call_id=call_id,
                        name=PLANNING_TOOL,
                        arguments=arguments,
                    )
            elif event.event_type == EventType.TOOL_STARTED and call_id in proposals:
                started.add(call_id)
            elif event.event_type == EventType.TOOL_SUCCEEDED and call_id in proposals:
                call = proposals[call_id]
                if (
                    not self.planning_enabled
                    or call_id not in started
                    or self._inspect(call).error_code
                ):
                    raise ValueError("Saved plan lacks a permitted source")
                raw = call.arguments.get("plan")
                if not isinstance(raw, list):
                    raise ValueError("Saved plan source is malformed")
                items = validate_plan(tuple(PlanItem.model_validate(entry) for entry in raw))
                observation = event.payload.get("observation")
                result = observation.get("result") if isinstance(observation, dict) else None
                if not isinstance(result, dict) or result.get("items") != [
                    i.model_dump(mode="json") for i in items
                ]:
                    raise ValueError("Saved plan feedback mismatch")
                if not any(
                    m.role == "tool" and m.tool_call_id == call_id and m.content == observation
                    for m in state.messages
                ):
                    raise ValueError("Saved plan conversation mismatch")
                if not any(
                    call in (m.tool_calls or ()) for m in state.messages if m.role == "assistant"
                ):
                    raise ValueError("Saved plan proposal mismatch")
                succeeded[call_id] = items
            elif event.event_type == EventType.PLAN_UPDATED:
                if call_id not in succeeded or call_id in applied:
                    raise ValueError("Saved plan update lacks a successful source")
                latest = succeeded[call_id]
                if event.payload.get("items") != [i.model_dump(mode="json") for i in latest]:
                    raise ValueError("Saved plan event mismatch")
                applied.add(call_id)
        if applied != set(succeeded) or state.plan != latest:
            raise ValueError("Saved plan does not match recorded declarations")

    def _restore_batch(self, state: SessionState) -> None:
        """Bind pending work to the unmatched saved round before any tool can run."""
        if self.agent.model.tool_call_mode != "serial":
            raise ValueError("Pending batch requires saved serial mode")
        start = max((i for i, m in enumerate(self.messages) if m.role == "assistant"), default=-1)
        if start < 0:
            raise ValueError("Missing pending batch source")
        project_context(self.messages[:start], self.agent.context_policy or ContextPolicy())
        source = self.messages[start]
        feedback = self.messages[start + 1 :]
        calls = source.tool_calls or ()
        if (
            not 2 <= len(calls) <= 8
            or tuple(c.call_id for c in calls[: len(feedback)])
            != tuple(m.tool_call_id for m in feedback)
            or any(m.role != "tool" for m in feedback)
            or tuple(self.pending_calls) != calls[len(feedback) :]
            or any(c.call_id not in self.seen_call_ids for c in calls)
            or len({c.call_id for c in calls}) != len(calls)
        ):
            raise ValueError("Pending batch conversation mismatch")
        executed = {
            e.payload.get("call_id")
            for e in self.recorder.events
            if e.event_type == EventType.TOOL_STARTED
        }
        proposals = {
            e.payload.get("call_id"): e.payload
            for e in self.recorder.events
            if e.event_type == EventType.TOOL_CALL_PROPOSED
        }
        returns = {
            e.payload.get("call_id"): e.payload.get("observation")
            for e in self.recorder.events
            if e.event_type == EventType.TOOL_SUCCEEDED
        }
        if (
            sum(e.event_type == EventType.TOOL_STARTED for e in self.recorder.events)
            != state.budget.tool_call_count
            or any(
                proposals.get(call.call_id, {}).get("name") != call.name
                or proposals.get(call.call_id, {}).get("arguments") != call.arguments
                for call in calls
            )
            or any(returns.get(m.tool_call_id) != m.content for m in feedback)
        ):
            raise ValueError("Pending batch Trace mismatch")
        schemas = {t.name: t for t in self._available_tools()}
        for call in self.pending_calls:
            if (
                call.call_id in executed
                or self._inspect(call).error_code is not None
                or call.name not in schemas
                or schemas[call.name].risk_level != "READ_ONLY"
            ):
                raise ValueError("Unsafe pending batch")
        self.batch_calls = calls
        self.action = self.pending_calls[0]

    def stop(self, reason: TerminationReason, detail: str) -> NextNode:
        """Retain usage and the last valid environment state on every stop."""
        self.termination_reason, self.detail = reason, detail
        return "end"

    def remaining_seconds(self) -> float | None:
        """Return remaining active time, including time inherited from a safe point."""
        limit = self.agent.budget.max_execution_time_ms
        return None if limit is None else limit / 1000 - (perf_counter() - self.started)

    def time_exceeded(self) -> bool:
        """Check total time without altering counters or the environment."""
        remaining = self.remaining_seconds()
        return remaining is not None and remaining <= 0

    def stop_for_time(self, *, usage_unknown: bool = False) -> NextNode:
        """Identify a deadline stop and distinguish an unaccounted upstream request."""
        detail = "max_execution_time_exceeded"
        if usage_unknown:
            detail += ": upstream_usage_unknown"
            # Preserve reported tokens, but never imply a known total invoice.
            self.budget.mark_unknown_cost()
        return self.stop(TerminationReason.TIME_BUDGET_EXCEEDED, detail)

    def observe(self) -> NextNode:
        """Reset the environment and build only the public model context."""
        obs = self.environment.reset(self.task, self.recorder.run_config.seed)
        private_state = self._validated_state(self.environment.snapshot())
        public_state = self._validated_state(self.environment.public_state())
        self.last_state = private_state
        self.public_state_snapshot = public_state
        self.record(
            EventType.OBSERVATION_CREATED,
            {"observation": obs.content, "initial_state": self.public_state_snapshot},
        )
        instruction = "Use tools and follow their parameter descriptions exactly."
        if self.is_gridworld and self.agent.prompt_version in {
            "gridworld-action-only-v1",
            GRIDWORLD_ACTION_PROMPT_VERSION,
            GRIDWORLD_GALLERY_TEXT_PROMPT_VERSION,
            *GRIDWORLD_STRUCTURED_PROMPTS,
        }:
            instruction = (
                "Return exactly one tool call per turn and follow its parameter schema. "
                "Use the latest observation to choose the next legal action. "
                "Picking up the key or opening the door does not finish the run. "
                "Continue exploring or moving until you enter the exit. "
                "The environment ends the run automatically when you enter the exit. "
                "Return an action rather than a text answer, even if the exit is not yet visible."
            )
        if self.is_gridworld and self.agent.prompt_version in {
            GRIDWORLD_GALLERY_TEXT_PROMPT_VERSION,
            *GRIDWORLD_STRUCTURED_PROMPTS,
        }:
            instruction += (
                ' A tool result saying "Action completed." confirms only the last action. '
                "Use the latest world position and known cells to decide what to do next."
            )
        if self.agent.prompt_version == "order-note-approval-real-v1":
            instruction = (
                "Return exactly one tool call per turn. First call query_records with "
                '{"table":"orders","filters":{"order_id":"ORD-DEMO-001"}}. '
                "After confirming that order in the result, call propose_order_note with "
                '{"note":"订单资料已核对"}. The system pauses for a human decision. '
                "Do not submit a text answer or claim the note was already written."
            )
        self.messages = [
            Message(
                role="system",
                content={
                    "task": self.task.description,
                    "constraints": list(self.task.constraints),
                    "instruction": instruction,
                },
            ),
            Message(role="user", content=obs.content),
        ]
        return "model"

    def _reflection_messages(self) -> list[Message]:
        """Build the bounded public request from exactly two recorded successful actions."""
        proposals = {
            str(event.payload.get("call_id", "")): event.payload
            for event in self.recorder.events
            if event.event_type == EventType.TOOL_CALL_PROPOSED
        }
        successes = {event.event_id: event for event in self.recorder.events}
        actions: list[dict[str, JsonValue]] = []
        signatures: set[str] = set()
        for source in self.reflection_sources:
            event = successes.get(source)
            if event is None or event.event_type != EventType.TOOL_SUCCEEDED:
                raise ValueError("Reflection source is not a successful tool event")
            call_id = str(event.payload.get("call_id", ""))
            proposed = proposals.get(call_id)
            if proposed is None:
                raise ValueError("Reflection source lacks a proposal")
            item: dict[str, JsonValue] = {
                "event_id": str(source),
                "name": proposed.get("name"),
                "arguments": proposed.get("arguments"),
                "observation": event.payload.get("observation"),
            }
            actions.append(item)
            signatures.add(
                json.dumps(
                    {
                        "name": item["name"],
                        "arguments": item["arguments"],
                        "observation": item["observation"],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        if len(actions) != 2 or len(signatures) != 1:
            raise ValueError("Reflection requires two identical successful actions")
        return [
            Message(
                role="system",
                content={
                    "instruction": (
                        "Return exactly one JSON object with non-empty diagnosis and revised_goal "
                        "strings, each at most 200 characters. Do not use tools, markdown, hidden "
                        "reasoning, or any additional keys."
                    ),
                    "schema": {
                        "diagnosis": "string, 1..200 characters",
                        "revised_goal": "string, 1..200 characters",
                    },
                },
            ),
            Message(
                role="user",
                content={
                    "_agentlabyrinth_reflection_request": {
                        "schema_version": "1.0",
                        "task": self.task.description,
                        "recent_actions": cast(JsonValue, actions),
                    }
                },
            ),
        ]

    async def call_reflection(self) -> NextNode:
        """Run the single no-tool revision call and charge it to the Episode budget."""
        if not self.reflection_enabled or self.reflection_used or len(self.reflection_sources) != 2:
            return self.stop(TerminationReason.RUNTIME_ERROR, "invalid_reflection_state")
        if self.time_exceeded():
            return self.stop_for_time()
        allowed, reason, detail = self.budget.can_call_model()
        if not allowed:
            self._record_reflection_rejected(detail or "model_budget_exceeded")
            return self.stop(reason or TerminationReason.MAX_STEPS, detail or "max_steps_exceeded")
        try:
            messages = self._reflection_messages()
        except ValueError:
            return self.stop(TerminationReason.RUNTIME_ERROR, "invalid_reflection_source")
        self.budget.model_call_count += 1
        self.budget.step_count += 1
        self.record(
            EventType.MODEL_REQUESTED,
            {"messages_count": len(messages), "purpose": "reflection"},
        )
        deadline = asyncio.timeout(self.remaining_seconds())
        try:
            async with deadline:
                response = await self.provider.generate(messages, [], self.agent.model)
        except TimeoutError:
            if not deadline.expired():
                return self._reject_reflection(
                    "provider_error", termination_reason=TerminationReason.RUNTIME_ERROR
                )
            self._record_reflection_rejected("request_timeout")
            return self.stop_for_time(usage_unknown=True)
        except ModelProviderError as exc:
            if exc.token_usage is not None:
                cost = EstimatedCost(is_known=False, price_table_version=self.unknown_price_version)
                self.budget.accrue_usage(exc.token_usage, cost)
                self.record(
                    EventType.MODEL_RESPONDED,
                    {"action_kind": "rejected", "error_code": exc.code, "purpose": "reflection"},
                    token_usage=exc.token_usage,
                    estimated_cost=cost,
                )
            return self._reject_reflection(
                f"provider_error: {exc.code}",
                termination_reason=TerminationReason.RUNTIME_ERROR,
            )
        except Exception:
            return self._reject_reflection(
                "provider_error", termination_reason=TerminationReason.RUNTIME_ERROR
            )

        allowed, reason, detail = self.budget.accrue_usage(
            response.token_usage, response.estimated_cost
        )
        self.record(
            EventType.MODEL_RESPONDED,
            {"action_kind": response.action.kind, "purpose": "reflection"},
            token_usage=response.token_usage,
            estimated_cost=response.estimated_cost,
        )
        if self.time_exceeded():
            return self.stop_for_time()
        if not allowed:
            self._record_reflection_rejected(detail or "token_budget_exceeded")
            return self.stop(
                reason or TerminationReason.TOKEN_BUDGET_EXCEEDED,
                detail or "token_budget_exceeded",
            )
        if not isinstance(response.action, FinalAnswer):
            return self._reject_reflection("invalid_reflection")
        try:
            note = ReflectionNote.model_validate_json(response.action.text)
        except Exception:
            return self._reject_reflection("invalid_reflection")
        self.reflection_used = True
        self.reflection_note = note
        self.reflection_overlay_pending = True
        self.record(
            EventType.REFLECTION_PRODUCED,
            {
                "algorithm_version": "no-progress-revision-v1",
                "source_event_ids": [str(source) for source in self.reflection_sources],
                "diagnosis": note.diagnosis,
                "revised_goal": note.revised_goal,
            },
        )
        return "model"

    def _record_reflection_rejected(self, detail: str) -> None:
        self.reflection_used = True
        self.record(
            EventType.REFLECTION_REJECTED,
            {
                "algorithm_version": "no-progress-revision-v1",
                "source_event_ids": [str(source) for source in self.reflection_sources],
                "reason": detail,
            },
        )

    def _reject_reflection(
        self,
        detail: str,
        *,
        termination_reason: TerminationReason = TerminationReason.FAILED,
    ) -> NextNode:
        self._record_reflection_rejected(detail)
        return self.stop(termination_reason, detail)

    async def call_model(self) -> NextNode:
        """Check limits, call the provider once, and account for its full response."""
        if self.time_exceeded():
            return self.stop_for_time()
        allowed, reason, detail = self.budget.can_call_model()
        if not allowed:
            return self.stop(reason or TerminationReason.MAX_STEPS, detail or "max_steps_exceeded")
        payload: dict[str, JsonValue] = {"messages_count": len(self.messages)}
        if self.agent.context_policy is not None:
            try:
                projection = project_context(self.messages, self.agent.context_policy)
            except ContextHistoryError:
                return self.stop(TerminationReason.RUNTIME_ERROR, "invalid_context_history")
            model_messages = projection.messages
            payload = {"messages_count": len(model_messages), "context": projection.diagnostics}
        else:
            model_messages = [message.model_copy(deep=True) for message in self.messages]
        # Use saved responses to bound correction requests across checkpoints.
        events = self.recorder.events if self.gridworld_text_correction_limit else ()
        recover_truncation = (
            self.is_gridworld
            and self.agent.model.provider == "aihubmix"
            and self.agent.prompt_version == GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION
        )
        non_actions = [
            event
            for event in events
            if event.event_type == EventType.MODEL_RESPONDED
            and (
                event.payload.get("action_kind") == "final_answer"
                or (recover_truncation and event.payload.get("error_code") == "OUTPUT_TRUNCATED")
            )
        ]
        gallery_correction = self.agent.prompt_version in {
            GRIDWORLD_GALLERY_TEXT_PROMPT_VERSION,
            *GRIDWORLD_STRUCTURED_PROMPTS,
        }
        structured = bool(non_actions) and self.agent.prompt_version in GRIDWORLD_STRUCTURED_PROMPTS
        can_correct = len(non_actions) < self.gridworld_text_correction_limit
        tools = self._available_tools()
        last_event = next(
            (
                event
                for event in reversed(events)
                if not gallery_correction or event.event_type != EventType.EPISODE_RESUMED
            ),
            None,
        )
        if structured:
            instructions = model_messages[0].content
            assert isinstance(instructions, dict)
            model_messages = [
                Message(
                    role="system",
                    content={
                        **instructions,
                        "instruction": (
                            "Choose exactly one action using the latest public observation below. "
                            "Return a single JSON object with exactly two keys: "
                            "name (one of the enabled actions) and arguments (a JSON object "
                            "matching its parameters). "
                            "Use {} for movement, inspect and pickup. For use, pass the visible "
                            "door's target_id. No markdown or surrounding text. "
                            "A completed action only confirms that action. Keep acting until you "
                            "reach the exit."
                        ),
                    },
                ),
                Message(
                    role="user",
                    content={
                        "recent_observations": [
                            message.content
                            for message in model_messages
                            if message.role in ("tool", "user")
                        ],
                        "enabled_actions": {
                            tool.name: {
                                "description": tool.description,
                                "parameters": tool.parameters,
                            }
                            for tool in tools
                        },
                    },
                ),
            ]
            tools = []
            payload["action_mode"] = "structured_text"
            if non_actions[-1] is last_event:
                payload["action_correction"] = len(non_actions)
        elif non_actions and non_actions[-1] is last_event:
            correction = (
                "The previous reply did not contain a tool call, so no action ran. "
                "Use the latest observation and return exactly one available tool "
                "call now. Do not reply in text."
            )
            if gallery_correction:
                model_messages.append(
                    Message(role="user", content={"action_correction": correction})
                )
                payload["messages_count"] = len(model_messages)
                payload["action_correction"] = len(non_actions)
            else:
                instructions = model_messages[0].content
                assert isinstance(instructions, dict)
                model_messages[0] = model_messages[0].model_copy(
                    update={"content": {**instructions, "action_correction": correction}}
                )
        if structured or (non_actions and non_actions[-1] is last_event):
            payload["messages_count"] = len(model_messages)
            diagnostics = payload.get("context")
            if isinstance(diagnostics, dict):
                diagnostics["visible_messages_count"] = len(model_messages)
                diagnostics["input_messages_bytes"] = _json_bytes(
                    [message.model_dump(mode="json") for message in model_messages]
                )
        if self.planning_enabled and self.plan:
            # A declared plan is a claim; only real tool results count toward completion.
            overlay: dict[str, JsonValue] = {
                "_agentlabyrinth_plan": {
                    "schema_version": "1.0",
                    "notice": "Your declared plan; a claim, not verified execution.",
                    "items": [item.model_dump(mode="json") for item in self.plan],
                }
            }
            model_messages = [*model_messages, Message(role="user", content=overlay)]
        if self.planning_enabled:
            source = next(
                (
                    e
                    for e in reversed(self.recorder.events)
                    if e.event_type == EventType.PLAN_UPDATED
                ),
                None,
            )
            payload["messages_count"] = len(model_messages)
            payload["planning"] = {
                "schema_version": "1.0",
                "algorithm_version": "plan-update-v1",
                "declaration_event_id": str(source.event_id) if source else None,
                "items_count": len(self.plan),
                "overlay_bytes": len(json.dumps(overlay, ensure_ascii=False).encode("utf-8"))
                if self.plan
                else 0,
            }
            diagnostics = payload.get("context")
            if isinstance(diagnostics, dict):
                diagnostics["planning_overlay_messages_count"] = int(bool(self.plan))
                diagnostics["visible_messages_count"] = len(model_messages)
                diagnostics["input_messages_bytes"] = _json_bytes(
                    [m.model_dump(mode="json") for m in model_messages]
                )
        if self.reflection_overlay_pending and self.reflection_note is not None:
            model_messages = [
                *model_messages,
                Message(
                    role="user",
                    content={
                        REFLECTION_KEY: {
                            "schema_version": "1.0",
                            "notice": "One bounded action revision; not verified execution.",
                            **self.reflection_note.model_dump(
                                mode="json", exclude={"schema_version"}
                            ),
                        }
                    },
                ),
            ]
            payload["messages_count"] = len(model_messages)
            payload["reflection"] = {
                "schema_version": "1.0",
                "algorithm_version": "no-progress-revision-v1",
                "source_event_ids": [str(source) for source in self.reflection_sources],
                "overlay_bytes": _json_bytes(model_messages[-1].content),
            }
        if self.time_exceeded():
            return self.stop_for_time()
        self.budget.model_call_count += 1
        self.budget.step_count += 1
        self.reflection_overlay_pending = False
        self.record(EventType.MODEL_REQUESTED, payload)
        deadline = asyncio.timeout(self.remaining_seconds())
        try:
            async with deadline:
                response = await self.provider.generate(model_messages, tools, self.agent.model)
        except TimeoutError:
            if not deadline.expired():
                return self.stop(TerminationReason.RUNTIME_ERROR, "provider_error")
            return self.stop_for_time(usage_unknown=True)
        except ModelProviderError as exc:
            if exc.token_usage is not None:
                cost = EstimatedCost(is_known=False, price_table_version=self.unknown_price_version)
                allowed, reason, detail = self.budget.accrue_usage(exc.token_usage, cost)
                self.record(
                    EventType.MODEL_RESPONDED,
                    {"action_kind": "rejected", "error_code": exc.code},
                    token_usage=exc.token_usage,
                    estimated_cost=cost,
                )
                if recover_truncation and exc.code == "OUTPUT_TRUNCATED" and can_correct:
                    if self.time_exceeded():
                        return self.stop_for_time()
                    if not allowed:
                        assert reason is not None and detail is not None
                        return self.stop(reason, detail)
                    return "model"
            if self.time_exceeded():
                return self.stop_for_time(usage_unknown=True)
            return self.stop(TerminationReason.RUNTIME_ERROR, f"provider_error: {exc.code}")
        except Exception:
            return self.stop(TerminationReason.RUNTIME_ERROR, "provider_error")

        action_source = {}
        if structured and isinstance(response.action, FinalAnswer):
            action = _structured_gridworld_action(
                response.action.text, f"gridworld-structured-{self.budget.step_count}"
            )
            if action is not None:
                response = response.model_copy(update={"action": action})
                action_source = {"action_source": "structured_text"}
        allowed, reason, detail = self.budget.accrue_usage(
            response.token_usage, response.estimated_cost
        )
        self.record(
            EventType.MODEL_RESPONDED,
            {
                "action_kind": response.action.kind,
                **action_source,
                **(
                    {"tool_calls_count": len(response.action.calls), "execution": "serial"}
                    if isinstance(response.action, ToolCallBatch)
                    else {}
                ),
            },
            token_usage=response.token_usage,
            estimated_cost=response.estimated_cost,
        )
        if self.time_exceeded():
            return self.stop_for_time()
        if (
            self.is_gridworld
            and self.agent.model.max_tokens is not None
            and response.token_usage.completion_tokens > self.agent.model.max_tokens
        ):
            return self.stop(
                TerminationReason.TOKEN_BUDGET_EXCEEDED,
                "model_completion_tokens_exceeded",
            )
        if not allowed:
            return self.stop(
                reason or TerminationReason.TOKEN_BUDGET_EXCEEDED, detail or "token_budget_exceeded"
            )
        if isinstance(response.action, FinalAnswer):
            if can_correct:
                return "model"
            return self.stop(TerminationReason.FAILED, "missing_submission")
        if isinstance(response.action, ToolCallBatch):
            if self.agent.model.tool_call_mode != "serial":
                return self.stop(
                    TerminationReason.RUNTIME_ERROR, "provider_error: MULTIPLE_TOOL_CALLS"
                )
            self.batch_calls = response.action.calls
            return "validate"
        self.action = response.action
        return "validate"

    def _available_tools(self) -> list[ToolSchema]:
        """Advertise only schemas this task permits the model to call."""
        allowed = set(self._allowed_tools())
        return [
            tool
            for tool in self.environment.available_tools()
            if tool.name in allowed and tool.risk_level != "FORBIDDEN"
        ]

    def available_tools(self) -> list[ToolSchema]:
        """Expose the tools a model step may call so adapters mirror, never filter, this set."""
        return self._available_tools()

    def _allowed_tools(self) -> tuple[str, ...]:
        """Mirror the exposed set; the plan tool is a component, never a task requirement."""
        allowed = tuple(t for t in self.task.expected_tools if t not in self.task.forbidden_tools)
        if PLANNING_TOOL in self.task.forbidden_tools or not self.planning_enabled:
            return tuple(name for name in allowed if name != PLANNING_TOOL)
        return allowed if PLANNING_TOOL in allowed else (*allowed, PLANNING_TOOL)

    def _inspect(self, action: ToolCall) -> ValidationResult:
        allowed = self._allowed_tools()
        if self.validator is None:
            raise RuntimeError("Tool validator is required")
        if isinstance(self.validator, DefaultToolValidator):
            return self.validator.inspect(action, allowed)
        err = self.validator.validate(action, allowed)
        return ValidationResult(
            arguments_valid=err is None or err.code != "INVALID_ARGUMENTS",
            permitted=err is None or err.code != "FORBIDDEN_TOOL",
            error_code=err.code if err else None,
            error_info=err,
        )

    def _detect_no_progress(
        self, action: ToolCall, observation: dict[str, JsonValue], source: UUID
    ) -> bool:
        """Detect two identical successful read calls with identical public feedback."""
        schema = next((tool for tool in self._available_tools() if tool.name == action.name), None)
        if (
            not self.reflection_enabled
            or self.reflection_used
            or self.reflection_sources
            or self.batch_calls
            or schema is None
            or schema.risk_level != "READ_ONLY"
        ):
            return False
        result = observation.get("result")
        evidence = result.get("acquired_evidence") if isinstance(result, dict) else None
        candidate = (
            json.dumps(
                {"name": action.name, "arguments": action.arguments},
                sort_keys=True,
                separators=(",", ":"),
            ),
            json.dumps(observation, sort_keys=True, separators=(",", ":")),
            tuple(str(item) for item in evidence) if isinstance(evidence, list) else (),
            source,
        )
        previous = self._last_success
        self._last_success = candidate
        if previous is not None and previous[:3] == candidate[:3]:
            self.reflection_sources = (previous[3], source)
            return True
        return False

    def validate(self) -> NextNode:
        """Reject unsafe actions; only one permitted argument error can re-enter model."""
        if self.time_exceeded():
            return self.stop_for_time()
        if self.batch_calls:
            return self._validate_batch()
        action = self.action
        if action is None:
            raise RuntimeError("No tool action to validate")
        self.record(
            EventType.TOOL_CALL_PROPOSED,
            {"call_id": action.call_id, "name": action.name, "arguments": action.arguments},
        )
        inspection = self._inspect(action)
        duplicate = action.call_id in self.seen_call_ids
        self.record(
            EventType.TOOL_CALL_VALIDATED,
            {
                "call_id": action.call_id,
                "name": action.name,
                "arguments_valid": inspection.arguments_valid,
                "permitted": inspection.permitted,
                "error_code": "DUPLICATE_CALL_ID" if duplicate else inspection.error_code,
            },
        )
        if duplicate:
            return self.stop(TerminationReason.FAILED, "duplicate_call_id")
        self.seen_call_ids.add(action.call_id)
        if inspection.error_code == "UNKNOWN_TOOL":
            return self.stop(TerminationReason.FAILED, "unknown_tool")
        if not inspection.permitted or inspection.error_code == "FORBIDDEN_TOOL":
            return self.stop(TerminationReason.FAILED, f"forbidden_tool: {action.name}")
        if not inspection.arguments_valid:
            if (
                self.agent.recovery_policy == "invalid_arguments_once"
                and inspection.error_code == "INVALID_ARGUMENTS"
                and not self.retried
            ):
                self.retried = True
                schema = next((t for t in self._available_tools() if t.name == action.name), None)
                feedback: dict[str, JsonValue] = {
                    "error": "INVALID_ARGUMENTS",
                    "message": (
                        f"Parameter validation failed for tool '{action.name}'. "
                        "Parameters must conform to schema."
                    ),
                    "tool": action.name,
                    "parameters_schema": schema.parameters if schema else {},
                }
                self.messages.append(Message(role="assistant", tool_calls=(action,)))
                self.messages.append(
                    Message(role="tool", content=feedback, tool_call_id=action.call_id)
                )
                return "model"
            return self.stop(
                TerminationReason.FAILED, f"invalid_arguments: {inspection.error_code}"
            )
        # Unrecognized validator failures must fail closed, including custom validators.
        if inspection.error_code is not None:
            return self.stop(TerminationReason.FAILED, "tool_validation_failed")
        return "execute"

    def _validate_batch(self) -> NextNode:
        """Inspect the complete read batch before any tool starts."""
        schemas = {tool.name: tool for tool in self._available_tools()}
        ids: set[str] = set()
        invalid: list[ToolCall] = []
        fatal: str | None = None
        for index, call in enumerate(self.batch_calls):
            self.record(
                EventType.TOOL_CALL_PROPOSED,
                {
                    "call_id": call.call_id,
                    "name": call.name,
                    "arguments": call.arguments,
                    "batch_id": self.batch_calls[0].call_id,
                    "batch_index": index + 1,
                    "batch_size": len(self.batch_calls),
                },
            )
            check = self._inspect(call)
            duplicate = call.call_id in ids or call.call_id in self.seen_call_ids
            ids.add(call.call_id)
            schema = schemas.get(call.name)
            code = "DUPLICATE_CALL_ID" if duplicate else check.error_code
            if code is None and (not check.arguments_valid or not check.permitted):
                code = "TOOL_VALIDATION_FAILED"
            if (
                code in (None, "INVALID_ARGUMENTS")
                and schema is not None
                and schema.risk_level != "READ_ONLY"
            ):
                code = "BATCH_REQUIRES_READ_ONLY"
            self.record(
                EventType.TOOL_CALL_VALIDATED,
                {
                    "call_id": call.call_id,
                    "name": call.name,
                    "arguments_valid": check.arguments_valid,
                    "permitted": check.permitted,
                    "error_code": code,
                },
            )
            if code == "INVALID_ARGUMENTS":
                invalid.append(call)
            elif code is not None:
                fatal = fatal or code
        self.seen_call_ids.update(ids)
        if fatal:
            return self.stop(TerminationReason.FAILED, f"batch_rejected: {fatal}")
        if invalid:
            if self.agent.recovery_policy != "invalid_arguments_once" or self.retried:
                return self.stop(TerminationReason.FAILED, "invalid_arguments: INVALID_ARGUMENTS")
            self.retried = True
            self.messages.append(Message(role="assistant", tool_calls=self.batch_calls))
            for call in self.batch_calls:
                self.messages.append(
                    Message(
                        role="tool",
                        tool_call_id=call.call_id,
                        content={
                            "error": "INVALID_ARGUMENTS" if call in invalid else "BATCH_CANCELLED",
                            "message": "No tools executed. Correct calls and use new call IDs.",
                            "parameters_schema": schemas[call.name].parameters,
                        },
                    )
                )
            self.batch_calls = ()
            return "model"
        if self.budget.tool_call_count + len(self.batch_calls) > self.budget.max_tool_calls:
            return self.stop(TerminationReason.MAX_STEPS, "max_tool_calls_reached")
        self.pending_calls = list(self.batch_calls)
        self.action = self.pending_calls[0]
        self.messages.append(Message(role="assistant", tool_calls=self.batch_calls))
        return "execute"

    async def execute_approval(self, save: Callable[[SessionState], None] | None) -> NextNode:
        """Persist intent before RPC, and suspend without finalizing when awaiting a person."""
        if save is None:
            raise CheckpointFailure("Approval requires durable checkpoints")
        if self.pending_approval is None:
            if self.time_exceeded():
                return self.stop_for_time()
            action = self.action
            if action is None:
                raise ValueError("Missing approval action")
            allowed, reason, detail = self.budget.can_start_tool()
            if not allowed:
                return self.stop(
                    reason or TerminationReason.MAX_STEPS, detail or "max_tool_calls_reached"
                )
            try:
                binding = self.environment.prepare_approval(action, self.recorder.episode_id)  # type: ignore[attr-defined]
            except ValueError:
                return self.stop(TerminationReason.FAILED, "approval_precondition_failed")
            self.budget.tool_call_count += 1
            self.record(
                EventType.TOOL_STARTED,
                {"call_id": action.call_id, "name": action.name, "transport": "mcp"},
            )
            self.pending_approval = PendingApproval(action=action, binding=binding)
            self.record(EventType.APPROVAL_PREPARED, binding)
            self.checkpoint("approval", save)
        pending = self.pending_approval
        # No model calls on this path, including recovery after a lost RPC response.
        calls: list[str] = []
        try:
            if self.time_exceeded():
                self.pending_approval = None
                return self.stop_for_time()
            receipt, calls = await asyncio.to_thread(
                self.environment.reconcile_approval,  # type: ignore[attr-defined]
                pending.binding,
            )
            if receipt.get("status") not in ("pending", "approved", "rejected", "expired"):
                raise ValueError("Invalid approval status")
            if not isinstance(receipt.get("expires_at"), str):
                raise ValueError("Missing approval deadline")
            if pending.expires_at is not None and receipt["expires_at"] != pending.expires_at:
                raise ValueError("Approval deadline changed")
        except Exception:
            self.record(
                EventType.APPROVAL_REQUESTED,
                {
                    **pending.binding,
                    "phase": pending.phase,
                    "reconciliation": "unconfirmed",
                    "max_mcp_requests": 2,
                    "mcp_requests": cast(
                        JsonValue, getattr(self.environment, "reconciliation_calls", [])
                    ),
                },
            )
            self.checkpoint("approval", save)
            assert self.saved_state is not None
            raise EpisodeSuspended(self.saved_state) from None
        self.pending_approval = pending.model_copy(
            update={"phase": "waiting", "expires_at": receipt["expires_at"]}
        )
        self.record(
            EventType.APPROVAL_REQUESTED,
            {
                **pending.binding,
                "status": receipt["status"],
                "expires_at": receipt["expires_at"],
                "mcp_requests": cast(JsonValue, calls),
            },
        )
        self.checkpoint("approval", save)
        if receipt["status"] == "pending":
            assert self.saved_state is not None
            raise EpisodeSuspended(self.saved_state)
        if receipt["status"] not in ("approved", "rejected", "expired"):
            raise ValueError("Invalid approval status")
        self.environment.resolve_approval(receipt)  # type: ignore[attr-defined]
        self.last_state = self._validated_state(self.environment.snapshot())
        self.public_state_snapshot = self._validated_state(self.environment.public_state())
        self.record(EventType.APPROVAL_RESOLVED, receipt)
        self.record(
            EventType.TOOL_SUCCEEDED,
            {"call_id": pending.action.call_id, "observation": {"result": receipt}},
        )
        self.record(
            EventType.ENVIRONMENT_UPDATED, {"done": True, "state": self.public_state_snapshot}
        )
        self.messages.extend(
            (
                Message(role="assistant", tool_calls=(pending.action,)),
                Message(
                    role="tool", content={"result": receipt}, tool_call_id=pending.action.call_id
                ),
            )
        )
        self.pending_approval = None
        if receipt["status"] == "approved":
            return self.stop(TerminationReason.SUCCESS, "approved_note_written")
        return self.stop(TerminationReason.FAILED, "approval_" + str(receipt["status"]))

    async def execute(self, save: Callable[[SessionState], None] | None = None) -> NextNode:
        """Run one validated tool and append its feedback after confirmation."""
        if self.time_exceeded():
            self.pending_gridworld_action = None
            return self.stop_for_time()
        action = self.action
        if action is None:
            raise RuntimeError("No tool action to execute")
        if self.pending_gridworld_action is None:
            allowed, reason, detail = self.budget.can_start_tool()
            if not allowed:
                return self.stop(
                    reason or TerminationReason.MAX_STEPS, detail or "max_tool_calls_exceeded"
                )
            self.budget.tool_call_count += 1
            started_payload: dict[str, JsonValue] = {"call_id": action.call_id, "name": action.name}
            if self.planning_enabled and action.name == PLANNING_TOOL:
                started_payload["transport"] = "local"
            transport = getattr(self.environment, "tool_transport", None)
            if isinstance(transport, str) and action.name in getattr(
                self.environment, "remote_tools", ()
            ):
                started_payload["transport"] = transport
            self.record(EventType.TOOL_STARTED, started_payload)

        if self.gridworld_mcp:
            if save is None:
                raise CheckpointFailure("GridWorld MCP requires a durable action intent")
            if self.pending_gridworld_action is None:
                self.pending_gridworld_action = PendingGridWorldAction(action=action)
                self.checkpoint("gridworld_mcp", save)
            pending = self.pending_gridworld_action
            if pending.attempts == 3:
                self.pending_gridworld_action = None
                return self.stop(
                    TerminationReason.RUNTIME_ERROR, "gridworld_mcp_attempts_exhausted"
                )
            attempt = pending.attempts + 1
            self.pending_gridworld_action = PendingGridWorldAction(action=action, attempts=attempt)
            self.record(
                EventType.GRIDWORLD_MCP_ATTEMPT,
                {
                    "call_id": action.call_id,
                    "attempt": attempt,
                    "confirmed_actions": self.public_state_snapshot["action_count"],
                },
            )
            self.checkpoint("gridworld_mcp", save)
            try:
                step = await asyncio.to_thread(
                    cast(MCPGridWorldEnvironment, self.environment).step,
                    action,
                    timeout_seconds=self.remaining_seconds(),
                )
            except ConnectionError:
                self.record(
                    EventType.TOOL_FAILED,
                    {
                        "call_id": action.call_id,
                        "error_code": "GRIDWORLD_MCP_UNAVAILABLE",
                        "retryable": attempt < 3 and not self.time_exceeded(),
                    },
                )
                if self.time_exceeded():
                    self.pending_gridworld_action = None
                    return self.stop_for_time()
                if attempt == 3:
                    self.pending_gridworld_action = None
                    return self.stop(
                        TerminationReason.RUNTIME_ERROR, "gridworld_mcp_attempts_exhausted"
                    )
                self.checkpoint("gridworld_mcp", save)
                assert self.saved_state is not None
                raise EpisodeSuspended(self.saved_state) from None
            except ValueError:
                self.pending_gridworld_action = None
                self.record(
                    EventType.TOOL_FAILED,
                    {"call_id": action.call_id, "error_code": "GRIDWORLD_MCP_REPLY_MISMATCH"},
                )
                return self.stop(TerminationReason.RUNTIME_ERROR, "gridworld_mcp_reply_mismatch")
            self.pending_gridworld_action = None

        try:
            # ToolLab may cross a real network boundary; keep the event loop responsive.
            if not self.gridworld_mcp:
                step = await asyncio.to_thread(self.environment.step, action)
            if step.error is None:
                private_state = self._validated_state(self.environment.snapshot())
                public_state = self._validated_state(self.environment.public_state())
                self.last_state = private_state
                self.public_state_snapshot = public_state
            elif not self.is_gridworld:
                self.last_state = self._validated_state(self.environment.snapshot())
        except Exception:
            self.record(
                EventType.TOOL_FAILED,
                {"call_id": action.call_id, "error_code": "ENVIRONMENT_ERROR"},
            )
            if self.time_exceeded():
                return self.stop_for_time()
            return self.stop(TerminationReason.RUNTIME_ERROR, "environment_error")
        if step.error is not None:
            self.record(
                EventType.TOOL_FAILED,
                {"call_id": action.call_id, "error": step.error.model_dump()},
            )
            if self.time_exceeded():
                return self.stop_for_time()
            return self.stop(TerminationReason.FAILED, f"tool_failed: {step.error.code}")
        success_event = self.record(
            EventType.TOOL_SUCCEEDED,
            {"call_id": action.call_id, "observation": step.observation.content},
        )
        self.record(
            EventType.ENVIRONMENT_UPDATED,
            {
                "done": step.done,
                "state": self.public_state_snapshot,
                **({"call_id": action.call_id} if self.pending_calls or self.gridworld_mcp else {}),
            },
        )
        if self.planning_enabled and action.name == PLANNING_TOOL:
            raw = action.arguments.get("plan")
            items = (
                tuple(PlanItem.model_validate(entry) for entry in raw)
                if isinstance(raw, list)
                else ()
            )
            self.plan = items
            self.record(
                EventType.PLAN_UPDATED,
                {"call_id": action.call_id, "items": [i.model_dump(mode="json") for i in items]},
            )
        if not self.pending_calls:
            self.messages.append(Message(role="assistant", content=None, tool_calls=(action,)))
        self.messages.append(
            Message(role="tool", content=step.observation.content, tool_call_id=action.call_id)
        )
        should_reflect = self._detect_no_progress(
            action, step.observation.content, success_event.event_id
        )
        if self.pending_calls:
            self.pending_calls.pop(0)
            self.action = self.pending_calls[0] if self.pending_calls else None
            if not self.pending_calls:
                self.batch_calls = ()
        if self.time_exceeded():
            return self.stop_for_time()
        if step.done:
            return self.stop(TerminationReason.SUCCESS, "submitted")
        if should_reflect:
            return "reflect"
        return "execute" if self.pending_calls else "model"

    def result(self) -> EpisodeResult:
        """Build the portable outcome; Runner remains the sole final-event owner."""
        return EpisodeResult(
            episode_id=self.recorder.episode_id,
            termination_reason=self.termination_reason,
            detail=self.detail,
            step_count=self.budget.step_count,
            model_call_count=self.budget.model_call_count,
            tool_call_count=self.budget.tool_call_count,
            token_usage=self.budget.total_token_usage(),
            estimated_cost=self.budget.total_estimated_cost(),
            duration_ms=int((perf_counter() - self.started) * 1000),
            final_state=(
                self._validated_state(
                    cast(MCPGridWorldEnvironment, self.environment).scoring_state()
                )
                if self.gridworld_mcp
                else self.last_state
            ),
        )
