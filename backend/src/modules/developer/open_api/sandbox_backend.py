"""沙盒後端（子專案 5 §5.14、計畫裁定 1、2）：模擬模式的開放 API 由 `SandboxBackend` 處理，
與正式的 `ProductionBackend` 實作同一個 `OrderBackend` 介面（路由、驗證、錯誤碼、輸出形狀都相同）。

- 訂單存在 `dev_sandbox_order`（隨工作區串聯刪除），**不進模擬的銷售模組**：不保留、不扣庫存、
  不寫錢包與 history，也不動 `workspace.seq`；模擬工作區的快照完全不變。
- 驗證與正式相同：`validate_amounts`、發票資訊（`validate_invoice_hint`）、統一訂單的檢查
  （`parse_unified`），錯誤碼、訊息與 `detail` 的鍵一致。
- 商品：模擬工作區啟用中的 `product`，以 `normalize_code(sku)` 與品項的 `code` 完全相符比對
  （同一個寫法有多筆時取最早建立的）；找不到 422 `product_unknown`。不做任何對照表。
- 可賣量 `on_hand − reserved`（字串）；不足照收，`backorder: true`、`shortages: [{code,
  shortfall}]`。
- 筆數上限：模擬模式的集合上限（`records.RECORD_LIMIT`，500 筆）；`APP__RECORD_LIMIT` 設得更低
  時以較低者為準。超過 422 `record_limit`。
- 對外狀態與正式相同：沙盒的「已接單」（`accepted`）對外就是正式的 `awaiting_shipment`
  （待出貨）；其餘狀態原樣。`version` 建立時 1，每次對外狀態改變加 1。
- 建立與取消直接以 `outbound.publish` 發 `order.accepted`（dedup `accepted:{id}`）、
  `order.cancelled`（dedup `cancelled:co:{id}`），內容與正式相同（不含收件人與買方）。
- `events`：這個工作區的沙盒訂單的事件（`events_api.page`，與正式同樣的 30 天、提交延遲與分頁）。
  沙盒金鑰不綁定官網：整個工作區就是一個沙盒官網。
- `simulate`：沙盒專用的模擬出貨、送達、退回、開立發票（見 `sandbox_router`）。退回與正式相同：
  訂單狀態維持已出貨，只記 `returned_at`、版本加 1 並發 `order.returned`。
"""

import secrets
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Column, DateTime, Text, cast, func, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel, col, select

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.channels.unified import status_label as order_status_label
from src.modules.channels.views import AWAITING, BACKORDER_LABEL
from src.modules.developer import outbound
from src.modules.developer.open_api import events_api, orders
from src.modules.developer.open_api.models import OpenOrderIn
from src.modules.developer.open_api.query import (
    decode_time_cursor,
    encode_time_cursor,
    parse_limit,
    parse_time,
    query_invalid,
)
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.inventory.entity import ProductRow
from src.platform import records
from src.platform.context import CommandContext

ACCEPTED = "accepted"
CANCELLED = "cancelled"
SHIPPED = "shipped"
DELIVERED = "delivered"
RETURNED = "returned"
SANDBOX_UNIT = "個"
SANDBOX_TAX_TYPE = "taxable"
DEFAULT_CARRIER = "tcat"
TRACKING_PREFIX = "SBX"
INVOICE_PREFIX = "ZZ"
INVOICE_DIGITS = 8
EVENT_LABELS = {
    "shipped": "出貨",
    "delivered": "送達",
    "returned": "退回",
    "invoice_issued": "開立發票",
}
CODE_MAX = 200
_SEQ_DIGITS = 18


def _tz(nullable: bool = True) -> Any:
    return Column(DateTime(timezone=True), nullable=nullable)


class SandboxOrderRow(SQLModel, table=True):
    """沙盒訂單（`dev_sandbox_order`）。`body` 是建立時的請求內容（已通過驗證）。"""

    __tablename__ = "dev_sandbox_order"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    external_order_id: str
    body: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    body_digest: str
    status: str = ACCEPTED
    version: int = 1
    backorder: bool = False
    shortages: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    carrier: str | None = None
    tracking_number: str | None = None
    shipped_at: datetime | None = Field(default=None, sa_column=_tz())
    invoice_no: str | None = None
    invoice_issued_at: datetime | None = Field(default=None, sa_column=_tz())
    # 模擬退回的時間：與正式相同，退回不改訂單狀態（維持已出貨），只記時間並通知
    returned_at: datetime | None = Field(default=None, sa_column=_tz())
    created_at: datetime = Field(sa_column=_tz(nullable=False))
    updated_at: datetime = Field(sa_column=_tz(nullable=False))


# --- 輸出 ---------------------------------------------------------------------------------


def public_status(status: str) -> str:
    """對外的狀態值（與正式的統一訂單狀態相同）：沙盒的已接單就是待出貨。"""
    return AWAITING if status == ACCEPTED else status


def status_label(row: SandboxOrderRow) -> str:
    status = public_status(row.status)
    if status == AWAITING and row.backorder:
        return BACKORDER_LABEL
    return order_status_label(status, row.body)


def _taipei_day(at: datetime | None) -> str | None:
    return at.astimezone(clock.TAIPEI).date().isoformat() if at is not None else None


def _instant(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return clock.iso(datetime.fromisoformat(value))
    except ValueError:
        return None


def order_out(row: SandboxOrderRow) -> dict[str, Any]:
    """與正式相同的 `OrderOut`（不含收件人與買方資料）。"""
    shipments = []
    if row.tracking_number is not None:
        shipments.append(
            {
                "carrier": row.carrier,
                "tracking_number": row.tracking_number,
                "cvs_payment_no": None,
                "status": "shipped",
                "shipped_on": _taipei_day(row.shipped_at),
            }
        )
    invoice = (
        {
            "number": row.invoice_no,
            "issued_on": _taipei_day(row.invoice_issued_at),
            "status": "issued",
        }
        if row.invoice_no is not None
        else None
    )
    return {
        "external_order_id": row.external_order_id,
        "status": public_status(row.status),
        "status_label": status_label(row),
        "version": row.version,
        "backorder": row.backorder,
        "shortages": [
            {"code": s.get("code"), "shortfall": s.get("shortfall")} for s in row.shortages
        ],
        "placed_at": _instant(row.body.get("placed_at")),
        "created_at": clock.iso(row.created_at),
        "updated_at": clock.iso(row.updated_at),
        "shipments": shipments,
        "invoice": invoice,
    }


def public_order(row: SandboxOrderRow, **extra: Any) -> dict[str, Any]:
    """webhook 的 `data.order`（與正式相同）。"""
    return {
        "external_order_id": row.external_order_id,
        "status": public_status(row.status),
        "version": row.version,
        **extra,
    }


# --- 商品 ---------------------------------------------------------------------------------


def _workspace_id(ctx: CommandContext) -> uuid.UUID:
    return ctx.require_workspace().id


def _active_products(ctx: CommandContext) -> list[ProductRow]:
    stmt = select(ProductRow).where(
        ProductRow.workspace_id == _workspace_id(ctx),
        col(ProductRow.active).is_(True),
    )
    return list(ctx.db.exec(stmt.order_by(col(ProductRow.seq))).all())


def _by_code(products: list[ProductRow]) -> dict[str, ProductRow]:
    """`normalize_code(sku)` → 商品（同一個寫法有多筆時取最早建立的）。"""
    out: dict[str, ProductRow] = {}
    for p in products:
        out.setdefault(normalize_code(p.sku), p)
    return out


def _available(product: ProductRow) -> int:
    return product.on_hand - product.reserved


def _page(
    ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
) -> tuple[list[ProductRow], str | None]:
    """啟用中的模擬商品，依 `seq` 分頁（與正式相同的參數與游標）。正規化後編號相同的商品只列
    下單時會比對到的那一筆（`_by_code`：最早建立的），商品、可賣量與下單三者一致。"""
    n = parse_limit(limit)
    after: int | None = None
    if cursor:
        if not cursor.isascii() or not cursor.isdigit() or len(cursor) > _SEQ_DIGITS:
            raise query_invalid()
        after = int(cursor)
    # 去重要看全部的商品（重複編號中最早的那一筆可能在前一頁）
    every = _active_products(ctx)
    chosen = {p.id for p in _by_code(every).values()}
    rows = [
        r
        for r in every
        if r.id in chosen and (after is None or (r.seq is not None and r.seq > after))
    ]
    if code:
        if len(code) > CODE_MAX:
            raise query_invalid()
        key = normalize_code(code)
        rows = [r for r in rows if normalize_code(r.sku) == key]
    page = rows[:n]
    return page, (str(page[-1].seq) if len(rows) > n else None)


# --- 訂單 ---------------------------------------------------------------------------------


def _sandbox_account(workspace_id: uuid.UUID) -> ChannelAccountRow:
    """沙盒沒有通路帳號：以工作區當作唯一的沙盒官網（只供統一訂單的檢查，不寫入資料庫）。"""
    return ChannelAccountRow(company_id=workspace_id, id=workspace_id, kind="website")


def _unified_digest(ctx: CommandContext, order_in: OpenOrderIn) -> str:
    return orders.parse_unified(order_in, _sandbox_account(_workspace_id(ctx)), ctx.now).raw_digest


def _same_content(
    ctx: CommandContext, row: SandboxOrderRow, order_in: OpenOrderIn, digest: str
) -> bool:
    """「內容相同」與正式相同：以統一訂單的內容雜湊判斷（不受鍵的順序與 `2`／`"2"` 寫法影響）。"""
    if row.body_digest == digest:
        return True
    try:
        stored = OpenOrderIn.model_validate(row.body)
    except ValidationError:
        return False
    return _unified_digest(ctx, stored) == _unified_digest(ctx, order_in)


def find_order(
    ctx: CommandContext, external_order_id: str, *, lock: bool = False
) -> SandboxOrderRow:
    stmt = select(SandboxOrderRow).where(
        SandboxOrderRow.workspace_id == _workspace_id(ctx),
        SandboxOrderRow.external_order_id == external_order_id,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = ctx.db.exec(stmt).first()
    if row is None:
        raise orders.order_missing()
    return row


def _shortages(order_in: OpenOrderIn, found: dict[str, ProductRow]) -> list[dict[str, Any]]:
    wanted: dict[uuid.UUID, Decimal] = {}
    first: list[ProductRow] = []
    for line in order_in.lines:
        product = found[normalize_code(line.code)]
        if product.id not in wanted:
            wanted[product.id] = Decimal(0)
            first.append(product)
        wanted[product.id] += parse_qty(line.quantity, allow_fraction=True, field="quantity")
    out: list[dict[str, Any]] = []
    for product in first:
        available = Decimal(max(_available(product), 0))
        if wanted[product.id] > available:
            out.append(
                {"code": product.sku, "shortfall": format_qty(wanted[product.id] - available)}
            )
    return out


def _check_limit(ctx: CommandContext) -> None:
    """沙盒訂單筆數：模擬模式的集合上限；`APP__RECORD_LIMIT` 更低時以它為準。"""
    limit = records.RECORD_LIMIT
    configured = ctx.settings.app.record_limit if ctx.settings is not None else None
    if configured is not None:
        limit = min(limit, configured)
    count = ctx.db.exec(
        select(func.count())
        .select_from(SandboxOrderRow)
        .where(SandboxOrderRow.workspace_id == _workspace_id(ctx))
    ).one()
    ensure(count <= limit, 422, "record_limit", "紀錄超出上限")


def create(
    ctx: CommandContext, order_in: OpenOrderIn, body_digest: str
) -> tuple[int, dict[str, Any]]:
    orders.validate_amounts(order_in)
    orders.validate_invoice_hint(order_in)
    _unified_digest(ctx, order_in)  # 統一訂單的檢查（與正式相同的 422 payload_invalid）
    workspace_id = _workspace_id(ctx)
    existing = ctx.db.exec(
        select(SandboxOrderRow).where(
            SandboxOrderRow.workspace_id == workspace_id,
            SandboxOrderRow.external_order_id == order_in.external_order_id,
        )
    ).first()
    if existing is not None:
        if not _same_content(ctx, existing, order_in, body_digest):
            raise orders.order_conflict(order_in.external_order_id)
        return 200, order_out(existing)
    by_code = _by_code(_active_products(ctx))
    found = {
        normalize_code(line.code): by_code.get(normalize_code(line.code)) for line in order_in.lines
    }
    unknown: list[str] = []
    for line in order_in.lines:
        if found[normalize_code(line.code)] is None and line.code not in unknown:
            unknown.append(line.code)
    if unknown:
        raise orders.product_unknown(unknown)
    shortages = _shortages(order_in, {k: v for k, v in found.items() if v is not None})
    row = SandboxOrderRow(
        workspace_id=workspace_id,
        external_order_id=order_in.external_order_id,
        body=order_in.model_dump(mode="json"),
        body_digest=body_digest,
        status=ACCEPTED,
        version=1,
        backorder=bool(shortages),
        shortages=shortages,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    _check_limit(ctx)
    outbound.publish(
        ctx,
        "order.accepted",
        {"order": public_order(row, backorder=row.backorder, shortages=shortages)},
        dedup_key=f"accepted:{row.id}",
        channel_order_ref=str(row.id),
    )
    return 201, order_out(row)


def get(ctx: CommandContext, external_order_id: str) -> dict[str, Any]:
    return order_out(find_order(ctx, external_order_id))


def list_orders(
    ctx: CommandContext, updated_since: str | None, cursor: str | None, limit: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """依 `(updated_at, id)` 由舊到新（與正式相同的參數與游標）。"""
    n = parse_limit(limit)
    since = parse_time(updated_since)
    stmt = select(SandboxOrderRow).where(SandboxOrderRow.workspace_id == _workspace_id(ctx))
    if since is not None:
        stmt = stmt.where(col(SandboxOrderRow.updated_at) >= since)
    if cursor:
        at, raw_id = decode_time_cursor(cursor)
        try:
            last_id = uuid.UUID(raw_id)
        except ValueError:
            raise query_invalid() from None
        stmt = stmt.where(
            tuple_(col(SandboxOrderRow.updated_at), col(SandboxOrderRow.id)) > tuple_(at, last_id)
        )
    stmt = stmt.order_by(col(SandboxOrderRow.updated_at), col(SandboxOrderRow.id)).limit(n + 1)
    rows = list(ctx.db.exec(stmt).all())
    more = len(rows) > n
    rows = rows[:n]
    next_cursor = encode_time_cursor(rows[-1].updated_at, rows[-1].id) if more else None
    return [order_out(r) for r in rows], next_cursor


def _bump(ctx: CommandContext, row: SandboxOrderRow) -> None:
    row.version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def cancel(ctx: CommandContext, external_order_id: str, reason: str | None) -> dict[str, Any]:
    row = find_order(ctx, external_order_id, lock=True)
    if row.status == CANCELLED:
        return order_out(row)
    if row.status != ACCEPTED:
        raise orders.already_shipped()
    text = (reason or "").strip() or orders.DEFAULT_CANCEL_REASON
    row.status = CANCELLED
    _bump(ctx, row)
    ctx.db.flush()
    outbound.publish(
        ctx,
        "order.cancelled",
        {"order": public_order(row, reason=text)},
        dedup_key=f"cancelled:co:{row.id}",
        channel_order_ref=str(row.id),
    )
    return order_out(row)


# --- 模擬事件（沙盒專用） -------------------------------------------------------------------


def allowed_events(row: SandboxOrderRow) -> list[str]:
    """目前可以模擬的事件：出貨要已接單；送達、退回要已出貨而且還沒退回（兩者互斥、退回只能
    一次）；開立發票要未取消且只能一次。"""
    out: list[str] = []
    if row.status == ACCEPTED:
        out.append("shipped")
    if row.status == SHIPPED and row.returned_at is None:
        out += ["delivered", "returned"]
    if row.status != CANCELLED and row.invoice_no is None:
        out.append("invoice_issued")
    return out


def _transition_error(row: SandboxOrderRow, event: str, allowed: list[str]) -> Problem:
    choices = "、".join(f"{EVENT_LABELS[e]}（{e}）" for e in allowed) if allowed else "沒有"
    return Problem(
        409,
        "sandbox_transition",
        f"這張沙盒訂單目前是「{status_label(row)}」，不能模擬{EVENT_LABELS[event]}；"
        f"現在可以模擬的事件：{choices}",
        detail={"status": public_status(row.status), "allowed": allowed},
    )


def _next_invoice_no(ctx: CommandContext) -> str:
    """這個工作區的下一個模擬發票號碼（ZZ00000000 起依序）。"""
    last = ctx.db.exec(
        select(func.max(SandboxOrderRow.invoice_no)).where(
            SandboxOrderRow.workspace_id == _workspace_id(ctx)
        )
    ).one()
    n = int(last[len(INVOICE_PREFIX) :]) + 1 if last else 0
    return f"{INVOICE_PREFIX}{n:0{INVOICE_DIGITS}d}"


def _tracking_number() -> str:
    return f"{TRACKING_PREFIX}{secrets.randbelow(10**10):010d}"


def simulate(
    ctx: CommandContext,
    external_order_id: str,
    event: str,
    carrier: str | None,
    tracking_number: str | None,
) -> dict[str, Any]:
    row = find_order(ctx, external_order_id, lock=True)
    allowed = allowed_events(row)
    if event not in allowed:
        raise _transition_error(row, event, allowed)
    if event != "shipped" and (carrier is not None or tracking_number is not None):
        raise Problem(
            422,
            "payload_invalid",
            "carrier 與 tracking_number 只能用在 shipped",
            detail={"field": "carrier" if carrier is not None else "tracking_number"},
        )
    data: dict[str, Any]
    if event == "shipped":
        row.status = SHIPPED
        row.carrier = carrier or DEFAULT_CARRIER
        row.tracking_number = tracking_number or _tracking_number()
        row.shipped_at = ctx.now
        _bump(ctx, row)
        webhook = "order.shipped"
        dedup_key = f"shipped:{row.id}:{row.tracking_number}"
        data = {
            "order": public_order(row),
            "shipment": {
                "carrier": row.carrier,
                "tracking_number": row.tracking_number,
                "cvs_payment_no": None,
                "shipped_on": _taipei_day(row.shipped_at),
            },
        }
    elif event in (DELIVERED, RETURNED):
        # 與正式（物流貨態）相同：送達把狀態改成已送達；退回不改狀態，只記時間、加版本並通知
        if event == DELIVERED:
            row.status = DELIVERED
        else:
            row.returned_at = ctx.now
        _bump(ctx, row)
        webhook = f"order.{event}"
        dedup_key = f"{event}:{row.id}"
        data = {
            "order": public_order(row),
            "shipment": {
                "carrier": row.carrier,
                "tracking_number": row.tracking_number,
                "cvs_payment_no": None,
                "occurred_at": clock.iso(ctx.now),
            },
        }
    else:
        row.invoice_no = _next_invoice_no(ctx)
        row.invoice_issued_at = ctx.now
        _bump(ctx, row)
        webhook = "invoice.issued"
        dedup_key = f"invoice.issued:{row.id}"
        data = {
            "order": public_order(row),
            "invoice": {
                "number": row.invoice_no,
                "issued_on": _taipei_day(row.invoice_issued_at),
                "total_amount": row.body.get("amounts", {}).get("order_total"),
                "simulated": True,
            },
        }
    ctx.db.flush()
    outbound.publish(ctx, webhook, data, dedup_key=dedup_key, channel_order_ref=str(row.id))
    return order_out(row)


# --- 後端 ---------------------------------------------------------------------------------


def _inventory(
    ctx: CommandContext,
    code: str | None,
    warehouse_code: str | None,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    if warehouse_code:
        raise Problem(
            422,
            "warehouse_unknown",
            "找不到這個倉庫代號（沙盒沒有倉庫，不帶 warehouse_code 就是全部的可賣量）",
        )
    rows, next_cursor = _page(ctx, code, cursor, limit)
    return {
        "items": [
            {"code": r.sku, "available": str(_available(r)), "warehouse_code": None} for r in rows
        ],
        "next_cursor": next_cursor,
    }


class SandboxBackend:
    """模擬模式：訂單在 `dev_sandbox_order`，商品與可賣量讀模擬工作區的 `product`（只讀）。"""

    def create(
        self, ctx: CommandContext, order_in: OpenOrderIn, body_digest: str
    ) -> tuple[int, dict[str, Any]]:
        return create(ctx, order_in, body_digest)

    def get(self, ctx: CommandContext, external_order_id: str) -> dict[str, Any]:
        return get(ctx, external_order_id)

    def list(
        self,
        ctx: CommandContext,
        updated_since: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return list_orders(ctx, updated_since, cursor, limit)

    def cancel(
        self, ctx: CommandContext, external_order_id: str, reason: str | None
    ) -> dict[str, Any]:
        return cancel(ctx, external_order_id, reason)

    def products(
        self, ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]:
        rows, next_cursor = _page(ctx, code, cursor, limit)
        return {
            "items": [
                {
                    "code": r.sku,
                    "name": r.name,
                    "unit": SANDBOX_UNIT,
                    "unit_price_cents": r.price_minor,
                    "tax_type": SANDBOX_TAX_TYPE,
                }
                for r in rows
            ],
            "next_cursor": next_cursor,
        }

    def inventory(
        self,
        ctx: CommandContext,
        code: str | None,
        warehouse_code: str | None,
        cursor: str | None,
        limit: str | None,
    ) -> dict[str, Any]:
        return _inventory(ctx, code, warehouse_code, cursor, limit)

    def events(
        self, ctx: CommandContext, since: str | None, cursor: str | None, limit: str | None
    ) -> dict[str, Any]:
        refs = select(cast(SandboxOrderRow.id, Text)).where(
            SandboxOrderRow.workspace_id == _workspace_id(ctx)
        )
        return events_api.page(ctx, since, cursor, limit, refs)
