"""BOM 展開試算（`GET /api/v1/manufacturing/boms/explode?item_id=&qty=`，子專案 2 §5.9）。

- 依使用中的 BOM 逐階往下展開；沒有使用中 BOM 的商品是葉節點。每個節點的數量都以
  `boms.need` 計算（與工單、MRP 同一個函式）。`level` 是節點在樹中的深度（主件為 0）。
- `totals` 是葉節點用量的合計（依第一次出現的順序）。
- 成本：有 `cost:read` 時節點帶 `estimated_unit_cost_minor`、`estimated_source`（取自
  `costing.api.estimates`），合計帶 `estimated_minor = round_half_up(qty × unit_cost_minor)`，
  沒有成本時為 null；沒有 `cost:read` 時回應中沒有任何 `estimated_` 鍵。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing.api import estimates
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.manufacturing import boms
from src.modules.erp.manufacturing.entity import MfgBomLineRow, MfgBomRow
from src.platform.context import CommandContext
from src.platform.records import parse_id


def _active_structure(
    ctx: CommandContext, company_id: uuid.UUID
) -> dict[uuid.UUID, tuple[MfgBomRow, list[MfgBomLineRow]]]:
    """主件 → (使用中 BOM, 明細)，一次讀完整家公司的使用中 BOM。"""
    heads = {
        b.id: b
        for b in ctx.db.execute(
            select(MfgBomRow).where(
                MfgBomRow.workspace_id == company_id, MfgBomRow.status == boms.ACTIVE
            )
        ).scalars()
    }
    lines: dict[uuid.UUID, list[MfgBomLineRow]] = {bom_id: [] for bom_id in heads}
    if heads:
        stmt = (
            select(MfgBomLineRow)
            .where(
                MfgBomLineRow.workspace_id == company_id,
                MfgBomLineRow.bom_id.in_(list(heads)),
            )
            .order_by(MfgBomLineRow.bom_id, MfgBomLineRow.line_no)
        )
        for line in ctx.db.execute(stmt).scalars():
            lines[line.bom_id].append(line)
    return {b.item_id: (b, lines[b.id]) for b in heads.values()}


def explode(ctx: CommandContext, item_id: str | None, qty: str | None) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    parsed = parse_id(item_id)
    root_item = (
        ctx.db.get(ItemRow, {"workspace_id": company_id, "id": parsed})
        if parsed is not None
        else None
    )
    if root_item is None:
        raise boms.item_missing()
    root_qty = parse_qty(qty, allow_fraction=root_item.allow_fraction, field="qty")
    structure = _active_structure(ctx, company_id)
    every = {root_item.id} | {
        line.component_item_id for _bom, lines in structure.values() for line in lines
    }
    found = boms.items_by_id(ctx.db, company_id, every)

    totals: dict[uuid.UUID, Decimal] = {}
    visited: set[uuid.UUID] = set()

    def node(item: ItemRow, amount: Decimal, level: int, path: frozenset[uuid.UUID]) -> dict:
        if item.id in path:
            # 使用中的 BOM 在啟用時已檢查過循環；這裡只是防止資料被繞過時無限展開
            raise Problem(422, "bom_cycle", "BOM 形成循環，請檢查使用中的 BOM")
        visited.add(item.id)
        entry = structure.get(item.id)
        out: dict[str, Any] = {
            "item_id": str(item.id),
            "code": item.code,
            "name": item.name,
            "unit": item.stock_unit,
            "qty": format_qty(amount),
            "level": level,
            "bom_id": str(entry[0].id) if entry else None,
            "bom_version": entry[0].version if entry else None,
            "children": [],
        }
        if entry is None:
            totals[item.id] = totals.get(item.id, Decimal(0)) + amount
            return out
        bom, lines = entry
        for line in lines:
            child = found[line.component_item_id]
            used = boms.need(
                amount,
                line.qty,
                Decimal(bom.base_qty),
                Decimal(line.scrap_pct),
                child.allow_fraction,
            )
            out["children"].append(node(child, used, level + 1, path | {item.id}))
        return out

    root = node(root_item, root_qty, 0, frozenset())
    total_rows = [
        {
            "item_id": str(i),
            "code": found[i].code,
            "name": found[i].name,
            "unit": found[i].stock_unit,
            "qty": format_qty(q),
        }
        for i, q in totals.items()
    ]
    if can_see_cost(ctx):
        costs = estimates(ctx.db, company_id, list(visited))
        _with_node_costs(root, costs)
        for row, q in zip(total_rows, totals.values(), strict=True):
            unit = costs.get(uuid.UUID(row["item_id"]), {}).get("unit_cost_minor")
            with decimal_context():
                row["estimated_minor"] = round_half_up(q * unit) if unit is not None else None
    return {"root": root, "totals": total_rows}


def _with_node_costs(root: dict[str, Any], costs: dict[uuid.UUID, dict[str, Any]]) -> None:
    stack = [root]
    while stack:
        n = stack.pop()
        cost = costs.get(uuid.UUID(n["item_id"]), {})
        n["estimated_unit_cost_minor"] = cost.get("unit_cost_minor")
        n["estimated_source"] = cost.get("source")
        stack.extend(n["children"])
