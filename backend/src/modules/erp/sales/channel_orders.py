"""通路訂單（子專案 2 §5.13，藍圖 #50、#51）：子專案 5 把平台或官網的訂單轉成 `ChannelOrder`
後呼叫；在呼叫方的命令交易內執行，不檢查角色權限（呼叫方的命令已檢查）。

- 冪等：`(公司, channel_account_id, channel_order_no)` 已存在時回傳既有訂單（`created=False`）；
- 商品以 `inventory.match_items`（商品編號或條碼，正規化後完全相符）比對；任何一列找不到時不建立
  訂單，`missing = [{line_no, key}]`；組合商品照常成為訂單的一列；
- 單價為含稅分（`price_includes_tax=True`），不套用價格規則（金額以平台為準）；運費是內建勞務商品
  `SHIPPING` 一列；平台負擔的折扣是「平台折扣（平台負擔）」負數調整列（每個稅別一列，依各稅別
  的未稅金額比例分攤，不參與整張折扣的分攤）；賣家負擔的各列 `line_discount` 存在該列的
  `discount_minor`、只從該列扣除，`order_discount` 是訂單的整張折扣，依商品與運費列的未稅金額
  比例分攤；
- 驗算「明細合計＋運費−各折扣＝`order_total`」（以 `compute_totals` 算出的訂單含稅合計），
  不符 422 `amount_mismatch`，`detail = {computed, order_total}`；
- `confirm=True` 時直接確認（計入已承諾量），缺貨不阻擋，回傳 `shortages`。
- `cancel`：已出貨 409 `already_shipped`；其他同訂單作廢（撤回訂金請求、寫 `sales.order_voided`）。
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp.common import docs, pricing
from src.modules.erp.common.qty import parse_qty
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.bootstrap import SHIPPING_CODE
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.sales import channels, orders
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import SalesOrderLineRow, SalesOrderRow
from src.platform.context import CommandContext
from src.platform.events import TAIPEI

PLATFORM_DISCOUNT_LABEL = "平台折扣（平台負擔）"
CHANNEL_ORDER_NO_MAX = 100
AMOUNT_MAX = 10**10


@dataclass
class ChannelOrderLine:
    qty: Decimal
    unit_price_minor: int
    item_code: str | None = None
    barcode: str | None = None
    line_discount: int = 0


@dataclass
class ChannelOrder:
    channel_account_id: uuid.UUID
    channel_order_no: str
    placed_at: datetime
    lines: list[ChannelOrderLine]
    order_total: int
    buyer: dict[str, Any]
    invoice_by: str = "merchant"
    buyer_tax_id: str | None = None
    invoice_title: str | None = None
    carrier_type: str | None = None
    carrier_id: str | None = None
    npoban: str | None = None
    want_paper: bool = False
    payment_status: str = "unpaid"
    paid_at: datetime | None = None
    payment_note: str | None = None
    order_discount: int = 0
    platform_discount: int = 0
    shipping_fee: int = 0
    warehouse_id: uuid.UUID | None = None


@dataclass
class ChannelOrderResult:
    order_id: uuid.UUID | None
    created: bool
    missing: list[dict[str, Any]] = field(default_factory=list)
    shortages: list[dict[str, Any]] = field(default_factory=list)


def _amount(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= AMOUNT_MAX:
        raise dl.payload_invalid(f"{name}要是 0 以上的整數（元）")
    return value


def _order_no(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not 0 < len(text) <= CHANNEL_ORDER_NO_MAX:
        raise dl.payload_invalid("通路訂單編號不正確")
    return text


def find(ctx: CommandContext, channel_account_id: uuid.UUID, order_no: str) -> SalesOrderRow | None:
    company = ctx.require_workspace()
    return ctx.db.execute(
        select(SalesOrderRow).where(
            SalesOrderRow.workspace_id == company.id,
            SalesOrderRow.channel_account_id == channel_account_id,
            SalesOrderRow.channel_order_no == order_no,
        )
    ).scalar_one_or_none()


def _match(
    ctx: CommandContext, lines: list[ChannelOrderLine]
) -> tuple[list[uuid.UUID | None], list[dict[str, Any]]]:
    codes = {ln.item_code for ln in lines if ln.item_code}
    barcodes = {ln.barcode for ln in lines if ln.barcode}
    found = inventory_api.match_items(ctx, codes, barcodes)
    ids: list[uuid.UUID | None] = []
    missing: list[dict[str, Any]] = []
    for n, ln in enumerate(lines, start=1):
        ref = None
        for key in (ln.item_code, ln.barcode):
            if key and found.get(key) is not None:
                ref = found[key]
                break
        if ref is None:
            missing.append({"line_no": n, "key": ln.item_code or ln.barcode})
        ids.append(ref.item_id if ref is not None else None)
    return ids, missing


def _shipping_item(ctx: CommandContext) -> ItemRow:
    company = ctx.require_workspace()
    row = ctx.db.execute(
        select(ItemRow).where(
            ItemRow.workspace_id == company.id, ItemRow.code_key == normalize_code(SHIPPING_CODE)
        )
    ).scalar_one_or_none()
    if row is None:
        raise Problem(
            409, "item_missing", "找不到內建的「運費」商品（編號 SHIPPING），請聯絡系統管理員"
        )
    return row


def _rows(
    ctx: CommandContext, order: ChannelOrder, item_ids: list[uuid.UUID | None]
) -> list[SalesOrderLineRow]:
    rows: list[SalesOrderLineRow] = []
    for ln, item_id in zip(order.lines, item_ids, strict=True):
        item = dl.any_item(ctx, item_id)
        qty = parse_qty(ln.qty, allow_fraction=item.allow_fraction)
        price = _amount(ln.unit_price_minor, "單價")
        rows.append(
            sl.item_line(
                ctx,
                SalesOrderLineRow,
                item,
                qty,
                unit_price_minor=price,
                discount_minor=ln.line_discount * 100,
            )
        )
    if order.shipping_fee:
        shipping = _shipping_item(ctx)
        rows.append(
            sl.item_line(
                ctx,
                SalesOrderLineRow,
                shipping,
                Decimal(1),
                unit_price_minor=order.shipping_fee * 100,
            )
        )
    if order.platform_discount:
        rows.extend(_platform_lines(ctx, rows, order.platform_discount * 100))
    return rows


def _platform_lines(
    ctx: CommandContext, rows: list[SalesOrderLineRow], cents: int
) -> list[SalesOrderLineRow]:
    """平台負擔的折扣：每個稅別一列負數調整列，依各稅別（扣明細折扣後）的未稅金額比例以
    `allocate` 分攤，任何稅別都不會被扣成負數；只有一種稅別時就是一列。"""
    company = ctx.require_workspace()
    groups: dict[str, int] = {}
    for line in sl.amount_inputs(rows):  # type: ignore[arg-type]
        amount = pricing.line_cents(line) - line.discount_minor
        weight = pricing.net_weight(amount, line.tax_type, True)
        groups[line.tax_type] = groups.get(line.tax_type, 0) + weight
    kinds = sorted(groups)
    shares = pricing.allocate(cents, [groups[k] for k in kinds])
    return [
        SalesOrderLineRow(
            workspace_id=company.id,
            doc_id=uuid.uuid4(),
            line_no=0,
            line_kind="adjustment",
            item_id=None,
            description=PLATFORM_DISCOUNT_LABEL,
            qty=Decimal(1),
            unit_price_minor=-share,
            tax_type=kind,
        )
        for kind, share in zip(kinds, shares, strict=True)
        if share
    ]


def create(ctx: CommandContext, order: ChannelOrder, confirm: bool = True) -> ChannelOrderResult:
    channel = channels.get_channel(ctx, order.channel_account_id)
    order_no = _order_no(order.channel_order_no)
    existing = find(ctx, channel.id, order_no)
    if existing is not None:
        return ChannelOrderResult(existing.id, False, [], list(existing.shortages))
    if not order.lines:
        raise dl.payload_invalid("通路訂單至少要有一列商品")
    if order.invoice_by not in orders.INVOICE_BY:
        raise dl.payload_invalid("發票開立方式不正確")
    for value, name in (
        (order.order_total, "訂單金額"),
        (order.order_discount, "賣家折扣"),
        (order.platform_discount, "平台折扣"),
        (order.shipping_fee, "運費"),
        *((ln.line_discount, "商品折扣") for ln in order.lines),
    ):
        _amount(value, name)
    item_ids, missing = _match(ctx, order.lines)
    if missing:
        return ChannelOrderResult(None, False, missing, [])
    placed = order.placed_at if order.placed_at.tzinfo else order.placed_at.replace(tzinfo=TAIPEI)
    doc_date = dl.doc_date(
        ctx, placed.astimezone(TAIPEI).date().isoformat(), orders.KIND, only=orders.DATE_CHECKS
    )
    house = (
        dl.warehouse(ctx, order.warehouse_id)
        if order.warehouse_id is not None
        else orders.default_warehouse(ctx, None, channel.default_warehouse_id)
    )
    rows = _rows(ctx, order, item_ids)
    seller_discount = order.order_discount
    fields: dict[str, Any] = {
        "notes": None,
        "customer_id": None,
        "warehouse_id": house.id,
        "price_includes_tax": True,
        "payment_terms": "cash",
        "order_discount": seller_discount,
        "channel_account_id": channel.id,
        "channel_order_no": order_no,
        "invoice_by": order.invoice_by,
    }
    probe = SimpleNamespace(price_includes_tax=True, order_discount=seller_discount)
    computed = sl.totals(probe, rows).total  # type: ignore[arg-type]
    if computed != order.order_total:
        raise Problem(
            422,
            "amount_mismatch",
            f"訂單金額對不上：明細合計＋運費−折扣是 {computed} 元，通路訂單的實付金額是 "
            f"{order.order_total} 元",
            detail={"computed": computed, "order_total": order.order_total},
        )
    doc = orders.new_order(ctx, doc_date=doc_date, rows=rows, rules=False, **fields)
    orders.apply_extra(
        ctx,
        doc,
        {
            "buyer": order.buyer,
            "buyer_tax_id": order.buyer_tax_id,
            "invoice_title": order.invoice_title,
            "carrier_type": order.carrier_type,
            "carrier_id": order.carrier_id,
            "npoban": order.npoban,
            "want_paper": order.want_paper,
            "payment_status": order.payment_status,
            "paid_at": order.paid_at,
            "payment_note": order.payment_note,
        },
    )
    ctx.db.flush()
    shortages = orders.confirm_doc(ctx, doc) if confirm else []
    return ChannelOrderResult(doc.id, True, [], list(shortages))


def cancel(
    ctx: CommandContext, channel_account_id: uuid.UUID, channel_order_no: str, reason: str
) -> uuid.UUID:
    channel = channels.get_channel(ctx, channel_account_id)
    doc = find(ctx, channel.id, _order_no(channel_order_no))
    if doc is None:
        raise docs.doc_missing()
    orders.void_doc(ctx, doc, reason, channel=True)
    return doc.id
