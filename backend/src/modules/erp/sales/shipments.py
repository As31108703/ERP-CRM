"""出貨單（`SH`／`sal_shipment`，子專案 2 §5.8、§5.11、§5.12）。

- 建立：`{source_kind: "sal_order", source_id}` 由已確認（含部分出貨）的訂單轉出，沒有給明細時
  帶入每一列「訂單 − 已出」的數量（全部出完時 409 `nothing_to_ship`），客戶、出貨倉、含稅與否、
  付款方式、`invoice_by` 沿用訂單；或直接開（`customer_id` 與明細，同訂單明細的形狀）。
- 明細 `{source_line_id?, item_id, qty, warehouse_id?, lot_no? | lot_id?, ...}`：有 `source_line_id`
  時必須是來源訂單同一項商品的明細，單價、折扣、稅別、組合快照一律沿用訂單明細（body 的這些
  欄位不採用）；數量不能超過「訂單 − 已出」（422 `ship_qty_exceeds`）。倉庫：明細 → 訂單明細
  → 表頭；批號商品可以指定既有的批號（`lot_no` 找不到 404 `lot_missing`），沒指定時過帳依先到
  期先出（`pick_fefo`）；勞務沒有倉庫與批號。金額見 `invoicing.proportional`。
- 調整列（通路訂單的平台折扣，每個稅別一列）一律自動帶上（使用者與 `ship_order(lines=…)` 拿不掉）：
  金額 = 調整列 × 這張同稅別商品未稅 ÷ 訂單同稅別商品未稅（一般的張數不超過剩下的金額），出完
  這個稅別最後一件商品的那一張取「調整列 − 已出」；已出以已過帳出貨單的金額計算，不寫
  `shipped_qty`，訂單狀態只看商品列。
- 表頭 `carrier`、`tracking_no`（`set_tracking`）、`invoice_no`、`invoice_date`（只由子專案 4 的
  回呼寫入）、`deposit_net_applied`、`deposit_tax_applied`。
- 過帳（`shipment.post`，`sales:ship`）：每列寫 `shipment` 異動（負數量；組合商品依明細的
  `bundle_snapshot` 展開到單品，`bundle_item_id` 記組合商品；勞務不寫），庫存不足 409
  `stock_insufficient`（通路訂單不例外）；更新訂單的已出數量與狀態（部分出貨／已出貨）；依訂金
  建立順序扣抵**已開立**且未扣完的訂金；寫一筆 `sales.shipment_posted`；`invoice_by ==
  "merchant"` 時寫一筆 `kind="sale"` 的發票請求，金額與事件相同。
- 作廢：草稿只改狀態。已過帳的：有銷貨退回單、已有發票號碼時 409 `doc_has_downstream`（替代做法
  `{kind: "sal_return", verb: null, label: "開銷貨退回單"}`）；單據日期檢查（月份已結算 409）；
  撤回 `sale` 請求，處理器回 `too_late` 時 409 `invoice_in_progress`；反向異動、反向事件、訂單
  數量回復、扣抵紀錄標為已沖回並扣回訂金的已扣抵金額。
- `set_tracking`：填寫物流業者與單號（草稿或已過帳），已過帳的寫 `sales.tracking_set`
  `{schema: 1, order_id, shipment_id, channel_account_id, channel_order_no, carrier, tracking_no}`。
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.erp import date_guard, invoice_requests
from src.modules.erp.common import docs, master, reversal
from src.modules.erp.common.pricing import compute_totals, net_cents_by_line
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.inventory import availability, bundles, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import LotRow, MoveRow
from src.modules.erp.purchasing.lines import line_dollars
from src.modules.erp.sales import deposits, invoicing, orders
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import DepositRow, SalesOrderLineRow, SalesOrderRow
from src.modules.erp.sales.shipment_entity import (
    ReturnRow,
    ShipmentDepositRow,
    ShipmentLineRow,
    ShipmentRow,
)
from src.modules.privacy import mask
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "sal_shipment"
PREFIX = "shipment"
EVENT_TYPE = "sales.shipment_posted"
TRACKING_EVENT = "sales.tracking_set"
RETURN_KIND = "sal_return"
TRACKING_MAX = 60
HEADER_KEYS = {
    "doc_date",
    "notes",
    "customer_id",
    "warehouse_id",
    "price_includes_tax",
    "payment_terms",
    "carrier",
    "tracking_no",
    "lines",
}
CREATE_KEYS = HEADER_KEYS | {"source_kind", "source_id"}
LINE_KEYS = sl.LINE_KEYS | {"source_line_id"}
TRACKING_KEYS = {"carrier", "tracking_no"}

docs.register_doc_table(KIND, ShipmentRow, code="SH", label="出貨單", action_prefix=PREFIX)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "customer_id",
        "warehouse_id",
        "price_includes_tax",
        "payment_terms",
        "carrier",
        "tracking_no",
        "invoice_no",
        "invoice_date",
        "invoice_voided_at",
        "void_reason",
    ),
)
audit.register_table(
    "sal_shipment_line",
    ("item_id", "qty", "unit_price_minor", "discount_pct", "tax_type", "warehouse_id", "lot_no"),
)


# --- 來源訂單 -----------------------------------------------------------------------------


def order_of(ctx: CommandContext, doc: ShipmentRow) -> SalesOrderRow | None:
    if doc.order_id is None:
        return None
    return docs.load(ctx, SalesOrderRow, doc.order_id)


def _order_lines(ctx: CommandContext, order: SalesOrderRow | None) -> dict[uuid.UUID, Any]:
    if order is None:
        return {}
    return {r.id: r for r in orders.order_lines(ctx, order)}


def prefill(ctx: CommandContext, order: SalesOrderRow) -> list[dict[str, Any]]:
    """每一個商品列「訂單 − 已出」；調整列（平台折扣）由 `_sync_adjustments` 自動加上。"""
    out: list[dict[str, Any]] = []
    for src in orders.order_lines(ctx, order):
        if src.line_kind != "item":
            continue
        left = Decimal(src.qty) - Decimal(src.shipped_qty)
        if left <= 0:
            continue
        out.append(
            {
                "source_line_id": str(src.id),
                "item_id": str(src.item_id) if src.item_id else None,
                "qty": format_qty(left),
            }
        )
    if not out:
        raise Problem(409, "nothing_to_ship", "這張訂單已經全部出貨，沒有可以帶入的數量")
    return out


# --- 明細 -------------------------------------------------------------------------------


def _lot(ctx: CommandContext, item: ItemRow, raw: dict[str, Any]) -> tuple[Any, str | None]:
    if item.item_type == "bundle" or not item.lot_tracked:
        return None, None
    lot_id = lots.outbound_lot(ctx, item, raw)
    if lot_id is None:
        return None, None
    lot = ctx.db.get(LotRow, {"workspace_id": item.workspace_id, "id": lot_id})
    return lot_id, lot.lot_no if lot is not None else None


def _warehouse(
    ctx: CommandContext, item: ItemRow | None, value: object, fallback: uuid.UUID | None
) -> uuid.UUID | None:
    if item is None or item.item_type == "service":
        return None
    if not sl.blank(value):
        return dl.warehouse(ctx, value).id
    return fallback


def _from_source(
    ctx: CommandContext, raw: dict[str, Any], src: SalesOrderLineRow, header: uuid.UUID
) -> ShipmentLineRow:
    if not sl.blank(raw.get("item_id")) and str(raw.get("item_id")) != str(src.item_id or ""):
        raise dl.payload_invalid("來源明細不是這張訂單同一項商品的明細")
    item = dl.any_item(ctx, src.item_id)
    qty = dl.qty(raw.get("qty"), item)
    lot_id, lot_no = _lot(ctx, item, raw)
    return ShipmentLineRow(
        workspace_id=src.workspace_id,
        doc_id=uuid.uuid4(),
        line_no=0,
        source_line_id=src.id,
        line_kind=src.line_kind,
        item_id=src.item_id,
        description=src.description,
        qty=qty,
        unit_price_minor=src.unit_price_minor,
        discount_pct=src.discount_pct,
        discount_minor=src.discount_minor,
        tax_type=src.tax_type,
        bundle_snapshot=src.bundle_snapshot,
        warehouse_id=_warehouse(ctx, item, raw.get("warehouse_id"), src.warehouse_id or header),
        lot_id=lot_id,
        lot_no=lot_no,
    )


def _direct(ctx: CommandContext, raw: dict[str, Any], header: uuid.UUID) -> ShipmentLineRow:
    """直接開的列：以訂單明細的解析（商品、單價、折扣、稅別、組合快照）建立；不套用價格規則。"""
    parsed = sl.parse_lines(ctx, {"lines": [raw]}, SalesOrderLineRow)[0]
    item = dl.any_item(ctx, parsed.item_id)
    lot_id, lot_no = _lot(ctx, item, raw)
    return ShipmentLineRow(
        workspace_id=parsed.workspace_id,
        doc_id=uuid.uuid4(),
        line_no=0,
        line_kind="item",
        item_id=parsed.item_id,
        description=parsed.description,
        qty=parsed.qty,
        unit_price_minor=parsed.unit_price_minor,
        discount_pct=parsed.discount_pct,
        discount_minor=parsed.discount_minor,
        tax_type=parsed.tax_type,
        bundle_snapshot=parsed.bundle_snapshot,
        warehouse_id=_warehouse(ctx, item, raw.get("warehouse_id"), header),
        lot_id=lot_id,
        lot_no=lot_no,
    )


def _lines(
    ctx: CommandContext,
    raw_lines: list[dict[str, Any]],
    source: dict[uuid.UUID, Any] | None,
    header: uuid.UUID,
) -> list[ShipmentLineRow]:
    out: list[ShipmentLineRow] = []
    for raw in raw_lines:
        dl.only_keys(raw, LINE_KEYS)
        if sl.blank(raw.get("source_line_id")):
            out.append(
                _direct(ctx, {k: v for k, v in raw.items() if k != "source_line_id"}, header)
            )
            continue
        if source is None:
            raise dl.payload_invalid("沒有來源訂單的出貨單不能指定來源明細")
        line_id = parse_id(raw.get("source_line_id"))
        src = source.get(line_id) if line_id is not None else None
        if src is None:
            raise dl.payload_invalid("來源明細不是這張訂單的明細")
        if src.line_kind != "item":
            continue  # 調整列一律由 `_sync_adjustments` 帶入，不能拿掉也不能改
        out.append(_from_source(ctx, raw, src, header))
    return out


def _adjustment_row(src: SalesOrderLineRow) -> ShipmentLineRow:
    return ShipmentLineRow(
        workspace_id=src.workspace_id,
        doc_id=uuid.uuid4(),
        line_no=0,
        source_line_id=src.id,
        line_kind=src.line_kind,
        item_id=None,
        description=src.description,
        qty=Decimal(src.qty),
        unit_price_minor=src.unit_price_minor,
        discount_pct=src.discount_pct,
        discount_minor=src.discount_minor,
        tax_type=src.tax_type,
    )


def _sync_adjustments(
    ctx: CommandContext,
    order: SalesOrderRow | None,
    rows: list[ShipmentLineRow],
    exclude: uuid.UUID | None,
) -> list[ShipmentLineRow]:
    """商品列之後接上訂單每一個還沒出完金額的調整列（平台折扣），使用者與 `ship_order(lines=…)`
    都拿不掉；已出的調整金額以已過帳出貨單的金額計算（不看 `shipped_qty`）。這張沒有同稅別商品的
    調整列不加（金額會是 0）。"""
    items = [r for r in rows if r.line_kind == "item"]
    if order is None:
        return items
    adjustments = [r for r in orders.order_lines(ctx, order) if r.line_kind != "item"]
    if not adjustments:
        return items
    sources = _order_sources(ctx, order)
    done = _shipped(ctx, [r.id for r in adjustments], exclude)
    kept = {r.source_line_id: r for r in rows if r.line_kind != "item"}
    kinds = {r.tax_type for r in items}
    order_items = [r for r in orders.order_lines(ctx, order) if r.line_kind == "item"]
    out = list(items)
    for src in adjustments:
        left = sources[src.id].amount - done.get(src.id, invoicing.ZERO).amount
        # 這張沒有同稅別的商品時，分到的金額一定是 0，不加（除非同稅別的商品都已出完、只剩尾差）
        settled = all(
            Decimal(r.shipped_qty) >= Decimal(r.qty)
            for r in order_items
            if r.tax_type == src.tax_type
        )
        if left != 0 and (src.tax_type in kinds or settled):
            out.append(kept.get(src.id) or _adjustment_row(src))
    return out


def _check_limits(
    rows: list[ShipmentLineRow], source: dict[uuid.UUID, Any], *, posted: bool = False
) -> None:
    """有來源的列：這張的數量不能超過「訂單 − 已出」（已出不含草稿）。"""
    wanted: dict[uuid.UUID, Decimal] = {}
    first: dict[uuid.UUID, ShipmentLineRow] = {}
    for r in rows:
        if r.source_line_id is None or r.line_kind != "item":
            continue
        wanted[r.source_line_id] = wanted.get(r.source_line_id, Decimal(0)) + Decimal(r.qty)
        first.setdefault(r.source_line_id, r)
    for line_id, qty in wanted.items():
        src = source[line_id]
        left = Decimal(src.qty) - Decimal(src.shipped_qty)
        if qty > left:
            ordered, shipped = format_qty(Decimal(src.qty)), format_qty(Decimal(src.shipped_qty))
            raise Problem(
                422,
                "ship_qty_exceeds",
                f"第 {first[line_id].line_no or src.line_no} 列最多可出 {format_qty(max(left, 0))}"
                f"（訂單 {ordered}，已出貨 {shipped}）",
                detail={
                    "source_line_id": str(line_id),
                    "max_qty": format_qty(max(left, Decimal(0))),
                },
            )


# --- 金額 -------------------------------------------------------------------------------


def _order_sources(ctx: CommandContext, order: SalesOrderRow) -> dict[uuid.UUID, invoicing.Source]:
    """訂單各明細的全額：與訂單畫面相同的 `compute_totals` 結果。"""
    rows = orders.order_lines(ctx, order)
    t = sl.totals(order, rows)  # type: ignore[arg-type]
    nets = net_cents_by_line(t, sl.amount_inputs(rows))  # type: ignore[arg-type]
    kinds = [r.tax_type for r in rows]
    groups: dict[str, tuple[int, int, int]] = dict(t.groups)
    net = line_dollars(groups, nets, kinds, 0)
    tax = line_dollars(groups, nets, kinds, 1)
    return {
        r.id: invoicing.Source(Decimal(r.qty), t.line_cents[i], nets[i], net[i], tax[i])
        for i, r in enumerate(rows)
    }


def _shipped(
    ctx: CommandContext, line_ids: list[uuid.UUID], exclude: uuid.UUID | None
) -> dict[uuid.UUID, invoicing.Source]:
    """訂單明細已出的數量與金額（已過帳的其他出貨單）。"""
    if not line_ids:
        return {}
    company = ctx.require_workspace()
    stmt = (
        select(
            ShipmentLineRow.source_line_id,
            func.sum(ShipmentLineRow.qty),
            func.coalesce(func.sum(ShipmentLineRow.amount_minor), 0),
            func.coalesce(func.sum(ShipmentLineRow.net_minor), 0),
            func.coalesce(func.sum(ShipmentLineRow.net_amount), 0),
            func.coalesce(func.sum(ShipmentLineRow.tax_amount), 0),
        )
        .join(
            ShipmentRow,
            (ShipmentRow.workspace_id == ShipmentLineRow.workspace_id)
            & (ShipmentRow.id == ShipmentLineRow.doc_id),
        )
        .where(ShipmentLineRow.workspace_id == company.id)
        .where(ShipmentLineRow.source_line_id.in_(line_ids))  # type: ignore[union-attr]
        .where(ShipmentRow.status == docs.POSTED)
        .group_by(ShipmentLineRow.source_line_id)
    )
    if exclude is not None:
        stmt = stmt.where(ShipmentRow.id != exclude)
    return {
        k: invoicing.Source(Decimal(q), int(a), int(c), int(n), int(t))
        for k, q, a, c, n, t in ctx.db.execute(stmt).all()
    }


def _adjustment_amounts(
    order_lines: dict[uuid.UUID, Any],
    sources: dict[uuid.UUID, invoicing.Source],
    done: dict[uuid.UUID, invoicing.Source],
    rows: list[ShipmentLineRow],
    net_cents: list[int],
    i: int,
) -> tuple[int, int, int, int]:
    """調整列：依「這張同稅別商品未稅 ÷ 訂單同稅別商品未稅」比例；出完這個稅別最後一件商品的
    那一張取「調整列 − 已出」。一般的列不超過剩下的金額。"""
    row = rows[i]
    src, prior = sources[row.source_line_id], done.get(row.source_line_id, invoicing.ZERO)  # type: ignore[index]
    kind = row.tax_type
    same = [r for r in order_lines.values() if r.line_kind == "item" and r.tax_type == kind]
    mine: dict[uuid.UUID, Decimal] = {}
    ship_net = 0
    for j, r in enumerate(rows):
        if r.line_kind == "item" and r.source_line_id is not None and r.tax_type == kind:
            mine[r.source_line_id] = mine.get(r.source_line_id, Decimal(0)) + Decimal(r.qty)
            ship_net += net_cents[j]
    final = all(Decimal(r.shipped_qty) + mine.get(r.id, Decimal(0)) >= Decimal(r.qty) for r in same)
    whole = sum(sources[r.id].net_cents for r in same)
    ratio = Decimal(ship_net) / Decimal(whole) if whole else Decimal(0)
    out = []
    for full, used in (
        (src.amount, prior.amount),
        (src.net_cents, prior.net_cents),
        (src.net, prior.net),
        (src.tax, prior.tax),
    ):
        left = full - used
        out.append(left if final else invoicing.cap(round_half_up(Decimal(full) * ratio), left))
    return out[0], out[1], out[2], out[3]


def compute_amounts(
    ctx: CommandContext, doc: ShipmentRow, rows: list[ShipmentLineRow], order: SalesOrderRow | None
) -> invoicing.Amounts:
    """有來源的商品列依訂單明細比例（`invoicing.proportional`），調整列見
    `_adjustment_amounts`，直接開的列以 `compute_totals`。"""
    n = len(rows)
    cents, net_cents, net, tax = [0] * n, [0] * n, [0] * n, [0] * n
    sourced = [i for i, r in enumerate(rows) if r.source_line_id is not None]
    if sourced:
        assert order is not None
        sources = _order_sources(ctx, order)
        done = _shipped(ctx, [rows[i].source_line_id for i in sourced], doc.id)  # type: ignore[misc]
        items = [i for i in sourced if rows[i].line_kind == "item"]
        part = invoicing.proportional(
            [(rows[i].source_line_id, Decimal(rows[i].qty), rows[i].tax_type) for i in items],  # type: ignore[misc]
            sources,
            done,
            doc.price_includes_tax,
        )
        for j, i in enumerate(items):
            cents[i], net_cents[i] = part.cents[j], part.net_cents[j]
            net[i], tax[i] = part.net[j], part.tax[j]
        order_lines = _order_lines(ctx, order)
        for i in sourced:
            if rows[i].line_kind != "item":
                cents[i], net_cents[i], net[i], tax[i] = _adjustment_amounts(
                    order_lines, sources, done, rows, net_cents, i
                )
    direct = [i for i in range(n) if rows[i].source_line_id is None]
    if direct:
        subset = [rows[i] for i in direct]
        inputs = sl.amount_inputs(subset)  # type: ignore[arg-type]
        t = compute_totals(inputs, price_includes_tax=doc.price_includes_tax)
        nets = net_cents_by_line(t, inputs)
        kinds = [r.tax_type for r in subset]
        groups: dict[str, tuple[int, int, int]] = dict(t.groups)
        d_net = line_dollars(groups, nets, kinds, 0)
        d_tax = line_dollars(groups, nets, kinds, 1)
        for j, i in enumerate(direct):
            cents[i], net_cents[i], net[i], tax[i] = t.line_cents[j], nets[j], d_net[j], d_tax[j]
    return invoicing.Amounts(cents, net_cents, net, tax, [r.tax_type for r in rows])


def doc_amounts(
    ctx: CommandContext, doc: ShipmentRow, rows: list[ShipmentLineRow]
) -> invoicing.Amounts:
    """過帳過的出貨單用過帳時存下的金額；草稿即時計算。"""
    if rows and all(r.net_amount is not None for r in rows):
        return invoicing.Amounts(
            [int(r.amount_minor or 0) for r in rows],
            [int(r.net_minor or 0) for r in rows],
            [int(r.net_amount or 0) for r in rows],
            [int(r.tax_amount or 0) for r in rows],
            [r.tax_type for r in rows],
        )
    return compute_amounts(ctx, doc, rows, order_of(ctx, doc))


# --- 建立與修改 -------------------------------------------------------------------------


def _text(value: object, field: str) -> str | None:
    return master.text_value(value, field=field, max_len=TRACKING_MAX)


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    order: SalesOrderRow | None = None
    if not sl.blank(body.get("source_kind")) or not sl.blank(body.get("source_id")):
        if body.get("source_kind") != orders.KIND:
            raise dl.payload_invalid("出貨單只能由訂單轉出")
        order = docs.load(ctx, SalesOrderRow, body.get("source_id"))
        docs.require_status(order, *orders.OPEN, verb="轉出貨")
        if "customer_id" in body and str(body.get("customer_id") or "") != str(
            order.customer_id or ""
        ):
            raise dl.payload_invalid("出貨單的客戶必須與訂單相同")
        customer_id = order.customer_id
        profile = sl.profile_of(ctx, customer_id)
    else:
        customer = sl.customer(ctx, body.get("customer_id"), required=False)
        customer_id = customer.id if customer is not None else None
        profile = sl.profile_of(ctx, customer_id)
    if not sl.blank(body.get("warehouse_id")):
        house = dl.warehouse(ctx, body.get("warehouse_id")).id
    elif order is not None:
        house = order.warehouse_id
    else:
        house = orders.default_warehouse(ctx, profile).id
    raw = dl.raw_lines(body, required=order is None) or (
        prefill(ctx, order) if order is not None else []
    )
    source = _order_lines(ctx, order) if order is not None else None
    rows = _sync_adjustments(ctx, order, _lines(ctx, raw, source, house), None)
    if source is not None:
        _check_limits(rows, source)
    doc = docs.new_doc(
        ctx,
        ShipmentRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        customer_id=customer_id,
        order_id=order.id if order else None,
        warehouse_id=house,
        price_includes_tax=(
            order.price_includes_tax if order else sl.price_includes_tax(body, profile)
        ),
        payment_terms=(
            order.payment_terms if order else sl.payment_terms(body.get("payment_terms"), profile)
        ),
        invoice_by=order.invoice_by if order else "merchant",
        carrier=_text(body.get("carrier"), "carrier"),
        tracking_no=_text(body.get("tracking_no"), "tracking_no"),
        source_kind=orders.KIND if order else None,
        source_id=order.id if order else None,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, ShipmentLineRow, doc, rows)
    compute_amounts(ctx, doc, rows, order)  # 折扣不合法時 422
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, ShipmentRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    order = order_of(ctx, doc)
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "carrier" in body:
        doc.carrier = _text(body.get("carrier"), "carrier")
    if "tracking_no" in body:
        doc.tracking_no = _text(body.get("tracking_no"), "tracking_no")
    profile = None
    if "customer_id" in body and str(body.get("customer_id") or "") != str(doc.customer_id or ""):
        if order is not None:
            raise dl.payload_invalid("出貨單的客戶必須與訂單相同")
        customer = sl.customer(ctx, body.get("customer_id"), required=False)
        doc.customer_id = customer.id if customer is not None else None
        profile = sl.profile_of(ctx, doc.customer_id)
    if order is None:
        if body.get("price_includes_tax") is not None:
            doc.price_includes_tax = sl.price_includes_tax(body, profile)
        if "payment_terms" in body:
            doc.payment_terms = sl.payment_terms(body.get("payment_terms"), profile)
    elif body.get("price_includes_tax") not in (None, doc.price_includes_tax) or (
        "payment_terms" in body and body.get("payment_terms") not in (None, "", doc.payment_terms)
    ):
        raise dl.payload_invalid("由訂單轉出的出貨單，含稅與否與付款方式沿用訂單")
    if "warehouse_id" in body and not sl.blank(body.get("warehouse_id")):
        doc.warehouse_id = dl.warehouse(ctx, body.get("warehouse_id")).id
    rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    if "lines" in body:
        source = _order_lines(ctx, order) if order is not None else None
        rows = _lines(ctx, dl.raw_lines(body), source, doc.warehouse_id)
        rows = _sync_adjustments(ctx, order, rows, doc.id)
        if source is not None:
            _check_limits(rows, source)
        docs.replace_lines(ctx, ShipmentLineRow, doc, rows)
    compute_amounts(ctx, doc, rows, order)
    docs.touch(ctx, doc)
    return str(doc.id)


# --- 過帳 -------------------------------------------------------------------------------


def _out_moves(
    ctx: CommandContext,
    doc: ShipmentRow,
    row: ShipmentLineRow,
    item: ItemRow,
    house: uuid.UUID,
    qty: Decimal,
    *,
    lot_id: uuid.UUID | None,
    bundle_item_id: uuid.UUID | None,
) -> None:
    """一個單品的出貨異動；批號商品沒指定批號時先到期先出。逐列寫入，後面的列挑批號時已扣掉
    前面的列。"""
    company = ctx.require_workspace()
    if not item.lot_tracked:
        picks: list[tuple[uuid.UUID | None, Decimal]] = [(None, qty)]
    elif lot_id is not None:
        picks = [(lot_id, qty)]
    else:
        picks = list(lots.pick_fefo(ctx.db, company.id, item.id, house, qty))
    ledger.post_moves(
        ctx,
        [
            ledger.MoveIn(
                item_id=item.id,
                warehouse_id=house,
                qty=-q,
                move_kind="shipment",
                doc_kind=KIND,
                doc_id=doc.id,
                doc_line_id=row.id,
                doc_date=doc.doc_date,
                lot_id=lot,
                bundle_item_id=bundle_item_id,
            )
            for lot, q in picks
        ],
    )


def _post_moves(
    ctx: CommandContext, doc: ShipmentRow, rows: list[ShipmentLineRow]
) -> dict[uuid.UUID, ItemRow]:
    items: dict[uuid.UUID, ItemRow] = {}
    for row in rows:
        if row.item_id is None:
            continue
        item = items.setdefault(row.item_id, dl.any_item(ctx, row.item_id))
        if item.item_type == "service":
            continue
        house = row.warehouse_id or doc.warehouse_id
        dl.warehouse(ctx, house, active=False)
        if item.item_type == "bundle":
            snapshot = row.bundle_snapshot or bundles.snapshot(ctx.db, item.workspace_id, item.id)
            for part_id, qty in bundles.expand(snapshot, Decimal(row.qty)):
                part = items.setdefault(part_id, dl.any_item(ctx, part_id))
                _out_moves(ctx, doc, row, part, house, qty, lot_id=None, bundle_item_id=item.id)
        else:
            _out_moves(
                ctx, doc, row, item, house, Decimal(row.qty), lot_id=row.lot_id, bundle_item_id=None
            )
    return items


def stock_ids(items: dict[uuid.UUID, ItemRow]) -> set[uuid.UUID]:
    """影響可售量的商品（勞務除外）。"""
    return {i for i, item in items.items() if item.item_type != "service"}


def _set_order_status(order: SalesOrderRow, rows: list[SalesOrderLineRow]) -> None:
    if order.status not in (orders.CONFIRMED, orders.PARTIAL, orders.SHIPPED):
        return
    items = [r for r in rows if r.line_kind == "item"]
    if items and all(Decimal(r.shipped_qty) >= Decimal(r.qty) for r in items):
        order.status = orders.SHIPPED
    elif any(Decimal(r.shipped_qty) > 0 for r in items):
        order.status = orders.PARTIAL
    else:
        order.status = orders.CONFIRMED


def _apply_to_order(
    ctx: CommandContext, order: SalesOrderRow, rows: list[ShipmentLineRow], sign: int
) -> None:
    """訂單明細的已出數量加上（`sign=-1` 時扣回）這張的數量，並更新訂單狀態。"""
    delta: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        if r.source_line_id is not None and r.line_kind == "item":
            delta[r.source_line_id] = delta.get(r.source_line_id, Decimal(0)) + Decimal(r.qty)
    lines = orders.order_lines(ctx, order)
    for line in lines:
        if line.id in delta:
            line.shipped_qty = max(Decimal(line.shipped_qty) + sign * delta[line.id], Decimal(0))
            ctx.db.add(line)
    _set_order_status(order, lines)
    docs.touch(ctx, order)
    ctx.db.flush()


def _apply_deposits(
    ctx: CommandContext, doc: ShipmentRow, order: SalesOrderRow | None, total: int
) -> list[dict[str, int]]:
    """依訂金建立順序扣抵已開立、未扣完的訂金：`min(本次含稅總計 − 已扣, 訂金剩餘含稅額)`；
    稅額 = `round_half_up(訂金稅額 × 扣抵含稅額 ÷ 訂金含稅額)`（扣完的那一次取剩下的稅額）。"""
    if order is None or total <= 0:
        return []
    out: list[dict[str, int]] = []
    taken = 0
    for dep in deposits.deposits_of(ctx, order):
        if dep.status == deposits.WITHDRAWN or dep.invoice_no is None:
            continue
        left = dep.total - dep.applied_net - dep.applied_tax
        take = min(total - taken, left)
        if take <= 0:
            continue
        if take == left:
            tax = dep.tax - dep.applied_tax
        else:
            tax = min(round_half_up(Decimal(dep.tax) * take / dep.total), dep.tax - dep.applied_tax)
        net = take - tax
        dep.applied_net += net
        dep.applied_tax += tax
        ctx.db.add(dep)
        ctx.db.add(
            ShipmentDepositRow(
                workspace_id=doc.workspace_id,
                shipment_id=doc.id,
                deposit_id=dep.id,
                request_id=dep.request_id,
                net=net,
                tax=tax,
                created_at=ctx.now,
            )
        )
        out.append({"request_id": dep.request_id, "net": net, "tax": tax})
        taken += take
        if taken >= total:
            break
    doc.deposit_net_applied = sum(d["net"] for d in out)
    doc.deposit_tax_applied = sum(d["tax"] for d in out)
    ctx.db.flush()
    return out


def _description(row: ShipmentLineRow, items: dict[uuid.UUID, ItemRow]) -> str | None:
    if row.description:
        return row.description
    item = items.get(row.item_id) if row.item_id is not None else None
    return item.name if item is not None else None


def _request_lines(
    doc: ShipmentRow,
    rows: list[ShipmentLineRow],
    items: dict[uuid.UUID, ItemRow],
    amounts: invoicing.Amounts,
) -> list[dict[str, Any]]:
    return [
        {
            "item_id": str(r.item_id) if r.item_id else None,
            "description": _description(r, items),
            "qty": format_qty(Decimal(r.qty)),
            "unit_price_minor": r.unit_price_minor,
            "tax_type": r.tax_type,
            "amount": amounts.amount(i, doc.price_includes_tax),
        }
        for i, r in enumerate(rows)
    ]


def post_doc(ctx: CommandContext, doc: ShipmentRow) -> None:
    """草稿 → 已過帳（HTTP 與 `sales.api.ship_order` 共用）。見模組說明。"""
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    order = order_of(ctx, doc)
    if order is not None:
        docs.require_status(order, *orders.OPEN, verb="出貨")
        doc.customer_id = order.customer_id
    elif doc.customer_id is None:
        raise Problem(422, "customer_required", "請先選擇客戶再確認出貨")
    rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    synced = _sync_adjustments(ctx, order, rows, doc.id)
    if [r.id for r in synced] != [r.id for r in rows]:
        # 草稿之後其他出貨單過帳，調整列要補上或拿掉（逐列增刪，不重寫商品列）
        keep = {r.id for r in synced}
        for r in rows:
            if r.id not in keep:
                ctx.db.delete(r)
        last = max((r.line_no for r in rows), default=0)
        existing = {r.id for r in rows}
        for r in synced:
            if r.id not in existing:
                last += 1
                r.workspace_id, r.doc_id, r.line_no = doc.workspace_id, doc.id, last
                ctx.db.add(r)
        ctx.db.flush()
        rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    if not any(r.line_kind == "item" for r in rows):
        raise dl.payload_invalid("出貨單沒有明細")
    if order is not None:
        _check_limits(rows, _order_lines(ctx, order))
    amounts = compute_amounts(ctx, doc, rows, order)
    for i, row in enumerate(rows):
        row.amount_minor, row.net_minor = amounts.cents[i], amounts.net_cents[i]
        row.net_amount, row.tax_amount = amounts.net[i], amounts.tax[i]
        ctx.db.add(row)
    ctx.db.flush()
    items = _post_moves(ctx, doc, rows)
    availability.mark_changed(ctx, stock_ids(items))
    if order is not None:
        _apply_to_order(ctx, order, rows, 1)
    applied = _apply_deposits(ctx, doc, order, amounts.total)
    who = invoicing.party(ctx, doc.customer_id, order)
    payload = invoicing.common_payload(
        doc.doc_date, doc.payment_terms, doc.price_includes_tax, doc.invoice_by, who, amounts
    )
    request_lines = _request_lines(doc, rows, items, amounts)
    payload["deposit_applied"] = {
        "net": sum(d["net"] for d in applied),
        "tax": sum(d["tax"] for d in applied),
    }
    payload["lines"] = [
        {
            "item_id": line["item_id"],
            "item_type": items[r.item_id].item_type if r.item_id else None,
            **{k: line[k] for k in ("description", "qty", "unit_price_minor", "tax_type")},
            "amount": line["amount"],
        }
        for r, line in zip(rows, request_lines, strict=True)
    ]
    payload["reversal"] = False
    events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)
    if doc.invoice_by == "merchant":
        request = invoice_requests.create(
            ctx,
            kind="sale",
            source_kind="shipment",
            source_id=doc.id,
            source_doc_no=doc.doc_no,
            content=invoicing.request_content(
                ctx,
                who,
                doc.price_includes_tax,
                request_lines,
                amounts,
                deposit_applied=applied,
            ),
        )
        doc.sale_request_id = request.id
    docs.mark_posted(ctx, doc)
    ctx.db.flush()
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, ShipmentRow, doc_id, expect_version=version)
    post_doc(ctx, doc)
    return str(doc.id)


# --- 作廢 -------------------------------------------------------------------------------


def has_returns(ctx: CommandContext, doc: ShipmentRow) -> bool:
    stmt = (
        select(ReturnRow.id)
        .where(ReturnRow.workspace_id == doc.workspace_id, ReturnRow.shipment_id == doc.id)
        .where(ReturnRow.status == docs.POSTED)
        .limit(1)
    )
    return ctx.db.execute(stmt).first() is not None


def _blockers(ctx: CommandContext, doc: ShipmentRow, *, dates: bool) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED:
        return []
    out: list[docs.VoidBlocker] = []
    if has_returns(ctx, doc):
        out.append(
            docs.VoidBlocker(
                "這張出貨單已經有銷貨退回單，不能作廢。要退貨請開銷貨退回單。",
                alternative_kind=RETURN_KIND,
                alternative_label="開銷貨退回單",
            )
        )
    if doc.invoice_no:
        out.append(
            docs.VoidBlocker(
                f"這張出貨單已經開了發票 {doc.invoice_no}，不能作廢。要退貨請開銷貨退回單。",
                alternative_kind=RETURN_KIND,
                alternative_label="開銷貨退回單",
            )
        )
    if dates and not out:
        try:
            date_guard.check(ctx, doc.doc_date, KIND)
        except Problem as problem:
            out.append(docs.VoidBlocker(problem.message))
    return out


def _withdraw(ctx: CommandContext, request_id: int | None) -> None:
    if request_id is None:
        return
    company = ctx.require_workspace()
    request = invoice_requests.get(ctx.db, company.id, request_id)
    if invoice_requests.withdraw(ctx, request) == "too_late":
        raise Problem(
            409,
            "invoice_in_progress",
            "這張出貨單的發票正在開立中，暫時不能作廢。等發票開好後請改開銷貨退回單",
        )


def _release_deposits(ctx: CommandContext, doc: ShipmentRow) -> None:
    stmt = select(ShipmentDepositRow).where(
        ShipmentDepositRow.workspace_id == doc.workspace_id,
        ShipmentDepositRow.shipment_id == doc.id,
        ShipmentDepositRow.reversed.is_(False),  # type: ignore[attr-defined]
    )
    for applied in ctx.db.execute(stmt).scalars():
        dep = ctx.db.get(DepositRow, {"workspace_id": doc.workspace_id, "id": applied.deposit_id})
        if dep is not None:
            dep.applied_net -= applied.net
            dep.applied_tax -= applied.tax
            ctx.db.add(dep)
        applied.reversed = True
        ctx.db.add(applied)
    ctx.db.flush()


def emit_reversal(ctx: CommandContext, doc: Any, event_type: str) -> int | None:
    """作廢：找到單據的原事件，寫一筆金額與數量取負、`reversal: true` 的同型別事件。"""

    def negate(payload: dict[str, Any]) -> None:
        payload["net_by_tax"] = {k: -v for k, v in payload["net_by_tax"].items()}
        for key in ("tax", "total", "goods_net", "allowance_net"):
            if key in payload:
                payload[key] = -payload[key]
        payload["deposit_applied"] = {k: -v for k, v in payload["deposit_applied"].items()}
        payload["lines"] = [
            {
                **line,
                "qty": invoicing.negate_qty(line["qty"]),
                "amount": -line["amount"],
                **({"allowance": -line["allowance"]} if "allowance" in line else {}),
            }
            for line in payload["lines"]
        ]

    return reversal.emit_reversal(ctx, doc, event_type, negate)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, ShipmentRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.DRAFT:
        docs.mark_voided(ctx, doc, reason)
        return str(doc.id)
    docs.ensure_voidable(_blockers(ctx, doc, dates=False))
    date_guard.check(ctx, doc.doc_date, KIND)
    _withdraw(ctx, doc.sale_request_id)
    rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    ledger.reverse_moves(ctx, KIND, doc.id)
    order = order_of(ctx, doc)
    if order is not None:
        _apply_to_order(ctx, order, rows, -1)
    _release_deposits(ctx, doc)
    emit_reversal(ctx, doc, EVENT_TYPE)
    docs.mark_voided(ctx, doc, reason)
    ctx.db.flush()
    availability.mark_changed(
        ctx, stock_ids({r.item_id: dl.any_item(ctx, r.item_id) for r in rows if r.item_id})
    )
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 物流單號 ---------------------------------------------------------------------------


def apply_tracking(ctx: CommandContext, doc: ShipmentRow, carrier: object, number: object) -> None:
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="填寫物流單號")
    carrier_text = _text(carrier, "carrier")
    number_text = _text(number, "tracking_no")
    if carrier_text is None or number_text is None:
        raise Problem(422, "tracking_required", "請填寫物流業者與物流單號")
    doc.carrier, doc.tracking_no = carrier_text, number_text
    docs.touch(ctx, doc)
    ctx.db.flush()
    if doc.status != docs.POSTED:
        return
    order = order_of(ctx, doc)
    events.emit(
        ctx,
        TRACKING_EVENT,
        dl.doc_ref(doc),
        {
            "schema": 1,
            "order_id": str(order.id) if order else None,
            "shipment_id": str(doc.id),
            "channel_account_id": (
                str(order.channel_account_id) if order and order.channel_account_id else None
            ),
            "channel_order_no": order.channel_order_no if order else None,
            "carrier": carrier_text,
            "tracking_no": number_text,
        },
        occurred_on=doc.doc_date,
    )


def set_tracking(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, TRACKING_KEYS)
    doc = docs.load(ctx, ShipmentRow, doc_id, expect_version=version)
    apply_tracking(ctx, doc, body.get("carrier"), body.get("tracking_no"))
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


@dataclass
class _MoveInfo:
    lot_ids: list[uuid.UUID]
    cost: int | None


def _moves_by_line(ctx: CommandContext, doc: ShipmentRow) -> dict[uuid.UUID, _MoveInfo]:
    """過帳過的出貨單各列的批號與成本（成本結算前為 None），以原異動計算。"""
    if doc.status == docs.DRAFT:
        return {}
    stmt = (
        select(MoveRow)
        .where(MoveRow.workspace_id == doc.workspace_id)
        .where(MoveRow.doc_kind == KIND, MoveRow.doc_id == doc.id)
        .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
        .order_by(MoveRow.id)  # type: ignore[arg-type]
    )
    out: dict[uuid.UUID, _MoveInfo] = {}
    for m in ctx.db.execute(stmt).scalars():
        if m.doc_line_id is None:
            continue
        info = out.setdefault(m.doc_line_id, _MoveInfo([], 0))
        if m.lot_id is not None and m.lot_id not in info.lot_ids:
            info.lot_ids.append(m.lot_id)
        if info.cost is not None and m.cost_minor is not None:
            info.cost += abs(m.cost_minor)
        else:
            info.cost = None
    return out


def flow(ctx: CommandContext, doc: ShipmentRow) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    order = order_of(ctx, doc)
    if order is not None:
        out.append(
            {
                "kind": orders.KIND,
                "id": str(order.id),
                "doc_no": order.doc_no,
                "label": "訂單",
                "state": "done",
                "progress": None,
            }
        )
    out.append(
        {
            "kind": KIND,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": "出貨單",
            "state": "done" if doc.status == docs.POSTED else "pending",
            "progress": None,
        }
    )
    returns = ctx.db.execute(
        select(ReturnRow)
        .where(ReturnRow.workspace_id == doc.workspace_id, ReturnRow.shipment_id == doc.id)
        .where(ReturnRow.status != docs.VOIDED)
        .order_by(ReturnRow.seq)  # type: ignore[arg-type]
    ).scalars()
    for r in returns:
        out.append(
            {
                "kind": RETURN_KIND,
                "id": str(r.id),
                "doc_no": r.doc_no,
                "label": "銷貨退回單",
                "state": "done" if r.status == docs.POSTED else "pending",
                "progress": None,
            }
        )
    return out


def lines_out(
    ctx: CommandContext, doc: ShipmentRow, rows: list[ShipmentLineRow], amounts: invoicing.Amounts
) -> tuple[list[dict[str, Any]], int | None]:
    """明細輸出與成本合計（有 `cost:read` 才輸出成本）。"""
    moves = _moves_by_line(ctx, doc)
    lot_ids = {lot for info in moves.values() for lot in info.lot_ids}
    names = dl.Names(ctx).load(
        {r.item_id for r in rows if r.item_id is not None},
        {r.warehouse_id for r in rows if r.warehouse_id is not None},
        lot_ids,
    )
    see_cost = can_see_cost(ctx)
    total_cost: int | None = 0
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        item = (
            names.item(r.item_id)
            if r.item_id is not None
            else {"item_id": None, "item_code": None, "item_name": None, "unit": None}
        )
        info = moves.get(r.id)
        lot_no = r.lot_no
        if lot_no is None and info is not None and info.lot_ids:
            lot_no = "、".join(n for n in (names.lot_no(x) for x in info.lot_ids) if n)
        line: dict[str, Any] = {
            "id": str(r.id),
            "line_no": r.line_no,
            "line_kind": r.line_kind,
            **item,
            "description": r.description,
            "qty": dl.fmt(r.qty),
            "unit_price_minor": r.unit_price_minor,
            "discount_pct": format_qty(Decimal(r.discount_pct))
            if r.discount_pct is not None
            else None,
            "discount_minor": r.discount_minor,
            "tax_type": r.tax_type,
            "amount_minor": amounts.cents[i],
            "net_minor": amounts.net_cents[i],
            "bundle_snapshot": r.bundle_snapshot,
            "warehouse_id": str(r.warehouse_id) if r.warehouse_id else None,
            "warehouse_name": names.warehouse_name(r.warehouse_id) if r.warehouse_id else None,
            "lot_no": lot_no,
            "source_line_id": str(r.source_line_id) if r.source_line_id else None,
        }
        if see_cost:
            cost = info.cost if info is not None else (0 if doc.status != docs.DRAFT else None)
            line["cost_minor"] = cost
            total_cost = None if total_cost is None or cost is None else total_cost + cost
        out.append(line)
    return out, total_cost if see_cost else None


def out(ctx: CommandContext, doc: ShipmentRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    amounts = doc_amounts(ctx, doc, rows)
    order = order_of(ctx, doc)
    out_lines, total_cost = lines_out(ctx, doc, rows, amounts)
    data = docs.header_out(
        doc,
        lines=out_lines,
        flow=flow(ctx, doc),
        void=docs.void_out(
            _blockers(ctx, doc, dates=True),
            allowed_status=doc.status in (docs.DRAFT, docs.POSTED),
        ),
        next_action=dl.next_post(doc, "確認出貨"),
    )
    house = dl.Names(ctx).load(set(), {doc.warehouse_id}).warehouse_name(doc.warehouse_id)
    data |= {
        "customer_id": str(doc.customer_id) if doc.customer_id else None,
        "customer_name": (
            sl.customer_names(ctx, {doc.customer_id}).get(doc.customer_id)
            if doc.customer_id
            else (order.buyer or {}).get("name")
            if order is not None
            else None
        ),
        "order_id": str(order.id) if order else None,
        "order_no": order.doc_no if order else None,
        "warehouse_id": str(doc.warehouse_id),
        "warehouse_name": house,
        "price_includes_tax": doc.price_includes_tax,
        "payment_terms": doc.payment_terms,
        "invoice_by": doc.invoice_by,
        "channel_order_no": order.channel_order_no if order else None,
        # 通路帳號與訂單日期（子專案 4 Task 13：前端判斷發票由誰開不必再讀訂單）
        "channel_account_id": (
            str(order.channel_account_id) if order and order.channel_account_id else None
        ),
        "order_date": order.doc_date.isoformat() if order else None,
        "carrier": doc.carrier,
        "tracking_no": doc.tracking_no,
        "invoice_no": doc.invoice_no,
        "invoice_date": doc.invoice_date.isoformat() if doc.invoice_date else None,
        "invoice_voided_at": docs._iso(doc.invoice_voided_at),
        "deposit_net_applied": doc.deposit_net_applied,
        "deposit_tax_applied": doc.deposit_tax_applied,
        "warnings": [],
        "net": str(amounts.total_net),
        "tax": str(amounts.total_tax),
        "total": str(amounts.total),
    }
    if can_see_cost(ctx):
        data["total_cost_minor"] = total_cost
        net_cents = sum(amounts.net_cents)
        data["gross_margin_minor"] = net_cents - total_cost if total_cost is not None else None
    return _restricted_view(ctx, doc, data)


def _restricted_view(ctx: CommandContext, doc: ShipmentRow, data: dict[str, Any]) -> dict[str, Any]:
    """停止利用而依法保留的出貨單（子專案 6 Task 20）：沒有老闆、會計、記帳士角色時，來自訂單
    買方的名稱為 null 並帶 `pii_restricted`。"""
    if not mask.is_restricted(ctx, KIND, doc.id):
        return data
    if doc.customer_id is None:
        for key in ("customer_name", "party_name"):
            if key in data:
                data[key] = None
    data[mask.RESTRICTED_KEY] = True
    return data


def prefetch(ctx: CommandContext, docs: list[ShipmentRow]) -> None:
    """清單的一頁：一次查好限制顯示（`mask.prefetch_restricted`）。"""
    mask.prefetch_restricted(ctx, KIND, [d.id for d in docs])


def summary(ctx: CommandContext, doc: ShipmentRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ShipmentLineRow, doc)
    amounts = doc_amounts(ctx, doc, rows)
    order = order_of(ctx, doc)
    name = (
        sl.customer_names(ctx, {doc.customer_id}).get(doc.customer_id) if doc.customer_id else None
    )
    if name is None and order is not None:
        name = (order.buyer or {}).get("name")
    data = {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "party_name": name,
        "total": str(amounts.total),
        "row_version": doc.row_version,
    }
    return _restricted_view(ctx, doc, data)
