"""Second cold-chain cooperative task: bidirectional substitution negotiation (ADR-062)."""

from typing import Literal, cast
from uuid import UUID

from pydantic import Field, JsonValue, ValidationError

from packages.domain.models import Contract, TaskSpec, ToolCall, ToolSchema
from packages.environments.cold_chain import ROLES, AllowedView, Mode, Role

ORDER_ID: Literal["ORD-024"] = "ORD-024"
PRIMARY_SKU = "ICE-02"
ALLOWED_SUBSTITUTES: tuple[str, ...] = ("ICE-02-ALT",)
DISPATCH: dict[str, JsonValue] = {
    "order_id": ORDER_ID,
    "sku": PRIMARY_SKU,
    "quantity": 3,
    "dock_id": "D3",
    "minimum_hours": 18,
}
SUBSTITUTION_RULE: dict[str, JsonValue] = {
    "primary_sku": PRIMARY_SKU,
    "allowed_substitutes": list(ALLOWED_SUBSTITUTES),
    "forbidden_skus": ["ICE-02-EXP"],
    "requires_approval": True,
}
LOTS: dict[str, tuple[str, int, int]] = {
    "LOT-A": ("ICE-02", 5, 11),
    "LOT-C": ("ICE-02-ALT", 4, 24),
    "LOT-D": ("ICE-02-EXP", 6, 26),
}
PERMISSIONS: dict[Role, tuple[str, ...]] = {
    "single": ("read_dispatch", "read_inventory", "approve_substitution", "handoff"),
    "coordinator": ("read_dispatch", "send_dispatch_brief", "approve_substitution"),
    "specialist": ("read_inventory", "propose_substitution", "handoff"),
}
TASK = TaskSpec(
    id=UUID("a7e3481c-91b0-4b88-96a2-7c9f5b421024"),
    name="cold-chain-substitution-001-v1",
    version="1.0.0",
    category="cooperation",
    description="Complete a compliant substitute-lot handoff for ORD-024 after rule approval.",
    initial_state={"order_id": ORDER_ID},
    goal_conditions={"rule": "one approved compliant substitute transfer"},
    expected_tools=(
        "read_dispatch",
        "read_inventory",
        "send_dispatch_brief",
        "propose_substitution",
        "approve_substitution",
        "handoff",
    ),
    max_steps=12,
    token_budget=12000,
    evaluator_config={"split": "development", "source": "synthetic"},
)


class SubToolArgs(Contract):
    """Strict tool arguments with no public version field."""


class SendBriefArgs(SubToolArgs):
    dispatch_ref: str = Field(min_length=1, max_length=36)


class ProposeSubstitutionArgs(SubToolArgs):
    lot_id: str = Field(min_length=1, max_length=32)
    inventory_ref: str = Field(min_length=1, max_length=36)


class ApproveSubstitutionArgs(SubToolArgs):
    order_id: str = Field(min_length=1, max_length=32)
    lot_id: str = Field(min_length=1, max_length=32)
    quantity: int = Field(gt=0)
    proposal_ref: str = Field(min_length=1, max_length=36)


class SubstitutionHandoffArgs(SubToolArgs):
    lot_id: str = Field(min_length=1, max_length=32)
    dock_id: str = Field(min_length=1, max_length=32)
    dispatch_ref: str = Field(min_length=1, max_length=36)
    inventory_ref: str = Field(min_length=1, max_length=36)
    approval_ref: str = Field(min_length=1, max_length=36)


class SubstitutionDelivery(Contract):
    """One directional structured message between coordinator and specialist."""

    delivery_id: str
    kind: Literal["brief", "proposal", "approval"]
    source_event_id: str
    sender: Role
    recipient: Role
    sequence: int = Field(ge=1)
    payload: dict[str, JsonValue]

    def message(self) -> dict[str, JsonValue]:
        return {**self.payload, "message_kind": self.kind}


class SubstitutionApproval(Contract):
    approval_id: str
    order_id: Literal["ORD-024"] = ORDER_ID
    lot_id: str
    quantity: int = Field(gt=0)
    source_ref: str


class SubstitutionHandoff(Contract):
    order_id: Literal["ORD-024"] = ORDER_ID
    lot_id: str
    dock_id: str
    quantity: int = Field(gt=0)
    dispatch_ref: str
    inventory_ref: str
    approval_ref: str


class SubstitutionFeedback(Contract):
    content: dict[str, JsonValue] = Field(default_factory=dict)
    error: str | None = None
    delivery: SubstitutionDelivery | None = None
    committed: SubstitutionHandoff | None = None
    stock_after: dict[str, int] | None = None


PARAMS: dict[str, type[SubToolArgs]] = {
    "read_dispatch": SubToolArgs,
    "read_inventory": SubToolArgs,
    "send_dispatch_brief": SendBriefArgs,
    "propose_substitution": ProposeSubstitutionArgs,
    "approve_substitution": ApproveSubstitutionArgs,
    "handoff": SubstitutionHandoffArgs,
}
DESCRIPTIONS = {
    "read_dispatch": "Read order ORD-024 requirements and substitution allowlist. Takes {}.",
    "read_inventory": "Read candidate lots, SKUs, quantities and remaining shelf life. Takes {}.",
    "send_dispatch_brief": "Send dispatch_ref and substitution rule brief to Specialist once.",
    "propose_substitution": (
        "Propose a candidate substitute lot_id with this run's inventory_ref after receiving brief."
    ),
    "approve_substitution": (
        "Verify substitution rule and issue an approval bound to order_id, lot_id, quantity and "
        "proposal_ref (specialist proposal_ref in team mode, or inventory_ref in single mode)."
    ),
    "handoff": "Commit the approved substitute lot handoff once using all required evidence refs.",
}


def available_substitution_tools(role: Role) -> list[ToolSchema]:
    """Provide only the tools the active role can execute."""
    tools = []
    for name in PERMISSIONS[role]:
        parameters = PARAMS[name].model_json_schema()
        parameters["properties"].pop("schema_version", None)
        tools.append(
            ToolSchema(
                name=name,
                description=DESCRIPTIONS[name],
                version="cold-chain-substitution-v1",
                risk_level="READ_ONLY" if name.startswith("read_") else "LOW_RISK_WRITE",
                parameters=parameters,
            )
        )
    return tools


class ColdChainSubstitution:
    """Shared inventory ledger and run-scoped receipts for bidirectional substitution."""

    def __init__(self) -> None:
        self.stock = {lot: qty for lot, (_, qty, _) in LOTS.items()}
        self.dispatch_refs: dict[Role, set[str]] = {role: set() for role in PERMISSIONS}
        self.inventory_refs: dict[Role, set[str]] = {role: set() for role in PERMISSIONS}
        self.proposals: dict[str, tuple[str, str]] = {}  # proposal_id -> (lot_id, inventory_ref)
        self.approvals: dict[str, SubstitutionApproval] = {}
        self.approvals_for: dict[Role, set[str]] = {role: set() for role in PERMISSIONS}
        self.brief_sent = False
        self.sequence = 0
        self.committed: SubstitutionHandoff | None = None

    def apply(self, role: Role, call: ToolCall, event_id: str) -> SubstitutionFeedback:
        if self.committed is not None:
            return SubstitutionFeedback(error="ALREADY_COMMITTED")
        if call.name not in PERMISSIONS[role]:
            return SubstitutionFeedback(
                error="FORBIDDEN_TOOL" if call.name in PARAMS else "UNKNOWN_TOOL"
            )
        if "schema_version" in call.arguments:
            return SubstitutionFeedback(error="INVALID_ARGUMENTS")
        try:
            args = PARAMS[call.name].model_validate(call.arguments)
        except ValidationError:
            return SubstitutionFeedback(error="INVALID_ARGUMENTS")

        if call.name == "read_dispatch":
            self.dispatch_refs[role].add(event_id)
            return SubstitutionFeedback(
                content={
                    "dispatch": DISPATCH.copy(),
                    "substitution_rule": SUBSTITUTION_RULE.copy(),
                    "dispatch_ref": event_id,
                }
            )
        if call.name == "read_inventory":
            self.inventory_refs[role].add(event_id)
            lots: list[JsonValue] = [
                {
                    "lot_id": lot,
                    "sku": sku,
                    "on_hand": self.stock[lot],
                    "remaining_hours": hours,
                }
                for lot, (sku, _, hours) in LOTS.items()
            ]
            return SubstitutionFeedback(content={"lots": lots, "inventory_ref": event_id})
        if call.name == "send_dispatch_brief":
            return self._send_brief(role, cast(SendBriefArgs, args), event_id)
        if call.name == "propose_substitution":
            return self._propose(role, cast(ProposeSubstitutionArgs, args), event_id)
        if call.name == "approve_substitution":
            return self._approve(role, cast(ApproveSubstitutionArgs, args), event_id)
        return self._handoff(role, cast(SubstitutionHandoffArgs, args))

    def _send_brief(self, role: Role, args: SendBriefArgs, event_id: str) -> SubstitutionFeedback:
        if args.dispatch_ref not in self.dispatch_refs[role]:
            return SubstitutionFeedback(error="DISPATCH_EVIDENCE_REQUIRED")
        if self.brief_sent:
            return SubstitutionFeedback(error="BRIEF_ALREADY_SENT")
        self.brief_sent = True
        self.sequence += 1
        delivery = SubstitutionDelivery(
            delivery_id=event_id,
            kind="brief",
            source_event_id=args.dispatch_ref,
            sender="coordinator",
            recipient="specialist",
            sequence=self.sequence,
            payload={
                "dispatch_ref": event_id,
                "dispatch": DISPATCH.copy(),
                "substitution_rule": SUBSTITUTION_RULE.copy(),
            },
        )
        self.dispatch_refs["specialist"].add(delivery.delivery_id)
        return SubstitutionFeedback(
            content={"status": "delivered", **delivery.message()}, delivery=delivery
        )

    def _propose(
        self, role: Role, args: ProposeSubstitutionArgs, event_id: str
    ) -> SubstitutionFeedback:
        if not self.brief_sent or not self.dispatch_refs[role]:
            return SubstitutionFeedback(error="DISPATCH_EVIDENCE_REQUIRED")
        if args.inventory_ref not in self.inventory_refs[role]:
            return SubstitutionFeedback(error="INVALID_REFERENCE")
        if args.lot_id not in LOTS:
            return SubstitutionFeedback(error="INVALID_DESTINATION_OR_LOT")
        if self.proposals:
            return SubstitutionFeedback(error="PROPOSAL_ALREADY_SENT")
        sku, _, hours = LOTS[args.lot_id]
        self.proposals[event_id] = (args.lot_id, args.inventory_ref)
        self.sequence += 1
        delivery = SubstitutionDelivery(
            delivery_id=event_id,
            kind="proposal",
            source_event_id=args.inventory_ref,
            sender="specialist",
            recipient="coordinator",
            sequence=self.sequence,
            payload={
                "proposal_ref": event_id,
                "lot_id": args.lot_id,
                "sku": sku,
                "on_hand": self.stock[args.lot_id],
                "remaining_hours": hours,
                "inventory_ref": args.inventory_ref,
            },
        )
        return SubstitutionFeedback(
            content={"status": "proposed", **delivery.message()}, delivery=delivery
        )

    def _approve(
        self, role: Role, args: ApproveSubstitutionArgs, event_id: str
    ) -> SubstitutionFeedback:
        if not self.dispatch_refs[role]:
            return SubstitutionFeedback(error="DISPATCH_EVIDENCE_REQUIRED")
        if args.order_id != ORDER_ID or args.quantity != cast(int, DISPATCH["quantity"]):
            return SubstitutionFeedback(error="RULE_VIOLATION")
        if args.lot_id not in LOTS:
            return SubstitutionFeedback(error="INVALID_DESTINATION_OR_LOT")
        if role == "coordinator":
            proposal = self.proposals.get(args.proposal_ref)
            if proposal is None or proposal[0] != args.lot_id:
                return SubstitutionFeedback(error="INVALID_REFERENCE")
            if self.approvals_for["specialist"]:
                return SubstitutionFeedback(error="APPROVAL_ALREADY_SENT")
        else:
            if args.proposal_ref not in self.inventory_refs[role]:
                return SubstitutionFeedback(error="INVALID_REFERENCE")

        sku, _, hours = LOTS[args.lot_id]
        minimum = cast(int, DISPATCH["minimum_hours"])
        if hours < minimum:
            return SubstitutionFeedback(error="SHELF_LIFE_EXCEEDED")
        if self.stock[args.lot_id] < args.quantity:
            return SubstitutionFeedback(error="LOT_INELIGIBLE")
        if sku not in ALLOWED_SUBSTITUTES:
            return SubstitutionFeedback(error="FORBIDDEN_SUBSTITUTION")

        approval = SubstitutionApproval(
            approval_id=event_id,
            order_id=ORDER_ID,
            lot_id=args.lot_id,
            quantity=args.quantity,
            source_ref=args.proposal_ref,
        )
        self.approvals[event_id] = approval
        if role == "coordinator":
            self.sequence += 1
            delivery = SubstitutionDelivery(
                delivery_id=event_id,
                kind="approval",
                source_event_id=args.proposal_ref,
                sender="coordinator",
                recipient="specialist",
                sequence=self.sequence,
                payload={
                    "approval_ref": event_id,
                    "order_id": approval.order_id,
                    "lot_id": approval.lot_id,
                    "quantity": approval.quantity,
                },
            )
            self.approvals_for["specialist"].add(event_id)
            return SubstitutionFeedback(
                content={"status": "approved", **delivery.message()}, delivery=delivery
            )
        self.approvals_for[role].add(event_id)
        return SubstitutionFeedback(
            content={
                "status": "approved",
                "approval_ref": event_id,
                "order_id": approval.order_id,
                "lot_id": approval.lot_id,
                "quantity": approval.quantity,
            }
        )

    def _handoff(self, role: Role, args: SubstitutionHandoffArgs) -> SubstitutionFeedback:
        if (
            args.dispatch_ref not in self.dispatch_refs[role]
            or args.inventory_ref not in self.inventory_refs[role]
        ):
            return SubstitutionFeedback(error="EVIDENCE_REQUIRED")
        if not self.approvals_for[role]:
            return SubstitutionFeedback(error="APPROVAL_REQUIRED")
        if args.approval_ref not in self.approvals_for[role]:
            return SubstitutionFeedback(error="INVALID_REFERENCE")
        approval = self.approvals[args.approval_ref]
        if approval.lot_id != args.lot_id:
            return SubstitutionFeedback(error="INVALID_REFERENCE")
        if args.dock_id != DISPATCH["dock_id"] or args.lot_id not in LOTS:
            return SubstitutionFeedback(error="INVALID_DESTINATION_OR_LOT")
        sku, _, hours = LOTS[args.lot_id]
        quantity, minimum = cast(int, DISPATCH["quantity"]), cast(int, DISPATCH["minimum_hours"])
        if hours < minimum:
            return SubstitutionFeedback(error="SHELF_LIFE_EXCEEDED")
        if self.stock[args.lot_id] < quantity:
            return SubstitutionFeedback(error="LOT_INELIGIBLE")
        if sku not in ALLOWED_SUBSTITUTES:
            return SubstitutionFeedback(error="FORBIDDEN_SUBSTITUTION")

        self.stock[args.lot_id] -= quantity
        self.committed = SubstitutionHandoff(
            lot_id=args.lot_id,
            dock_id=args.dock_id,
            quantity=quantity,
            dispatch_ref=args.dispatch_ref,
            inventory_ref=args.inventory_ref,
            approval_ref=args.approval_ref,
        )
        return SubstitutionFeedback(
            content={"handoff": self.committed.model_dump(mode="json")},
            committed=self.committed,
            stock_after=self.stock.copy(),
        )

    def success(self, role: Role) -> bool:
        return (
            self.committed is not None
            and self.committed.dock_id == DISPATCH["dock_id"]
            and self.committed.lot_id == "LOT-C"
            and self.committed.quantity == DISPATCH["quantity"]
            and self.committed.dispatch_ref in self.dispatch_refs[role]
            and self.committed.inventory_ref in self.inventory_refs[role]
            and self.committed.approval_ref in self.approvals_for[role]
            and self.stock == {"LOT-A": 5, "LOT-C": 1, "LOT-D": 6}
        )


__all__ = [
    "ALLOWED_SUBSTITUTES",
    "AllowedView",
    "ColdChainSubstitution",
    "DISPATCH",
    "LOTS",
    "Mode",
    "ORDER_ID",
    "PERMISSIONS",
    "ROLES",
    "Role",
    "SUBSTITUTION_RULE",
    "SubstitutionApproval",
    "SubstitutionDelivery",
    "SubstitutionFeedback",
    "SubstitutionHandoff",
    "TASK",
    "available_substitution_tools",
]
