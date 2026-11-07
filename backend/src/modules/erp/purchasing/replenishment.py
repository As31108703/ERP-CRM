"""補貨建議（子專案 2 §5.5）。

`suggestions(db, company_id)`：`replenish = buy`、未封存的庫存商品，當「可售量 + 未到貨採購量」
小於 `reorder_point` 時，建議量 = `reorder_point + safety_stock − (可售量 + 未到貨)`，再取
`max(建議量, min_order_qty)`，`order_multiple` 大於 0 時向上取到它的倍數。

- 可售量來自 `inventory.availability.available`（只計 nettable 倉庫）；
- 未到貨採購量 = 草稿、已確認、部分進貨的採購單明細「庫存數量 − 已進」（大於 0 的）合計
  （`purchasing.api.open_order_supply` 與 `draft_order_supply`），
  只算 nettable 倉庫的明細與還沒決定倉庫的明細（與可售量的範圍一致）；草稿也算，轉成採購單
  草稿之後建議就會消失，不會重複建單；理由文字另外寫出其中草稿的數量；
- 供應商是商品的預設供應商（可為 None，由畫面選）；預估金額 = 建議量 × 最近進價（分）。

`create_orders(ctx, body)`（`replenish.create_orders`）：`{warehouse_id?, lines: [{item_id,
supplier_id, qty}]}` 依供應商（照第一次出現的順序）各建立一張採購單草稿，回傳第一張的 id；
`warehouse_id` 是採購單的表頭倉庫，沒給時依供應商預設倉庫 → 公司唯一的倉庫，都沒有時明細的
倉庫留空，到進貨時再決定（`purchasing.api.create_draft_orders`）。
"""

import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import select
from sqlmodel import Session

from src.core.twd import round_half_up
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, bundles
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.purchasing import api
from src.platform.context import CommandContext

CREATE_KEYS = {"lines", "warehouse_id"}
LINE_KEYS = {"item_id", "supplier_id", "qty"}
_ZERO = Decimal(0)


@dataclass(frozen=True)
class Suggestion:
    item_id: uuid.UUID
    supplier_id: uuid.UUID | None
    qty: Decimal
    reason: str
    estimated_minor: int


def on_order(
    db: Session, company_id: uuid.UUID, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """商品 → (未到貨採購量, 其中草稿的數量)：已確認、部分進貨與草稿採購單
    （`api.open_order_supply`、`api.draft_order_supply`）。"""
    if not item_ids:
        return {}
    wanted = set(item_ids)
    out: dict[uuid.UUID, tuple[Decimal, Decimal]] = {}
    for rows, draft in (
        (api.open_order_supply(db, company_id), False),
        (api.draft_order_supply(db, company_id), True),
    ):
        for row in rows:
            if row.item_id not in wanted:
                continue
            total, drafts = out.get(row.item_id, (_ZERO, _ZERO))
            out[row.item_id] = (total + row.qty, drafts + row.qty if draft else drafts)
    return out


def _round_up(qty: Decimal, multiple: Decimal) -> Decimal:
    if multiple <= 0:
        return qty
    return (qty / multiple).to_integral_value(rounding=ROUND_CEILING) * multiple


def suggestions(db: Session, company_id: uuid.UUID) -> list[Suggestion]:
    items = list(
        db.execute(
            select(ItemRow)
            .where(ItemRow.workspace_id == company_id, ItemRow.archived_at.is_(None))
            .where(ItemRow.replenish == "buy")
            .where(ItemRow.item_type.in_(bundles.STOCKED_TYPES))
            .order_by(ItemRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    ids = [i.id for i in items]
    avail = availability.available(db, company_id, ids)
    coming = on_order(db, company_id, ids)
    out: list[Suggestion] = []
    for item in items:
        have = avail.get(item.id, _ZERO)
        incoming, drafts = coming.get(item.id, (_ZERO, _ZERO))
        point = Decimal(item.reorder_point)
        if have + incoming >= point:
            continue
        need = point + Decimal(item.safety_stock) - (have + incoming)
        qty = _round_up(max(need, Decimal(item.min_order_qty)), Decimal(item.order_multiple))
        if qty <= 0:
            continue
        draft_note = f"（其中草稿 {format_qty(drafts)}）" if drafts > 0 else ""
        reason = (
            f"可售 {format_qty(have)}、在途 {format_qty(incoming)}{draft_note}，"
            f"低於再訂購點 {format_qty(point)}"
        )
        out.append(
            Suggestion(
                item_id=item.id,
                supplier_id=item.default_supplier_id,
                qty=qty,
                reason=reason,
                estimated_minor=round_half_up(qty * (item.purchase_price_minor or 0)),
            )
        )
    return out


def create_orders(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    dl.only_keys(body, CREATE_KEYS)
    rows: list[api.DraftPoLine] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        supplier = raw.get("supplier_id")
        if not isinstance(supplier, str) or not supplier:
            raise dl.payload_invalid("每一列都要選供應商")
        rows.append(api.DraftPoLine(raw.get("item_id"), supplier, raw.get("qty")))  # type: ignore[arg-type]
    created = api.create_draft_orders(ctx, rows, warehouse_id=body.get("warehouse_id"))  # type: ignore[arg-type]
    assert created
    return str(created[0])
