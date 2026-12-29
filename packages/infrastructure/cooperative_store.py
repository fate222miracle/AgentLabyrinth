"""Immutable, revision-checked storage for the fixed Fake comparison."""

from datetime import UTC, datetime
from hashlib import sha256
from time import time_ns
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, model_validator
from sqlalchemy import BigInteger, Column, Engine, MetaData, Row, String, Table, Text, select

from packages.application.cooperative_handoff import (
    BUDGET,
    DEEPSEEK_MODEL,
    DEEPSEEK_MODELS,
    MODEL,
    CooperativeRun,
    Turn,
    rebuild_world,
    verify_record,
)
from packages.application.cooperative_substitution import (
    SubstitutionRun,
    SubstitutionTurn,
    rebuild_substitution_world,
    verify_substitution_record,
)
from packages.domain.models import Budget, Contract, ModelConfig, TerminationReason
from packages.environments.cold_chain import Mode


class CooperativeArm(Contract):
    real_handoff: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    run_id: UUID
    mode: Mode
    started: bool = False
    active_ms: int = Field(default=0, ge=0)
    turns: tuple[Turn, ...] = Field(default=(), max_length=12)
    reason: TerminationReason | None = None
    detail: str | None = None

    def result(self, real_model: ModelConfig = DEEPSEEK_MODEL) -> CooperativeRun | None:
        if self.reason is None or self.detail is None:
            return None
        return CooperativeRun(
            model=real_model if self.real_handoff else MODEL,
            schema_version="1.2" if self.real_handoff else "1.0",
            runtime="fixed-turn-deepseek-v1" if self.real_handoff else "fixed-turn-fake-v1",
            action_protocol="cold-chain-single-action-json-v1"
            if self.real_handoff
            else "native-single-tool-v1",
            run_id=self.run_id,
            mode=self.mode,
            duration_ms=self.active_ms,
            reason=self.reason,
            detail=self.detail,
            turns=self.turns,
        )

    @model_validator(mode="after")
    def verify_state(self) -> Self:
        if not self.started and (self.turns or self.active_ms or self.reason is not None):
            raise ValueError("An untouched arm cannot have progress")
        if (self.reason is None) != (self.detail is None):
            raise ValueError("Both terminal fields are required")
        result = self.result()
        if result is None:
            rebuild_world(self.run_id, self.mode, self.turns, simulated=not self.real_handoff)
        else:
            verify_record(result)
        return self


TaskId = Literal["cold-chain-handoff-001-v1", "cold-chain-substitution-001-v1"]


class SubstitutionArm(Contract):
    provider: Literal["fake", "deepseek"]
    run_id: UUID
    mode: Mode
    started: bool = False
    active_ms: int = Field(default=0, ge=0)
    turns: tuple[SubstitutionTurn, ...] = Field(default=(), max_length=12)
    reason: TerminationReason | None = None
    detail: str | None = None

    def result(self, real_model: ModelConfig = DEEPSEEK_MODEL) -> SubstitutionRun | None:
        if self.reason is None or self.detail is None:
            return None
        real = self.provider == "deepseek"
        return SubstitutionRun(
            run_id=self.run_id,
            mode=self.mode,
            turns=self.turns,
            duration_ms=self.active_ms,
            reason=self.reason,
            detail=self.detail,
            schema_version="1.2" if real else "1.0",
            model=real_model if real else MODEL,
            runtime="fixed-turn-deepseek-v1" if real else "fixed-turn-fake-v1",
            action_protocol="cold-chain-single-action-json-v1" if real else "native-single-tool-v1",
        )

    @model_validator(mode="after")
    def verify_state(self) -> Self:
        if (
            not self.started
            and (self.turns or self.active_ms or self.reason is not None)
            or (self.reason is None) != (self.detail is None)
        ):
            raise ValueError("Invalid substitution arm progress")
        result = self.result()
        if result is not None:
            verify_substitution_record(result)
        else:
            rebuild_substitution_world(
                self.run_id, self.mode, self.turns, simulated=self.provider == "fake"
            )
        return self


class CooperativeComparisonRecord(Contract):
    comparison_id: UUID
    revision: int = Field(default=1, ge=1)
    created_at: datetime
    task_id: TaskId = "cold-chain-handoff-001-v1"
    seed: Literal[1] = 1
    model: ModelConfig = MODEL
    budget: Budget = BUDGET
    total_token_budget: Literal[12000] = 12000
    team_only: bool = Field(default=False, exclude_if=lambda value: not value)
    pending_round: int | None = Field(
        default=None, ge=1, le=12, exclude_if=lambda value: value is None
    )
    resumed: bool = False
    single: CooperativeArm | SubstitutionArm
    team: CooperativeArm | SubstitutionArm

    @property
    def completed(self) -> bool:
        return (self.team_only or self.single.reason is not None) and self.team.reason is not None

    @model_validator(mode="after")
    def verify_pair(self) -> Self:
        for arm in (self.single, self.team):
            if isinstance(arm, SubstitutionArm):
                if (
                    self.task_id != "cold-chain-substitution-001-v1"
                    or arm.provider != self.model.provider
                ):
                    raise ValueError("Substitution arm configuration mismatch")
            elif self.task_id != "cold-chain-handoff-001-v1" or self.model not in (
                DEEPSEEK_MODELS if arm.real_handoff else (MODEL,)
            ):
                raise ValueError("Handoff arm configuration mismatch")
        if (
            self.model not in (MODEL, *DEEPSEEK_MODELS)
            or self.budget != BUDGET
            or self.created_at.utcoffset() != UTC.utcoffset(None)
            or self.single.mode != "single"
            or self.team.mode != "team"
            or len({self.comparison_id, self.single.run_id, self.team.run_id}) != 3
            or (self.team.started and self.single.reason is None and not self.team_only)
            or (
                self.team_only
                and (self.model not in DEEPSEEK_MODELS or self.single.started or self.resumed)
            )
            or (
                not self.team_only
                and self.model.provider == "deepseek"
                and (self.model != DEEPSEEK_MODEL or not self.completed)
            )
            or (
                self.pending_round is not None
                and (
                    not self.team_only
                    or not self.team.started
                    or self.completed
                    or self.pending_round != len(self.team.turns) + 1
                )
            )
        ):
            raise ValueError("Invalid cooperative comparison configuration or ownership")
        return self


table = Table(
    "cooperative_comparisons",
    MetaData(),
    Column("comparison_id", String(36), primary_key=True),
    Column("revision", BigInteger, nullable=False),
    Column("updated_at_ns", BigInteger, nullable=False),
    Column("payload", Text, nullable=False),
    Column("sha256", String(64), nullable=False),
)


class CooperativeComparisonStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @staticmethod
    def _load(row: Row[tuple[str, int, int, str, str]]) -> CooperativeComparisonRecord:
        if sha256(row.payload.encode("utf-8")).hexdigest() != row.sha256:
            raise ValueError("Cooperative comparison hash mismatch")
        record = CooperativeComparisonRecord.model_validate_json(row.payload)
        if str(record.comparison_id) != row.comparison_id or record.revision != row.revision:
            raise ValueError("Cooperative comparison identity or revision mismatch")
        return record

    def create(
        self,
        task_id: TaskId = "cold-chain-handoff-001-v1",
        *,
        team_only: bool = False,
        model_id: str = DEEPSEEK_MODEL.model,
    ) -> CooperativeComparisonRecord:
        def new_arm(mode: Mode) -> CooperativeArm | SubstitutionArm:
            if task_id == "cold-chain-substitution-001-v1":
                return SubstitutionArm(
                    run_id=uuid4(), mode=mode, provider="deepseek" if team_only else "fake"
                )
            return CooperativeArm(
                run_id=uuid4(), mode=mode, real_handoff=True if team_only else None
            )

        record = CooperativeComparisonRecord(
            comparison_id=uuid4(),
            created_at=datetime.now(UTC),
            task_id=task_id,
            team_only=team_only,
            model=DEEPSEEK_MODEL.model_copy(update={"model": model_id}) if team_only else MODEL,
            single=new_arm("single"),
            team=new_arm("team"),
        )
        payload = record.model_dump_json()
        with self.engine.begin() as connection:
            connection.execute(
                table.insert().values(
                    comparison_id=str(record.comparison_id),
                    revision=record.revision,
                    updated_at_ns=time_ns(),
                    payload=payload,
                    sha256=sha256(payload.encode("utf-8")).hexdigest(),
                )
            )
        return record

    def load(self, comparison_id: UUID) -> CooperativeComparisonRecord:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(table).where(table.c.comparison_id == str(comparison_id))
            ).one_or_none()
            if row is None:
                raise FileNotFoundError("Cooperative comparison not found")
            return self._load(row)

    def recent(self) -> tuple[list[CooperativeComparisonRecord], int]:
        records, unreadable = [], 0
        with self.engine.connect() as connection:
            for row in connection.execute(
                select(table).order_by(table.c.updated_at_ns.desc()).limit(20)
            ):
                try:
                    records.append(self._load(row))
                except ValueError:
                    unreadable += 1
        return records, unreadable

    def publish(
        self, before: CooperativeComparisonRecord, after: CooperativeComparisonRecord
    ) -> CooperativeComparisonRecord:
        """Verify the previous saved value and append at most one confirmed turn."""
        next_record = CooperativeComparisonRecord.model_validate_json(after.model_dump_json())
        if before.completed or next_record.revision != before.revision + 1:
            raise ValueError("Comparison is complete or the revision is invalid")
        if next_record.model_dump(
            exclude={"revision", "resumed", "single", "team", "pending_round"}
        ) != before.model_dump(
            exclude={"revision", "resumed", "single", "team", "pending_round"}
        ) or (before.resumed and not next_record.resumed):
            raise ValueError("Cooperative comparison configuration changed")
        if before.team_only:
            advanced = len(next_record.team.turns) != len(before.team.turns)
            if advanced != (before.pending_round is not None and next_record.pending_round is None):
                raise ValueError("Real responses require a saved pending request")
        changes = 0
        for prev, current in ((before.single, next_record.single), (before.team, next_record.team)):
            if prev == current:
                continue
            changes += 1
            if (
                prev.reason is not None
                or current.run_id != prev.run_id
                or current.mode != prev.mode
                or current.active_ms < prev.active_ms
                or (prev.started and not current.started)
                or current.turns[: len(prev.turns)] != prev.turns
                or len(current.turns) > len(prev.turns) + 1
            ):
                raise ValueError("Saved arm must preserve its confirmed prefix")
        if changes > 1:
            raise ValueError("Only one arm may advance per revision")
        payload = next_record.model_dump_json()
        with self.engine.begin() as connection:
            result = connection.execute(
                table.update()
                .where(
                    table.c.comparison_id == str(before.comparison_id),
                    table.c.revision == before.revision,
                    table.c.sha256 == sha256(before.model_dump_json().encode("utf-8")).hexdigest(),
                )
                .values(
                    revision=next_record.revision,
                    updated_at_ns=time_ns(),
                    payload=payload,
                    sha256=sha256(payload.encode("utf-8")).hexdigest(),
                )
            )
            if result.rowcount != 1:
                raise ValueError("Saved cooperative comparison changed before commit")
        return next_record
