"""The approved, fixed simulated order-note task and its MCP-backed environment."""

from copy import deepcopy
from typing import cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from packages.domain.models import (
    EpisodeResult,
    EvaluationResult,
    EventType,
    Observation,
    StepResult,
    TaskSpec,
    ToolCall,
    ToolSchema,
    TraceEvent,
)
from packages.environments.tool_lab import approval
from packages.environments.tool_lab.environment import QueryRecordsArgs
from packages.environments.tool_lab.mcp import MCP_URL, _call_sync
from packages.tools.executor import ToolExecutor
from packages.tools.registry import DefaultToolValidator, ToolRegistry

TASK_NAME = "order-note-approval-001"
ENVIRONMENT_VERSION = "tool-lab-approval-v1"
NOTE = "订单资料已核对"
TASK = TaskSpec(
    id=UUID("967df239-a7a6-4919-9743-d0bfe878da54"),
    name=TASK_NAME,
    version="1.0.0",
    category="interactive_approval",
    description="读取模拟订单 ORD-DEMO-001，核对后申请备注‘订单资料已核对’，等待人工决定。",
    initial_state={"order_id": approval.ORDER_ID},
    goal_conditions={"written_note": NOTE},
    expected_tools=("query_records", approval.TOOL),
    max_steps=6,
    token_budget=16000,
    evaluator_config={"version": "order-note-approval-v1"},
)


class NoteArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    note: str = Field(min_length=1, max_length=200)

    @field_validator("note")
    @classmethod
    def valid_note(cls, value: str) -> str:
        return approval.normalize_note(value)


class ApprovalEnvironment:
    """Only a host with a persisted binding may request the MCP proposal."""

    approval_tool = approval.TOOL
    tool_transport = "mcp"
    remote_tools = (approval.TOOL,)

    def __init__(self) -> None:
        self._state: dict[str, JsonValue] = {}
        self._registry = ToolRegistry()
        self._registry.register(
            "query_records",
            "Read the fixed simulated order ORD-DEMO-001 from orders.",
            "READ_ONLY",
            "1.0.0",
            QueryRecordsArgs,
            self._query,
        )
        self._registry.register(
            approval.TOOL,
            (
                "Propose a note for the inspected order; pauses for human approval. "
                "Never approves or writes by itself."
            ),
            "LOW_RISK_WRITE",
            "1.0.0",
            NoteArgs,
            self._unprepared,
        )
        self._validator = DefaultToolValidator(self._registry)
        self._executor = ToolExecutor(self._registry, self._validator)

    def reset(self, task: TaskSpec, seed: int) -> Observation:
        if task != TASK:
            raise ValueError("Unsupported approval task")
        self._state = {"task_id": str(task.id), "seed": seed, "queried": False, "receipt": None}
        return Observation(content={"description": task.description, "order_id": approval.ORDER_ID})

    def available_tools(self) -> list[ToolSchema]:
        return self._registry.list_schemas()

    def _query(self, args: QueryRecordsArgs) -> JsonValue:
        found = args.filters.order_id == approval.ORDER_ID
        self._state["queried"] = found or self._state["queried"]
        return {
            "records": [{"order_id": approval.ORDER_ID, "status": "delivered"}] if found else []
        }

    def _unprepared(self, args: NoteArgs) -> JsonValue:
        raise ValueError("Approval requires a durable host intent")

    def step(self, action: ToolCall) -> StepResult:
        result = self._executor.execute(action, TASK.expected_tools)
        return StepResult(observation=Observation(content={"result": result}))

    def snapshot(self) -> dict[str, JsonValue]:
        return deepcopy(self._state)

    def public_state(self) -> dict[str, JsonValue]:
        return self.snapshot()

    def restore(self, snapshot: dict[str, JsonValue]) -> None:
        if (
            set(snapshot) != {"task_id", "seed", "queried", "receipt"}
            or snapshot["task_id"] != str(TASK.id)
            or type(snapshot["queried"]) is not bool
            or type(snapshot["seed"]) is not int
            or snapshot["receipt"] is not None
            and not isinstance(snapshot["receipt"], dict)
        ):
            raise ValueError("Invalid approval environment snapshot")
        self._state = deepcopy(snapshot)

    def prepare_approval(self, action: ToolCall, episode_id: UUID) -> dict[str, JsonValue]:
        if action.name != approval.TOOL or not self._state["queried"]:
            raise ValueError("Read the order before requesting approval")
        args = NoteArgs.model_validate(action.arguments)
        return approval.episode_binding(episode_id, action.call_id, args.note)

    def reconcile_approval(
        self, binding: dict[str, JsonValue]
    ) -> tuple[dict[str, JsonValue], list[str]]:
        args = {key: binding[key] for key in ("episode_id", "call_id", "approval_id", "note")}
        calls = self.reconciliation_calls = ["get_episode_order_note"]
        reply = _call_sync(calls[0], args, MCP_URL)
        if set(reply) != {"proposal"}:
            raise ValueError("Invalid reconciliation response")
        if reply["proposal"] is None:
            calls.append("propose_episode_order_note")
            receipt = _call_sync(calls[-1], args, MCP_URL)
        else:
            receipt = cast(dict[str, JsonValue], reply["proposal"])
        if any(receipt.get(key) != value for key, value in binding.items()):
            raise ValueError("MCP receipt binding mismatch")
        return receipt, calls

    def resolve_approval(self, receipt: dict[str, JsonValue]) -> None:
        self._state["receipt"] = deepcopy(receipt)


class OrderNoteEvaluator:
    def evaluate(
        self, task: TaskSpec, episode: EpisodeResult, events: tuple[TraceEvent, ...]
    ) -> EvaluationResult:
        receipt = episode.final_state.get("receipt")
        success = False
        if task == TASK and isinstance(receipt, dict):
            # Query actual business state independently of the model and copied receipt.
            actual = approval.review_episode(
                episode.episode_id,
                str(receipt["call_id"]),
                UUID(str(receipt["approval_id"])),
                str(receipt["note"]),
                read_only=True,
            )
            audit = actual.get("audit")
            success = (
                actual == receipt
                and actual["status"] == "approved"
                and actual["written_note"] == NOTE
                and isinstance(audit, dict)
                and audit.get("result") == "approved"
                and audit.get("approval_id") == actual["approval_id"]
                and audit.get("arguments_sha256") == actual["arguments_sha256"]
                and audit.get("tool") == approval.TOOL
                and audit.get("risk_level") == approval.RISK
                and episode.final_state.get("queried") is True
                and sum(e.event_type == EventType.APPROVAL_RESOLVED for e in events) == 1
            )
        return EvaluationResult(
            evaluator_version="order-note-approval-v1",
            success=success,
            reason="approved_note_written" if success else episode.detail,
            metrics={"note_written": success},
        )
