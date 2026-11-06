"""庫存單據（期初開帳、調撥、調整、盤點）共用的解析與輸出。

- 明細的商品、倉庫、批號一律在公司範圍內查詢：不存在或屬於別家公司時 404（`item_missing`、
  `warehouse_missing`、`lot_missing`），訊息不帶任何名稱；
- 組合商品 409 `bundle_not_stocked`、勞務 409 `item_not_stocked`、封存的商品 409 `item_archived`；
- 單據日期：沒填時是今天（台北），並通過 `date_guard.check`；
- 明細的倉庫（`line_warehouse`）：明細 → 表頭 → 公司唯一的倉庫，都沒有 422 `warehouse_required`。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem, ensure
from src.modules.erp import date_guard
from src.modules.erp.common import docs, master, routes
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory import ledger
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.inventory.ledger_entity import LotRow
from src.platform.context import CommandContext
from src.platform.events import TAIPEI, DocRef
from src.platform.records import parse_id

LINES_MAX = 1000
NOTES_MAX = 500


def payload_invalid(message: str = "參數不符") -> Problem:
    return Problem(422, "payload_invalid", message)


def only_keys(body: dict[str, Any], allowed: set[str]) -> None:
    ensure(set(body) <= allowed, 422, "payload_invalid", "參數不符")


def raw_lines(body: dict[str, Any], *, required: bool = True) -> list[dict[str, Any]]:
    raw = body.get("lines")
    if raw is None and not required:
        return []
    if not isinstance(raw, list) or not 0 < len(raw) <= LINES_MAX:
        raise payload_invalid(f"明細至少一列、最多 {LINES_MAX} 列")
    if not all(isinstance(line, dict) for line in raw):
        raise payload_invalid("明細格式不正確")
    return raw


def notes(body: dict[str, Any]) -> str | None:
    return master.text_value(body.get("notes"), field="notes", max_len=NOTES_MAX)


def today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(TAIPEI).date()


def doc_date(
    ctx: CommandContext, value: object, doc_kind: str, *, only: frozenset[str] | None = None
) -> date:
    """單據日期（沒填時今天）並通過單據日期檢查；`only` 同 `date_guard.check`。"""
    d = today(ctx) if value is None else routes.parse_date(value)
    date_guard.check(ctx, d, doc_kind, only=only)
    return d


def item_missing() -> Problem:
    return Problem(404, "item_missing", "找不到這項商品")


def warehouse_missing() -> Problem:
    return Problem(404, "warehouse_missing", "找不到這個倉庫")


def any_item(ctx: CommandContext, value: object) -> ItemRow:
    parsed = parse_id(value)
    company = ctx.require_workspace()
    row = ctx.db.get(ItemRow, {"workspace_id": company.id, "id": parsed}) if parsed else None
    if row is None:
        raise item_missing()
    return row


def stocked_item(ctx: CommandContext, value: object) -> ItemRow:
    """有庫存的商品；組合商品、勞務、封存的商品拒絕。"""
    row = any_item(ctx, value)
    if row.item_type == "bundle":
        raise ledger.bundle_not_stocked()
    if row.item_type == "service":
        raise ledger.item_not_stocked(row.name)
    if row.archived_at is not None:
        raise Problem(409, "item_archived", f"『{row.name}』已封存，不能放進新的單據")
    return row


def warehouse(ctx: CommandContext, value: object, *, active: bool = True) -> WarehouseRow:
    parsed = parse_id(value)
    company = ctx.require_workspace()
    row = ctx.db.get(WarehouseRow, {"workspace_id": company.id, "id": parsed}) if parsed else None
    if row is None:
        raise warehouse_missing()
    if active and row.archived_at is not None:
        raise Problem(409, "record_archived", f"『{row.name}』已封存，不能放進新的單據")
    return row


def warehouse_required() -> Problem:
    return Problem(
        422,
        "warehouse_required",
        "有不只一個倉庫，請在每一列（或表頭）選擇倉庫",
    )


def resolve_warehouse(
    ctx: CommandContext, value: object, header: WarehouseRow | None = None
) -> WarehouseRow | None:
    """明細的倉庫：明細有填用明細的；沒填時用表頭的；表頭也沒有時，公司只有一個未封存的倉庫
    就用它；有多個倉庫而且都沒填時 None（由呼叫端決定要不要擋）。"""
    if value not in (None, ""):
        return warehouse(ctx, value)
    if header is not None:
        return header
    company = ctx.require_workspace()
    active = list(
        ctx.db.execute(
            select(WarehouseRow)
            .where(WarehouseRow.workspace_id == company.id, WarehouseRow.archived_at.is_(None))
            .limit(2)
        ).scalars()
    )
    return active[0] if len(active) == 1 else None


def line_warehouse(
    ctx: CommandContext, value: object, header: WarehouseRow | None = None
) -> WarehouseRow:
    """同 `resolve_warehouse`，但決定不了倉庫時 422 `warehouse_required`。"""
    house = resolve_warehouse(ctx, value, header)
    if house is None:
        raise warehouse_required()
    return house


def qty(value: object, item: ItemRow, *, allow_zero: bool = False) -> Any:
    return parse_qty(value, allow_fraction=item.allow_fraction, allow_zero=allow_zero)


def optional_date(value: object, field: str) -> date | None:
    if value is None or value == "":
        return None
    return routes.parse_date(value, "date_invalid", f"{field}的日期格式不正確")


def doc_ref(doc: Any) -> DocRef:
    return DocRef(docs.table_of(doc).kind, doc.id, doc.doc_no)


# --- 輸出 -------------------------------------------------------------------------------


class Names:
    """輸出時一次查好商品、倉庫、批號的名稱。"""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx
        self.company_id = ctx.require_workspace().id
        self._items: dict[uuid.UUID, ItemRow] = {}
        self._houses: dict[uuid.UUID, WarehouseRow] = {}
        self._lots: dict[uuid.UUID, LotRow] = {}

    def load(
        self,
        item_ids: set[uuid.UUID],
        warehouse_ids: set[uuid.UUID] = frozenset(),  # type: ignore[assignment]
        lot_ids: set[uuid.UUID] = frozenset(),  # type: ignore[assignment]
    ) -> "Names":
        db, c = self.ctx.db, self.company_id
        if item_ids:
            stmt = select(ItemRow).where(ItemRow.workspace_id == c, ItemRow.id.in_(item_ids))
            self._items.update({r.id: r for r in db.execute(stmt).scalars()})
        if warehouse_ids:
            stmt2 = select(WarehouseRow).where(
                WarehouseRow.workspace_id == c, WarehouseRow.id.in_(warehouse_ids)
            )
            self._houses.update({r.id: r for r in db.execute(stmt2).scalars()})
        lots = {i for i in lot_ids if i is not None}
        if lots:
            stmt3 = select(LotRow).where(LotRow.workspace_id == c, LotRow.id.in_(lots))
            self._lots.update({r.id: r for r in db.execute(stmt3).scalars()})
        return self

    def item(self, item_id: uuid.UUID) -> dict[str, Any]:
        row = self._items.get(item_id)
        return {
            "item_id": str(item_id),
            "item_code": row.code if row else None,
            "item_name": row.name if row else None,
            "unit": row.stock_unit if row else None,
        }

    def warehouse_name(self, warehouse_id: uuid.UUID) -> str | None:
        row = self._houses.get(warehouse_id)
        return row.name if row else None

    def lot_no(self, lot_id: uuid.UUID | None) -> str | None:
        row = self._lots.get(lot_id) if lot_id is not None else None
        return row.lot_no if row else None


def fmt(q: Any) -> str | None:
    return format_qty(q) if q is not None else None


def void_state(doc: Any) -> dict[str, Any]:
    """草稿與已過帳都可以作廢（草稿作廢不寫異動）；已作廢的不行。"""
    return docs.void_out([], allowed_status=doc.status in (docs.DRAFT, docs.POSTED))


def next_post(doc: Any, label: str) -> dict[str, str] | None:
    return {"verb": "post", "label": label} if doc.status == docs.DRAFT else None


def summary(doc: Any, party_name: str | None) -> dict[str, Any]:
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "party_name": party_name,
        "total": None,
        "row_version": doc.row_version,
    }


def lines_of[T](ctx: CommandContext, model: type[T], doc: Any) -> list[T]:
    m: Any = model
    stmt = (
        select(m).where(m.workspace_id == doc.workspace_id, m.doc_id == doc.id).order_by(m.line_no)
    )
    return list(ctx.db.execute(stmt).scalars())


def void_reason(body: dict[str, Any]) -> str:
    only_keys(body, {"reason"})
    return docs.void_reason(body.get("reason"))
