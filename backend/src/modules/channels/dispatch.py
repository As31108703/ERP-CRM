"""官網 webhook 分派（子專案 5 §5.13、裁定 R-18）：事件讀取方 `channels.dispatch`。

讀取的事件（`EVENT_TYPES`）屬於官網（通路帳號 `kind == "website"`）的訂單時，以系統身分執行命令
`channel_order.publish`（`channels:write`，「通知官網」）：更新官網訂單的狀態與對外版本
（`public_version`），再以 `developer.outbound.publish` 發出 webhook。其他事件（平台訂單、
沒有通路的訂單、沒有啟用 `channels` 的公司）直接略過，不寫入任何東西。

對照（`data.order` 一律是 `{external_order_id, status, version}` 加列出的欄位）：
- `channel_order.accepted` → `order.accepted`，dedup `accepted:{channel_order_id}`；
  `order.backorder`、`order.shortages: [{code, shortfall}]`。
- `sales.order_voided` → `order.cancelled`，dedup `cancelled:{order_id}`；`order.reason`。
- `sales.shipment_posted`（出貨單有單號）、`sales.tracking_set` → `order.shipped`，dedup
  `shipped:{shipment_id}:{tracking_number}`；`shipment: {carrier, tracking_number,
  cvs_payment_no, shipped_on}`（`cvs_payment_no` 取自同一張出貨單、同一個寄貨編號的託運單）。
- `invoice.issued`／`invoice.voided` → 同名，dedup `{type}:{invoice_id}`；`invoice: {number,
  issued_on｜voided_on, total_amount}`（作廢經 `einvoice.api.invoice_ref` 找到訂單）。
- `invoice.cancelled`（註銷重開）→ `invoice.voided`，dedup `invoice.voided:{invoice_id}`；
  `invoice: {number, voided_on, total_amount, reason: "註銷重開"}`（重開的發票另以
  `invoice.issued` 通知）。
- `allowance.issued` → 同名，dedup `allowance:{allowance_id}`；`allowance: {number,
  invoice_number, issued_on, amount, tax_amount}`。

- `consignment.tracking_attached`（Task 11，裁定 R-18）→ `order.shipped`，dedup 與出貨單相同
  `shipped:{shipment_id}:{tracking_number}`（帶回單號時子專案 2 的出貨單過帳或補填單號也會發出
  同一件事，只通知一次）；`shipment` 同上，`cvs_payment_no` 取自託運單。
- `consignment.status_changed`：`delivered` → `order.delivered`
  （dedup `delivered:{consignment_id}`，
  官網訂單狀態從待出貨或已出貨改為已送達）、`returned` → `order.returned`（dedup
  `returned:{consignment_id}`）；`shipment: {carrier, tracking_number, cvs_payment_no,
  occurred_at}`。其他貨態不通知。託運單事件以 `channel_order_id`（沒有時以銷售訂單）找到官網訂單。

出貨單作廢（`sales.shipment_posted` 的反向事件）而銷售訂單已經沒有出貨時，已出貨的官網訂單
退回待出貨、對外版本加 1，不發 webhook（沒有對應的事件型別）。

對外版本：接單時已由建立訂單的那一方設為 1（版本為 0 時這裡補成 1）；取消在訂單還沒取消時
加 1（官網自己取消時已經加過）；出貨、發票、折讓每次加 1。webhook 帶加完的值，與
`GET /orders/{id}` 的 `version` 相同。`data` 不含任何收件人與買方資料。

冪等：命令的收據 key 是 `channels.dispatch:{event.id}`（同一個事件重讀時回放，不再發布）；
同一件事來自不同事件（例如出貨單過帳與之後補填相同的單號）以 `dedup_key` 擋下，已發布過的
不加版本也不再發布。
"""

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.channels import api as channels_api
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.ingest import ACCEPTED_EVENT, load_order
from src.modules.developer import outbound
from src.modules.developer.entity import OutboundEventRow
from src.modules.einvoice import api as einvoice_api
from src.modules.einvoice import events as einvoice_events
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales import orders as sales_orders
from src.modules.erp.sales import shipments as sales_shipments
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.erp.sales.shipment_entity import ShipmentRow
from src.modules.logistics import entity as logistics_entity
from src.modules.logistics.entity import ConsignmentRow
from src.platform import commands, events
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

NAME = "channels.dispatch"
MODULE = "channels"
PUBLISH = "channel_order.publish"
WEBSITE = "website"
CANCELLED = "cancelled"
SHIPPED = "shipped"
AWAITING = "awaiting_shipment"
POSTED = "posted"
REISSUE_REASON = "註銷重開"

ORDER_VOIDED = sales_orders.VOIDED_EVENT
SHIPMENT_POSTED = sales_shipments.EVENT_TYPE
TRACKING_SET = sales_shipments.TRACKING_EVENT
INVOICE_ISSUED = einvoice_events.INVOICE_ISSUED
INVOICE_VOIDED = einvoice_events.INVOICE_VOIDED
INVOICE_CANCELLED = einvoice_events.INVOICE_CANCELLED
ALLOWANCE_ISSUED = einvoice_events.ALLOWANCE_ISSUED
TRACKING_ATTACHED = logistics_entity.TRACKING_ATTACHED
CONSIGNMENT_STATUS = logistics_entity.STATUS_CHANGED
DELIVERED = "delivered"
# 託運單狀態 → 對外的 webhook 型別（其他狀態不通知）
CONSIGNMENT_WEBHOOKS = {"delivered": "order.delivered", "returned": "order.returned"}

EVENT_TYPES = frozenset(
    {
        ACCEPTED_EVENT,
        ORDER_VOIDED,
        SHIPMENT_POSTED,
        TRACKING_SET,
        INVOICE_ISSUED,
        INVOICE_VOIDED,
        INVOICE_CANCELLED,
        ALLOWANCE_ISSUED,
        TRACKING_ATTACHED,
        CONSIGNMENT_STATUS,
    }
)

commands.register_production(
    MODULE,
    Command(PUBLISH, "channels:write", "system", allow_system=True, label="通知官網"),
)


# --- 找出事件所屬的官網訂單（唯讀） -------------------------------------------------------


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except ValueError:
        return None


def _website_order(
    db: Session, company_id: uuid.UUID, channel_account_id: object, order_no: object
) -> ChannelOrderRow | None:
    account_id = _uuid(channel_account_id)
    if account_id is None or not isinstance(order_no, str):
        return None
    account = db.get(ChannelAccountRow, {"company_id": company_id, "id": account_id})
    if account is None or account.kind != WEBSITE:
        return None
    return channels_api.find_by_external(db, company_id, account_id, order_no)


def _shipment(db: Session, company_id: uuid.UUID, shipment_id: object) -> ShipmentRow | None:
    sid = _uuid(shipment_id)
    if sid is None:
        return None
    return db.get(ShipmentRow, {"workspace_id": company_id, "id": sid})


def _shipment_id(event: BusinessEventRow) -> object:
    if event.event_type == TRACKING_SET:
        return event.payload.get("shipment_id")
    return event.doc_id


def _consignment_order(
    db: Session, company_id: uuid.UUID, payload: dict[str, Any]
) -> ChannelOrderRow | None:
    """託運單事件所屬的官網訂單：先看 `channel_order_id`，沒有時由銷售訂單的通路帳號與編號找。"""
    row_id = _uuid(payload.get("channel_order_id"))
    if row_id is not None:
        row = db.get(ChannelOrderRow, {"workspace_id": company_id, "id": row_id})
        if row is None:
            return None
        return _website_order(db, company_id, row.channel_account_id, row.external_order_id)
    order_id = _uuid(payload.get("sales_order_id"))
    order = (
        db.get(SalesOrderRow, {"workspace_id": company_id, "id": order_id})
        if order_id is not None
        else None
    )
    if order is None:
        return None
    return _website_order(db, company_id, order.channel_account_id, order.channel_order_no)


def resolve(db: Session, event: BusinessEventRow) -> ChannelOrderRow | None:
    """事件所屬的官網訂單；不是官網的訂單（或找不到）時 None。"""
    company_id, payload, kind = event.company_id, event.payload, event.event_type
    if kind == ACCEPTED_EVENT:
        row_id = _uuid(payload.get("channel_order_id"))
        row = (
            db.get(ChannelOrderRow, {"workspace_id": company_id, "id": row_id})
            if row_id is not None
            else None
        )
        if row is None:
            return None
        return _website_order(db, company_id, row.channel_account_id, row.external_order_id)
    if kind in (ORDER_VOIDED, TRACKING_SET, INVOICE_ISSUED):
        return _website_order(
            db, company_id, payload.get("channel_account_id"), payload.get("channel_order_no")
        )
    if kind == SHIPMENT_POSTED:
        shipment = _shipment(db, company_id, event.doc_id)
        if shipment is None or shipment.order_id is None:
            return None
        order = db.get(SalesOrderRow, {"workspace_id": company_id, "id": shipment.order_id})
        if order is None:
            return None
        return _website_order(db, company_id, order.channel_account_id, order.channel_order_no)
    if kind in (TRACKING_ATTACHED, CONSIGNMENT_STATUS):
        return _consignment_order(db, company_id, payload)
    if kind in (INVOICE_VOIDED, INVOICE_CANCELLED, ALLOWANCE_ISSUED):
        invoice_id = _uuid(payload.get("invoice_id"))
        ref = einvoice_api.invoice_ref(db, company_id, invoice_id) if invoice_id else None
        if ref is None:
            return None
        return _website_order(db, company_id, ref.channel_account_id, ref.channel_order_no)
    return None


# --- 命令 channel_order.publish -----------------------------------------------------------


def _published(ctx: CommandContext, dedup_key: str) -> bool:
    found = ctx.db.execute(
        select(OutboundEventRow.id).where(
            OutboundEventRow.workspace_id == ctx.require_workspace().id,
            OutboundEventRow.dedup_key == dedup_key,
        )
    ).first()
    return found is not None


def _bump(ctx: CommandContext, row: ChannelOrderRow) -> None:
    row.public_version += 1
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def _set_status(ctx: CommandContext, row: ChannelOrderRow, status: str) -> bool:
    if row.status == status:
        return False
    row.status = status
    _bump(ctx, row)
    return True


def _order(row: ChannelOrderRow, **extra: Any) -> dict[str, Any]:
    return {
        "external_order_id": row.external_order_id,
        "status": row.status,
        "version": row.public_version,
        **extra,
    }


def _day(value: object) -> str | None:
    if isinstance(value, date):
        return value.isoformat()
    return value if isinstance(value, str) else None


Planned = tuple[str, str, Callable[[], dict[str, Any]]]


def _accepted(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned:
    shortages = [
        {"code": s.get("code"), "shortfall": s.get("shortfall")}
        for s in event.payload.get("shortages") or []
        if isinstance(s, dict)
    ]

    def apply() -> dict[str, Any]:
        if row.public_version == 0:
            _bump(ctx, row)
        return {"order": _order(row, backorder=bool(shortages), shortages=shortages)}

    return "order.accepted", f"accepted:{row.id}", apply


def _cancelled(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned:
    def apply() -> dict[str, Any]:
        _set_status(ctx, row, CANCELLED)
        return {"order": _order(row, reason=event.payload.get("reason"))}

    return "order.cancelled", f"cancelled:{event.payload.get('order_id')}", apply


def _cvs_payment_no(ctx: CommandContext, shipment_id: uuid.UUID, tracking: str) -> str | None:
    """出貨單的超商寄貨編號：同一張出貨單、同一個單號的託運單（綠界超商寄件單建立後出貨時，
    出貨單過帳的事件先到，`cvs_payment_no` 取自那張託運單）；沒有時 None。"""
    return ctx.db.execute(
        select(ConsignmentRow.cvs_payment_no)
        .where(
            ConsignmentRow.workspace_id == ctx.require_workspace().id,
            ConsignmentRow.shipment_id == shipment_id,
            ConsignmentRow.cvs_payment_no == tracking,
            ConsignmentRow.status != "void",
        )
        .limit(1)
    ).scalar_one_or_none()


def _shipped(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned | None:
    company_id = ctx.require_workspace().id
    shipment = _shipment(ctx.db, company_id, _shipment_id(event))
    if shipment is None:
        return None
    if event.event_type == TRACKING_SET:
        carrier, tracking = event.payload.get("carrier"), event.payload.get("tracking_no")
    else:
        carrier, tracking = shipment.carrier, shipment.tracking_no
    if not tracking:
        # 還沒有物流單號：補填單號時（`sales.tracking_set`）才通知
        return None

    def apply() -> dict[str, Any]:
        # 每張出貨單（或換了單號）都是一次對外的改變；狀態只從待出貨往前走
        if row.status == AWAITING:
            row.status = SHIPPED
        _bump(ctx, row)
        return {
            "order": _order(row),
            "shipment": {
                "carrier": carrier,
                "tracking_number": tracking,
                "cvs_payment_no": _cvs_payment_no(ctx, shipment.id, tracking),
                "shipped_on": shipment.doc_date.isoformat(),
            },
        }

    return "order.shipped", f"shipped:{shipment.id}:{tracking}", apply


def _invoice(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned | None:
    payload = event.payload
    invoice_id = _uuid(payload.get("invoice_id"))
    if invoice_id is None:
        return None
    ref = einvoice_api.invoice_ref(ctx.db, ctx.require_workspace().id, invoice_id)
    if ref is None:
        return None
    if event.event_type == INVOICE_ISSUED:
        kind, invoice = "invoice.issued", {"issued_on": ref.issued_on.isoformat()}
    elif event.event_type == INVOICE_VOIDED:
        kind, invoice = "invoice.voided", {"voided_on": _day(payload.get("voided_on"))}
    else:  # 註銷重開：舊發票對官網而言就是作廢，重開的發票另有 invoice.issued
        kind = "invoice.voided"
        invoice = {"voided_on": event.occurred_on.isoformat(), "reason": REISSUE_REASON}

    def apply() -> dict[str, Any]:
        _bump(ctx, row)
        body = {"number": ref.number, **invoice, "total_amount": ref.total_amount}
        return {"order": _order(row), "invoice": body}

    return kind, f"{kind}:{invoice_id}", apply


def _allowance(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned:
    payload = event.payload

    def apply() -> dict[str, Any]:
        _bump(ctx, row)
        return {
            "order": _order(row),
            "allowance": {
                "number": payload.get("allowance_number"),
                "invoice_number": payload.get("invoice_number"),
                "issued_on": _day(payload.get("issued_on")),
                "amount": payload.get("amount"),
                "tax_amount": payload.get("tax_amount"),
            },
        }

    return "allowance.issued", f"allowance:{payload.get('allowance_id')}", apply


def _consignment(ctx: CommandContext, event: BusinessEventRow) -> ConsignmentRow | None:
    cid = _uuid(event.payload.get("consignment_id"))
    if cid is None:
        return None
    return ctx.db.get(ConsignmentRow, {"workspace_id": ctx.require_workspace().id, "id": cid})


def _attached(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned | None:
    payload = event.payload
    consignment = _consignment(ctx, event)
    tracking = payload.get("tracking_number")
    shipment_id = _uuid(payload.get("shipment_id"))
    if consignment is None or not tracking or shipment_id is None:
        return None
    shipment = _shipment(ctx.db, ctx.require_workspace().id, shipment_id)
    if shipment is None or shipment.status != POSTED:
        # 只有真的過帳的出貨單才通知已出貨
        return None
    shipped_on = shipment.doc_date

    def apply() -> dict[str, Any]:
        if row.status == AWAITING:
            row.status = SHIPPED
        _bump(ctx, row)
        return {
            "order": _order(row),
            "shipment": {
                "carrier": payload.get("carrier"),
                "tracking_number": tracking,
                "cvs_payment_no": consignment.cvs_payment_no,
                "shipped_on": shipped_on.isoformat(),
            },
        }

    return "order.shipped", f"shipped:{shipment_id}:{tracking}", apply


def _consignment_status(
    ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow
) -> Planned | None:
    payload = event.payload
    webhook = CONSIGNMENT_WEBHOOKS.get(str(payload.get("status")))
    consignment = _consignment(ctx, event)
    if webhook is None or consignment is None:
        return None

    def apply() -> dict[str, Any]:
        if webhook == "order.delivered" and row.status in (AWAITING, SHIPPED):
            row.status = DELIVERED
        _bump(ctx, row)
        return {
            "order": _order(row),
            "shipment": {
                "carrier": consignment.carrier,
                "tracking_number": consignment.tracking_number,
                "cvs_payment_no": consignment.cvs_payment_no,
                "occurred_at": payload.get("occurred_at"),
            },
        }

    prefix = "delivered" if webhook == "order.delivered" else "returned"
    return webhook, f"{prefix}:{consignment.id}", apply


def _unship(ctx: CommandContext, row: ChannelOrderRow) -> None:
    """出貨單作廢（`sales.shipment_posted` 的反向事件）：銷售訂單已經沒有過帳的出貨單時，
    狀態從已出貨退回待出貨、對外版本加 1（官網從 `GET /orders` 看得到，也可以再取消）。
    沒有對應的 webhook 型別，所以不發布。"""
    if row.status != SHIPPED or row.sales_order_id is None:
        return
    view = sales_api.order_view(ctx.db, row.workspace_id, row.sales_order_id)
    if view is None or any(s.status == "posted" for s in view.shipments):
        return
    _set_status(ctx, row, AWAITING)


def _plan(ctx: CommandContext, row: ChannelOrderRow, event: BusinessEventRow) -> Planned | None:
    kind = event.event_type
    if kind == ACCEPTED_EVENT:
        return _accepted(ctx, row, event)
    if kind == ORDER_VOIDED:
        return _cancelled(ctx, row, event)
    if kind in (SHIPMENT_POSTED, TRACKING_SET):
        return _shipped(ctx, row, event)
    if kind in (INVOICE_ISSUED, INVOICE_VOIDED, INVOICE_CANCELLED):
        return _invoice(ctx, row, event)
    if kind == ALLOWANCE_ISSUED:
        return _allowance(ctx, row, event)
    if kind == TRACKING_ATTACHED:
        return _attached(ctx, row, event)
    if kind == CONSIGNMENT_STATUS:
        return _consignment_status(ctx, row, event)
    return None


def publish(
    ctx: CommandContext, channel_order_id: uuid.UUID, event: BusinessEventRow
) -> str | None:
    """命令 `channel_order.publish` 的內容：鎖住官網訂單，更新狀態與對外版本，發布 webhook。
    回傳事件 id；這件事已經發布過（同一個 `dedup_key`）或沒有要通知的內容時 None。"""
    row = load_order(ctx, channel_order_id, lock=True)
    if event.event_type == SHIPMENT_POSTED and event.payload.get("reversal"):
        _unship(ctx, row)
        return None
    planned = _plan(ctx, row, event)
    if planned is None:
        return None
    webhook, dedup_key, apply = planned
    if _published(ctx, dedup_key):
        return None
    data = apply()
    ctx.db.flush()
    return outbound.publish(ctx, webhook, data, dedup_key=dedup_key, channel_order_ref=str(row.id))


# --- 讀取方 -------------------------------------------------------------------------------


def _channels_enabled(db: Session, company_id: uuid.UUID) -> bool:
    modules = db.execute(
        text("SELECT modules FROM workspace WHERE id = :c"), {"c": company_id}
    ).scalar()
    return isinstance(modules, list) and MODULE in modules


def key_of(event_id: int) -> str:
    return f"{NAME}:{event_id}"


def handle(db: Session, event: BusinessEventRow, settings: Settings) -> None:
    if not _channels_enabled(db, event.company_id):
        return
    row = resolve(db, event)
    if row is None:
        return
    channel_order_id = row.id

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str | None:
        return publish(ctx, channel_order_id, event)

    events.run_system(
        db.get_bind(),  # type: ignore[arg-type]
        settings,
        event,
        action=PUBLISH,
        handler=handler,
        payload={"event_id": event.id},
        key=key_of(event.id),
    )


events.register_consumer(NAME, handle, event_types=EVENT_TYPES, with_settings=True)
