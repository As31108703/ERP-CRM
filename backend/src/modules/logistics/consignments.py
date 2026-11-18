"""託運單與貨態（細部設計 §5.10）：帶回託運單號、作廢、套用貨態，以及出貨頁的讀取。

命令（模組 `logistics`）：
- `consignment.attach_tracking {order_ref, carrier, tracking_number}`（`logistics:write`，update，
  「帶回託運單號」，`allow_system=True` 給託運單號檔案的背景寫入）：
  1. `order_ref.resolve`（銷售訂單單號、出貨單單號或平台訂單編號）；
  2. 單號以 NFKC、去空白、轉大寫正規化；`(carrier, tracking_number)` 已用在別的訂單（沒有作廢的
     託運單）→ 409 `tracking_taken`「這張託運單號已經用在訂單 {銷售訂單單號}」；同一張訂單同一個
     單號 → 冪等，回傳原本的託運單（不再寫入）；
  3. 出貨：刷的是出貨單 → 寫到那張出貨單（`set_tracking`）；否則已過帳而還沒有單號的出貨單
     （最新的一張）→ `set_tracking`；訂單還有沒出的數量 → `ship_order(..., carrier, tracking_no)`
     （平台訂單從通路帳號的預設倉出貨）；已全部出貨 → 最新一張出貨單 `set_tracking`；銷售訂單已
     作廢或結案而沒有出貨單 → 409 `order_not_shippable`；
  4. 建立 `consignment(status="in_transit")` 與一筆貨態（`source = manual`，檔案匯入是 `file`），
     寫事件 `consignment.tracking_attached {schema: 1, consignment_id, channel_order_id,
     sales_order_id, shipment_id, carrier, tracking_number}`。
- `consignment.void`（`logistics:write`，transition，「作廢託運單」，`If-Match-Record`）：只有
  `requested`、`created` 可以作廢，其他 409 `consignment_status`。
- `consignment.apply_status`（system，`allow_system=True`，「更新貨態」）：見 `apply_status`。

HTTP 讀取（`logistics:read`）：`to_ship`、`list_consignments`（見各函式）。收件人姓名只給有
`logistics:write` 的人（老闆、業務、倉管）看完整，其他角色遮蔽為姓氏（`channels.privacy`）。
"""

import re
import unicodedata
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.channels import views as channel_views
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.privacy import mask_name
from src.modules.erp.common import master
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.erp.sales.orders import OPEN
from src.modules.logistics import labels, order_ref
from src.modules.logistics.adapters.base import StatusEvent
from src.modules.logistics.entity import (
    CLOSING,
    DOC_KIND,
    MODULE,
    SOURCES,
    STATUS_CHANGED,
    STATUS_LABELS,
    STATUSES,
    TRACKING_ATTACHED,
    VOIDABLE,
    ConsignmentEventRow,
    ConsignmentRow,
    advances,
)
from src.platform import audit, commands, events, permissions, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.events import TAIPEI
from src.platform.records import parse_id, parse_record_version

WRITE = "logistics:write"
ATTACH = "consignment.attach_tracking"
VOID = "consignment.void"
APPLY_STATUS = "consignment.apply_status"
AUDIT_TARGET = "consignment"
ATTACH_KEYS = frozenset({"order_ref", "carrier", "tracking_number"})
SCAN_KEYS = frozenset({"order_barcode", "tracking_barcode", "carrier"})
# 手動帶回的物流業者（平台物流的單號隨平台訂單同步，不在這裡帶回）
ATTACH_CARRIERS = tuple(c for c in labels.CARRIERS if c != "platform")
# 有自己檔案帶回流程的物流服務；其他業者記成 manual
FILE_PROVIDERS = frozenset({"tcat", "hct"})
_TRACKING_RE = re.compile(r"[0-9A-Z][0-9A-Z-]{0,49}", re.ASCII)
MESSAGE_MAX = 200
GROUPS = ("cvs", "home", "platform")
TO_SHIP_MAX = 500
DEFAULT_LIMIT = 50
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)
_CURSOR_RE = re.compile(r"([0-9]{1,20})_([0-9a-f-]{36})", re.ASCII)
ATTACHED_CODE = "tracking_attached"

commands.register_production(
    MODULE,
    Command(ATTACH, WRITE, "update", allow_system=True, label="帶回託運單號"),
    Command(VOID, WRITE, "transition", label="作廢託運單"),
    Command(APPLY_STATUS, WRITE, "system", allow_system=True, label="更新貨態"),
)
audit.register_table(
    ConsignmentRow.__tablename__,
    ("status", "carrier", "tracking_number", "shipment_id", "closed_at"),
)
audit.register_target(AUDIT_TARGET, "託運單")


# --- 共用 ---------------------------------------------------------------------------------


def consignment_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張託運單")


def load_consignment(
    ctx: CommandContext, consignment_id: object, *, lock: bool = False
) -> ConsignmentRow:
    parsed = parse_id(consignment_id)
    row = (
        ctx.db.get(
            ConsignmentRow,
            {"workspace_id": ctx.require_workspace().id, "id": parsed},
            with_for_update=lock or None,
            populate_existing=lock,
        )
        if parsed is not None
        else None
    )
    if row is None:
        raise consignment_missing()
    return row


def normalize_tracking(value: object) -> str:
    """NFKC、去除前後空白與中間的空白、轉大寫；格式不對 422 `tracking_invalid`
    （訊息不帶輸入值）。"""
    text = unicodedata.normalize("NFKC", value) if isinstance(value, str) else ""
    text = "".join(text.split()).upper()
    if _TRACKING_RE.fullmatch(text) is None:
        raise Problem(422, "tracking_invalid", "託運單號只能是英文字母、數字與「-」，最多 50 字")
    return text


def _carrier(value: object) -> str:
    if value not in ATTACH_CARRIERS:
        raise Problem(422, "fields_invalid", "物流業者不正確", detail={"field": "carrier"})
    return str(value)


def cvs_store(unified: dict[str, Any] | None) -> dict[str, Any] | None:
    """統一訂單收件人的超商門市；門市代號是空字串時視為沒有（蝦皮報表沒有門市代號，Carry T11）。
    品牌、代號、名稱都沒有時 None。"""
    recipient = (unified or {}).get("recipient") or {}
    cvs = recipient.get("cvs") if isinstance(recipient, dict) else None
    if not isinstance(cvs, dict):
        return None
    out = {
        key: (value.strip() or None) if isinstance(value, str) else None
        for key, value in ((k, cvs.get(k)) for k in ("brand", "store_id", "store_name"))
    }
    return out if any(out.values()) else None


def _cod(unified: dict[str, Any] | None) -> int | None:
    value = ((unified or {}).get("fulfillment") or {}).get("cod_amount")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _doc(row: ConsignmentRow) -> events.DocRef:
    return events.DocRef(DOC_KIND, row.id, row.tracking_number)


def _bump(ctx: CommandContext, row: ConsignmentRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


def add_event(ctx: CommandContext, row: ConsignmentRow, ev: StatusEvent, source: str) -> bool:
    """寫一筆貨態紀錄；`(consignment_id, provider_status_code, occurred_at)` 已存在時回 False
    （重複的通知，視為已處理）。"""
    if source not in SOURCES:
        raise RuntimeError(f"不認得的貨態來源 {source}")
    if ev.status is not None and ev.status not in STATUSES:
        raise RuntimeError(f"不認得的託運單狀態 {ev.status}")
    message = ev.message[:MESSAGE_MAX] if ev.message else None
    inserted = ctx.db.execute(
        pg_insert(ConsignmentEventRow)
        .values(
            workspace_id=row.workspace_id,
            consignment_id=row.id,
            provider_status_code=ev.provider_status_code,
            status=ev.status,
            occurred_at=ev.occurred_at,
            message=message,
            source=source,
            created_at=ctx.now,
        )
        .on_conflict_do_nothing(
            index_elements=["consignment_id", "provider_status_code", "occurred_at"]
        )
        .returning(ConsignmentEventRow.id)  # type: ignore[arg-type]
    ).scalar_one_or_none()
    return inserted is not None


def apply_status(ctx: CommandContext, row: ConsignmentRow, ev: StatusEvent, source: str) -> bool:
    """在呼叫方的命令交易內套用一筆貨態（`row` 已加列鎖）：寫 `consignment_event`（唯一鍵衝突
    視為已處理）；狀態只往前推進（`entity.advances`：`returning` 之後只能 `returned`，終結之後
    不變）；改變時寫 `consignment.status_changed {schema: 1, consignment_id, channel_order_id,
    sales_order_id, status, occurred_at}`，`delivered`、`returned` 寫 `closed_at`。回傳狀態是否
    改變。"""
    if not add_event(ctx, row, ev, source):
        return False
    if not advances(row.status, ev.status):
        return False
    before = row.status
    row.status = ev.status  # type: ignore[assignment]
    if row.status in CLOSING:
        row.closed_at = ctx.now
    _bump(ctx, row)
    ctx.db.flush()
    events.emit(
        ctx,
        STATUS_CHANGED,
        _doc(row),
        {
            "schema": 1,
            "consignment_id": str(row.id),
            "channel_order_id": str(row.channel_order_id) if row.channel_order_id else None,
            "sales_order_id": str(row.sales_order_id) if row.sales_order_id else None,
            "status": row.status,
            "occurred_at": clock.iso(ev.occurred_at),
        },
    )
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"status": {"from": before, "to": row.status}},
    )
    return True


def status_payload(consignment_id: uuid.UUID | str, ev: StatusEvent, source: str) -> dict[str, Any]:
    return {
        "consignment_id": str(consignment_id),
        "provider_status_code": ev.provider_status_code,
        "status": ev.status,
        "occurred_at": clock.iso(ev.occurred_at),
        "source": source,
    }


def run_apply_status(
    engine: Engine,
    settings: Settings,
    *,
    company_id: uuid.UUID,
    consignment_id: uuid.UUID,
    event: StatusEvent,
    source: str,
    key: str,
) -> pipeline.SystemResult:
    """以系統身分執行 `consignment.apply_status`（貨態通知、查詢補漏用；背景工作與事件讀取方改用
    `JobContext.run_system` 並以 `status_payload` 與 `apply_handler` 組出同樣的呼叫）。"""
    return pipeline.run_system(
        engine,
        settings,
        company_id=company_id,
        action=APPLY_STATUS,
        handler=apply_handler(consignment_id, event, source),
        payload=status_payload(consignment_id, event, source),
        key=key,
    )


def apply_handler(consignment_id: uuid.UUID, event: StatusEvent, source: str) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_consignment(ctx, consignment_id, lock=True)
        apply_status(ctx, row, event, source)
        return str(row.id)

    return handler


# --- 帶回託運單號 -------------------------------------------------------------------------


def order_no_of(ctx: CommandContext, other: ConsignmentRow) -> str:
    """託運單所屬訂單的單號（銷售訂單單號，沒有時是平台訂單編號）。"""
    no = None
    if other.sales_order_id is not None:
        order = ctx.db.get(
            SalesOrderRow, {"workspace_id": other.workspace_id, "id": other.sales_order_id}
        )
        no = order.doc_no if order is not None else None
    if no is None and other.channel_order_id is not None:
        channel = ctx.db.get(
            ChannelOrderRow, {"workspace_id": other.workspace_id, "id": other.channel_order_id}
        )
        no = channel.external_order_id if channel is not None else None
    return no or ""


def _taken(ctx: CommandContext, other: ConsignmentRow) -> Problem:
    return Problem(
        409,
        "tracking_taken",
        f"這張託運單號已經用在訂單 {order_no_of(ctx, other)}".rstrip(),
        detail={"consignment_id": str(other.id)},
    )


def find_by_tracking(
    ctx: CommandContext, carrier: str, tracking_number: str
) -> ConsignmentRow | None:
    return ctx.db.execute(
        select(ConsignmentRow).where(
            ConsignmentRow.workspace_id == ctx.require_workspace().id,
            ConsignmentRow.carrier == carrier,
            ConsignmentRow.tracking_number == tracking_number,
            ConsignmentRow.status != "void",
        )
    ).scalar_one_or_none()


def _channel_order(
    ctx: CommandContext, channel_order_id: uuid.UUID | None
) -> ChannelOrderRow | None:
    if channel_order_id is None:
        return None
    return ctx.db.get(
        ChannelOrderRow, {"workspace_id": ctx.require_workspace().id, "id": channel_order_id}
    )


def _warehouse(ctx: CommandContext, channel: ChannelOrderRow | None) -> uuid.UUID | None:
    if channel is None:
        return None
    account = ctx.db.get(
        ChannelAccountRow, {"company_id": channel.workspace_id, "id": channel.channel_account_id}
    )
    return account.default_warehouse_id if account is not None else None


def _ship(
    ctx: CommandContext,
    resolved: order_ref.ResolvedOrder,
    channel: ChannelOrderRow | None,
    carrier: str,
    tracking: str,
) -> uuid.UUID:
    """出貨或補上單號，回傳出貨單 id（規則見模組說明第 3 步）。"""
    if resolved.shipment_id is not None:
        sales_api.set_tracking(ctx, resolved.shipment_id, carrier, tracking)
        return resolved.shipment_id
    view = sales_api.order_view(ctx.db, ctx.require_workspace().id, resolved.sales_order_id)
    if view is None:
        raise order_ref.unknown(resolved.sales_doc_no)
    posted = [s for s in view.shipments if s.status == "posted"]
    bare = [s for s in posted if not s.tracking_no]
    if bare:
        sales_api.set_tracking(ctx, bare[-1].id, carrier, tracking)
        return bare[-1].id
    if view.status in OPEN:
        return sales_api.ship_order(
            ctx,
            resolved.sales_order_id,
            doc_date=ctx.now.astimezone(TAIPEI).date(),
            warehouse_id=_warehouse(ctx, channel),
            carrier=carrier,
            tracking_no=tracking,
        )
    if posted:
        sales_api.set_tracking(ctx, posted[-1].id, carrier, tracking)
        return posted[-1].id
    raise Problem(
        409,
        "order_not_shippable",
        f"銷售訂單 {view.doc_no} 目前是『{view.status_label}』，不能出貨",
    )


def attach_tracking(ctx: CommandContext, body: dict[str, Any], *, source: str = "manual") -> str:
    """帶回託運單號（規則見模組說明），回傳託運單 id。"""
    master.only_keys(body, ATTACH_KEYS)
    carrier = _carrier(body.get("carrier"))
    tracking = normalize_tracking(body.get("tracking_number"))
    resolved = order_ref.resolve(ctx, body.get("order_ref"))
    existing = find_by_tracking(ctx, carrier, tracking)
    if existing is not None:
        if existing.sales_order_id == resolved.sales_order_id:
            audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(existing.id), changes=None)
            return str(existing.id)
        raise _taken(ctx, existing)
    channel = _channel_order(ctx, resolved.channel_order_id)
    shipment_id = _ship(ctx, resolved, channel, carrier, tracking)
    unified = channel.unified if channel is not None else None
    row = ConsignmentRow(
        workspace_id=ctx.require_workspace().id,
        id=uuid.uuid4(),
        channel_order_id=resolved.channel_order_id,
        sales_order_id=resolved.sales_order_id,
        shipment_id=shipment_id,
        provider=carrier if carrier in FILE_PROVIDERS else "manual",
        carrier=carrier,
        service="cvs_c2c" if carrier.startswith("cvs_") else "home",
        tracking_number=tracking,
        cvs_store=cvs_store(unified),
        cod_amount=_cod(unified),
        status="in_transit",
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    add_event(
        ctx,
        row,
        StatusEvent(None, ATTACHED_CODE, "in_transit", ctx.now, None),
        source,
    )
    events.emit(
        ctx,
        TRACKING_ATTACHED,
        _doc(row),
        {
            "schema": 1,
            "consignment_id": str(row.id),
            "channel_order_id": str(row.channel_order_id) if row.channel_order_id else None,
            "sales_order_id": str(row.sales_order_id),
            "shipment_id": str(shipment_id),
            "carrier": carrier,
            "tracking_number": tracking,
        },
    )
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={
            "status": {"from": None, "to": row.status},
            "carrier": {"from": None, "to": carrier},
            "tracking_number": {"from": None, "to": tracking},
        },
    )
    return str(row.id)


def attach(ctx: CommandContext, _rid: str | None, body: dict[str, Any]) -> str:
    return attach_tracking(ctx, body)


def scan(ctx: CommandContext, _rid: str | None, body: dict[str, Any]) -> str:
    """刷單號：`{order_barcode, tracking_barcode, carrier}`，與帶回託運單號相同（`order_barcode`
    也接受出貨單號）。"""
    master.only_keys(body, SCAN_KEYS)
    return attach_tracking(
        ctx,
        {
            "order_ref": body.get("order_barcode"),
            "carrier": body.get("carrier"),
            "tracking_number": body.get("tracking_barcode"),
        },
    )


def void(ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None) -> str:
    expected = parse_record_version(header)
    master.only_keys(body, frozenset())
    row = load_consignment(ctx, rid, lock=True)
    if row.row_version != expected:
        raise master.stale(row.row_version)
    if row.status not in VOIDABLE:
        raise Problem(
            409,
            "consignment_status",
            f"這張託運單目前是『{STATUS_LABELS.get(row.status, row.status)}』，不能作廢",
            detail={"status": row.status},
        )
    before = row.status
    add_event(ctx, row, StatusEvent(row.provider_ref, "void", "void", ctx.now, None), "manual")
    row.status = "void"
    row.closed_at = ctx.now
    _bump(ctx, row)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"status": {"from": before, "to": "void"}},
    )
    return str(row.id)


# --- 讀取 ---------------------------------------------------------------------------------


def _invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _full_pii(ctx: CommandContext) -> bool:
    return permissions.has(ctx.roles, WRITE)


def _recipient_name(unified: dict[str, Any] | None, full: bool) -> str | None:
    data = unified or {}
    recipient = data.get("recipient") or {}
    buyer = data.get("buyer") or {}
    name = (recipient.get("name") if isinstance(recipient, dict) else None) or (
        buyer.get("name") if isinstance(buyer, dict) else None
    )
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip() if full else mask_name(name)


def _group_of(unified: dict[str, Any] | None) -> str | None:
    fulfillment = (unified or {}).get("fulfillment") or {}
    kind = fulfillment.get("kind")
    if kind == "platform_logistics":
        return "platform"
    if kind == "seller_cvs" or cvs_store(unified) is not None:
        return "cvs"
    if kind == "seller_home":
        return "home"
    return None


def to_ship(ctx: CommandContext, group: str | None) -> dict[str, Any]:
    """`GET /api/v1/logistics/to-ship?group=cvs|home|platform`：已轉成銷售訂單而還沒出完的平台
    訂單（銷售訂單是已確認或部分出貨），依出貨方式分組（`platform_logistics` → platform、
    `seller_cvs` 或有超商門市 → cvs、`seller_home` → home；買家自取不列）。依建立時間舊到新，
    最多 500 筆。"""
    if group is not None and group != "" and group not in GROUPS:
        raise _invalid()
    company_id = ctx.require_workspace().id
    rows = ctx.db.execute(
        select(ChannelOrderRow, SalesOrderRow.doc_no, ChannelAccountRow.display_name)
        .join(
            SalesOrderRow,
            (SalesOrderRow.workspace_id == ChannelOrderRow.workspace_id)
            & (SalesOrderRow.id == ChannelOrderRow.sales_order_id),
        )
        .join(
            ChannelAccountRow,
            (ChannelAccountRow.company_id == ChannelOrderRow.workspace_id)
            & (ChannelAccountRow.id == ChannelOrderRow.channel_account_id),
        )
        .where(
            ChannelOrderRow.workspace_id == company_id,
            SalesOrderRow.status.in_(OPEN),  # type: ignore[attr-defined]
        )
        .order_by(ChannelOrderRow.created_at, ChannelOrderRow.id)  # type: ignore[arg-type]
    ).all()
    full = _full_pii(ctx)
    items = []
    for row, doc_no, account_label in rows:
        kind = _group_of(row.unified)
        if kind is None or (group and kind != group):
            continue
        items.append(
            {
                "channel_order_id": str(row.id),
                "external_order_id": row.external_order_id,
                "account_label": account_label,
                "group": kind,
                "recipient_name": _recipient_name(row.unified, full),
                "cvs_store": cvs_store(row.unified),
                "cod_amount": _cod(row.unified),
                "sales_order": {"id": str(row.sales_order_id), "doc_no": doc_no},
            }
        )
        if len(items) >= TO_SHIP_MAX:
            break
    return {"items": items}


def _encode_cursor(row: ConsignmentRow) -> str:
    return f"{(row.created_at - _EPOCH) // _MICRO}_{row.id}"


def _decode_cursor(value: str) -> tuple[datetime, uuid.UUID]:
    m = _CURSOR_RE.fullmatch(value)
    if m is None:
        raise _invalid()
    try:
        return _EPOCH + int(m.group(1)) * _MICRO, uuid.UUID(m.group(2))
    except (ValueError, OverflowError):
        raise _invalid() from None


def consignment_out(
    row: ConsignmentRow, doc_no: str | None, external_order_id: str | None
) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "channel_order_id": str(row.channel_order_id) if row.channel_order_id else None,
        "external_order_id": external_order_id,
        "sales_order": (
            {"id": str(row.sales_order_id), "doc_no": doc_no}
            if row.sales_order_id is not None
            else None
        ),
        "shipment_id": str(row.shipment_id) if row.shipment_id else None,
        "provider": row.provider,
        "provider_label": labels.PROVIDER_LABELS.get(row.provider, row.provider),
        "carrier": row.carrier,
        "carrier_label": labels.carrier_label(row.carrier),
        "service": row.service,
        "service_label": labels.SERVICE_LABELS.get(row.service, row.service),
        "tracking_number": row.tracking_number,
        "cvs_payment_no": row.cvs_payment_no,
        "cvs_store": row.cvs_store,
        "cod_amount": row.cod_amount,
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "label": labels.consignment_label(row),
        "tracking_url": labels.TRACKING_URLS.get(row.carrier),
        "created_at": clock.iso(row.created_at),
        "closed_at": clock.iso(row.closed_at) if row.closed_at else None,
        "row_version": row.row_version,
    }


def list_consignments(
    ctx: CommandContext, *, status: str | None, group: str | None, cursor: str | None
) -> dict[str, Any]:
    """`GET /api/v1/logistics/consignments?status=&group=&cursor=`：新到舊，每頁 50 筆；
    `group`：cvs（超商）、home（宅配，不含平台物流）、platform（平台物流）。"""
    company_id = ctx.require_workspace().id
    stmt = select(ConsignmentRow).where(ConsignmentRow.workspace_id == company_id)
    if status:
        if status not in STATUSES:
            raise _invalid()
        stmt = stmt.where(ConsignmentRow.status == status)
    if group:
        if group not in GROUPS:
            raise _invalid()
        if group == "platform":
            stmt = stmt.where(ConsignmentRow.provider == "platform")
        elif group == "cvs":
            stmt = stmt.where(
                ConsignmentRow.provider != "platform",
                ConsignmentRow.service.in_(("cvs_c2c", "cvs_b2c")),  # type: ignore[attr-defined]
            )
        else:
            stmt = stmt.where(
                ConsignmentRow.provider != "platform", ConsignmentRow.service == "home"
            )
    if cursor:
        at, last_id = _decode_cursor(cursor)
        stmt = stmt.where(
            tuple_(ConsignmentRow.created_at, ConsignmentRow.id) < tuple_(at, last_id)
        )
    stmt = stmt.order_by(
        ConsignmentRow.created_at.desc(),  # type: ignore[attr-defined]
        ConsignmentRow.id.desc(),  # type: ignore[attr-defined]
    ).limit(DEFAULT_LIMIT + 1)
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > DEFAULT_LIMIT
    rows = rows[:DEFAULT_LIMIT]
    doc_nos = _doc_nos(ctx, {r.sales_order_id for r in rows if r.sales_order_id})
    externals = _externals(ctx, {r.channel_order_id for r in rows if r.channel_order_id})
    return {
        "items": [
            consignment_out(
                r,
                doc_nos.get(r.sales_order_id) if r.sales_order_id else None,
                externals.get(r.channel_order_id) if r.channel_order_id else None,
            )
            for r in rows
        ],
        "next_cursor": _encode_cursor(rows[-1]) if more else None,
    }


def _doc_nos(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = ctx.db.execute(
        select(SalesOrderRow.id, SalesOrderRow.doc_no).where(
            SalesOrderRow.workspace_id == ctx.require_workspace().id,
            SalesOrderRow.id.in_(ids),  # type: ignore[attr-defined]
        )
    ).all()
    return {i: no for i, no in rows}


def _externals(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = ctx.db.execute(
        select(ChannelOrderRow.id, ChannelOrderRow.external_order_id).where(
            ChannelOrderRow.workspace_id == ctx.require_workspace().id,
            ChannelOrderRow.id.in_(ids),  # type: ignore[attr-defined]
        )
    ).all()
    return {i: no for i, no in rows}


# --- 平台訂單詳情的時間軸 -----------------------------------------------------------------


def consignments_of(
    ctx: CommandContext, channel_order: ChannelOrderRow
) -> Sequence[ConsignmentRow]:
    conds = [ConsignmentRow.channel_order_id == channel_order.id]
    if channel_order.sales_order_id is not None:
        conds.append(ConsignmentRow.sales_order_id == channel_order.sales_order_id)
    return list(
        ctx.db.execute(
            select(ConsignmentRow)
            .where(ConsignmentRow.workspace_id == channel_order.workspace_id, or_(*conds))
            .order_by(ConsignmentRow.created_at)  # type: ignore[arg-type]
        ).scalars()
    )


def _timeline(ctx: CommandContext, channel_order: ChannelOrderRow) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in consignments_of(ctx, channel_order):
        ref = labels.carrier_label(c.carrier) + (
            f" {c.tracking_number}" if c.tracking_number else ""
        )
        rows = ctx.db.execute(
            select(ConsignmentEventRow)
            .where(
                ConsignmentEventRow.workspace_id == c.workspace_id,
                ConsignmentEventRow.consignment_id == c.id,
            )
            .order_by(ConsignmentEventRow.occurred_at, ConsignmentEventRow.id)  # type: ignore[arg-type]
        ).scalars()
        for ev in rows:
            state = (
                STATUS_LABELS.get(ev.status, ev.status) if ev.status else ev.provider_status_code
            )
            out.append(
                {"at": clock.iso(ev.occurred_at), "kind": "consignment", "text": f"{ref}：{state}"}
            )
    return out


channel_views.register_timeline(_timeline)
