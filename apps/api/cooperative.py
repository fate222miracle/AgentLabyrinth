"""Schedule the approved fixed comparison and expose only committed progress."""

import asyncio
import logging
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, model_validator

from packages.application.cooperative_handoff import (
    DEEPSEEK_MODEL,
    CooperativeRun,
    Turn,
    replay_turns,
    run_cooperative,
    summarize_turns,
)
from packages.application.cooperative_substitution import (
    SubstitutionRun,
    SubstitutionTurn,
    replay_substitution_turns,
    run_substitution,
    summarize_substitution_turns,
)
from packages.domain.models import Budget, ModelConfig
from packages.domain.ports import ModelProvider
from packages.environments.cold_chain import ROLES, AllowedView, Mode, Role
from packages.infrastructure.cooperative_store import (
    CooperativeArm,
    CooperativeComparisonRecord,
    CooperativeComparisonStore,
    SubstitutionArm,
    TaskId,
)
from packages.providers.deepseek import SINGLE_ACTION_PROTOCOL, DeepSeekModelProvider


class CooperativeStart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0", "1.1"]
    task_id: TaskId
    provider: Literal["fake", "deepseek"]

    @model_validator(mode="after")
    def check_protocol(self) -> "CooperativeStart":
        if (self.provider == "deepseek") != (self.schema_version == "1.1"):
            raise ValueError("A real team requires the explicit 1.1 start protocol")
        return self


class CooperativeView(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    comparison_id: UUID
    created_at: datetime
    revision: int
    status: Literal["waiting", "running", "interrupted", "completed"]
    resumed: bool
    team_only: bool = False
    pending_round: int | None = None
    task_id: str
    seed: int
    model: ModelConfig
    budget: Budget
    total_token_budget: int
    single: dict[str, JsonValue]
    team: dict[str, JsonValue]
    team_minus_single: dict[str, JsonValue] | None = None


class CooperativeList(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    items: list[CooperativeView]
    skipped_count: int


class CooperativeComparisons:
    # The signed-off pair is served only when its two original local artifacts are present.
    archive_id = UUID("c173c0ba-990d-4f80-bec0-7caa66bcdec6")

    def __init__(self, store: CooperativeComparisonStore, artifacts: Path | None = None) -> None:
        self.store = store
        self.archive = artifacts / "adr062-substitution-real-20261124" if artifacts else None
        # ponytail: one API process; use a durable worker lease for multi-process operation.
        self.active: dict[UUID, asyncio.Task[None]] = {}

    def load(self, comparison_id: UUID) -> CooperativeComparisonRecord:
        if comparison_id != self.archive_id:
            return self.store.load(comparison_id)
        archive = self.archive
        if archive is None or not archive.is_dir():
            raise FileNotFoundError("Archive is not installed")

        def saved_arm(run_id: str, digest: str, mode: Mode) -> SubstitutionArm:
            data = (archive / run_id / "run.json").read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError("The accepted archive has changed")
            run = SubstitutionRun.model_validate_json(data)
            if run.mode != mode or str(run.run_id) != run_id or run.model != DEEPSEEK_MODEL:
                raise ValueError("Mismatched archive identity")
            return SubstitutionArm(
                provider="deepseek",
                mode=mode,
                run_id=run.run_id,
                started=True,
                turns=run.turns,
                reason=run.reason,
                detail=run.detail,
                active_ms=run.duration_ms,
            )

        return CooperativeComparisonRecord(
            comparison_id=comparison_id,
            created_at=datetime.fromtimestamp(
                (archive / "comparison.json").stat().st_mtime, tz=UTC
            ),
            task_id="cold-chain-substitution-001-v1",
            model=DEEPSEEK_MODEL,
            single=saved_arm(
                "fbee97fd-7c91-47be-bf4f-d6ca253838f5",
                "84b20eaaeeb26097f65baea12e6cd5cf1c0a8f7e31e1654ac2d58ed3217ee0bc",
                "single",
            ),
            team=saved_arm(
                "c0d6f92e-cad7-4b37-b7e4-c57affb6fdfa",
                "2ae4f378ce322740ef29464d4570d97c4fb0891325e7866d68f4fb1d0b8e5cfd",
                "team",
            ),
        )

    def recent(self) -> tuple[list[CooperativeComparisonRecord], int]:
        items, unreadable = self.store.recent()
        if self.archive is not None and self.archive.is_dir():
            try:
                items.append(self.load(self.archive_id))
            except (ValueError, OSError):
                unreadable += 1
        return items, unreadable

    def schedule(self, comparison_id: UUID, *, resume: bool = False) -> None:
        if comparison_id in self.active:
            raise ValueError("Cooperative comparison is already running")
        task = asyncio.create_task(self._run(comparison_id, resume=resume))
        self.active[comparison_id] = task
        task.add_done_callback(lambda _: self.active.pop(comparison_id, None))

    @staticmethod
    def _arm_view(
        arm: CooperativeArm | SubstitutionArm, model: ModelConfig
    ) -> dict[str, JsonValue]:
        result = arm.result(model)
        if result is not None:
            summary = result.summary()
        elif isinstance(arm, SubstitutionArm):
            summary = summarize_substitution_turns(arm.turns, simulated=arm.provider == "fake")
        else:
            summary = summarize_turns(arm.turns, simulated=not arm.real_handoff)
        return {
            "run_id": str(arm.run_id),
            "started": arm.started,
            "turn_count": len(arm.turns),
            "duration_ms": arm.active_ms,
            **summary,
        }

    def view(self, record: CooperativeComparisonRecord) -> CooperativeView:
        if record.completed:
            status: Literal["waiting", "running", "interrupted", "completed"] = "completed"
        elif record.comparison_id in self.active:
            status = "running"
        elif record.single.started or record.team_only:
            status = "interrupted"
        else:
            status = "waiting"
        single, team = (
            self._arm_view(record.single, record.model),
            self._arm_view(record.team, record.model),
        )
        delta: dict[str, JsonValue] | None = None
        if record.pending_round is not None:
            team["usage_complete"] = False
        if record.completed and not record.team_only:
            delta = {}
            for name in (
                "model_calls",
                "tool_proposals",
                "messages_delivered",
                "illegal_actions",
                "reported_input_tokens",
                "reported_output_tokens",
                "duration_ms",
            ):
                left, right = single[name], team[name]
                complete = not name.endswith("_tokens") or (
                    single["usage_complete"] is True and team["usage_complete"] is True
                )
                delta[name] = (
                    right - left if complete and type(left) is int and type(right) is int else None
                )
        return CooperativeView(
            comparison_id=record.comparison_id,
            created_at=record.created_at,
            revision=record.revision,
            status=status,
            resumed=record.resumed,
            team_only=record.team_only,
            pending_round=record.pending_round,
            task_id=record.task_id,
            seed=record.seed,
            model=record.model,
            budget=record.budget,
            total_token_budget=record.total_token_budget,
            single=single,
            team=team,
            team_minus_single=delta,
        )

    def replay(
        self, comparison_id: UUID, mode: Mode, view: AllowedView, turn: int | None
    ) -> dict[str, JsonValue]:
        record = self.load(comparison_id)
        if record.team_only and mode != "team":
            raise ValueError("This run contains only a team")
        arm = record.single if mode == "single" else record.team
        result = arm.result(record.model)
        if isinstance(arm, SubstitutionArm):
            saved = arm.result(record.model)
            return replay_substitution_turns(
                arm.run_id,
                mode,
                arm.turns,
                view,
                turn,
                saved.summary() if saved else None,
                schema_version="1.2" if arm.provider == "deepseek" else "1.0",
                action_protocol=SINGLE_ACTION_PROTOCOL
                if arm.provider == "deepseek"
                else "native-single-tool-v1",
            )
        return replay_turns(
            arm.run_id,
            mode,
            arm.turns,
            view,
            turn,
            result.summary() if result else None,
            schema_version="1.2" if arm.real_handoff else "1.0",
            action_protocol=SINGLE_ACTION_PROTOCOL if arm.real_handoff else "native-single-tool-v1",
        )

    async def _run(self, comparison_id: UUID, *, resume: bool) -> None:
        try:
            record = await asyncio.to_thread(self.store.load, comparison_id)

            async def commit(**updates: object) -> None:
                nonlocal record
                updated = record.model_copy(update={"revision": record.revision + 1, **updates})
                record = await asyncio.to_thread(self.store.publish, record, updated)

            if record.team_only and (resume or record.team.started):
                return
            if resume and not record.completed and not record.resumed:
                await commit(resumed=True)
            modes = ("team",) if record.team_only else ("single", "team")
            for mode in modes:
                arm = record.single if mode == "single" else record.team
                if arm.reason is not None:
                    continue
                if not arm.started:
                    arm = arm.model_copy(update={"started": True})
                    await commit(**{mode: arm})

                async def save_turn(turn: Turn | SubstitutionTurn, elapsed_ms: int) -> None:
                    nonlocal arm
                    arm = arm.model_copy(
                        update={"turns": (*arm.turns, turn), "active_ms": elapsed_ms}
                    )
                    await commit(**{arm.mode: arm}, pending_round=None)

                async def save_request(number: int, role: Role) -> None:
                    await commit(pending_round=number)

                providers: dict[Role, ModelProvider] | None = (
                    {
                        role: DeepSeekModelProvider(single_action_json=True, timeout=30.0)
                        for role in ROLES[arm.mode]
                    }
                    if record.team_only
                    else None
                )
                result: CooperativeRun | SubstitutionRun
                if isinstance(arm, SubstitutionArm):
                    result = await run_substitution(
                        arm.mode,
                        providers=providers,
                        model=record.model,
                        action_protocol=SINGLE_ACTION_PROTOCOL
                        if record.team_only
                        else "native-single-tool-v1",
                        on_request=save_request if record.team_only else None,
                        run_id=arm.run_id,
                        previous_turns=arm.turns,
                        active_ms=arm.active_ms,
                        on_turn=save_turn,
                    )
                else:
                    result = await run_cooperative(
                        arm.mode,
                        providers=providers,
                        model=record.model,
                        action_protocol=SINGLE_ACTION_PROTOCOL
                        if record.team_only
                        else "native-single-tool-v1",
                        on_request=save_request if record.team_only else None,
                        run_id=arm.run_id,
                        previous_turns=arm.turns,
                        active_ms=arm.active_ms,
                        on_turn=save_turn,
                    )
                await commit(
                    **{
                        mode: arm.model_copy(
                            update={
                                "turns": result.turns,
                                "active_ms": result.duration_ms,
                                "reason": result.reason,
                                "detail": result.detail,
                            }
                        )
                    }
                )
        except Exception:
            logging.getLogger(__name__).warning(
                "Cooperative comparison interrupted at its last confirmed turn: %s", comparison_id
            )
