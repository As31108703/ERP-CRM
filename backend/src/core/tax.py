"""營業稅計算：單據層級以整數元計算並四捨五入到元，明細不分攤稅額。

稅率是參數（預設 5%），不寫死在計算裡；全程使用 Decimal。
"""

from decimal import Decimal
from typing import Literal, get_args

from src.core.twd import Dollars, require_int, round_half_up

TaxType = Literal["taxable", "zero_rated", "exempt"]
"""應稅、零稅率、免稅。"""

TAX_TYPES: tuple[str, ...] = get_args(TaxType)

DEFAULT_TAX_RATE = Decimal("0.05")


def _is_taxable(tax_type: TaxType) -> bool:
    if tax_type not in TAX_TYPES:
        raise ValueError("稅別必須是 taxable、zero_rated 或 exempt")
    return tax_type == "taxable"


def add_tax(
    net: Dollars, tax_type: TaxType, rate: Decimal = DEFAULT_TAX_RATE
) -> tuple[Dollars, Dollars, Dollars]:
    """未稅元 → (未稅, 稅額, 含稅)；稅額 = round(未稅 × 稅率)。"""
    net = require_int(net)
    tax = round_half_up(Decimal(net) * Decimal(rate)) if _is_taxable(tax_type) else 0
    return net, tax, net + tax


def split_inclusive(
    total: Dollars, tax_type: TaxType, rate: Decimal = DEFAULT_TAX_RATE
) -> tuple[Dollars, Dollars, Dollars]:
    """含稅元 → (未稅, 稅額, 含稅)；未稅 = round(含稅 ÷ (1 + 稅率))，稅額 = 含稅 − 未稅。"""
    total = require_int(total)
    if not _is_taxable(tax_type):
        return total, 0, total
    net = round_half_up(Decimal(total) / (1 + Decimal(rate)))
    return net, total - net, total
