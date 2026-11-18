"""商品比對（細部設計 §5.7）：訂單品項的貨號（`seller_sku`）就是本系統的商品編號。

- 比對只用子專案 2 的 `inventory.api.match_items`（編號以 `normalize_code` 正規化後完全相符，
  封存的商品視為找不到），本模組不另寫正規化，也**不建立任何對照**。
- 貨號空白 → `sku_missing {line_no, name}`；`match_items` 找不到 → `sku_unknown {line_no, sku,
  name}`。`line_no` 從 1 起算，依訂單品項的順序。
"""

from dataclasses import dataclass, field
from typing import Any, Literal

from src.modules.channels.unified import UnifiedOrder
from src.modules.erp.inventory import api as inventory_api
from src.platform.context import CommandContext

MatchCode = Literal["sku_missing", "sku_unknown"]


@dataclass(frozen=True)
class MatchProblem:
    code: MatchCode
    params: dict[str, Any] = field(default_factory=dict)


def _sku(value: str | None) -> str | None:
    """空白（含只有空白字元）視為沒有填。"""
    return value if value is not None and value.strip() else None


def match_lines(ctx: CommandContext, order: UnifiedOrder) -> list[MatchProblem]:
    """依品項順序列出對不上的品項；全部對得上時是空清單。"""
    skus = {sku for line in order.lines if (sku := _sku(line.seller_sku)) is not None}
    found = inventory_api.match_items(ctx, skus, set()) if skus else {}
    out: list[MatchProblem] = []
    for n, line in enumerate(order.lines, start=1):
        sku = _sku(line.seller_sku)
        if sku is None:
            out.append(MatchProblem("sku_missing", {"line_no": n, "name": line.name}))
        elif found.get(sku) is None:
            out.append(MatchProblem("sku_unknown", {"line_no": n, "sku": sku, "name": line.name}))
    return out
