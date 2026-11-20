"""平台物流同步（細部設計 §5.10「平台物流」）：以 `channels.api.register_after_ingest` 登記，
在平台訂單進件（與重新比對）的同一個命令交易內執行。

- 公司沒有啟用 `logistics` 模組時什麼都不做。
- `fulfillment.tracking_number` 有值 → 建立或更新這張平台訂單 `provider="platform"` 的託運單
  （`carrier` 取 `fulfillment.carrier`，沒有時是 `platform`；`service` 依超商與否；超商門市取自
  收件人，門市代號空字串視為沒有）。同一個單號已用在別的訂單（沒有作廢的託運單）時不建立，
  不讓平台資料擋下進件。
- 已有過帳的出貨單而單號不同 → `sales.set_tracking`（最新的一張出貨單）。
- 已取消的平台訂單不建立託運單（已建立的照舊更新）。
- 平台狀態 `delivered`／`completed` 而託運單還沒結案 → `apply_status(status="delivered",
  source="platform")`；
  建立時的狀態是 `in_transit`。內容相同的訂單重送時不重複建立（以平台訂單找到同一張託運單）。
"""

import uuid
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.channels import api as channels_api
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.unified import UnifiedOrder, is_pickup
from src.modules.erp.sales import api as sales_api
from src.modules.logistics import consignments
from src.modules.logistics.adapters.base import StatusEvent
from src.modules.logistics.entity import MODULE, TERMINAL, ConsignmentRow
from src.platform.context import CommandContext

PLATFORM = "platform"
DELIVERED_STATES = frozenset({"delivered", "completed"})
CANCELLED = "cancelled"
SHIPPED_CODE = "shipped"
DELIVERED_CODE = "delivered"


def _platform_consignment(ctx: CommandContext, row: ChannelOrderRow) -> ConsignmentRow | None:
    return ctx.db.execute(
        select(ConsignmentRow)
        .where(
            ConsignmentRow.workspace_id == row.workspace_id,
            ConsignmentRow.channel_order_id == row.id,
            ConsignmentRow.provider == PLATFORM,
            ConsignmentRow.status != "void",
        )
        .order_by(ConsignmentRow.created_at.desc())  # type: ignore[attr-defined]
        .limit(1)
        .with_for_update()
    ).scalar_one_or_none()


def _latest_shipment(ctx: CommandContext, row: ChannelOrderRow) -> Any:
    if row.sales_order_id is None:
        return None
    view = sales_api.order_view(ctx.db, row.workspace_id, row.sales_order_id)
    posted = [s for s in view.shipments if s.status == "posted"] if view is not None else []
    return posted[-1] if posted else None


def _same(value: str | None) -> str | None:
    """出貨單上的單號以同一套規則正規化後再比較（格式不合時原樣）。"""
    if not value:
        return None
    try:
        return consignments.normalize_tracking(value)
    except Problem:
        return value


def sync(ctx: CommandContext, row: ChannelOrderRow, order: UnifiedOrder) -> None:
    if MODULE not in (ctx.require_workspace().modules or []):
        return
    tracking_raw = order.fulfillment.tracking_number
    if not tracking_raw or not tracking_raw.strip():
        return
    try:
        tracking = consignments.normalize_tracking(tracking_raw)
    except Problem:
        # 平台給的單號格式不合本系統的規則：不建立託運單，也不擋下進件
        return
    carrier = order.fulfillment.carrier or PLATFORM
    taken = consignments.find_by_tracking(ctx, carrier, tracking)
    current = _platform_consignment(ctx, row)
    if taken is not None and (current is None or taken.id != current.id):
        return
    unified = row.unified
    if current is None and order.status == CANCELLED:
        # 已取消的訂單（例如安排出貨後買家取消）不建立託運單，否則它永遠不會結案
        return
    if current is None:
        current = ConsignmentRow(
            workspace_id=row.workspace_id,
            id=uuid.uuid4(),
            channel_order_id=row.id,
            sales_order_id=row.sales_order_id,
            provider=PLATFORM,
            carrier=carrier,
            service="cvs_c2c" if is_pickup(unified, carrier) else "home",
            tracking_number=tracking,
            cvs_store=consignments.cvs_store(unified),
            cod_amount=None,
            status="in_transit",
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        ctx.db.add(current)
        ctx.db.flush()
        consignments.add_event(
            ctx,
            current,
            StatusEvent(None, SHIPPED_CODE, "in_transit", order.source.observed_at, None),
            "platform",
        )
    else:
        changed = False
        if current.tracking_number != tracking or current.carrier != carrier:
            current.tracking_number, current.carrier = tracking, carrier
            changed = True
        if current.sales_order_id is None and row.sales_order_id is not None:
            current.sales_order_id = row.sales_order_id
            changed = True
        if changed:
            current.row_version += 1
            current.updated_at = ctx.now
            ctx.db.add(current)
            ctx.db.flush()
    shipment = _latest_shipment(ctx, row)
    if shipment is not None:
        if _same(shipment.tracking_no) != tracking:
            sales_api.set_tracking(ctx, shipment.id, carrier, tracking)
        if current.shipment_id != shipment.id:
            current.shipment_id = shipment.id
            ctx.db.add(current)
            ctx.db.flush()
    if order.status in DELIVERED_STATES and current.status not in TERMINAL:
        # 已經是送達（或其他終結狀態）時不再寫一筆：內容有變的重送（例如 delivered → completed）
        # 不會在時間軸多出一次送達事件（「已送達」或「已取貨」）
        consignments.apply_status(
            ctx,
            current,
            StatusEvent(None, DELIVERED_CODE, "delivered", order.source.observed_at, None),
            "platform",
        )


channels_api.register_after_ingest(sync)
