"""開放 API 的訂單（子專案 5 §5.11）：正式模式的建立、查詢、清單與取消，以及金額驗證。

命令（模組 `channels`，權限 `channels:write`）：
- `open_order.create`「官網建立訂單」：`ProductionBackend.create` 經 `run_api_key` 執行；
- `open_order.cancel`「官網取消訂單」。

建立（`create(ctx, order_in, body_digest)`）：
1. 通路帳號是金鑰綁定的官網（`ctx.api_key.channel_account_id`；沒有 409
   `channel_account_required`）。
2. 同一個編號已經有訂單：內容相同 → `(200, 既有)`；不同 → 409 `order_conflict`。「內容相同」以
   統一訂單的內容雜湊（`raw_digest`，由請求本文決定，不受鍵的順序與 `2`／`"2"` 這類寫法影響；
   `observed_at`、`origin` 不算）判斷，`body_digest` 只供沙盒後端保存。
3. 商品以 `match_items`（經 `channels.matching.find_items`）比對；對不上 422 `product_unknown`、
   `detail = {"codes": [...]}`，不建立任何資料（官網訂單不進待處理）。
4. `website.to_unified(order_in, account, now)` → `channels.ingest`（`origin = "open_api"`）→
   `(201, OrderOut)`。這次建立了銷售訂單時，對外版本從 1 開始（接單的 webhook 帶同一個版本）。

`OrderOut` 不含收件人與買方資料（會存進收據供回放）。出貨與發票經子專案 2 的 `order_view` 與
子專案 4 的 `by_source` 查詢（裁定 R-7）；缺貨明細取自 `channel_order.accepted` 事件。

取消（`cancel`）：已取消 → 原樣回傳；子專案 2 有未作廢的出貨單（沒有銷售訂單時看平台狀態）→
409 `already_shipped`；否則作廢銷售訂單（子專案 2 `cancel_channel_order`），訂單狀態改成
`cancelled`、對外版本加 1，寫修訂紀錄與 `channel_order.status_changed`。`order.cancelled`
webhook 由事件分派（`dispatch`）在 `sales.order_voided` 時發出，帶同一個版本；沒有銷售訂單的
訂單沒有這個事件，在這裡直接發布（dedup `cancelled:co:{channel_order_id}`）。

選店（`open_cvs_map_session`）：正式模式的 `POST /cvs-map-sessions`（與沙盒同一個路徑）交給
物流的 `map_sessions.open`（綠界電子地圖的一次性工作階段；命令 `cvs_map_session.create`，
scope `logistics:cvs_map`）。

對外版本（`channel_order.public_version`）：官網看得到的狀態每改變一次加 1（接單、取消、出貨、
發票）；改變狀態的那一方（這裡或 `dispatch`）負責加，webhook 帶加完的值。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, tuple_

from src.core import clock
from src.core.canonical import digest
from src.core.problem import Problem
from src.modules.channels import api as channels_api
from src.modules.channels import matching
from src.modules.channels.adapters import website
from src.modules.channels.entity import ChannelOrderRevisionRow, ChannelOrderRow
from src.modules.channels.ingest import AUDIT_TARGET, STATUS_EVENT
from src.modules.channels.unified import RowError, UnifiedOrder
from src.modules.channels.views import accepted_shortages, status_label
from src.modules.developer import outbound
from src.modules.developer.open_api.models import OpenOrderIn
from src.modules.developer.open_api.query import (
    decode_time_cursor,
    encode_time_cursor,
    parse_limit,
    parse_time,
    query_invalid,
)
from src.modules.einvoice import api as einvoice_api
from src.modules.erp.common.qty import parse_qty
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.logistics import map_sessions
from src.platform import audit, commands, events
from src.platform.commands import Command
from src.platform.context import CommandContext

MODULE = "channels"
WRITE = "channels:write"
CREATE = "open_order.create"
CANCEL = "open_order.cancel"
CANCELLED = "cancelled"
DEFAULT_CANCEL_REASON = "官網取消訂單"
# 平台狀態：貨已經離開倉庫，不能再取消
SHIPPED_LIKE = frozenset({"shipped", "delivered", "completed"})

commands.register_production(
    MODULE,
    Command(CREATE, WRITE, "create", label="官網建立訂單"),
    Command(CANCEL, WRITE, "transition", label="官網取消訂單"),
)


# --- 驗證 ---------------------------------------------------------------------------------


def body_digest(body: dict[str, Any]) -> str:
    """請求本文正規化 JSON（鍵排序）的 sha256。"""
    return digest(body)


def validate_amounts(order_in: OpenOrderIn) -> None:
    """每行 `unit_price_cents × quantity` 必須是整數元（否則 422 `amount_not_integer`）；
    `Σ(行金額 − line_discount) == items_total`、`items_total + shipping_fee_buyer −
    seller_discount == order_total`（否則 422 `amount_mismatch`，附本系統算出的數字）。"""
    items_total = 0
    for n, line in enumerate(order_in.lines, start=1):
        qty = parse_qty(line.quantity, allow_fraction=True, field="quantity")
        cents = Decimal(line.unit_price_cents) * qty
        if cents % 100 != 0:
            raise Problem(
                422,
                "amount_not_integer",
                f"第 {n} 個品項的金額（單價 × 數量）不是整數元",
                detail={"line_no": n},
            )
        items_total += int(cents // 100) - line.line_discount
    amounts = order_in.amounts
    order_total = items_total + amounts.shipping_fee_buyer - amounts.seller_discount
    if items_total != amounts.items_total or order_total != amounts.order_total:
        raise Problem(
            422,
            "amount_mismatch",
            "訂單金額對不起來：品項金額合計要等於 items_total，"
            "items_total + shipping_fee_buyer − seller_discount 要等於 order_total",
            detail={"computed": {"items_total": items_total, "order_total": order_total}},
        )


def validate_invoice_hint(order_in: OpenOrderIn) -> None:
    """買方發票資訊：與子專案 2 訂單同一套規則與錯誤（統編、載具配對、長度）。"""
    hint = order_in.invoice_hint
    if hint is None:
        return
    sales_api.validate_invoice_fields(
        buyer_tax_id=hint.buyer_tax_id,
        carrier_type=hint.carrier_type,
        carrier_id=hint.carrier_id,
        npoban=hint.npoban,
    )


# --- 讀取共用 -----------------------------------------------------------------------------


def _channel_required() -> Problem:
    return Problem(
        409, "channel_account_required", "這把金鑰沒有綁定官網，請建立綁定自家官網的金鑰"
    )


def order_conflict(external_order_id: str) -> Problem:
    return Problem(
        409,
        "order_conflict",
        f"訂單 {external_order_id} 已經建立，內容不能用重送修改；"
        "要修改請先取消再用新的訂單編號送出",
    )


def product_unknown(codes: list[str]) -> Problem:
    return Problem(
        422, "product_unknown", "找不到這些商品編號：" + "、".join(codes), detail={"codes": codes}
    )


def parse_unified(order_in: OpenOrderIn, account: ChannelAccountRow, now: datetime) -> UnifiedOrder:
    """官網訂單 → 統一訂單（`website.to_unified`）；統一訂單的檢查不過時 422 `payload_invalid`
    （`detail.field` 是欄位）。沙盒後端也經這裡，兩邊的驗證與錯誤相同。"""
    try:
        return website.to_unified(order_in, account, now)
    except RowError as exc:
        raise Problem(
            422, "payload_invalid", "請求內容格式不正確", detail={"field": exc.field}
        ) from None


def order_missing() -> Problem:
    return Problem(404, "order_missing", "找不到這張訂單")


def key_account_id(ctx: CommandContext) -> uuid.UUID | None:
    key = ctx.api_key
    return key.channel_account_id if key is not None else None


def _account(ctx: CommandContext) -> ChannelAccountRow:
    account_id = key_account_id(ctx)
    if account_id is None:
        raise _channel_required()
    account = ctx.db.get(
        ChannelAccountRow, {"company_id": ctx.require_workspace().id, "id": account_id}
    )
    if account is None or account.kind != "website":
        raise _channel_required()
    return account


def find_order(
    ctx: CommandContext, external_order_id: str, *, lock: bool = False
) -> ChannelOrderRow:
    """金鑰綁定的官網的訂單（原樣比對編號）；不存在、屬於別的官網或別家公司 404
    `order_missing`（回應相同，不透露是否存在）。"""
    account_id = key_account_id(ctx)
    if account_id is None:
        raise order_missing()
    stmt = select(ChannelOrderRow).where(
        ChannelOrderRow.workspace_id == ctx.require_workspace().id,
        ChannelOrderRow.channel_account_id == account_id,
        ChannelOrderRow.external_order_id == external_order_id,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = ctx.db.execute(stmt).scalar_one_or_none()
    if row is None:
        raise order_missing()
    return row


def _instant(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return clock.iso(datetime.fromisoformat(value))
    except ValueError:
        return None


def _day(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def sales_info(
    ctx: CommandContext, row: ChannelOrderRow
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """出貨（不含草稿；作廢的標 `voided`）與最近一張發票。"""
    if row.sales_order_id is None:
        return [], None
    company_id = row.workspace_id
    view = sales_api.order_view(ctx.db, company_id, row.sales_order_id)
    if view is None:
        return [], None
    shipments: list[dict[str, Any]] = []
    invoices: list[einvoice_api.InvoiceStatusView] = []
    for s in view.shipments:
        if s.status == "draft":
            continue
        shipments.append(
            {
                "carrier": s.carrier,
                "tracking_number": s.tracking_no,
                "cvs_payment_no": None,
                "status": "voided" if s.status == "voided" else "shipped",
                "shipped_on": s.doc_date.isoformat(),
            }
        )
        invoices.extend(einvoice_api.by_source(ctx.db, company_id, "shipment", s.id))
    numbered = [v for v in invoices if v.number is not None]
    latest = numbered[-1] if numbered else (invoices[-1] if invoices else None)
    invoice = (
        {"number": latest.number, "issued_on": _day(latest.issued_on), "status": latest.status}
        if latest is not None
        else None
    )
    return shipments, invoice


def order_out(
    ctx: CommandContext, row: ChannelOrderRow, shortages: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """`OrderOut`（JSON 值；不含收件人與買方資料）。"""
    if shortages is None:
        shortages = accepted_shortages(ctx.db, row.workspace_id, {row.id}).get(row.id) or []
    shipments, invoice = sales_info(ctx, row)
    return {
        "external_order_id": row.external_order_id,
        "status": row.status,
        "status_label": status_label(row, shortages),
        "version": row.public_version,
        "backorder": bool(shortages),
        "shortages": [{"code": s.get("code"), "shortfall": s.get("shortfall")} for s in shortages],
        "placed_at": _instant((row.unified or {}).get("placed_at")),
        "created_at": clock.iso(row.created_at),
        "updated_at": clock.iso(row.updated_at),
        "shipments": shipments,
        "invoice": invoice,
    }


def bump_public(ctx: CommandContext, row: ChannelOrderRow) -> None:
    """對外版本加 1（同時加 `row_version`：通路頁看到的狀態也變了）。"""
    row.public_version += 1
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


# --- 建立 ---------------------------------------------------------------------------------


def _unknown_codes(ctx: CommandContext, order_in: OpenOrderIn) -> list[str]:
    found = matching.find_items(ctx, {line.code for line in order_in.lines})
    out: list[str] = []
    for line in order_in.lines:
        if found.get(line.code) is None and line.code not in out:
            out.append(line.code)
    return out


def create(
    ctx: CommandContext, order_in: OpenOrderIn, _body_digest: str
) -> tuple[int, dict[str, Any]]:
    validate_amounts(order_in)
    validate_invoice_hint(order_in)
    account = _account(ctx)
    unified = parse_unified(order_in, account, ctx.now)
    company_id = ctx.require_workspace().id
    existing = channels_api.find_by_external(
        ctx.db, company_id, account.id, order_in.external_order_id
    )
    if existing is not None:
        if existing.raw_digest != unified.raw_digest:
            raise order_conflict(order_in.external_order_id)
        return 200, order_out(ctx, existing)
    unknown = _unknown_codes(ctx, order_in)
    if unknown:
        raise product_unknown(unknown)
    outcome = channels_api.ingest(ctx, unified)
    row = channels_api.get_order(ctx.db, company_id, outcome.channel_order_id)
    if outcome.result == "created" and row.sales_order_id is not None:
        # 已接單：對外版本從 1 開始（`order.accepted` 帶同一個版本，見 dispatch）
        row.public_version = 1
        ctx.db.add(row)
        ctx.db.flush()
    return 201, order_out(ctx, row)


# --- 查詢 ---------------------------------------------------------------------------------


def get(ctx: CommandContext, external_order_id: str) -> dict[str, Any]:
    return order_out(ctx, find_order(ctx, external_order_id))


def list_orders(
    ctx: CommandContext, updated_since: str | None, cursor: str | None, limit: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """金鑰綁定的官網的訂單，依 `(updated_at, id)` 由舊到新。"""
    n = parse_limit(limit)
    since = parse_time(updated_since)
    account_id = key_account_id(ctx)
    if account_id is None:
        if cursor:
            decode_time_cursor(cursor)
        return [], None
    stmt = select(ChannelOrderRow).where(
        ChannelOrderRow.workspace_id == ctx.require_workspace().id,
        ChannelOrderRow.channel_account_id == account_id,
    )
    if since is not None:
        stmt = stmt.where(ChannelOrderRow.updated_at >= since)  # type: ignore[operator]
    if cursor:
        at, raw_id = decode_time_cursor(cursor)
        try:
            last_id = uuid.UUID(raw_id)
        except ValueError:
            raise query_invalid() from None
        stmt = stmt.where(
            tuple_(ChannelOrderRow.updated_at, ChannelOrderRow.id) > tuple_(at, last_id)
        )
    stmt = stmt.order_by(
        ChannelOrderRow.updated_at,  # type: ignore[arg-type]
        ChannelOrderRow.id,  # type: ignore[arg-type]
    ).limit(n + 1)
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > n
    rows = rows[:n]
    shortages = accepted_shortages(ctx.db, ctx.require_workspace().id, {r.id for r in rows})
    items = [order_out(ctx, r, shortages.get(r.id) or []) for r in rows]
    next_cursor = encode_time_cursor(rows[-1].updated_at, rows[-1].id) if more else None
    return items, next_cursor


# --- 取消 ---------------------------------------------------------------------------------


def already_shipped() -> Problem:
    return Problem(409, "already_shipped", "這張訂單已經出貨，不能取消；請讓買家走退貨流程")


def cancel(ctx: CommandContext, external_order_id: str, reason: str | None) -> dict[str, Any]:
    row = find_order(ctx, external_order_id, lock=True)
    if row.status == CANCELLED:
        return order_out(ctx, row)
    text = (reason or "").strip() or DEFAULT_CANCEL_REASON
    if row.sales_order_id is None:
        # 沒有銷售訂單（進件時有待處理）：只看平台狀態
        if row.status in SHIPPED_LIKE:
            raise already_shipped()
    else:
        # 以子專案 2 的出貨為準（出貨單作廢後就可以取消）；子專案 2 也會在有出貨時回
        # 409 already_shipped（照原樣回給官網）
        view = sales_api.order_view(ctx.db, row.workspace_id, row.sales_order_id)
        if view is not None and any(s.status == "posted" for s in view.shipments):
            raise already_shipped()
        if view is not None and view.status != "voided":
            sales_api.cancel_channel_order(
                ctx, row.channel_account_id, row.external_order_id, reason=text
            )
    before = row.status
    row.status = CANCELLED
    bump_public(ctx, row)
    ctx.db.add(
        ChannelOrderRevisionRow(
            workspace_id=row.workspace_id,
            channel_order_id=row.id,
            at=ctx.now,
            origin="open_api",
            raw_digest=row.raw_digest,
            status_before=before,
            status_after=row.status,
            unified=row.unified,
        )
    )
    ctx.db.flush()
    events.emit(
        ctx,
        STATUS_EVENT,
        events.DocRef("channel_order", row.id, row.external_order_id),
        {
            "schema": 1,
            "channel_order_id": str(row.id),
            "channel_account_id": str(row.channel_account_id),
            "external_order_id": row.external_order_id,
            "status_before": before,
            "status_after": row.status,
        },
    )
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes=audit.diff({"status": before}, {"status": row.status}, frozenset()),
    )
    if row.sales_order_id is None:
        # 沒有銷售訂單就沒有 `sales.order_voided`，事件分派不會通知：在這裡直接發布
        # （官網自己取消時也通知，細部設計 §5.13）
        outbound.publish(
            ctx,
            "order.cancelled",
            {"order": public_order(row, reason=text)},
            dedup_key=f"cancelled:co:{row.id}",
            channel_order_ref=str(row.id),
        )
    return order_out(ctx, row)


def public_order(row: ChannelOrderRow, **extra: Any) -> dict[str, Any]:
    """webhook 的 `data.order`：`{external_order_id, status, version}` 加上 `extra`。"""
    return {
        "external_order_id": row.external_order_id,
        "status": row.status,
        "version": row.public_version,
        **extra,
    }


# --- 選店 ---------------------------------------------------------------------------------


def open_cvs_map_session(ctx: CommandContext, sub_type: str, return_url: str) -> dict[str, Any]:
    """正式模式的選店連結（綠界電子地圖）：`{url, expires_at}`。"""
    return map_sessions.open(ctx, sub_type=sub_type, return_url=return_url, api_key=ctx.api_key)
