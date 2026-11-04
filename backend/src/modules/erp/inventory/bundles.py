"""組合商品的組成（`inv_bundle_line`，子專案 2 §5.4「組合商品」）。

組合商品有自己的編號、售價與稅別，但沒有庫存：過帳時依組成的快照展開成各單品的異動。
- 組成只能是有庫存的商品（goods、material、semi、finished），不能是另一個組合或勞務；
- 同一組合內同一單品只能一列，至少一列，同一稅別；
- 單據明細建立時以 `snapshot` 存下組成，之後改組成不影響已建立的單據。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory.entity import BundleLineRow, ItemRow
from src.platform.context import CommandContext
from src.platform.records import parse_id

STOCKED_TYPES = frozenset({"goods", "material", "semi", "finished"})
LINES_MAX = 100


def _invalid(message: str) -> Problem:
    return Problem(422, "bundle_invalid", message)


def parse_lines(ctx: CommandContext, raw: object) -> list[tuple[ItemRow, Decimal]]:
    """檢查 `bundle_lines` 並回傳 `[(組成商品, 每組數量)]`。

    不合規定 422 `bundle_invalid`；組成稅別不一致 422 `bundle_mixed_tax`。"""
    ensure(
        isinstance(raw, list) and 0 < len(raw) <= LINES_MAX,
        422,
        "bundle_invalid",
        "組合商品至少要有一個組成商品",
    )
    company = ctx.require_workspace()
    out: list[tuple[ItemRow, Decimal]] = []
    seen: set[uuid.UUID] = set()
    for line in raw:  # type: ignore[union-attr]
        if not isinstance(line, dict) or set(line) != {"component_item_id", "qty"}:
            raise _invalid("組成要有商品與數量")
        item_id = parse_id(line["component_item_id"])
        item = (
            ctx.db.get(ItemRow, {"workspace_id": company.id, "id": item_id})
            if item_id is not None
            else None
        )
        if item is None:
            raise _invalid("找不到組成的商品")
        if item.item_type not in STOCKED_TYPES:
            raise _invalid(f"『{item.name}』不能當組成：組成只能是有庫存的單品")
        if item.archived_at is not None:
            raise _invalid(f"『{item.name}』已封存，不能當組成")
        if item.id in seen:
            raise _invalid(f"『{item.name}』在組成中重複，同一個單品只能一列")
        seen.add(item.id)
        out.append((item, parse_qty(line["qty"], allow_fraction=item.allow_fraction, field="qty")))
    if len({item.tax_type for item, _ in out}) > 1:
        raise Problem(422, "bundle_mixed_tax", "組合商品的組成必須是同一種稅別")
    return out


def replace_lines(
    ctx: CommandContext, bundle: ItemRow, lines: list[tuple[ItemRow, Decimal]]
) -> None:
    """整份取代組合商品的組成（改組成只影響之後建立的單據）。"""
    ctx.db.flush()
    ctx.db.execute(
        delete(BundleLineRow)
        .where(BundleLineRow.workspace_id == bundle.workspace_id)
        .where(BundleLineRow.bundle_item_id == bundle.id)
        .execution_options(synchronize_session=False)
    )
    for n, (item, qty) in enumerate(lines, start=1):
        ctx.db.add(
            BundleLineRow(
                workspace_id=bundle.workspace_id,
                bundle_item_id=bundle.id,
                component_item_id=item.id,
                qty=qty,
                seq=n,
            )
        )
    ctx.db.flush()


def line_rows(db: Session, company_id: uuid.UUID, bundle_item_id: uuid.UUID) -> list[BundleLineRow]:
    stmt = (
        select(BundleLineRow)
        .where(BundleLineRow.workspace_id == company_id)
        .where(BundleLineRow.bundle_item_id == bundle_item_id)
        .order_by(BundleLineRow.seq)
    )
    return list(db.execute(stmt).scalars())


def snapshot(db: Session, company_id: uuid.UUID, bundle_item_id: uuid.UUID) -> list[dict[str, Any]]:
    """組成的快照 `[{"item_id": "…", "qty": "2"}]`（依組成順序），單據明細建立時存下。"""
    return [
        {"item_id": str(r.component_item_id), "qty": format_qty(r.qty)}
        for r in line_rows(db, company_id, bundle_item_id)
    ]


def expand(snap: list[dict[str, Any]], qty: Decimal) -> list[tuple[uuid.UUID, Decimal]]:
    """明細數量 `qty` 組展開成 `[(單品 id, 數量)]`：數量 = 明細數量 × 每組數量。"""
    return [(uuid.UUID(s["item_id"]), Decimal(s["qty"]) * qty) for s in snap]


def bundles_containing(
    db: Session, company_id: uuid.UUID, item_ids: set[uuid.UUID] | frozenset[uuid.UUID]
) -> set[uuid.UUID]:
    """組成中含有 `item_ids` 任何一個商品的組合商品 id。"""
    if not item_ids:
        return set()
    stmt = (
        select(BundleLineRow.bundle_item_id)
        .where(BundleLineRow.workspace_id == company_id)
        .where(BundleLineRow.component_item_id.in_(item_ids))
        .distinct()
    )
    return set(db.execute(stmt).scalars())
