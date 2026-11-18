"""商品比對（細部設計 §5.7）：訂單品項的貨號（`seller_sku`）就是本系統的商品編號。

- 比對只用子專案 2 的 `inventory.api.match_items`（編號以 `normalize_code` 正規化後完全相符，
  封存的商品視為找不到），本模組不另寫正規化，也**不建立任何對照**。
- 檔案匯入的預檢以 `find_items` 一次查整份檔案的貨號，再以 `problems_of` 逐張比對。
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


def skus_of(order: UnifiedOrder) -> set[str]:
    """訂單裡有填的貨號（原字串）。"""
    return {sku for line in order.lines if (sku := _sku(line.seller_sku)) is not None}


def find_items(ctx: CommandContext, skus: set[str]) -> dict[str, Any]:
    """一次查出這些貨號的商品（`inventory.api.match_items`；找不到的值是 None）。"""
    return dict(inventory_api.match_items(ctx, skus, set())) if skus else {}


def match_lines(ctx: CommandContext, order: UnifiedOrder) -> list[MatchProblem]:
    """依品項順序列出對不上的品項；全部對得上時是空清單。"""
    return problems_of(order, find_items(ctx, skus_of(order)))


def problems_of(order: UnifiedOrder, found: dict[str, Any]) -> list[MatchProblem]:
    """以已查好的 `found`（貨號 → 商品或 None，見 `find_items`）比對；檔案匯入的預檢以整份
    檔案的貨號查一次，再逐張比對。"""
    out: list[MatchProblem] = []
    for n, line in enumerate(order.lines, start=1):
        sku = _sku(line.seller_sku)
        if sku is None:
            out.append(MatchProblem("sku_missing", {"line_no": n, "name": line.name}))
        elif found.get(sku) is None:  # 沒查到或不在 found 裡都算找不到
            out.append(MatchProblem("sku_unknown", {"line_no": n, "sku": sku, "name": line.name}))
    return out
