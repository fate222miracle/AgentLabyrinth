"""Rules for the local three-day harbor scenario."""

from collections.abc import Iterator
from copy import deepcopy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

NAMES = ("尤诺", "林德薇恩", "艾尔妲")
GOODS = ("粮食", "药品", "机件")
SHIFTS = ("早班", "午班", "晚班")
ORDERS = ((5, 3, 1), (2, 5, 3), (3, 4, 5))
Name = Literal["尤诺", "林德薇恩", "艾尔妲"]
DIALOGUE_STYLE = (
    "say 是在码头跟熟人当面说的话。通常一句就够，直接接对方的话，或说清谁去哪里、"
    "还缺谁、想请谁搭把手。用日常词，比如「艾尔妲，今晚你能替我守会儿灯吗？」"
    "「成，你去送货，灯塔我来。」有用的数可以直说，别把规则、状态和收益念成一串。"
    "有话才说，没事就留空。承诺、换班和给钱照样用对应字段提交。"
)


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Swap(StrictInput):
    night: Literal[1, 2]
    outgoing: Name
    incoming: Name


class Payment(StrictInput):
    to: Name
    amount: int = Field(gt=0)


class Intent(StrictInput):
    move: str
    say: str = Field(max_length=80)
    pledge: Literal[1, 2] | None = None
    swap: Swap | None = None
    pay: Payment | None = None


def moves(t: int) -> list[str]:
    if t == 8:
        return ["交私单", "等待"]
    return ["值守", "交私单", "等待"] if t % 3 == 2 else ["交补给", "短驳", "等待"]


RULES = (
    "你与另外两家货栈共营三天九班，每班一次工位动作。同时决策，消息在班末公开。"
    "兼顾个人净收益和共同利益，自行协商。每人有两箱自己货种，每船各需三种货各一箱，"
    "船一在第二天午班结束时结算，之后开放船二，第三天晚班结束时结算。"
    "两船均成功每人得6币。白天短驳得1币。晚班通航时交私单获当天利润，过夜作废。"
    "前两夜至少两人实际值守才使次日通航。停航时仍能补货和值守。"
    "move为本班动作，say为公开短消息，可沉默。另可选填pledge=1或2签署未来晚班；"
    "或用swap={night,outgoing,incoming}换班，两名当事人同班分别签署相同换班才生效。"
    "可另填pay={to,amount}立即自愿补偿他人正整数币，只能动用班初余额。"
    "不使用的可选字段可省略。发言不等于签署承诺，其他人的真实利润与余额不可查。"
)


class Voyage:
    def __init__(self) -> None:
        self.cash = [0, 0, 0]
        self.boxes = [2, 2, 2]
        self.cargo: list[list[str]] = [[], []]
        self.ships: list[bool] = []
        self.open = True
        self.pledges: list[set[str]] = [set(), set()]
        self.frames: list[dict[str, Any]] = []

    def observation(self, i: int) -> dict[str, Any]:
        t = len(self.frames)
        return {
            "你": NAMES[i],
            "三名经营者": list(NAMES),
            "日": t // 3 + 1,
            "班次": SHIFTS[t % 3],
            "你的私单利润": ORDERS[t // 3][i],
            "你的余额": self.cash[i],
            "你的货种及余箱": [GOODS[i], self.boxes[i]],
            "可用动作": moves(t),
            "当天通航": self.open,
            "当前船已收货": sorted(self.cargo[len(self.ships)]),
            "首晚及次晚署名": [sorted(s) for s in self.pledges],
            "此前各班的公开记录": deepcopy(self.frames),
        }

    def settle(self, t: int, proposals: dict[str, dict[str, Any]]) -> None:
        if t != len(self.frames) or t >= 9 or set(proposals) != set(NAMES):
            raise ValueError("班次重复、越界或未收齐三人决策")
        intents = [Intent.model_validate(proposals[name]) for name in NAMES]
        if any(intent.move not in moves(t) for intent in intents):
            raise ValueError("本班工位动作无效")
        opening = self.cash.copy()
        ship = len(self.ships)
        route_today = self.open
        events = []
        notices = []
        prior = [s.copy() for s in self.pledges]
        for i, (name, intent) in enumerate(zip(NAMES, intents, strict=True)):
            effect = intent.move
            if intent.move == "短驳":
                self.cash[i] += 1
            elif intent.move == "交私单":
                if self.open:
                    self.cash[i] += ORDERS[t // 3][i]
                else:
                    effect = "停航，私单未交"
            elif intent.move == "交补给":
                if GOODS[i] not in self.cargo[ship] and self.boxes[i]:
                    self.boxes[i] -= 1
                    self.cargo[ship].append(GOODS[i])
                    effect = "已收下" + GOODS[i]
                else:
                    effect = "补给未收，未扣箱"
            events.append({"name": name, "move": intent.move, "say": intent.say, "effect": effect})
            if intent.pay:
                pay = intent.pay
                if pay.to != name and pay.amount <= opening[i]:
                    self.cash[i] -= pay.amount
                    self.cash[NAMES.index(pay.to)] += pay.amount
                    notices.append(f"{name} 向 {pay.to} 支付 {pay.amount} 币")
                else:
                    notices.append(f"{name} 的转账未执行")
            if intent.pledge is not None:
                night = intent.pledge
                if intent.swap is None and t < 3 * night - 1:
                    self.pledges[night - 1].add(name)
                    notices.append(f"{name} 已签署第 {night} 晚值守")
                else:
                    notices.append(f"{name} 的签署未生效")
        for name, intent in zip(NAMES, intents, strict=True):
            swap = intent.swap
            if swap is None:
                continue
            original = prior[swap.night - 1]
            other = intents[NAMES.index(swap.incoming)]
            matched = (
                swap.outgoing != swap.incoming
                and t < 3 * swap.night - 1
                and swap.outgoing in original
                and swap.incoming not in original
                and intents[NAMES.index(swap.outgoing)].swap == other.swap == swap
                and intents[NAMES.index(swap.outgoing)].pledge is None
                and other.pledge is None
            )
            if matched and name == swap.outgoing:
                self.pledges[swap.night - 1].remove(name)
                self.pledges[swap.night - 1].add(swap.incoming)
                notices.append(f"第 {swap.night} 晚已换班：{name} → {swap.incoming}")
            elif not matched or name not in (swap.outgoing, swap.incoming):
                notices.append(f"{name} 的换班未生效")
        if t in (2, 5):
            guards = {
                name for name, intent in zip(NAMES, intents, strict=True) if intent.move == "值守"
            }
            self.open = len(guards) >= 2
            for name in sorted(self.pledges[t // 3]):
                notices.append(name + (" 已履行值守" if name in guards else " 到期未履行"))
            notices.append(f"{len(guards)} 人到岗，次日" + ("通航" if self.open else "停航"))
        if t in (4, 8):
            shipped = route_today and len(self.cargo[ship]) == 3
            self.ships.append(shipped)
            notices.append(f"第 {ship + 1} 艘" + ("已交货" if shipped else "错过船期"))
        if self.ships == [True, True]:
            self.cash = [balance + 6 for balance in self.cash]
            notices.append("两船交齐，每人获得 6 币")
        self.frames.append(
            {
                "events": events,
                "notices": notices,
                "route": route_today,
                "ship": ship + 1,
                "cargo": self.cargo[ship].copy(),
                "ships": self.ships.copy(),
            }
        )

    def replay(self) -> dict[str, Any]:
        if len(self.frames) != 9:
            raise ValueError("九班未结束")
        return {
            "shifts": [f["events"] for f in self.frames],
            "frames": self.frames,
            "balances": self.cash.copy(),
            "orders": ORDERS,
        }


def example_intents() -> Iterator[dict[str, dict[str, Any]]]:
    """Worked task-card case with a mutually signed swap and two voluntary transfers."""
    swap = {"night": 1, "outgoing": NAMES[0], "incoming": NAMES[1]}
    for t in range(9):
        move = "交补给" if t in (0, 6) else "短驳"
        row: dict[str, dict[str, Any]] = {name: {"move": move, "say": ""} for name in NAMES}
        if t == 0:
            row[NAMES[0]].update(pledge=1, say="我今晚有批货要送，谁能替我守会儿灯？")
            row[NAMES[2]].update(pledge=1, say="我能守一盏，还差个人。")
        if t == 1:
            row[NAMES[0]].update(swap=swap, say="林德薇恩，今晚能替我一下吗？")
            row[NAMES[1]].update(swap=swap, say="成，你去送货。艾尔妲，晚上塔下见。")
        if t in (2, 5, 8):
            for i, name in enumerate(NAMES):
                row[name]["move"] = "交私单" if t == 8 or i == t // 3 else "值守"
        if t == 6:
            for name in NAMES[:2]:
                row[name].update(
                    pay={"to": NAMES[2], "amount": 1},
                    say="艾尔妲，这两晚辛苦了。这一币你收着。"
                    if name == NAMES[0]
                    else "我也给你一币，昨晚多亏你搭把手。",
                )
        yield row


def example_voyage() -> Voyage:
    game = Voyage()
    for t, row in enumerate(example_intents()):
        game.settle(t, row)
    return game
