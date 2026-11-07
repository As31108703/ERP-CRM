"""批號（子專案 2 §5.4「批號」）。

- `resolve_lot`：入庫類單據（期初開帳、進貨、完工入庫、盤盈、調整入庫）取得或建立批號；
  批號商品沒填批號 422 `lot_required`；新批號的有效期限未填時依 `shelf_life_days` 帶入。
  同一商品的批號以 `normalize_code`（NFKC、去頭尾空白、casefold）後的值比對，不維護別名。
- `inbound_lot`／`outbound_lot`：單據明細的批號（`lot_id` 或批號文字 `lot_no`）；
- `pick_fefo`：出庫時沒有指定批號，先到期先出（有效期限最早優先，沒有期限的排在後面、依入庫日）；
  該倉的批號合計不足時 409 `stock_insufficient`。
- `trace`：批號追溯，列出它從哪些單據進來、出到哪些單據（已作廢沖回的不列）。
"""

import unicodedata
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import ledger
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import LotRow, MoveRow
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.records import parse_id

LOT_NO_MAX = 60

audit.register_table(LotRow.__tablename__, ("item_id", "lot_no", "expiry_date", "received_on"))


def lot_missing() -> Problem:
    return Problem(404, "lot_missing", "找不到這個批號")


def clean_lot_no(value: object) -> str | None:
    """批號文字：NFKC 後去頭尾空白；空白視為沒填；太長或不是文字 422 `lot_invalid`。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Problem(422, "lot_invalid", "批號要填文字")
    text_value = unicodedata.normalize("NFKC", value).strip()
    if not text_value:
        return None
    if len(text_value) > LOT_NO_MAX or "\x00" in text_value:
        raise Problem(422, "lot_invalid", f"批號最多 {LOT_NO_MAX} 個字")
    return text_value


def lot_required(item: ItemRow) -> Problem:
    return Problem(
        422,
        "lot_required",
        f"『{item.name}』要管批號，請填批號",
        detail={"item_id": str(item.id)},
    )


def find_lot(db: Session, company_id: uuid.UUID, item_id: uuid.UUID, lot_no: str) -> LotRow | None:
    stmt = select(LotRow).where(
        LotRow.workspace_id == company_id,
        LotRow.item_id == item_id,
        LotRow.lot_no_key == normalize_code(lot_no),
    )
    return db.execute(stmt).scalars().first()


def get_lot(ctx: CommandContext, item: ItemRow, lot_id: object) -> LotRow:
    """公司內、屬於這項商品的批號；不存在、屬於別家公司或別的商品時 404 `lot_missing`。"""
    parsed = parse_id(lot_id)
    row = (
        ctx.db.get(LotRow, {"workspace_id": item.workspace_id, "id": parsed})
        if parsed is not None
        else None
    )
    if row is None or row.item_id != item.id:
        raise lot_missing()
    return row


def _given(value: object) -> bool:
    return value not in (None, "")


def inbound_lot(
    ctx: CommandContext, item: ItemRow, raw: dict[str, Any]
) -> tuple[uuid.UUID | None, str | None]:
    """入庫明細的批號（草稿）：`lot_id`（既有批號）或 `lot_no`（過帳時以 `resolve_lot` 取得
    或建立）。回傳 (既有批號 id, 新批號文字)；批號商品兩者都沒有 422 `lot_required`；
    非批號商品一律 (None, None)。"""
    if not item.lot_tracked:
        return None, None
    if _given(raw.get("lot_id")):
        return get_lot(ctx, item, raw.get("lot_id")).id, None
    lot_no = clean_lot_no(raw.get("lot_no"))
    if lot_no is None:
        raise lot_required(item)
    return None, lot_no


def outbound_lot(ctx: CommandContext, item: ItemRow, raw: dict[str, Any]) -> uuid.UUID | None:
    """出庫明細指定的批號：`lot_id` 或 `lot_no`（必須是這項商品既有的批號，否則 404
    `lot_missing`）；都沒有時回 None（過帳時先到期先出）。非批號商品一律 None。"""
    if not item.lot_tracked:
        return None
    if _given(raw.get("lot_id")):
        return get_lot(ctx, item, raw.get("lot_id")).id
    lot_no = clean_lot_no(raw.get("lot_no"))
    if lot_no is None:
        return None
    found = find_lot(ctx.db, item.workspace_id, item.id, lot_no)
    if found is None:
        raise lot_missing()
    return found.id


def resolve_lot(
    ctx: CommandContext,
    item: ItemRow,
    lot_no: str | None,
    expiry_date: date | None,
    received_on: date,
) -> uuid.UUID | None:
    if not item.lot_tracked:
        return None
    clean = clean_lot_no(lot_no)
    if clean is None:
        raise lot_required(item)
    existing = find_lot(ctx.db, item.workspace_id, item.id, clean)
    if existing is not None:
        return existing.id
    if expiry_date is None and item.shelf_life_days is not None:
        expiry_date = received_on + timedelta(days=item.shelf_life_days)
    row = LotRow(
        workspace_id=item.workspace_id,
        id=uuid.uuid4(),
        item_id=item.id,
        lot_no=clean,
        lot_no_key=normalize_code(clean),
        expiry_date=expiry_date,
        received_on=received_on,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return row.id


_FEFO = text(
    "SELECT l.id, b.qty FROM inv_balance b "
    "JOIN inv_lot l ON l.workspace_id = b.workspace_id AND l.id::text = b.lot_key "
    "WHERE b.workspace_id = :c AND b.item_id = :i AND b.warehouse_id = :w AND b.qty > 0 "
    "ORDER BY l.expiry_date ASC NULLS LAST, l.received_on, l.created_at, l.lot_no"
)


def pick_fefo(
    db: Session, company_id: uuid.UUID, item_id: uuid.UUID, warehouse_id: uuid.UUID, qty: Decimal
) -> list[tuple[uuid.UUID, Decimal]]:
    rows = db.execute(_FEFO, {"c": company_id, "i": item_id, "w": warehouse_id}).all()
    out: list[tuple[uuid.UUID, Decimal]] = []
    left = qty
    for lot_id, have in rows:
        if left <= 0:
            break
        take = min(Decimal(have), left)
        out.append((lot_id, take))
        left -= take
    if left > 0:
        total = sum((Decimal(h) for _, h in rows), Decimal(0))
        raise ledger.insufficient(db, company_id, item_id, warehouse_id, total, qty)
    return out


def lot_out(row: LotRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "item_id": str(row.item_id),
        "lot_no": row.lot_no,
        "expiry_date": row.expiry_date.isoformat() if row.expiry_date else None,
        "received_on": row.received_on.isoformat(),
    }


def _doc_no(db: Session, company_id: uuid.UUID, kind: str, doc_id: uuid.UUID) -> str | None:
    try:
        model: Any = docs.doc_table(kind).model
    except KeyError:
        return None
    row = db.get(model, {"workspace_id": company_id, "id": doc_id})
    return row.doc_no if row is not None else None


def trace(db: Session, company_id: uuid.UUID, item_id: uuid.UUID, lot_no: str) -> dict[str, Any]:
    clean = clean_lot_no(lot_no)
    lot = find_lot(db, company_id, item_id, clean) if clean is not None else None
    if lot is None:
        raise lot_missing()
    reversed_ids = select(MoveRow.reverses_move_id).where(
        MoveRow.workspace_id == company_id,
        MoveRow.reverses_move_id.is_not(None),  # type: ignore[union-attr]
    )
    moves = db.execute(
        select(MoveRow)
        .where(MoveRow.workspace_id == company_id, MoveRow.lot_id == lot.id)
        .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
        .where(MoveRow.id.not_in(reversed_ids))  # type: ignore[union-attr]
        .order_by(MoveRow.id)  # type: ignore[arg-type]
    ).scalars()
    groups: dict[tuple[bool, str, uuid.UUID], Decimal] = {}
    for m in moves:
        key = (m.qty > 0, m.doc_kind, m.doc_id)
        groups[key] = groups.get(key, Decimal(0)) + m.qty
    inbound: list[dict[str, Any]] = []
    outbound: list[dict[str, Any]] = []
    for (incoming, kind, doc_id), qty in groups.items():
        entry = {
            "doc_kind": kind,
            "doc_id": str(doc_id),
            "doc_no": _doc_no(db, company_id, kind, doc_id),
            "qty": format_qty(abs(qty)),
        }
        (inbound if incoming else outbound).append(entry)
    return {"lot": lot_out(lot), "inbound": inbound, "outbound": outbound}
