"""數量（子專案 2 §5.2）：資料庫 `NUMERIC(18,4)`，Python 端一律 `Decimal`。

只接受 `str`、`int`、`Decimal`；浮點數帶有二進位誤差、布林值不是數量，都拒絕。
字串只接受十進位寫法（可帶負號與小數點，不接受指數、千分位或空字串）。
"""

import re
from decimal import Decimal, InvalidOperation

from src.core.problem import Problem

QTY_PLACES = 4
_QUANTUM = Decimal(1).scaleb(-QTY_PLACES)
# NUMERIC(18,4)：整數部分最多 14 位
_MAX = Decimal(10) ** (18 - QTY_PLACES)
_QTY_RE = re.compile(r"-?[0-9]+(\.[0-9]+)?", re.ASCII)


def _invalid(field: str) -> Problem:
    return Problem(
        422,
        "quantity_invalid",
        "數量要填數字，最多 4 位小數",
        detail={"field": field},
    )


def _to_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise _invalid(field)
    if isinstance(value, str):
        text = value.strip()
        if _QTY_RE.fullmatch(text) is None:
            raise _invalid(field)
        value = text
    try:
        q = Decimal(value)
    except InvalidOperation:
        raise _invalid(field) from None
    if not q.is_finite():
        raise _invalid(field)
    return q


def parse_qty(
    value: object,
    *,
    allow_fraction: bool,
    field: str = "qty",
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    """驗證並回傳數量（量化到 4 位小數）。

    不是數字、超過 4 位小數、超出範圍、為 0（`allow_zero` 除外）或負數（`allow_negative`
    除外）時 422 `quantity_invalid`；商品不允許小數卻有小數時 422 `quantity_fraction`。"""
    q = _to_decimal(value, field)
    # 先比範圍再量化（超大的值量化時會超出 Decimal 精度）
    if abs(q) >= _MAX or q != q.quantize(_QUANTUM):
        raise _invalid(field)
    if (q == 0 and not allow_zero) or (q < 0 and not allow_negative):
        raise _invalid(field)
    if not allow_fraction and q != q.to_integral_value():
        raise Problem(
            422,
            "quantity_fraction",
            "這項商品的數量不能有小數",
            detail={"field": field},
        )
    return q.quantize(_QUANTUM)


def format_qty(q: Decimal) -> str:
    """去掉多餘的 0：`12.5000` → `12.5`、`100.0000` → `100`；不使用科學記號。"""
    out = format(q.normalize(), "f")
    return "0" if out in ("-0", "0") else out
