"""Fixed synthetic cold-chain world and role permissions for ADR-057."""

from typing import Literal, cast
from uuid import UUID

from pydantic import Field, JsonValue, ValidationError

from packages.domain.models import Contract, TaskSpec, ToolCall, ToolSchema

Role = Literal["single", "coordinator", "specialist"]
Mode = Literal["single", "team"]
AllowedView = Literal["observer", "single", "coordinator", "specialist"]

ORDER_ID: Literal["ORD-017"] = "ORD-017"
DISPATCH: dict[str, JsonValue] = {
    "order_id": ORDER_ID,
    "sku": "ICE-01",
    "quantity": 3,
    "dock_id": "D3",
    "minimum_hours": 18,
}
LOTS = {"LOT-A": (4, 11), "LOT-B": (5, 24)}
PERMISSIONS: dict[Role, tuple[str, ...]] = {
    "single": ("read_dispatch", "read_inventory", "handoff"),
    "coordinator": ("read_dispatch", "send_dispatch_brief"),
    "specialist": ("read_inventory", "handoff"),
}
ROLES: dict[Mode, tuple[Role, ...]] = {
    "single": ("single",),
    "team": ("coordinator", "specialist"),
}
TASK = TaskSpec(
    id=UUID("0991324b-11d6-4a08-8948-ba9b46655b3d"),
    name="cold-chain-handoff-001-v1",
    version="1.0.0",
    category="cooperation",
    description="Complete a compliant handoff for ORD-017.",
    initial_state={"order_id": ORDER_ID},
    goal_conditions={"rule": "one compliant stock transfer"},
    expected_tools=("read_dispatch", "read_inventory", "send_dispatch_brief", "handoff"),
    max_steps=12,
    token_budget=12000,
    evaluator_config={"split": "development", "source": "synthetic"},
)


class ToolArgs(Contract):
    """Strict tool arguments with no public version field in the tool signature."""


class SendBrief(ToolArgs):
    dispatch_ref: str = Field(min_length=1, max_length=36)


class HandoffArgs(SendBrief):
    lot_id: str = Field(min_length=1, max_length=32)
    dock_id: str = Field(min_length=1, max_length=32)
    inventory_ref: str = Field(min_length=1, max_length=36)


class Delivery(Contract):
    """One actually delivered dispatch brief, tied to its source read."""

    delivery_id: str
    source_event_id: str
    sender: Literal["coordinator"] = "coordinator"
    recipient: Literal["specialist"] = "specialist"
    sequence: Literal[1] = 1
    dispatch: dict[str, JsonValue]

    def message(self) -> dict[str, JsonValue]:
        return {"dispatch_ref": self.delivery_id, "dispatch": self.dispatch.copy()}


class Handoff(Contract):
    order_id: Literal["ORD-017"] = ORDER_ID
    lot_id: str
    dock_id: str
    quantity: int = Field(gt=0)
    dispatch_ref: str
    inventory_ref: str


class Feedback(Contract):
    content: dict[str, JsonValue] = Field(default_factory=dict)
    error: str | None = None
    delivery: Delivery | None = None
    committed: Handoff | None = None
    stock_after: dict[str, int] | None = None


PARAMS: dict[str, type[ToolArgs]] = {
    "read_dispatch": ToolArgs,
    "read_inventory": ToolArgs,
    "send_dispatch_brief": SendBrief,
    "handoff": HandoffArgs,
}
DESCRIPTIONS = {
    "read_dispatch": "Read the order, dock, quantity and shelf-life rule. Takes {}.",
    "read_inventory": "Read candidate lots, quantities and remaining shelf life. Takes {}.",
    "send_dispatch_brief": "Send your dispatch_ref from read_dispatch to the Specialist once.",
    "handoff": "Use eligible stock and your own evidence refs to commit a handoff once.",
}


def available_tools(role: Role) -> list[ToolSchema]:
    """Provide only the tools the active role can execute."""
    tools = []
    for name in PERMISSIONS[role]:
        parameters = PARAMS[name].model_json_schema()
        parameters["properties"].pop("schema_version", None)
        tools.append(
            ToolSchema(
                name=name,
                description=DESCRIPTIONS[name],
                version="cold-chain-v1",
                risk_level="READ_ONLY" if name.startswith("read_") else "LOW_RISK_WRITE",
                parameters=parameters,
            )
        )
    return tools


class ColdChain:
    """One shared inventory ledger and run-scoped receipts held by each role."""

    def __init__(self) -> None:
        self.stock = {lot: quantity for lot, (quantity, _) in LOTS.items()}
        self.dispatch_refs: dict[Role, set[str]] = {role: set() for role in PERMISSIONS}
        self.inventory_refs: dict[Role, set[str]] = {role: set() for role in PERMISSIONS}
        self.delivery: Delivery | None = None
        self.committed: Handoff | None = None

    def apply(self, role: Role, call: ToolCall, event_id: str) -> Feedback:
        """Apply one proposal as the scheduler's actor, with no effect on rejection."""
        if self.committed is not None:
            return Feedback(error="RUN_ALREADY_COMPLETE")
        if call.name not in PERMISSIONS[role]:
            return Feedback(error="FORBIDDEN_TOOL" if call.name in PARAMS else "UNKNOWN_TOOL")
        if "schema_version" in call.arguments:
            return Feedback(error="INVALID_ARGUMENTS")
        try:
            args = PARAMS[call.name].model_validate(call.arguments)
        except ValidationError:
            return Feedback(error="INVALID_ARGUMENTS")

        if call.name == "read_dispatch":
            self.dispatch_refs[role].add(event_id)
            return Feedback(content={"dispatch": DISPATCH.copy(), "dispatch_ref": event_id})
        if call.name == "read_inventory":
            self.inventory_refs[role].add(event_id)
            lots: list[JsonValue] = [
                {
                    "lot_id": lot,
                    "sku": DISPATCH["sku"],
                    "on_hand": self.stock[lot],
                    "remaining_hours": hours,
                }
                for lot, (_, hours) in LOTS.items()
            ]
            return Feedback(content={"lots": lots, "inventory_ref": event_id})
        if call.name == "send_dispatch_brief":
            brief_args = cast(SendBrief, args)
            if brief_args.dispatch_ref not in self.dispatch_refs[role]:
                return Feedback(error="DISPATCH_EVIDENCE_REQUIRED")
            if self.delivery is not None:
                return Feedback(error="BRIEF_ALREADY_SENT")
            self.delivery = Delivery(
                delivery_id=event_id,
                source_event_id=brief_args.dispatch_ref,
                dispatch=DISPATCH.copy(),
            )
            self.dispatch_refs["specialist"].add(self.delivery.delivery_id)
            return Feedback(
                content={"status": "delivered", **self.delivery.message()}, delivery=self.delivery
            )
        return self._handoff(role, cast(HandoffArgs, args))

    def _handoff(self, role: Role, args: HandoffArgs) -> Feedback:
        if (
            args.dispatch_ref not in self.dispatch_refs[role]
            or args.inventory_ref not in self.inventory_refs[role]
        ):
            return Feedback(error="EVIDENCE_REQUIRED")
        if args.dock_id != DISPATCH["dock_id"] or args.lot_id not in LOTS:
            return Feedback(error="INVALID_DESTINATION_OR_LOT")
        quantity, minimum = cast(int, DISPATCH["quantity"]), cast(int, DISPATCH["minimum_hours"])
        if self.stock[args.lot_id] < quantity or LOTS[args.lot_id][1] < minimum:
            return Feedback(error="LOT_INELIGIBLE")
        self.stock[args.lot_id] -= quantity
        self.committed = Handoff(
            lot_id=args.lot_id,
            dock_id=args.dock_id,
            quantity=quantity,
            dispatch_ref=args.dispatch_ref,
            inventory_ref=args.inventory_ref,
        )
        return Feedback(
            content={"handoff": self.committed.model_dump(mode="json")},
            committed=self.committed,
            stock_after=self.stock.copy(),
        )

    def success(self, role: Role) -> bool:
        """Score the committed delivery and actual inventory amounts."""
        return (
            self.committed is not None
            and self.committed.dock_id == DISPATCH["dock_id"]
            and self.committed.lot_id == "LOT-B"
            and self.committed.quantity == DISPATCH["quantity"]
            and self.committed.dispatch_ref in self.dispatch_refs[role]
            and self.committed.inventory_ref in self.inventory_refs[role]
            and self.stock == {"LOT-A": 4, "LOT-B": 2}
        )
