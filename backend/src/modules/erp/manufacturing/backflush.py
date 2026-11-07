"""倒扣料（子專案 2 §5.9）：完工入庫過帳時自動扣的材料量。

本次倒扣量 = `max(need(累計完工量, 用量, 基準量, 損耗率) − (已領 − 已退), 0)`。

以「累計」完工量計算應耗用量，再扣掉已經領出（含之前倒扣、手動領料，減去退料）的量：
- 分批完工的尾差不會累積：每件 0.5 個螺絲、不允許小數，三次各完工 1 件依序扣 1、0、1 個；
- 手動領過的量不會重複扣：同一項材料已經領足時本次倒扣 0。
用量計算一律呼叫 `boms.need`，不在這裡自己乘。
"""

from decimal import Decimal

from src.modules.erp.manufacturing import boms
from src.modules.erp.manufacturing.wo_entity import WoMaterialRow


def amount(output_cum_after: Decimal, material: WoMaterialRow, allow_fraction: bool) -> Decimal:
    """這次完工後（累計完工量 `output_cum_after`）這項材料還要倒扣的量，不小於 0。"""
    needed = boms.need(
        output_cum_after,
        Decimal(material.line_qty),
        Decimal(material.base_qty),
        Decimal(material.scrap_pct),
        allow_fraction,
    )
    taken = Decimal(material.issued_qty) - Decimal(material.returned_qty)
    return max(needed - taken, Decimal(0))
