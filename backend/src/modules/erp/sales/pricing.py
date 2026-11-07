"""銷售的價格規則掛鉤（子專案 2 §5.8、§5.9）。

零售模組（Task 12）以 `register(fn)` 登記價格規則；銷售模組不知道規則的內容。報價、訂單、
出貨單建立或整份取代明細時呼叫 `apply(ctx, doc_date, lines)`：每一列回傳 `PricingResult`
（套用的規則，`unit_price_minor`／`discount_pct` 為 None 表示不改）或 None（沒有規則）。
沒有登記時全部 None。明細存下 `applied_rule_id`、`applied_rule_label`；使用者以
`remove_rule: true` 移除時該列不套用。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.platform.context import CommandContext


@dataclass(frozen=True)
class PricingLine:
    item_id: uuid.UUID
    qty: Decimal
    unit_price_minor: int
    price_includes_tax: bool


@dataclass(frozen=True)
class PricingResult:
    unit_price_minor: int | None
    discount_pct: Decimal | None
    rule_id: uuid.UUID
    rule_label: str


PricingFn = Callable[[CommandContext, date, list[PricingLine]], list[PricingResult | None]]
_FN: list[PricingFn] = []


def register(fn: PricingFn) -> None:
    """登記價格規則（只有一個；再登記時取代原本的）。"""
    _FN[:] = [fn]


def clear() -> None:
    _FN.clear()


def apply(
    ctx: CommandContext, doc_date: date, lines: list[PricingLine]
) -> list[PricingResult | None]:
    if not _FN or not lines:
        return [None] * len(lines)
    out = _FN[0](ctx, doc_date, lines)
    if len(out) != len(lines):
        raise RuntimeError("價格規則回傳的列數與明細不符")
    return out
