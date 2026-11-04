"""新臺幣金額：單價與成本以整數「分」、單據總計以整數「元」表示。

換算一律用 Decimal 與 ROUND_HALF_UP，不經過浮點數。
"""

from contextlib import AbstractContextManager
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from typing import Any

CURRENCY = "TWD"
"""正式模式的幣別代碼。"""

Cents = int
"""單價與成本，單位為分（1/100 元）。"""

Dollars = int
"""單據總計與稅額，單位為元。"""

_ONE = Decimal(1)

DECIMAL_PREC = 50
"""換算時的有效位數：50 位可精確處理遠超過 int64 的金額，不會因位數不足而出錯。"""


def decimal_context() -> AbstractContextManager[Context]:
    """所有金額與稅額的 Decimal 運算都在這個精度下進行。"""
    return localcontext(prec=DECIMAL_PREC)


def require_int(n: Any, name: str = "金額") -> int:
    """金額必須是整數；浮點數與布林值都拒絕，避免把誤差帶進計算。"""
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError(f"{name}必須是整數")
    return n


def round_half_up(value: Decimal) -> int:
    """四捨五入到整數，0.5 遠離零進位（-0.5 → -1）。"""
    with decimal_context():
        return int(value.quantize(_ONE, rounding=ROUND_HALF_UP))


def line_total_cents(unit_cents: Cents, qty: int) -> Cents:
    """明細金額（分）= 單價（分）× 數量；明細不四捨五入。"""
    return require_int(unit_cents, "單價") * require_int(qty, "數量")


def round_dollars(cents: Cents) -> Dollars:
    """分 → 元，四捨五入：1250 → 13、1249 → 12。"""
    with decimal_context():
        return round_half_up(Decimal(require_int(cents)) / 100)


def format_twd(dollars: Dollars) -> str:
    """`NT$ 1,234`；負數為 `-NT$ 1,234`。"""
    value = require_int(dollars)
    sign = "-" if value < 0 else ""
    return f"{sign}NT$ {abs(value):,}"
