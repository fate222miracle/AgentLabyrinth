"""Cold-chain bidirectional substitution runner, records and role replay (ADR-062)."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import perf_counter
from typing import Literal, cast
from uuid import UUID, uuid4, uuid5

from pydantic import Field, JsonValue

from packages.application.cooperative_handoff import BUDGET, DEEPSEEK_MODELS, MODEL, ActionProtocol
from packages.application.trace import write_text_atomically
from packages.domain.models import (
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
from packages.environments.cold_chain_substitution import (
    PERMISSIONS,
    ROLES,
    TASK,
    AllowedView,
    ColdChainSubstitution,
    Mode,
    Role,
    SubstitutionFeedback,
    available_substitution_tools,
)
from packages.runtime.handwritten.budget import BudgetTracker


class SubstitutionTurn(Contract):
    """One consumed model round and any associated proposal and confirmed effects."""

    turn_id: UUID
    round: int = Field(ge=1, le=12)
    actor: Role
    usage: TokenUsage | None
    proposal: ToolCall | None = None
    feedback: SubstitutionFeedback | None = None
    error: str | None = None


class SubstitutionRun(Contract):
    """An immutable substitution run result with the frozen Fake or DeepSeek policy."""

    schema_version: Literal["1.0", "1.2"] = "1.0"  # type: ignore[assignment]

    run_id: UUID
    suite: Literal["cooperative-handoff-v1"] = "cooperative-handoff-v1"
    task_id: Literal["cold-chain-substitution-001-v1"] = "cold-chain-substitution-001-v1"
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
    turns: tuple[SubstitutionTurn, ...] = Field(max_length=12)

    def summary(self) -> dict[str, JsonValue]:
        return {
            "success": self.reason == TerminationReason.SUCCESS,
            "termination": self.reason.value,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
            **summarize_substitution_turns(self.turns, simulated=self.model.provider == "fake"),
        }


def summarize_substitution_turns(
    turns: tuple[SubstitutionTurn, ...], *, simulated: bool = True
) -> dict[str, JsonValue]:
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


def substitution_role_messages(turn: SubstitutionTurn, role: Role) -> list[Message]:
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
    delivery = turn.feedback.delivery if turn.feedback else None
    if delivery is not None and delivery.recipient == role:
        messages.append(
            Message(
                role="user",
                content={
                    **delivery.message(),
                    "sender": delivery.sender,
                    "source_event_id": delivery.source_event_id,
                    "delivery_sequence": delivery.sequence,
                },
            )
        )
    return messages


def _select_substitute_lot(
    lots: list[dict[str, JsonValue]],
    dispatch: dict[str, JsonValue],
    rule: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    allowed = set(cast(list[str], rule["allowed_substitutes"]))
    quantity = cast(int, dispatch["quantity"])
    minimum = cast(int, dispatch["minimum_hours"])
    return next(
        lot
        for lot in lots
        if lot["sku"] in allowed
        and cast(int, lot["on_hand"]) >= quantity
        and cast(int, lot["remaining_hours"]) >= minimum
    )


class FakeSubstitutionProvider:
    """Plan the substitution fixture from this role's actual observations and advertised tools."""

    async def generate(
        self, messages: list[Message], tools: list[ToolSchema], config: ModelConfig
    ) -> ModelResponse:
        facts: dict[str, JsonValue] = {}
        called: set[str] = set()
        for message in messages:
            if message.role == "assistant" and message.tool_calls:
                called.update(call.name for call in message.tool_calls)
            elif message.role in ("tool", "user") and isinstance(message.content, dict):
                facts.update(message.content)

        names = {tool.name for tool in tools}
        args: dict[str, JsonValue] = {}

        if "dispatch_ref" not in facts and "read_dispatch" in names:
            name = "read_dispatch"
        elif "inventory_ref" not in facts and "read_inventory" in names:
            name = "read_inventory"
        elif "send_dispatch_brief" in names and "send_dispatch_brief" not in called:
            name = "send_dispatch_brief"
            args = {"dispatch_ref": facts["dispatch_ref"]}
        elif "propose_substitution" in names:
            if "dispatch" not in facts or "substitution_rule" not in facts:
                name = "read_inventory"
            elif "propose_substitution" not in called:
                dispatch = cast(dict[str, JsonValue], facts["dispatch"])
                rule = cast(dict[str, JsonValue], facts["substitution_rule"])
                lots = cast(list[dict[str, JsonValue]], facts["lots"])
                candidate = _select_substitute_lot(lots, dispatch, rule)
                name = "propose_substitution"
                args = {
                    "lot_id": candidate["lot_id"],
                    "inventory_ref": facts["inventory_ref"],
                }
            elif "approval_ref" not in facts:
                name = "read_inventory"
            else:
                dispatch = cast(dict[str, JsonValue], facts["dispatch"])
                name = "handoff"
                args = {
                    "lot_id": facts["lot_id"],
                    "dock_id": dispatch["dock_id"],
                    "dispatch_ref": facts["dispatch_ref"],
                    "inventory_ref": facts["inventory_ref"],
                    "approval_ref": facts["approval_ref"],
                }
        elif "approve_substitution" in names and "handoff" not in names:
            if "proposal_ref" not in facts:
                name = "read_dispatch"
            else:
                dispatch = cast(dict[str, JsonValue], facts["dispatch"])
                name = "approve_substitution"
                args = {
                    "order_id": dispatch["order_id"],
                    "lot_id": facts["lot_id"],
                    "quantity": dispatch["quantity"],
                    "proposal_ref": facts["proposal_ref"],
                }
        else:
            dispatch = cast(dict[str, JsonValue], facts["dispatch"])
            rule = cast(dict[str, JsonValue], facts["substitution_rule"])
            lots = cast(list[dict[str, JsonValue]], facts["lots"])
            candidate = _select_substitute_lot(lots, dispatch, rule)
            if "approval_ref" not in facts:
                name = "approve_substitution"
                args = {
                    "order_id": dispatch["order_id"],
                    "lot_id": candidate["lot_id"],
                    "quantity": dispatch["quantity"],
                    "proposal_ref": facts["inventory_ref"],
                }
            else:
                name = "handoff"
                args = {
                    "lot_id": candidate["lot_id"],
                    "dock_id": dispatch["dock_id"],
                    "dispatch_ref": facts["dispatch_ref"],
                    "inventory_ref": facts["inventory_ref"],
                    "approval_ref": facts["approval_ref"],
                }

        return ModelResponse(
            action=ToolCall(call_id=str(uuid4()), name=name, arguments=args),
            token_usage=TokenUsage(prompt_tokens=40, completion_tokens=20),
        )


async def run_substitution(
    mode: Mode,
    *,
    providers: dict[Role, ModelProvider] | None = None,
    run_id: UUID | None = None,
    previous_turns: tuple[SubstitutionTurn, ...] = (),
    active_ms: int = 0,
    on_turn: Callable[[SubstitutionTurn, int], Awaitable[None]] | None = None,
    model: ModelConfig = MODEL,
    action_protocol: ActionProtocol = "native-single-tool-v1",
    on_request: Callable[[int, Role], Awaitable[None]] | None = None,
) -> SubstitutionRun:
    """Run one single/team bidirectional substitution episode under the frozen budget."""
    if model not in (MODEL, *DEEPSEEK_MODELS):
        raise ValueError("Unknown cooperative model configuration")
    real = model in DEEPSEEK_MODELS
    if real != (action_protocol == "cold-chain-single-action-json-v1"):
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
        {role: FakeSubstitutionProvider() for role in roles} if providers is None else providers
    )
    if set(active) != set(roles):
        raise ValueError("Provider roles must match the selected run mode")
    run_id = run_id or uuid4()
    world = rebuild_substitution_world(run_id, mode, previous_turns, simulated=not real)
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
            histories[role].extend(substitution_role_messages(turn, role))
    if world.committed is not None:
        passed = world.success(roles[-1])
        return SubstitutionRun(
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
        and previous_turns[-1].error not in ("MULTIPLE_TOOL_CALLS", "NO_TOOL_ACTION")
    ):
        raise ValueError("A terminal model response cannot be resumed")

    start = perf_counter()
    assert BUDGET.max_execution_time_ms is not None
    deadline = start + (BUDGET.max_execution_time_ms - active_ms) / 1000
    turns = list(previous_turns)

    def duration() -> int:
        return active_ms + int((perf_counter() - start) * 1000)

    async def confirm(turn: SubstitutionTurn, *, terminal: bool = False) -> None:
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
                    available_substitution_tools(role),
                    model,
                )
        except TimeoutError:
            reason, detail = (
                (TerminationReason.TIME_BUDGET_EXCEEDED, "max_execution_time_exceeded")
                if timeout.expired()
                else (TerminationReason.RUNTIME_ERROR, "REQUEST_TIMEOUT")
            )
            await confirm(
                SubstitutionTurn(
                    turn_id=turn_id, round=number, actor=role, usage=None, error=detail
                ),
                terminal=True,
            )
            break
        except ModelProviderError as error:
            reason, detail = TerminationReason.RUNTIME_ERROR, error.code
            reported = error.token_usage
            if reported is not None and reported.simulated == real:
                reported = None
            await confirm(
                SubstitutionTurn(
                    turn_id=turn_id, round=number, actor=role, usage=reported, error=detail
                ),
                terminal=True,
            )
            break
        except Exception:
            reason, detail = TerminationReason.RUNTIME_ERROR, "PROVIDER_ERROR"
            await confirm(
                SubstitutionTurn(
                    turn_id=turn_id, round=number, actor=role, usage=None, error=detail
                ),
                terminal=True,
            )
            break

        usage = response.token_usage if "token_usage" in response.model_fields_set else None
        if usage is not None and usage.simulated == real:
            usage = None
        action = response.action if isinstance(response.action, ToolCall) else None
        if action:
            budget.tool_call_count += 1
        turn = SubstitutionTurn(
            turn_id=turn_id, round=number, actor=role, usage=usage, proposal=action
        )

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
                    histories[view_role].extend(substitution_role_messages(turn, view_role))
                if world.committed is not None:
                    rule_passed = world.success(role)
                    reason = TerminationReason.SUCCESS if rule_passed else TerminationReason.FAILED
                    detail = "handoff_committed" if rule_passed else "handoff_rule_failed"
                    break
                continue
        await confirm(turn.model_copy(update={"error": detail}), terminal=True)
        break

    return SubstitutionRun(
        schema_version="1.2" if real else "1.0",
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


def rebuild_substitution_world(
    run_id: UUID, mode: Mode, turns: tuple[SubstitutionTurn, ...], *, simulated: bool = True
) -> ColdChainSubstitution:
    """Verify the confirmed prefix and derive its state without calling a model."""
    roles = ROLES[mode]
    world, reported_tokens = ColdChainSubstitution(), 0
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


def verify_substitution_record(run: SubstitutionRun) -> None:
    """Check the final verdict against the confirmed, ordered effects."""
    fake = run.schema_version == "1.0"
    expected_protocol: ActionProtocol = (
        "native-single-tool-v1" if fake else "cold-chain-single-action-json-v1"
    )
    if (
        run.budget != BUDGET
        or run.model not in ((MODEL,) if fake else DEEPSEEK_MODELS)
        or run.runtime != ("fixed-turn-fake-v1" if fake else "fixed-turn-deepseek-v1")
        or run.action_protocol != expected_protocol
    ):
        raise ValueError("Saved run configuration does not match this task")
    world = rebuild_substitution_world(run.run_id, run.mode, run.turns, simulated=fake)
    passed = world.success(ROLES[run.mode][-1])
    if passed != (run.reason == TerminationReason.SUCCESS):
        raise ValueError("Saved verdict disagrees with the final inventory")
    if world.committed is not None:
        expected_detail = "handoff_committed" if passed else "handoff_rule_failed"
        if run.detail != expected_detail:
            raise ValueError("Saved terminal detail disagrees with the committed handoff")


def save_substitution_run(run: SubstitutionRun, directory: Path) -> Path:
    """Publish a complete artifact in a fresh run directory."""
    verify_substitution_record(run)
    run_dir = directory / str(run.run_id)
    run_dir.mkdir(parents=True, exist_ok=False)
    path = run_dir / "run.json"
    write_text_atomically(path, run.model_dump_json(indent=2) + "\n")
    return path


def read_substitution_run(path: Path) -> SubstitutionRun:
    """Load a recorded substitution run with no provider or business I/O."""
    run = SubstitutionRun.model_validate_json(path.read_text(encoding="utf-8"))
    verify_substitution_record(run)
    return run


def replay_substitution(
    run: SubstitutionRun,
    view: AllowedView = "observer",
    through_turn: int | None = None,
) -> dict[str, JsonValue]:
    """Show recorded turns or the exact messages visible to one role at a prefix."""
    return replay_substitution_turns(
        run.run_id,
        run.mode,
        run.turns,
        view,
        through_turn,
        run.summary(),
        schema_version=run.schema_version,
        action_protocol=run.action_protocol,
    )


def replay_substitution_turns(
    run_id: UUID,
    mode: Mode,
    turns: tuple[SubstitutionTurn, ...],
    view: AllowedView,
    through_turn: int | None,
    summary: dict[str, JsonValue] | None,
    *,
    schema_version: str = "1.0",
    action_protocol: ActionProtocol = "native-single-tool-v1",
) -> dict[str, JsonValue]:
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
            if (visible := substitution_role_messages(turn, view))
        ]
    return result
