"""Durable single-process scheduling for the approved interactive pilot."""

import asyncio
import logging
from pathlib import Path
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from packages.application.checkpoint import (
    EpisodeCheckpoint,
    EpisodeStore,
    resume_checkpointed_episode,
)
from packages.application.trace import JsonTraceRecorder
from packages.domain.models import (
    DEEPSEEK_MODEL_IDS,
    AgentSpec,
    Budget,
    EpisodeArtifact,
    EventType,
    ModelConfig,
    ModelResponse,
    RunConfig,
    TokenUsage,
    ToolCall,
    TraceEvent,
)
from packages.domain.ports import ModelProvider
from packages.environments.tool_lab import approval
from packages.environments.tool_lab.interactive import (
    ENVIRONMENT_VERSION,
    NOTE,
    TASK,
    ApprovalEnvironment,
    OrderNoteEvaluator,
)
from packages.providers.aihubmix import AIHubMixModelProvider
from packages.providers.deepseek import DeepSeekModelProvider
from packages.providers.fake import FakeModelProvider
from packages.runtime.handwritten.runtime import HandwrittenRuntime
from packages.runtime.session import EpisodeSession, EpisodeSuspended


class InteractiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0", "1.1"] = "1.0"
    task_id: Literal["order-note-approval-001"] = "order-note-approval-001"
    provider: Literal["fake", "aihubmix", "deepseek"] = "fake"
    model: str = Field(default="fake", min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_model_pair(self) -> Self:
        if (self.schema_version, self.provider, self.model == "fake") not in {
            ("1.0", "fake", True),
            ("1.1", "aihubmix", False),
            ("1.1", "deepseek", False),
        } or (self.provider == "deepseek") != (self.model in DEEPSEEK_MODEL_IDS):
            raise ValueError("Invalid interactive model selection")
        return self


class ContinueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"] = "1.0"


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"] = "1.0"
    approval_id: UUID
    arguments_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    decision: Literal["approve", "reject"]

    @field_validator("approval_id", mode="before")
    @classmethod
    def parse_uuid(cls, value: object) -> object:
        return UUID(value) if isinstance(value, str) else value


class ExecutionView(BaseModel):
    schema_version: Literal["1.0", "1.1"] = "1.0"
    episode_id: UUID
    task_id: Literal["order-note-approval-001"] = "order-note-approval-001"
    status: Literal["running", "awaiting_approval", "interrupted", "completed"]
    elapsed_ms: int
    events: tuple[TraceEvent, ...]
    approval: dict[str, JsonValue] | None = None
    artifact: EpisodeArtifact | None = None
    model: str | None = None
    can_continue: bool | None = None

    @model_serializer(mode="wrap")
    def serialize_version(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data: dict[str, object] = handler(self)
        if self.schema_version == "1.0":
            data.pop("model", None)
            data.pop("can_continue", None)
        return data


def pilot_agent(real_model: str | None = None) -> AgentSpec:
    max_output = 2048 if real_model else 800
    return AgentSpec(
        id=UUID("bd62e5f5-24fc-42f4-9107-1a16d96496f4"),
        name="Order approval" if real_model else "Order approval Fake",
        version="1.0.0",
        description="Model proposes a simulated order note for a human decision"
        if real_model
        else "Fixed offline approval lifecycle validation",
        model=ModelConfig(
            schema_version="1.1",
            provider=(
                "deepseek"
                if real_model in DEEPSEEK_MODEL_IDS
                else "aihubmix"
                if real_model
                else "fake"
            ),
            model=real_model or "fake-orders-v1",
            tool_call_mode="single",
            max_tokens=max_output,
        ),
        prompt_version="order-note-approval-real-v1" if real_model else "order-note-approval-v1",
        tool_set_version="order-note-approval-v1",
        budget=Budget(
            schema_version="1.1",
            max_steps=6,
            max_model_calls=6,
            max_tool_calls=6,
            max_prompt_tokens=16000,
            max_completion_tokens=6 * max_output,
            max_execution_time_ms=120000,
        ),
    )


def pilot_provider(call_count: int = 0) -> FakeModelProvider:
    actions = (
        ToolCall(
            call_id="approval-query-1",
            name="query_records",
            arguments={"table": "orders", "filters": {"order_id": approval.ORDER_ID}},
        ),
        ToolCall(call_id="approval-proposal-2", name=approval.TOOL, arguments={"note": NOTE}),
    )
    return FakeModelProvider(
        initial_call_count=call_count,
        custom_responses=[
            ModelResponse(
                action=action, token_usage=TokenUsage(prompt_tokens=40, completion_tokens=20)
            )
            for action in actions
        ],
    )


def _real_model(agent: AgentSpec) -> str | None:
    return agent.model.model if agent.model.provider != "fake" else None


def _can_continue(cp: EpisodeCheckpoint) -> bool:
    return _real_model(cp.agent) is None or cp.session.next_node in ("approval", "end")


class InteractiveEpisodes:
    def __init__(self, store: EpisodeStore, artifacts_dir: Path) -> None:
        self.store, self.artifacts_dir = store, artifacts_dir
        # ponytail: one API process; use a durable worker lease before multi-process deployment.
        self.running: dict[UUID, asyncio.Task[None]] = {}

    def _checkpoint(self, episode_id: UUID) -> EpisodeCheckpoint:
        cp = self.store.load_checkpoint(episode_id)
        cp.validate_integrity()
        if (
            cp.task != TASK
            or cp.agent != pilot_agent(_real_model(cp.agent))
            or cp.run_config
            != RunConfig(
                environment_version=ENVIRONMENT_VERSION, runtime_version="handwritten-approval-v1"
            )
        ):
            raise ValueError("Unsupported interactive checkpoint")
        pending = cp.session.pending_approval
        if pending is not None:
            expected = approval.episode_binding(
                episode_id, pending.action.call_id, str(pending.action.arguments.get("note", ""))
            )
            prepared = [e for e in cp.events if e.event_type == EventType.APPROVAL_PREPARED]
            started = [e for e in cp.events if e.event_type == EventType.TOOL_STARTED]
            approval_started = [e for e in started if e.payload.get("name") == approval.TOOL]
            if (
                len(prepared) != 1
                or prepared[0].payload != expected
                or pending.action.call_id not in cp.session.seen_call_ids
                or cp.session.budget.tool_call_count != len(started)
                or len(approval_started) != 1
                or approval_started[0].payload.get("call_id") != pending.action.call_id
                or cp.session.last_state.get("queried") is not True
            ):
                raise ValueError("Approval intent lacks matching execution evidence")
            if expected != pending.binding or pending.action.name != approval.TOOL:
                raise ValueError("Approval checkpoint binding mismatch")
        return cp

    def start(self, real_model: str | None = None) -> UUID:
        agent = pilot_agent(real_model)
        config = RunConfig(
            environment_version=ENVIRONMENT_VERSION, runtime_version="handwritten-approval-v1"
        )
        recorder = JsonTraceRecorder(config, episode_id=uuid4())
        recorder.record(EventType.EPISODE_STARTED, 0, {"seed": config.seed})
        session = EpisodeSession(
            agent, TASK, ApprovalEnvironment(), recorder, pilot_provider(), None
        )
        node = session.observe()
        session.checkpoint(
            node, lambda state: self.store.save(state, agent, TASK, config, recorder)
        )
        return recorder.episode_id

    def snapshot(self, episode_id: UUID) -> ExecutionView:
        final = self.store.load_completed(episode_id)
        if final is not None:
            model = _real_model(final.agent)
            if final.task != TASK or final.agent != pilot_agent(model):
                raise ValueError("Not an interactive episode")
            receipt = final.episode.final_state.get("receipt")
            return ExecutionView(
                schema_version="1.1" if model else "1.0",
                model=model,
                can_continue=False,
                episode_id=episode_id,
                status="completed",
                artifact=final,
                elapsed_ms=final.episode.duration_ms,
                events=final.events,
                approval=receipt if isinstance(receipt, dict) else None,
            )
        try:
            cp = self._checkpoint(episode_id)
        except FileNotFoundError:
            if self.store.load_completed(episode_id) is not None:
                return self.snapshot(episode_id)
            raise
        pending = cp.session.pending_approval
        active = episode_id in self.running and not self.running[episode_id].done()
        proposal = None
        if pending is not None and not (active and pending.phase == "preparing"):
            try:
                proposal = approval.review_episode(
                    episode_id,
                    pending.action.call_id,
                    UUID(str(pending.binding["approval_id"])),
                    str(pending.binding["note"]),
                    read_only=True,
                )
                if pending.expires_at is not None and proposal["expires_at"] != pending.expires_at:
                    raise ValueError("Approval deadline mismatch")
            except approval.UnknownApproval:
                if pending.phase == "waiting":
                    raise ValueError("Previously confirmed approval missing") from None
        active = episode_id in self.running and not self.running[episode_id].done()
        waiting = (
            pending is not None
            and pending.phase == "waiting"
            and proposal is not None
            and proposal["status"] == "pending"
        )
        model = _real_model(cp.agent)
        return ExecutionView(
            schema_version="1.1" if model else "1.0",
            model=model,
            can_continue=_can_continue(cp),
            episode_id=episode_id,
            status="running" if active else "awaiting_approval" if waiting else "interrupted",
            approval=proposal,
            elapsed_ms=cp.session.elapsed_ms,
            events=cp.events,
        )

    def decide(self, episode_id: UUID, request: ApprovalDecision) -> None:
        view = self.snapshot(episode_id)
        if view.artifact is not None:
            receipt = view.approval
            if (
                receipt is None
                or receipt["approval_id"] != str(request.approval_id)
                or receipt["arguments_sha256"] != request.arguments_sha256
            ):
                raise ValueError("Approval decision binding mismatch")
            return
        cp = self._checkpoint(episode_id)
        pending = cp.session.pending_approval
        if pending is None or pending.phase != "waiting":
            raise ValueError("Episode has no confirmed pending approval")
        if (
            pending.binding["approval_id"] != str(request.approval_id)
            or pending.binding["arguments_sha256"] != request.arguments_sha256
        ):
            raise ValueError("Approval decision binding mismatch")
        approval.review_episode(
            episode_id,
            pending.action.call_id,
            request.approval_id,
            str(pending.binding["note"]),
            "approved" if request.decision == "approve" else "rejected",
        )

    def schedule(self, episode_id: UUID, *, initial: bool = False) -> None:
        if episode_id in self.running and not self.running[episode_id].done():
            return
        if self.store.load_completed(episode_id) is not None:
            return
        cp = self._checkpoint(episode_id)
        if not _can_continue(cp) and not (initial and cp.session.budget.model_call_count == 0):
            raise ValueError("Model execution cannot be replayed from this checkpoint")
        task = asyncio.create_task(self._run(episode_id))
        self.running[episode_id] = task
        task.add_done_callback(
            lambda done: (
                self.running.pop(episode_id, None) if self.running.get(episode_id) is done else None
            )
        )

    async def _run(self, episode_id: UUID) -> None:
        try:
            cp = await asyncio.to_thread(self._checkpoint, episode_id)
            if cp.agent.model.provider == "deepseek":
                provider: ModelProvider = DeepSeekModelProvider(required_tool=True)
            elif cp.agent.model.provider == "aihubmix":
                provider = AIHubMixModelProvider(min_request_interval=13.0)
            else:
                provider = pilot_provider(cp.session.budget.model_call_count)
            await resume_checkpointed_episode(
                episode_id,
                HandwrittenRuntime(provider),
                ApprovalEnvironment(),
                OrderNoteEvaluator(),
                self.artifacts_dir,
                store=self.store,
            )
        except EpisodeSuspended:
            pass
        except Exception:
            # Preserve the last durable point. Explicit continue is the only retry.
            logging.getLogger(__name__).warning("Interactive episode interrupted: %s", episode_id)
