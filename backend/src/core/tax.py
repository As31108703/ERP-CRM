"""營業稅計算：單據層級以整數元計算並四捨五入到元，明細不分攤稅額。

稅率是參數（預設 5%），不寫死在計算裡；全程使用 Decimal。
"""

from decimal import Decimal
from typing import Literal, get_args

from src.core.twd import Dollars, decimal_context, require_int, round_half_up

TaxType = Literal["taxable", "zero_rated", "exempt"]
"""應稅、零稅率、免稅。"""

TAX_TYPES: tuple[str, ...] = get_args(TaxType)

# 稅別的白話名稱（`GET /api/v1/erp/options` 的 `tax_types` 取自這裡），依 TAX_TYPES 的順序
TAX_TYPE_LABELS: dict[str, str] = {"taxable": "應稅", "zero_rated": "零稅率", "exempt": "免稅"}
if tuple(TAX_TYPE_LABELS) != TAX_TYPES:
    raise RuntimeError("TAX_TYPE_LABELS 必須與 TaxType 的稅別一致")

DEFAULT_TAX_RATE = Decimal("0.05")


def _rate(rate: Decimal | str | int) -> Decimal:
    """稅率只接受 Decimal、字串或整數；float 帶有二進位誤差，直接拒絕。"""
    if isinstance(rate, bool) or not isinstance(rate, Decimal | str | int):
        raise TypeError("稅率必須是 Decimal、字串或整數，不接受浮點數")
    return Decimal(rate)


def _is_taxable(tax_type: TaxType) -> bool:
    if tax_type not in TAX_TYPES:
        raise ValueError("稅別必須是 taxable、zero_rated 或 exempt")
    return tax_type == "taxable"


def add_tax(
    net: Dollars, tax_type: TaxType, rate: Decimal | str | int = DEFAULT_TAX_RATE
) -> tuple[Dollars, Dollars, Dollars]:
    """未稅元 → (未稅, 稅額, 含稅)；稅額 = round(未稅 × 稅率)。"""
    net = require_int(net)
    rate = _rate(rate)
    if not _is_taxable(tax_type):
        return net, 0, net
    with decimal_context():
        tax = round_half_up(Decimal(net) * rate)
    return net, tax, net + tax


def split_inclusive(
    total: Dollars, tax_type: TaxType, rate: Decimal | str | int = DEFAULT_TAX_RATE
) -> tuple[Dollars, Dollars, Dollars]:
    """含稅元 → (未稅, 稅額, 含稅)；未稅 = round(含稅 ÷ (1 + 稅率))，稅額 = 含稅 − 未稅。"""
    total = require_int(total)
    rate = _rate(rate)
    if not _is_taxable(tax_type):
        return total, 0, total
    with decimal_context():
        net = round_half_up(Decimal(total) / (1 + rate))
    return net, total - net, total
