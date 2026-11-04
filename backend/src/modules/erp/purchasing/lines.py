"""採購單據（採購單、進貨、進貨退出）共用的表頭、明細、金額、輸出與事件。

表頭：
- `supplier_id`：`suppliers` 集合的 crm 紀錄，否則 404 `record_missing`；封存的供應商不能開新單
  （409 `record_archived`）；
- `price_includes_tax`：沒給時取供應商交易資料（沒有交易資料時 false，B2B 慣例未稅）；
- `order_discount`：整張折扣（元，非負整數），不合法 422 `discount_invalid`；
- `warehouse_id`：表頭倉庫（明細沒填倉庫時的預設值）；沒給時取供應商交易資料的預設倉庫。

明細（`parse_line`）：`{item_id, description?, qty, unit?: stock|purchase, unit_price_minor?,
discount_pct?, tax_type?, warehouse_id?, lot_no?, lot_id?, expiry_date?, source_line_id?}`；
- 組合商品 409 `bundle_not_stocked`、封存的商品 409 `item_archived`；勞務沒有倉庫與批號；
- `unit` 預設 `stock`；`purchase` 時 `stock_qty = qty × purchase_factor`；
- `unit_price_minor` 沒給時用呼叫端給的預設價（來源明細或最近進價）；
- `tax_type` 預設來自商品；空字串視為沒填。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select

from src.core.money import INT_MAX
from src.core.problem import Problem
from src.core.tax import TAX_TYPES, add_tax
from src.core.twd import round_dollars, round_half_up
from src.modules.crm import records as crm_records
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.common import docs, master, pricing
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory import ledger, lots
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.inventory.ledger_entity import LotRow
from src.modules.erp.parties.entity import ProfileRow
from src.modules.erp.parties.service import find_profile
from src.platform import events
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

MODULE = "purchasing"
DESCRIPTION_MAX = 200
UNITS = ("stock", "purchase")
NO_STOCK = frozenset({"service"})
LINE_KEYS = {
    "item_id",
    "description",
    "qty",
    "unit",
    "unit_price_minor",
    "discount_pct",
    "tax_type",
    "warehouse_id",
    "lot_no",
    "lot_id",
    "expiry_date",
    "source_line_id",
}


def _given(value: object) -> bool:
    return value not in (None, "")


# --- 表頭 -------------------------------------------------------------------------------


def supplier(
    ctx: CommandContext, value: object, *, active: bool = True
) -> tuple[CrmRecordRow, ProfileRow | None]:
    row = crm_records.find_record(ctx, "suppliers", value)
    if active and row.archived_at is not None:
        raise Problem(409, "record_archived", "這家供應商已封存，不能開新的單據")
    return row, find_profile(ctx.db, row.workspace_id, row.id)


def price_includes_tax(body: dict[str, Any], profile: ProfileRow | None) -> bool:
    if "price_includes_tax" in body and body["price_includes_tax"] is not None:
        return master.bool_value(body["price_includes_tax"], "price_includes_tax")
    return profile.price_includes_tax if profile is not None else False


def order_discount(value: object) -> int:
    if value in (None, ""):
        return 0
    return master.int_value(value, "order_discount", min_=0, max_=INT_MAX, code="discount_invalid")


def header_warehouse(
    ctx: CommandContext, value: object, profile: ProfileRow | None
) -> WarehouseRow | None:
    if _given(value):
        return dl.warehouse(ctx, value)
    if profile is not None and profile.default_warehouse_id is not None:
        house = dl.warehouse(ctx, profile.default_warehouse_id, active=False)
        return house if house.archived_at is None else None
    return None


def party_names(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    if not ids:
        return {}
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        select(CrmRecordRow.id, CrmRecordRow.name).where(
            CrmRecordRow.workspace_id == company.id, CrmRecordRow.id.in_(ids)
        )
    ).all()
    return {i: n for i, n in rows}


# --- 明細 -------------------------------------------------------------------------------


def purchasable_item(ctx: CommandContext, value: object) -> ItemRow:
    item = dl.any_item(ctx, value)
    if item.item_type == "bundle":
        raise ledger.bundle_not_stocked()
    if item.archived_at is not None:
        raise Problem(409, "item_archived", f"『{item.name}』已封存，不能放進新的單據")
    return item


def stocked(item: ItemRow) -> bool:
    return item.item_type not in NO_STOCK


def unit_of(value: object) -> str:
    if value in (None, ""):
        return "stock"
    if value not in UNITS:
        raise dl.payload_invalid("單位要選庫存單位或採購單位")
    return str(value)


def factor(item: ItemRow, unit: str) -> int:
    return item.purchase_factor if unit == "purchase" else 1


def quantities(item: ItemRow, value: object, unit: str) -> tuple[Decimal, Decimal]:
    """(輸入數量, 庫存數量)。商品不允許小數時，換算後的庫存數量必須是整數。"""
    if unit == "stock":
        q = dl.qty(value, item)
        return q, q
    q = parse_qty(value, allow_fraction=True)
    stock = q * item.purchase_factor
    if not item.allow_fraction and stock != stock.to_integral_value():
        raise Problem(422, "quantity_fraction", "這項商品的數量不能有小數", detail={"field": "qty"})
    return q, parse_qty(stock, allow_fraction=True)


def price(value: object, default: int) -> int:
    if value in (None, ""):
        return default
    return master.int_value(value, "unit_price_minor", min_=0, max_=INT_MAX, code="price_invalid")


def discount_pct(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    invalid = Problem(422, "discount_invalid", "折扣百分比要填 0 到 100 的數字")
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise invalid
    try:
        pct = Decimal(str(value).strip())
    except InvalidOperation:
        raise invalid from None
    if not pct.is_finite() or not 0 <= pct <= 100 or pct != pct.quantize(Decimal("0.0001")):
        raise invalid
    return pct


def tax_type(value: object, item: ItemRow) -> str:
    if value in (None, ""):
        return item.tax_type
    if value not in TAX_TYPES:
        raise dl.payload_invalid("稅別要選應稅、零稅率或免稅")
    return str(value)


def description(value: object) -> str | None:
    return master.text_value(value, field="description", max_len=DESCRIPTION_MAX)


def optional_warehouse(
    ctx: CommandContext, value: object, header: WarehouseRow | None
) -> uuid.UUID | None:
    """明細 → 表頭 → 公司唯一的倉庫；有多個倉庫而且都沒填時 None。"""
    try:
        return dl.line_warehouse(ctx, value, header).id
    except Problem as exc:
        if exc.code == "warehouse_required":
            return None
        raise


@dataclass
class ParsedLine:
    item: ItemRow
    fields: dict[str, Any]


def parse_line(
    ctx: CommandContext,
    raw: dict[str, Any],
    header: WarehouseRow | None,
    *,
    default_price: Callable[[ItemRow, str], int],
    lot_mode: str,
    warehouse_required: bool = True,
) -> ParsedLine:
    """明細的共同欄位。`default_price(item, unit)` 是沒填單價時的預設值；`lot_mode`：
    `inbound`（進貨：既有批號或新批號文字，草稿可以先不填）、`none`（採購單：不記批號）。
    `warehouse_required=False`（採購單）：明細 → 表頭 → 公司唯一的倉庫，都沒有時留空，
    到進貨時再決定。"""
    item = purchasable_item(ctx, raw.get("item_id"))
    unit = unit_of(raw.get("unit"))
    q, stock_q = quantities(item, raw.get("qty"), unit)
    fields: dict[str, Any] = {
        "item_id": item.id,
        "description": description(raw.get("description")),
        "qty": q,
        "unit": unit,
        "stock_qty": stock_q,
        "unit_price_minor": price(raw.get("unit_price_minor"), default_price(item, unit)),
        "discount_pct": discount_pct(raw.get("discount_pct")),
        "tax_type": tax_type(raw.get("tax_type"), item),
        "warehouse_id": None,
        "lot_no": None,
        "expiry_date": None,
    }
    if stocked(item):
        if warehouse_required:
            fields["warehouse_id"] = dl.line_warehouse(ctx, raw.get("warehouse_id"), header).id
        else:
            fields["warehouse_id"] = optional_warehouse(ctx, raw.get("warehouse_id"), header)
        if lot_mode == "inbound" and item.lot_tracked:
            if _given(raw.get("lot_id")):
                lot = lots.get_lot(ctx, item, raw.get("lot_id"))
                fields["lot_id"] = lot.id
                fields["lot_no"] = lot.lot_no
            else:
                fields["lot_id"] = None
                fields["lot_no"] = lots.clean_lot_no(raw.get("lot_no"))
            fields["expiry_date"] = dl.optional_date(raw.get("expiry_date"), "有效期限")
    return ParsedLine(item, fields)


def last_price(item: ItemRow, unit: str) -> int:
    """最近進價（每庫存單位）換算成輸入單位；沒有最近進價時 0。"""
    return (item.purchase_price_minor or 0) * factor(item, unit)


# --- 金額 -------------------------------------------------------------------------------


def amount_in(row: Any) -> pricing.LineAmountIn:
    return pricing.LineAmountIn(
        unit_price_minor=int(row.unit_price_minor),
        qty=Decimal(row.qty),
        tax_type=row.tax_type,
        discount_pct=Decimal(row.discount_pct) if row.discount_pct is not None else None,
    )


def totals(doc: Any, rows: list[Any]) -> tuple[pricing.DocTotals, list[int]]:
    """(單據合計, 各列未稅分)。沒有明細時合計為 0。"""
    inputs = [amount_in(r) for r in rows]
    result = pricing.compute_totals(
        inputs, price_includes_tax=doc.price_includes_tax, order_discount=doc.order_discount
    )
    return result, pricing.net_cents_by_line(result, inputs)


def groups_from_net_cents(
    net_cents: list[int], tax_types: list[str]
) -> dict[str, tuple[int, int, int]]:
    """以各列未稅分（例如退出依原進貨比例算出的金額）求各稅別的 (未稅, 稅額, 含稅) 元。"""
    sums: dict[str, int] = {}
    for cents, kind in zip(net_cents, tax_types, strict=True):
        sums[kind] = sums.get(kind, 0) + cents
    return {kind: add_tax(round_dollars(c), kind) for kind, c in sums.items()}  # type: ignore[arg-type]


def totals_out(groups: dict[str, tuple[int, int, int]]) -> dict[str, str]:
    return {
        "net": str(sum(g[0] for g in groups.values())),
        "tax": str(sum(g[1] for g in groups.values())),
        "total": str(sum(g[2] for g in groups.values())),
    }


def line_net_dollars(
    groups: dict[str, tuple[int, int, int]], net_cents: list[int], tax_types: list[str]
) -> list[int]:
    """各列未稅元：各稅別的未稅元依列的未稅分以 `allocate` 分攤，總和等於單據未稅。"""
    return line_dollars(groups, net_cents, tax_types, 0)


def line_dollars(
    groups: dict[str, tuple[int, int, int]], net_cents: list[int], tax_types: list[str], part: int
) -> list[int]:
    """各稅別的未稅（`part=0`）或稅額（`part=1`）元，依列的未稅分以 `allocate` 分攤到各列。"""
    out = [0] * len(net_cents)
    for kind, amounts in groups.items():
        idx = [i for i, t in enumerate(tax_types) if t == kind]
        shares = pricing.allocate(amounts[part], [net_cents[i] for i in idx])
        for i, share in zip(idx, shares, strict=True):
            out[i] = share
    return out


def unit_cost(net_cents: int, stock_qty: Decimal) -> int:
    """每庫存單位的未稅單價（分）。"""
    return round_half_up(Decimal(net_cents) / Decimal(stock_qty))


# --- 輸出 -------------------------------------------------------------------------------


class Lookup:
    """輸出時一次查好商品、倉庫、批號。"""

    def __init__(self, ctx: CommandContext, rows: list[Any], *extra_houses: uuid.UUID | None):
        company = ctx.require_workspace()
        db = ctx.db
        item_ids = {r.item_id for r in rows}
        houses = {r.warehouse_id for r in rows if r.warehouse_id} | {h for h in extra_houses if h}
        lot_ids = {getattr(r, "lot_id", None) for r in rows} - {None}
        self.items: dict[uuid.UUID, ItemRow] = {}
        self.houses: dict[uuid.UUID, WarehouseRow] = {}
        self.lots: dict[uuid.UUID, LotRow] = {}
        if item_ids:
            stmt = select(ItemRow).where(ItemRow.workspace_id == company.id)
            stmt = stmt.where(ItemRow.id.in_(item_ids))
            self.items = {r.id: r for r in db.execute(stmt).scalars()}
        if houses:
            stmt2 = select(WarehouseRow).where(WarehouseRow.workspace_id == company.id)
            stmt2 = stmt2.where(WarehouseRow.id.in_(houses))
            self.houses = {r.id: r for r in db.execute(stmt2).scalars()}
        if lot_ids:
            stmt3 = select(LotRow).where(LotRow.workspace_id == company.id)
            stmt3 = stmt3.where(LotRow.id.in_(lot_ids))
            self.lots = {r.id: r for r in db.execute(stmt3).scalars()}

    def house_name(self, house_id: uuid.UUID | None) -> str | None:
        row = self.houses.get(house_id) if house_id else None
        return row.name if row else None


def line_out(look: Lookup, r: Any) -> dict[str, Any]:
    item = look.items.get(r.item_id)
    lot_id = getattr(r, "lot_id", None)
    lot = look.lots.get(lot_id) if lot_id else None
    expiry = lot.expiry_date if lot else r.expiry_date
    return {
        "id": str(r.id),
        "line_no": r.line_no,
        "item_id": str(r.item_id),
        "item_code": item.code if item else None,
        "item_name": item.name if item else None,
        "item_type": item.item_type if item else None,
        "description": r.description,
        "qty": format_qty(Decimal(r.qty)),
        "unit": r.unit,
        "stock_qty": format_qty(Decimal(r.stock_qty)),
        "stock_unit": item.stock_unit if item else None,
        "purchase_unit": item.purchase_unit if item else None,
        "purchase_factor": item.purchase_factor if item else None,
        "lot_tracked": item.lot_tracked if item else False,
        "shelf_life_days": item.shelf_life_days if item else None,
        "unit_price_minor": r.unit_price_minor,
        "discount_pct": format_qty(Decimal(r.discount_pct)) if r.discount_pct is not None else None,
        "tax_type": r.tax_type,
        "subtotal_minor": pricing.line_cents(amount_in(r)),
        "warehouse_id": str(r.warehouse_id) if r.warehouse_id else None,
        "warehouse_name": look.house_name(r.warehouse_id),
        "lot_id": str(lot_id) if lot_id else None,
        "lot_no": lot.lot_no if lot else r.lot_no,
        "expiry_date": expiry.isoformat() if expiry else None,
        "source_line_id": str(r.source_line_id) if r.source_line_id else None,
    }


def header_fields(ctx: CommandContext, doc: Any, names: dict[uuid.UUID, str | None]) -> dict:
    data: dict[str, Any] = {
        "supplier_id": str(doc.supplier_id),
        "supplier_name": names.get(doc.supplier_id),
        "price_includes_tax": doc.price_includes_tax,
    }
    if doc.status not in (docs.DRAFT, docs.POSTED, docs.VOIDED):
        data["status_label"] = docs.status_label(doc)
    return data


def summary(ctx: CommandContext, doc: Any, total: str | None) -> dict[str, Any]:
    names = party_names(ctx, {doc.supplier_id})
    out = dl.summary(doc, names.get(doc.supplier_id))
    out["total"] = total
    if doc.status not in (docs.DRAFT, docs.POSTED, docs.VOIDED):
        out["status_label"] = docs.status_label(doc)
    return out


# --- 事件 -------------------------------------------------------------------------------


@dataclass(frozen=True)
class EventLine:
    item_id: uuid.UUID
    item_type: str | None
    stock_qty: Decimal
    net: int


def event_payload(
    ctx: CommandContext,
    doc: Any,
    groups: dict[str, tuple[int, int, int]],
    lines: list[EventLine],
    *,
    invoice_no: str | None,
    invoice_date: Any,
) -> dict[str, Any]:
    company = ctx.require_workspace()
    profile = find_profile(ctx.db, company.id, doc.supplier_id)
    return {
        "schema": 1,
        "supplier_id": str(doc.supplier_id),
        "supplier_tax_id": profile.tax_id if profile else None,
        "payment_terms": {
            "kind": profile.payment_terms if profile else "cash",
            "terms_days": profile.terms_days if profile else 0,
        },
        "price_includes_tax": doc.price_includes_tax,
        "net_by_tax": {kind: groups.get(kind, (0, 0, 0))[0] for kind in TAX_TYPES},
        "tax": sum(g[1] for g in groups.values()),
        "total": sum(g[2] for g in groups.values()),
        "supplier_invoice_no": invoice_no,
        "supplier_invoice_date": invoice_date.isoformat() if invoice_date else None,
        "lines": [
            {
                "item_id": str(e.item_id),
                "item_type": e.item_type,
                "qty": format_qty(e.stock_qty),
                "net": e.net,
            }
            for e in lines
        ],
        "reversal": False,
    }


def emit_reversal(ctx: CommandContext, doc: Any, event_type: str) -> int | None:
    """作廢：找到單據的原事件，寫一筆金額與數量取負、`reversal: true` 的同型別事件。"""
    company = ctx.require_workspace()
    original = ctx.db.execute(
        select(BusinessEventRow)
        .where(BusinessEventRow.company_id == company.id)
        .where(BusinessEventRow.event_type == event_type)
        .where(BusinessEventRow.doc_kind == docs.table_of(doc).kind)
        .where(BusinessEventRow.doc_id == doc.id)
        .where(BusinessEventRow.reverses_event_id.is_(None))  # type: ignore[union-attr]
        .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    if original is None:
        return None
    payload = dict(original.payload)
    payload["net_by_tax"] = {k: -v for k, v in payload["net_by_tax"].items()}
    payload["tax"] = -payload["tax"]
    payload["total"] = -payload["total"]
    payload["lines"] = [
        {**line, "qty": format_qty(-Decimal(line["qty"])), "net": -line["net"]}
        for line in payload["lines"]
    ]
    payload["reversal"] = True
    return events.emit(
        ctx,
        event_type,
        dl.doc_ref(doc),
        payload,
        reverses_event_id=original.id,
        occurred_on=doc.doc_date,
    )
