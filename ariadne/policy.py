"""Decide one bounded action from trusted facts. No I/O or approval storage."""

from dataclasses import dataclass, field
from typing import Literal


Outcome = Literal["execute", "prepare", "reconcile", "ask", "owner_only", "deny"]
Level = Literal["L0", "L1", "L2", "L3", "L4"]

INTERNAL_ACTIONS = frozenset({"draft", "checklist"})
AUTO_ACTIONS = INTERNAL_ACTIONS | {"status", "incident", "remind"}
_KNOWN_ACTIONS = AUTO_ACTIONS | {"compute", "promise"}


@dataclass(frozen=True, slots=True)
class Decision:
    outcome: Outcome
    reason: str
    level: Level


@dataclass(frozen=True, slots=True)
class Policy:
    """One pre-scoped grant snapshot. The caller must verify scope at dispatch."""

    auto_actions: frozenset[str]
    enabled: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("启用开关必须明确为真或假。")
        if type(self.auto_actions) not in (set, frozenset):
            raise ValueError("常设授权必须使用明确的动作集合。")
        # Snapshot the set before validation so later edits cannot add authority.
        actions = frozenset(self.auto_actions)
        if any(type(action) is not str or action not in AUTO_ACTIONS for action in actions):
            raise ValueError("常设授权只能包含已定义的低风险动作。")
        object.__setattr__(self, "auto_actions", actions)

    def decide(
        self,
        action: str,
        *,
        member: bool,
        verified: bool,
        evidence: bool = True,
        recipient_ok: bool = True,
        previous: str = "absent",
        approved: bool = False,
    ) -> Decision:
        """Classify the next step. Only execute permits the requested operation."""
        if not self.enabled:
            return Decision("deny", "已停用，不能执行新动作。", "L4")
        if verified is not True or member is not True:
            return Decision("deny", "身份或项目资格未核实。", "L4")
        if type(action) is not str or action not in _KNOWN_ACTIONS:
            return Decision("deny", "该动作不在允许范围内。", "L4")
        if recipient_ok is not True:
            return Decision("deny", "对象或可见范围未通过核验。", "L4")
        if type(approved) is not bool or type(evidence) is not bool:
            return Decision("deny", "批准状态或证据标记无效。", "L4")
        if action == "promise":
            return Decision("owner_only", "对客承诺须由本人亲自作出。", "L3")

        # Only a confirmed absence permits a fresh attempt, even with approval.
        if type(previous) is not str or previous != "absent":
            return Decision("reconcile", "先核对上次操作的凭据，禁止重复提交。", "L0")
        if not evidence:
            return Decision("prepare", "依据不足，只能在已获准范围内查证和草拟。", "L0")

        if action == "compute":
            if approved:
                return Decision("execute", "本次计算已获逐次批准。", "L2")
            return Decision("ask", "本次计算需要本人确认执行范围和限额。", "L2")

        if action in self.auto_actions:
            if action in INTERNAL_ACTIONS:
                return Decision("execute", "已获准在内部生成材料。", "L0")
            return Decision("execute", "符合当前常设授权的通知范围。", "L1")
        if approved:
            level: Level = "L0" if action in INTERNAL_ACTIONS else "L2"
            return Decision("execute", "仅本次动作已获批准。", level)
        return Decision("prepare", "没有该动作的授权，只做内部准备。", "L0")
