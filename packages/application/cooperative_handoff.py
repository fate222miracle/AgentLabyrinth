"""Cold-chain single/team runner, versioned records and read-only role replay."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import perf_counter
from typing import Literal, cast
from uuid import UUID, uuid4, uuid5

from pydantic import Field, JsonValue

from packages.application.trace import write_text_atomically
from packages.domain.models import (
    DEEPSEEK_MODEL_IDS,
    Budget,
    Contract,
    EstimatedCost,
    Message,
    ModelConfig,
    ModelResponse,
    TerminationReason,
    TokenUsage,
    ToolCall,
    ToolCallBatch,
    ToolSchema,
)
from packages.domain.ports import ModelProvider, ModelProviderError
from packages.environments.cold_chain import (
    PERMISSIONS,
    ROLES,
    TASK,
    AllowedView,
    ColdChain,
    Feedback,
    Mode,
    Role,
    available_tools,
)
from packages.runtime.handwritten.budget import BudgetTracker

ActionProtocol = Literal["native-single-tool-v1", "cold-chain-single-action-json-v1"]

MODEL = ModelConfig(
    schema_version="1.1",
    tool_call_mode="single",
    model="cold-chain-fake-v1",
    max_tokens=512,
)
DEEPSEEK_MODEL = MODEL.model_copy(update={"provider": "deepseek", "model": "deepseek-flash"})
DEEPSEEK_MODELS = tuple(
    DEEPSEEK_MODEL.model_copy(update={"model": key}) for key in DEEPSEEK_MODEL_IDS
)
BUDGET = Budget(
    schema_version="1.1",
    max_steps=12,
    max_model_calls=12,
    max_tool_calls=12,
    max_execution_time_ms=180_000,
    max_prompt_tokens=12_000,
    max_completion_tokens=12 * 512,
)


class Turn(Contract):
    """One consumed model round and any associated proposal and confirmed effects."""

    turn_id: UUID
    round: int = Field(ge=1, le=12)
    actor: Role
    usage: TokenUsage | None
    proposal: ToolCall | None = None
    feedback: Feedback | None = None
    error: str | None = None


class CooperativeRun(Contract):
    """An immutable run result with the frozen provider and runtime policy."""

    schema_version: Literal["1.0", "1.1", "1.2"] = "1.0"  # type: ignore[assignment]

    run_id: UUID
    suite: Literal["cooperative-handoff-v1"] = "cooperative-handoff-v1"
    task_id: Literal["cold-chain-handoff-001-v1"] = "cold-chain-handoff-001-v1"
    seed: Literal[1] = 1
    runtime: Literal["fixed-turn-fake-v1", "fixed-turn-deepseek-v1"] = "fixed-turn-fake-v1"
    action_protocol: ActionProtocol = "native-single-tool-v1"
    mode: Mode
    model: ModelConfig = MODEL
    budget: Budget = BUDGET
    total_token_budget: Literal[12000] = 12000
    duration_ms: int = Field(ge=0)
    reason: TerminationReason
    detail: str
    turns: tuple[Turn, ...] = Field(max_length=12)

    def summary(self) -> dict[str, JsonValue]:
        return {
            "success": self.reason == TerminationReason.SUCCESS,
            "termination": self.reason.value,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
            **summarize_turns(self.turns, simulated=self.model.provider == "fake"),
        }


def summarize_turns(turns: tuple[Turn, ...], *, simulated: bool = True) -> dict[str, JsonValue]:
    """Report only confirmed turns, including explicit unknown model usage."""
    reported = [turn.usage for turn in turns if turn.usage is not None]
    failures = sorted(
        {
            code
            for turn in turns
            if (code := turn.error or (turn.feedback.error if turn.feedback else None))
        }
    )
    return {
        "model_calls": len(turns),
        "tool_proposals": sum(turn.proposal is not None for turn in turns),
        "messages_delivered": sum(bool(turn.feedback and turn.feedback.delivery) for turn in turns),
        "illegal_actions": sum(bool(turn.feedback and turn.feedback.error) for turn in turns),
        "reported_input_tokens": sum(usage.prompt_tokens for usage in reported)
        if reported
        else None,
        "reported_output_tokens": sum(usage.completion_tokens for usage in reported)
        if reported
        else None,
        "usage_complete": len(reported) == len(turns),
        "usage_simulated": simulated,
        "failure_types": [*failures],
    }


def role_messages(turn: Turn, role: Role) -> list[Message]:
    """The projection shared by model input and saved per-role replay."""
    messages: list[Message] = []
    if turn.actor == role:
        if turn.proposal and turn.feedback:
            messages.extend(
                (
                    Message(role="assistant", tool_calls=(turn.proposal,)),
                    Message(
                        role="tool",
                        tool_call_id=turn.proposal.call_id,
                        content=(
                            {"error_code": turn.feedback.error}
                            if turn.feedback.error
                            else turn.feedback.content
                        ),
                    ),
                )
            )
        elif turn.error:
            messages.append(Message(role="user", content={"error_code": turn.error}))
    message = turn.feedback.delivery if turn.feedback else None
    if message is not None and message.recipient == role:
        messages.append(
            Message(
                role="user",
                content={
                    **message.message(),
                    "sender": message.sender,
                    "source_event_id": message.source_event_id,
                    "delivery_sequence": message.sequence,
                },
            )
        )
    return messages


class FakeHandoffProvider:
    """Plan the fixture from this role's actual observations and advertised tools."""

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        facts: dict[str, JsonValue] = {}
        for message in messages:
            if message.role in ("tool", "user") and isinstance(message.content, dict):
                facts.update(message.content)
        names = {tool.name for tool in tools}
        args: dict[str, JsonValue] = {}
        if "dispatch_ref" not in facts and "read_dispatch" in names:
            name = "read_dispatch"
        elif "inventory_ref" not in facts and "read_inventory" in names:
            name = "read_inventory"
        elif "send_dispatch_brief" in names:
            name = "send_dispatch_brief"
            args = {"dispatch_ref": facts["dispatch_ref"]}
        elif "dispatch" not in facts:
            name = "read_inventory"
        else:
            name = "handoff"
            dispatch = cast(dict[str, JsonValue], facts["dispatch"])
            lots = cast(list[dict[str, JsonValue]], facts["lots"])
            eligible = next(
                lot
                for lot in lots
                if lot["sku"] == dispatch["sku"]
                and cast(int, lot["on_hand"]) >= cast(int, dispatch["quantity"])
                and cast(int, lot["remaining_hours"]) >= cast(int, dispatch["minimum_hours"])
            )
            args = {
                "lot_id": eligible["lot_id"],
                "dock_id": dispatch["dock_id"],
                "dispatch_ref": facts["dispatch_ref"],
                "inventory_ref": facts["inventory_ref"],
            }
        return ModelResponse(
            action=ToolCall(call_id=str(uuid4()), name=name, arguments=args),
            token_usage=TokenUsage(prompt_tokens=40, completion_tokens=20),
        )


async def run_cooperative(
    mode: Mode,
    *,
    providers: dict[Role, ModelProvider] | None = None,
    run_id: UUID | None = None,
    previous_turns: tuple[Turn, ...] = (),
    active_ms: int = 0,
    on_turn: Callable[[Turn, int], Awaitable[None]] | None = None,
    model: ModelConfig = MODEL,
    action_protocol: ActionProtocol = "native-single-tool-v1",
    on_request: Callable[[int, Role], Awaitable[None]] | None = None,
) -> CooperativeRun:
    """Keep all decisions within one arm's frozen policy and budget."""
    if model not in (MODEL, *DEEPSEEK_MODELS):
        raise ValueError("Unknown cooperative model configuration")
    real = model in DEEPSEEK_MODELS
    if action_protocol == "cold-chain-single-action-json-v1" and not real:
        raise ValueError("Single-action JSON protocol requires the real DeepSeek configuration")
    if real and (
        providers is None
        or run_id is None
        or previous_turns
        or active_ms
        or on_request is None
        or on_turn is None
    ):
        raise ValueError("Real pilot requires a fresh, journaled run")
    roles = ROLES[mode]
    active: dict[Role, ModelProvider] = (
        {role: FakeHandoffProvider() for role in roles} if providers is None else providers
    )
    if set(active) != set(roles):
        raise ValueError("Provider roles must match the selected run mode")
    run_id = run_id or uuid4()
    world = rebuild_world(run_id, mode, previous_turns)
    budget = BudgetTracker(BUDGET, TASK, stop_at_token_limit=True)
    budget.step_count = budget.model_call_count = len(previous_turns)
    budget.tool_call_count = sum(turn.proposal is not None for turn in previous_turns)
    for turn in previous_turns:
        if turn.usage is not None:
            budget.accrue_usage(turn.usage, EstimatedCost())
    histories = {
        role: [
            Message(
                role="system", content={"role": role, "instruction": "Return one allowed action."}
            ),
            Message(role="user", content=TASK.initial_state | {"goal": TASK.description}),
        ]
        for role in roles
    }
    for turn in previous_turns:
        for role in roles:
            histories[role].extend(role_messages(turn, role))
    if world.committed is not None:
        passed = world.success(roles[-1])
        return CooperativeRun(
            run_id=run_id,
            mode=mode,
            reason=TerminationReason.SUCCESS if passed else TerminationReason.FAILED,
            detail="handoff_committed" if passed else "handoff_rule_failed",
            turns=previous_turns,
            duration_ms=active_ms,
        )
    if (
        previous_turns
        and previous_turns[-1].feedback is None
        and previous_turns[-1].error
        not in (
            "MULTIPLE_TOOL_CALLS",
            "NO_TOOL_ACTION",
        )
    ):
        raise ValueError("A terminal model response cannot be resumed")
    start = perf_counter()
    assert BUDGET.max_execution_time_ms is not None
    deadline = start + (BUDGET.max_execution_time_ms - active_ms) / 1000
    turns = list(previous_turns)

    def duration() -> int:
        return active_ms + int((perf_counter() - start) * 1000)

    async def confirm(turn: Turn, *, terminal: bool = False) -> None:
        turns.append(turn)
        if on_turn is not None and (real or not terminal):
            await on_turn(turn, duration())

    while True:
        ok, stopped, why = budget.can_call_model()
        if ok:
            ok, stopped, why = budget.can_start_tool()
        if not ok:
            assert stopped is not None and why is not None
            reason, detail = stopped, why
            break
        remaining = deadline - perf_counter()
        if remaining <= 0:
            reason, detail = TerminationReason.TIME_BUDGET_EXCEEDED, "max_execution_time_exceeded"
            break

        number = len(turns) + 1
        role = roles[(number - 1) % len(roles)]
        turn_id = uuid5(run_id, f"turn:{number}")
        if on_request is not None:
            await on_request(number, role)
        budget.model_call_count += 1
        budget.step_count += 1
        timeout = asyncio.timeout(max(0, deadline - perf_counter()))
        try:
            async with timeout:
                response = await active[role].generate(
                    [message.model_copy(deep=True) for message in histories[role]],
                    available_tools(role),
                    model,
                )
        except TimeoutError:
            reason, detail = (
                (TerminationReason.TIME_BUDGET_EXCEEDED, "max_execution_time_exceeded")
                if timeout.expired()
                else (TerminationReason.RUNTIME_ERROR, "REQUEST_TIMEOUT")
            )
            await confirm(
                Turn(turn_id=turn_id, round=number, actor=role, usage=None, error=detail),
                terminal=True,
            )
            break
        except ModelProviderError as error:
            reason, detail = TerminationReason.RUNTIME_ERROR, error.code
            reported = error.token_usage
            if reported is not None and reported.simulated == real:
                reported = None
            await confirm(
                Turn(turn_id=turn_id, round=number, actor=role, usage=reported, error=detail),
                terminal=True,
            )
            break
        except Exception:
            reason, detail = TerminationReason.RUNTIME_ERROR, "PROVIDER_ERROR"
            await confirm(
                Turn(turn_id=turn_id, round=number, actor=role, usage=None, error=detail),
                terminal=True,
            )
            break

        usage = response.token_usage if "token_usage" in response.model_fields_set else None
        if usage is not None and usage.simulated == real:
            usage = None
        action = response.action if isinstance(response.action, ToolCall) else None
        if action:
            budget.tool_call_count += 1
        turn = Turn(turn_id=turn_id, round=number, actor=role, usage=usage, proposal=action)

        if usage is None:
            reason, detail = TerminationReason.RUNTIME_ERROR, "MISSING_TOKEN_USAGE"
        else:
            ok, stopped, why = budget.accrue_usage(usage, response.estimated_cost)
            if perf_counter() >= deadline:
                reason, detail = (
                    TerminationReason.TIME_BUDGET_EXCEEDED,
                    "max_execution_time_exceeded",
                )
            elif model.max_tokens is not None and usage.completion_tokens > model.max_tokens:
                reason, detail = (
                    TerminationReason.TOKEN_BUDGET_EXCEEDED,
                    "max_output_tokens_exceeded",
                )
            elif not ok:
                assert stopped is not None and why is not None
                reason, detail = stopped, why
            elif real and action is None:
                reason, detail = TerminationReason.FAILED, "NO_TOOL_ACTION"
            else:
                if action is not None:
                    feedback = world.apply(role, action, str(turn_id))
                    turn = turn.model_copy(update={"feedback": feedback})
                else:
                    detail = (
                        "MULTIPLE_TOOL_CALLS"
                        if isinstance(response.action, ToolCallBatch)
                        else "NO_TOOL_ACTION"
                    )
                    turn = turn.model_copy(update={"error": detail})
                await confirm(turn)
                for view_role in roles:
                    histories[view_role].extend(role_messages(turn, view_role))
                if world.committed is not None:
                    rule_passed = world.success(role)
                    reason = TerminationReason.SUCCESS if rule_passed else TerminationReason.FAILED
                    detail = "handoff_committed" if rule_passed else "handoff_rule_failed"
                    break
                continue
        await confirm(turn.model_copy(update={"error": detail}), terminal=True)
        break

    schema_version: Literal["1.0", "1.1", "1.2"] = (
        "1.2"
        if real and action_protocol == "cold-chain-single-action-json-v1"
        else ("1.1" if real else "1.0")
    )
    return CooperativeRun(
        schema_version=schema_version,
        runtime="fixed-turn-deepseek-v1" if real else "fixed-turn-fake-v1",
        action_protocol=action_protocol,
        model=model,
        run_id=run_id,
        mode=mode,
        reason=reason,
        detail=detail,
        turns=tuple(turns),
        duration_ms=duration(),
    )


def rebuild_world(
    run_id: UUID, mode: Mode, turns: tuple[Turn, ...], *, simulated: bool = True
) -> ColdChain:
    """Verify the confirmed prefix and derive its state without calling a model."""
    roles = ROLES[mode]
    world, reported_tokens = ColdChain(), 0
    for index, turn in enumerate(turns, 1):
        if (
            reported_tokens >= TASK.token_budget
            or turn.round != index
            or turn.actor != roles[(index - 1) % len(roles)]
            or turn.turn_id != uuid5(run_id, f"turn:{index}")
            or world.committed is not None
        ):
            raise ValueError("Invalid saved turn sequence")
        if turn.usage is not None:
            if turn.usage.simulated != simulated:
                raise ValueError(
                    "Saved Fake run must contain only simulated usage"
                    if simulated
                    else "Saved DeepSeek run must contain only reported real usage"
                )
            reported_tokens += turn.usage.prompt_tokens + turn.usage.completion_tokens
        if turn.feedback is not None:
            if (
                turn.proposal is None
                or turn.error is not None
                or turn.usage is None
                or reported_tokens > TASK.token_budget
                or turn.usage.completion_tokens > 512
                or world.apply(turn.actor, turn.proposal, str(turn.turn_id)) != turn.feedback
            ):
                raise ValueError("Saved effect does not match the confirmed proposal")
        elif turn.error is None or (
            index < len(turns) and turn.error not in ("MULTIPLE_TOOL_CALLS", "NO_TOOL_ACTION")
        ):
            raise ValueError("Saved turn has an invalid stop boundary")
    return world


def verify_record(run: CooperativeRun) -> None:
    """Check the final verdict against the confirmed, ordered effects."""
    fake = run.schema_version == "1.0"
    expected_protocol: ActionProtocol = (
        "cold-chain-single-action-json-v1"
        if run.schema_version == "1.2"
        else "native-single-tool-v1"
    )
    if (
        run.budget != BUDGET
        or run.model not in ((MODEL,) if fake else DEEPSEEK_MODELS)
        or run.runtime != ("fixed-turn-fake-v1" if fake else "fixed-turn-deepseek-v1")
        or run.action_protocol != expected_protocol
    ):
        raise ValueError("Saved run configuration does not match this task")
    world = rebuild_world(run.run_id, run.mode, run.turns, simulated=fake)
    passed = world.success(ROLES[run.mode][-1])
    if passed != (run.reason == TerminationReason.SUCCESS):
        raise ValueError("Saved verdict disagrees with the final inventory")
    if world.committed is not None:
        expected_detail = "handoff_committed" if passed else "handoff_rule_failed"
        if run.detail != expected_detail:
            raise ValueError("Saved terminal detail disagrees with the committed handoff")


def save_run(run: CooperativeRun, directory: Path) -> Path:
    """Publish a complete artifact in a fresh run directory."""
    verify_record(run)
    run_dir = directory / str(run.run_id)
    run_dir.mkdir(parents=True, exist_ok=False)
    path = run_dir / "run.json"
    write_text_atomically(path, run.model_dump_json(indent=2) + "\n")
    return path


def read_run(path: Path) -> CooperativeRun:
    """Load a recorded run with no provider or business I/O."""
    run = CooperativeRun.model_validate_json(path.read_text(encoding="utf-8"))
    verify_record(run)
    return run


def replay(
    run: CooperativeRun,
    view: AllowedView = "observer",
    through_turn: int | None = None,
) -> dict[str, JsonValue]:
    """Show recorded turns or the exact messages visible to one role at a prefix."""
    return replay_turns(
        run.run_id,
        run.mode,
        run.turns,
        view,
        through_turn,
        run.summary(),
        schema_version=run.schema_version,
        action_protocol=run.action_protocol,
    )


def replay_turns(
    run_id: UUID,
    mode: Mode,
    turns: tuple[Turn, ...],
    view: AllowedView,
    through_turn: int | None,
    summary: dict[str, JsonValue] | None = None,
    *,
    schema_version: str = "1.0",
    action_protocol: ActionProtocol = "native-single-tool-v1",
) -> dict[str, JsonValue]:
    """Project only the selected confirmed prefix from a complete or active arm."""
    cutoff = len(turns) if through_turn is None else through_turn
    if not 0 <= cutoff <= len(turns):
        raise ValueError("Turn cursor is outside the saved run")
    selected = turns[:cutoff]
    result: dict[str, JsonValue] = {
        "schema_version": schema_version,
        "action_protocol": action_protocol,
        "run_id": str(run_id),
        "task": TASK.name,
        "view": view,
        "through_turn": cutoff,
        "order_id": TASK.initial_state["order_id"],
    }
    if view == "observer":
        result["turns"] = [turn.model_dump(mode="json") for turn in selected]
        if cutoff == len(turns) and summary is not None:
            result["result"] = summary
    else:
        if view not in ROLES[mode]:
            raise ValueError("Role did not participate in this run")
        result["available_tools"] = list(PERMISSIONS[view])
        result["turns"] = [
            {
                "round": turn.round,
                "messages": [message.model_dump(mode="json") for message in visible],
            }
            for turn in selected
            if (visible := role_messages(turn, view))
        ]
    return result
