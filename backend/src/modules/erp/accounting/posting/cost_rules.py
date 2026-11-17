"""月底成本傳票（細部設計 §5.4；事件 `cost.period_closed`，金額全部是分）。

規則仍是純函式：本月直接人工、製造費用各科目的發生額由入帳引擎事先放進 `RuleInput.extra`
（`labor_weights`、`overhead_weights`：`{科目 id: 元}`，依代碼排序；`account_names`：
`{科目 id: 名稱}`，來源 `conversion.rule_extra`）。

先依 payload 算出「每個科目的分淨額」（借正貸負），再一次換算成元（`to_dollar_lines`）：

| payload | 借 | 貸 |
|---|---|---|
| `cogs.shipment[t]`、`cogs.store_sale[t]` | `cogs` | 存貨（`t` 的角色） |
| `sales_returns[t]` | 存貨 | `cogs` |
| `adjustments.count_gain[t]`、`other[t]`（正數） | 存貨 | `inventory_gain_loss` |
| `adjustments.count_loss[t]`、`scrap[t]`、`sample[t]` | `inventory_gain_loss` | 存貨 |
| `adjustments.other[t]`（負數） | `inventory_gain_loss` | 存貨 |
| `issue_by_type[t]` | `wip` | 存貨 |
| `labor_minor` | `wip` | `cost_class = mfg_labor` 的科目（整數元，依發生額比例最大餘數法） |
| `overhead_minor` | `wip` | `cost_class = mfg_overhead` 的科目（同上） |
| `subcontract_minor` | `wip` | `subcontract_wip` |
| `fg_receipt_by_type[t]` | 存貨 | `wip` |
| `production_loss_minor` | `production_loss` | `wip` |

金額是帶正負號的分淨額，所以負數（例如在製品轉負改記生產損失時 `production_loss_minor < 0`）
自動記到另一邊。`wip_opening_minor`、`wip_ending_minor`、`ending_inventory` 不入帳：期初在製品
已在總帳（期初餘額或上個月的成本傳票），本月只記變動。

缺少的鍵視為 0（payload 第 1 版一律列出每一種商品）；金額不是整數、商品種類不認得而金額不是
0、`yyyymm` 不正確時 422 `event_incomplete`。本月有人工／製造費用卻沒有可以入帳的那一類科目時
409 `cost_class_missing`（入帳待處理給「前往科目表」、重新入帳與手動完成）；手動完成時那一組分錄
不帶入，摘要寫出請補上的分錄。

摘要只列有金額的部分：銷貨成本、製造、盤點與調整、尾差說明；全部都是 0 卻仍有分錄時（例如
商品存貨與原料存貨之間轉列）用一句通用說明（`GENERIC_SUMMARY`）。
"""

import calendar
import uuid
from datetime import date
from typing import Any

from src.core.problem import Problem
from src.core.twd import round_dollars
from src.modules.erp.accounting.coa import roles as role_defs
from src.modules.erp.accounting.coa.templates import COST_CLASS_LABELS, LABOR, OVERHEAD
from src.modules.erp.accounting.posting.rules import (
    INVENTORY_ROLES,
    ITEM_TYPE_ROLES,
    RuleInput,
    RuleOutput,
    incomplete,
    is_partial,
)
from src.modules.erp.accounting.posting.summaries import month
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.accounting.voucher.service import LineIn

COST_CLASS_MISSING = "cost_class_missing"
# 各部分淨額都是 0、只有存貨科目之間轉列時的摘要（Task 7 R-M2）
GENERIC_SUMMARY = "本月成本的增減互相抵銷，只在存貨科目之間轉列"
# 減少存貨的調整原因（`count_gain` 增加；`other` 依正負號）
_DECREASE_REASONS = ("count_loss", "scrap", "sample")


def to_dollar_lines(
    cents_by_account: dict[uuid.UUID, int],
    protected: frozenset[uuid.UUID] = frozenset(),
) -> tuple[list[LineIn], int, uuid.UUID | None]:
    """每個科目的分淨額（借正貸負，合計必須是 0）→ 元的分錄。

    每個科目 `round_half_up(|分| ÷ 100)`；借貸差額加到短少那一邊金額最大的一列（同額取分較大、
    再取先出現的）。`protected` 的科目（工費科目，金額已是整數元）不併尾差，除非短少那一邊
    只有它們。金額為 0 的科目不出列；借方在前、貸方在後，各依出現順序。
    回傳（分錄, 尾差元, 併入尾差的科目 id；沒有尾差時 None）。"""
    if sum(cents_by_account.values()) != 0:
        raise ValueError("各科目的分淨額合計不是 0")
    dollars = {a: round_dollars(c) for a, c in cents_by_account.items() if c != 0}
    diff = sum(dollars.values())
    target: uuid.UUID | None = None
    if diff:
        # diff > 0：借方多、貸方短少 → 加到貸方；diff < 0 反之
        short_credit = diff > 0
        side = [a for a in dollars if (cents_by_account[a] < 0) == short_credit]
        candidates = [a for a in side if a not in protected] or side
        target = max(candidates, key=lambda a: (abs(dollars[a]), abs(cents_by_account[a])))
        dollars[target] -= diff
    debits = [LineIn(account_id=a, debit=v) for a, v in dollars.items() if v > 0]
    credits = [LineIn(account_id=a, credit=-v) for a, v in dollars.items() if v < 0]
    return debits + credits, abs(diff), target


# --- payload ----------------------------------------------------------------------------------


def _int(inp: RuleInput, value: object, what: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        if is_partial(inp):
            return 0
        raise incomplete(inp, f"{what}不是整數")
    return value


def _by_type(inp: RuleInput, source: object, what: str) -> dict[str, int]:
    """`{商品種類: 分}`；金額 0 的種類略過，其他不認得的種類 422。"""
    if source is None:
        return {}
    if not isinstance(source, dict):
        if is_partial(inp):
            return {}
        raise incomplete(inp, f"{what}的格式不正確")
    out: dict[str, int] = {}
    for item_type, value in source.items():
        amount = _int(inp, value, what)
        if amount == 0:
            continue
        if ITEM_TYPE_ROLES.get(item_type) not in INVENTORY_ROLES:
            if is_partial(inp):
                continue
            raise incomplete(inp, f"{what}有不認得的商品種類 {item_type}")
        out[item_type] = amount
    return out


def _period(inp: RuleInput) -> str:
    raw = inp.payload.get("yyyymm")
    if isinstance(raw, str) and len(raw) == 6 and raw.isdigit() and 1 <= int(raw[4:]) <= 12:
        return raw
    if is_partial(inp):
        return f"{inp.occurred_on.year:04d}{inp.occurred_on.month:02d}"
    raise incomplete(inp, "缺少結算月份")


def _last_day(yyyymm: str) -> date:
    year, m = int(yyyymm[:4]), int(yyyymm[4:])
    return date(year, m, calendar.monthrange(year, m)[1])


class _Cents:
    """每個科目的分淨額（借正貸負），依第一次出現的順序。"""

    def __init__(self, inp: RuleInput) -> None:
        self.inp = inp
        self.by_account: dict[uuid.UUID, int] = {}
        # 工費科目（金額是整數元，不併尾差）
        self.protected: set[uuid.UUID] = set()
        # 手動完成時找不到科目的工費：（類別, 元）
        self.missing: list[tuple[str, int]] = []

    def add(self, account_id: uuid.UUID, cents: int) -> None:
        self.by_account[account_id] = self.by_account.get(account_id, 0) + cents

    def move(self, debit_role: str, credit_role: str, cents: int) -> None:
        """借 `debit_role`、貸 `credit_role` 各 `cents`（負數時方向相反）。"""
        if cents == 0:
            return
        self.add(self.inp.roles.get(debit_role), cents)
        self.add(self.inp.roles.get(credit_role), -cents)


def _stock(item_type: str) -> str:
    return ITEM_TYPE_ROLES[item_type]


def _weights(inp: RuleInput, key: str) -> dict[uuid.UUID, int]:
    raw = inp.extra.get(key)
    if not isinstance(raw, dict):
        return {}
    return {uuid.UUID(str(a)): max(0, int(v)) for a, v in raw.items()}


def _class_missing(cost_class: str) -> Problem:
    label = COST_CLASS_LABELS[cost_class]
    return Problem(
        409,
        COST_CLASS_MISSING,
        f"本月有{label}要轉入在製品，但科目表裡沒有可以記帳的『{label}』科目"
        "（官方代碼 514 直接人工、515–516 製造費用底下的科目）。請到科目表確認後再重新入帳",
        detail={"cost_class": cost_class},
    )


def largest_remainder(total: int, weights: list[int]) -> list[int]:
    """把整數 `total` 依權重分成整數，總和恰好等於 `total`（最大餘數法）：先取無條件捨去，
    剩下的一個一個給餘數最大的（同餘數取前面的）。權重合計為 0 時整筆給第一個。"""
    if not weights:
        return []
    sign, amount = (-1, -total) if total < 0 else (1, total)
    whole = sum(weights)
    if whole <= 0:
        return [sign * amount if i == 0 else 0 for i in range(len(weights))]
    out = [amount * w // whole for w in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(amount * weights[i] % whole), i))
    for i in order[: amount - sum(out)]:
        out[i] += 1
    return [sign * v for v in out]


def _conversion(inp: RuleInput, cents: _Cents, cost_class: str, total: int) -> None:
    """借 `wip`、貸這一類科目：類別金額先換成整數元，依本月發生額比例以最大餘數法分到各科目
    （權重全為 0 時記在代碼最小的那個科目），所以這一類各列合計恰好等於類別金額，換算時
    不產生尾差，尾差也不會併到別的科目（`unallocated` 不會出現假的 1 元）。"""
    dollars = round_dollars(total)
    if dollars == 0:
        return
    weights = _weights(inp, "labor_weights" if cost_class == LABOR else "overhead_weights")
    if not weights:
        if is_partial(inp):
            # 手動完成：這一組分錄不帶入，摘要請使用者補上
            cents.missing.append((cost_class, dollars))
            return
        raise _class_missing(cost_class)
    cents.add(inp.roles.get("wip"), dollars * 100)
    accounts = list(weights)
    for account_id, share in zip(
        accounts, largest_remainder(dollars, [weights[a] for a in accounts]), strict=True
    ):
        if share:
            cents.add(account_id, -share * 100)
            cents.protected.add(account_id)


def _account_name(inp: RuleInput, account_id: uuid.UUID) -> str:
    names = inp.extra.get("account_names")
    if isinstance(names, dict):
        name = names.get(account_id) or names.get(str(account_id))
        if isinstance(name, str) and name:
            return name
    # 測試替身或名稱查不到：用角色的白話名稱
    for role in role_defs.ROLES:
        try:
            if inp.roles.get(role) == account_id:
                return role_defs.label(role)
        except Problem:
            continue
    return "金額最大的一列"


def cost_period_closed(inp: RuleInput) -> RuleOutput:
    p: dict[str, Any] = inp.payload
    yyyymm = _period(inp)
    cents = _Cents(inp)
    # 銷貨成本
    cogs_src = p.get("cogs")
    cogs_src = cogs_src if isinstance(cogs_src, dict) else {}
    cogs_cents = 0
    for key, what in (("shipment", "出貨成本"), ("store_sale", "門市銷售成本")):
        for t, v in _by_type(inp, cogs_src.get(key), what).items():
            cents.move("cogs", _stock(t), v)
            cogs_cents += v
    for t, v in _by_type(inp, p.get("sales_returns"), "銷貨退回成本").items():
        cents.move(_stock(t), "cogs", v)
        cogs_cents -= v
    # 庫存調整與盤點
    adjustments = p.get("adjustments")
    adjustments = adjustments if isinstance(adjustments, dict) else {}
    adjusted = 0  # 存貨因盤點與調整的淨增加（分）
    for t, v in _by_type(inp, adjustments.get("count_gain"), "盤盈").items():
        cents.move(_stock(t), "inventory_gain_loss", v)
        adjusted += v
    for reason in _DECREASE_REASONS:
        for t, v in _by_type(inp, adjustments.get(reason), "存貨減少").items():
            cents.move("inventory_gain_loss", _stock(t), v)
            adjusted -= v
    for t, v in _by_type(inp, adjustments.get("other"), "其他調整").items():
        cents.move(_stock(t), "inventory_gain_loss", v)
        adjusted += v
    # 製造
    issue = _by_type(inp, p.get("issue_by_type"), "領料")
    for t, v in issue.items():
        cents.move("wip", _stock(t), v)
    labor = _int(inp, p.get("labor_minor"), "直接人工")
    overhead = _int(inp, p.get("overhead_minor"), "製造費用")
    _conversion(inp, cents, LABOR, labor)
    _conversion(inp, cents, OVERHEAD, overhead)
    subcontract = _int(inp, p.get("subcontract_minor"), "委外加工費")
    cents.move("wip", "subcontract_wip", subcontract)
    fg = _by_type(inp, p.get("fg_receipt_by_type"), "完工入庫")
    for t, v in fg.items():
        cents.move(_stock(t), "wip", v)
    loss = _int(inp, p.get("production_loss_minor"), "生產損失")
    cents.move("production_loss", "wip", loss)

    lines, tail, target = to_dollar_lines(cents.by_account, frozenset(cents.protected))
    parts: list[str] = []
    if cogs_cents:
        parts.append(
            f"本月賣出商品的成本是 {yuan(round_dollars(cogs_cents))} 元，從存貨轉成銷貨成本"
        )
    issue_total, fg_total = sum(issue.values()), sum(fg.values())
    if issue_total or labor or overhead or subcontract or fg_total or loss:
        mfg = (
            f"在製品投入材料 {yuan(round_dollars(issue_total))} 元、"
            f"人工 {yuan(round_dollars(labor))} 元、製造費用 {yuan(round_dollars(overhead))} 元，"
            f"完工轉出 {yuan(round_dollars(fg_total))} 元"
        )
        if subcontract:
            mfg += f"，委外加工 {yuan(round_dollars(subcontract))} 元"
        if loss:
            mfg += f"，生產損失 {yuan(round_dollars(loss))} 元"
        parts.append(mfg)
    if adjusted:
        way = "增加" if adjusted > 0 else "減少"
        parts.append(f"盤點與調整使存貨{way} {yuan(abs(round_dollars(adjusted)))} 元")
    if target is not None:
        parts.append(f"四捨五入尾差 {tail} 元已併入{_account_name(inp, target)}")
    if not parts and lines:
        # 各部分的淨額都是 0 卻仍有分錄（例如出貨的商品成本與銷貨退回的原料成本互相抵銷）
        parts.append(GENERIC_SUMMARY)
    summary = f"{month(yyyymm)} 月成本結算：" + "；".join(parts)
    if cents.missing:
        what = "、".join(
            f"借在製品、貸『{COST_CLASS_LABELS[k]}』{yuan(v)} 元" for k, v in cents.missing
        )
        summary += f"（系統找不到可以記帳的工費科目、請補上的分錄：{what}）"
    return RuleOutput(lines, summary, _last_day(yyyymm))
