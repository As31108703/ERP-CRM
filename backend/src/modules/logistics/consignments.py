"""託運單與貨態（細部設計 §5.10）：帶回託運單號、作廢、套用貨態，以及出貨頁的讀取。

命令（模組 `logistics`）：
- `consignment.attach_tracking {order_ref, carrier, tracking_number}`（`logistics:write`，update，
  「帶回託運單號」，`allow_system=True` 給託運單號檔案的背景寫入）：
  1. `order_ref.resolve`（銷售訂單單號、出貨單單號或平台訂單編號）；
  2. 單號以 NFKC、去空白、轉大寫正規化；`(carrier, tracking_number)` 已用在別的訂單（沒有作廢的
     託運單）→ 409 `tracking_taken`「這張託運單號已經用在訂單 {銷售訂單單號}」；同一張訂單同一個
     單號 → 冪等，回傳原本的託運單（不再寫入）；但託運單的出貨單已被作廢而清掉（`shipment_id`
     是 NULL）時照常走第 3 步，接回新的出貨單並再發一次 `consignment.tracking_attached`；
  3. 出貨（只有真的過帳的出貨單才算出貨）：刷的是出貨單 → 草稿就先寫上單號再以子專案 2 的
     「確認出貨」過帳（`sales.post_shipment`），已過帳就 `set_tracking`，已作廢 409
     `shipment_voided`；依訂單帶回時，有草稿出貨單 → 過帳最新一張草稿；否則已過帳而還沒有單號的
     出貨單（最新的一張）→ `set_tracking`；訂單還有沒出的數量 → `ship_order(..., carrier,
     tracking_no)`（平台訂單從通路帳號的預設倉出貨）；已全部出貨 → 最新一張 `set_tracking`；
     銷售訂單已作廢或結案而沒有出貨單 → 409 `order_not_shippable`。過帳失敗（例如庫存不足）
     照原樣回子專案 2 的錯誤，什麼都不帶回；
  4. 建立 `consignment(status="in_transit")` 與一筆貨態（`source = manual`，檔案匯入是 `file`），
     寫事件 `consignment.tracking_attached {schema: 1, consignment_id, channel_order_id,
     sales_order_id, shipment_id, carrier, tracking_number}`。
- `consignment.void`（`logistics:write`，transition，「作廢託運單」，`If-Match-Record`）：
  `requested`、`created` 可以作廢；沒有物流商 API 的託運單（自行輸入、檔案帶回，不含平台物流）在
  運送中而還沒有任何貨態時也可以（更正帶錯的單號）。作廢後單號釋放。其他 409 `consignment_status`。
  清單每列有 `creating`（還在建立中）、`can_print`（可以列印標籤）、`can_void` 與
  `void_hint`（`VOID_HINT`：原出貨單上的單號不會清除，請帶回正確的單號）。
- `consignment.release_shipment`（system）：讀取方 `logistics.shipments` 讀到出貨單作廢
  （`sales.shipment_posted` 的反向事件）時，指向它而可以作廢的託運單一起作廢；物流商或平台正在
  追蹤的只清掉 `shipment_id`，保留單號。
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

from sqlalchemy import Engine, case, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.channels import views as channel_views
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.privacy import mask_name
from src.modules.channels.unified import is_pickup
from src.modules.erp.common import master
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales import shipments as sales_shipments
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.erp.sales.orders import OPEN
from src.modules.logistics import labels, order_ref
from src.modules.logistics.adapters.base import StatusEvent, find_logistics_adapter
from src.modules.logistics.entity import (
    CLOSING,
    DOC_KIND,
    MODULE,
    SOURCES,
    STATUS_CHANGED,
    STATUSES,
    TERMINAL,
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
RELEASE = "consignment.release_shipment"
# 作廢託運單的說明（畫面在作廢按鈕旁與作廢成功後顯示，Carry T16）：原出貨單上的單號不會清掉
VOID_HINT = "作廢後這個單號就可以用在別張訂單；原出貨單上的單號不會清除，請帶回正確的單號。"
SHIPMENT_CONSUMER = "logistics.shipments"
DRAFT = "draft"
POSTED = "posted"
# 有這些能力的物流服務由物流商回報貨態，帶回的單號不能自行作廢（要經物流商取消）
CARRIER_API = frozenset({"create", "status_push", "status_poll"})
AUDIT_TARGET = "consignment"
ATTACH_KEYS = frozenset({"order_ref", "carrier", "tracking_number"})
SCAN_KEYS = frozenset({"order_barcode", "tracking_barcode", "carrier"})
# 手動帶回的物流業者（平台物流的單號隨平台訂單同步，不在這裡帶回）
ATTACH_CARRIERS = labels.ATTACH_CARRIERS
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
    Command(RELEASE, WRITE, "system", allow_system=True, label="出貨單作廢，託運單一起作廢"),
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
    不變；從 `failed` 往前推進時清除 `last_error`）；改變時寫 `consignment.status_changed
    {schema: 1, consignment_id, channel_order_id, sales_order_id, status, occurred_at}`，
    `delivered`、`returned` 寫 `closed_at`。回傳狀態是否改變。"""
    if not add_event(ctx, row, ev, source):
        return False
    if not advances(row.status, ev.status):
        return False
    before = row.status
    row.status = ev.status  # type: ignore[assignment]
    if before == "failed":
        # 記成失敗之後綠界才成立、而且真的在走（審查 T15 M-5）：「建立失敗／請到綠界後台取消」
        # 的提醒已經不符實際
        row.last_error = None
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


def find_many_by_tracking(
    ctx: CommandContext, carrier: str, tracking_numbers: set[str]
) -> dict[str, ConsignmentRow]:
    """一次查多個單號的未作廢託運單（託運單號檔案的預檢用）。"""
    if not tracking_numbers:
        return {}
    rows = ctx.db.execute(
        select(ConsignmentRow).where(
            ConsignmentRow.workspace_id == ctx.require_workspace().id,
            ConsignmentRow.carrier == carrier,
            ConsignmentRow.tracking_number.in_(tracking_numbers),  # type: ignore[union-attr]
            ConsignmentRow.status != "void",
        )
    ).scalars()
    return {r.tracking_number: r for r in rows if r.tracking_number is not None}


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


def _draft_first(
    ctx: CommandContext, shipment_id: uuid.UUID, carrier: str, tracking: str
) -> uuid.UUID:
    """草稿出貨單：先寫上單號再以子專案 2 的「確認出貨」過帳（`sales.post_shipment`，扣庫存、
    寫 `sales.shipment_posted`，事件裡已經有單號）；過帳失敗（例如庫存不足）照原樣拋出子專案 2
    的錯誤，整個命令回滾，什麼都不帶回。"""
    sales_api.set_tracking(ctx, shipment_id, carrier, tracking)
    sales_api.post_shipment(ctx, shipment_id)
    return shipment_id


def ship(
    ctx: CommandContext,
    resolved: order_ref.ResolvedOrder,
    channel: ChannelOrderRow | None,
    carrier: str,
    tracking: str,
) -> uuid.UUID:
    """出貨或補上單號，回傳已過帳的出貨單 id（規則見模組說明第 3 步）。"""
    view = sales_api.order_view(ctx.db, ctx.require_workspace().id, resolved.sales_order_id)
    if view is None:
        raise order_ref.unknown(resolved.sales_doc_no)
    if resolved.shipment_id is not None:
        shipment = next(s for s in view.shipments if s.id == resolved.shipment_id)
        if shipment.status == DRAFT:
            return _draft_first(ctx, shipment.id, carrier, tracking)
        if shipment.status != POSTED:
            raise Problem(409, "shipment_voided", f"出貨單 {shipment.doc_no} 已作廢")
        sales_api.set_tracking(ctx, shipment.id, carrier, tracking)
        return shipment.id
    drafts = [s for s in view.shipments if s.status == DRAFT]
    if drafts:
        return _draft_first(ctx, drafts[-1].id, carrier, tracking)
    posted = [s for s in view.shipments if s.status == POSTED]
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


def same_order(existing: ConsignmentRow, resolved: order_ref.ResolvedOrder) -> bool:
    """託運單是不是這張訂單的（銷售訂單相同，或平台訂單相同：平台物流可能在接單前就同步了單號）。"""
    if existing.sales_order_id is not None and existing.sales_order_id == resolved.sales_order_id:
        return True
    return (
        resolved.channel_order_id is not None
        and existing.channel_order_id == resolved.channel_order_id
    )


def emit_attached(ctx: CommandContext, row: ConsignmentRow, tracking: str | None = None) -> None:
    """事件 `consignment.tracking_attached`（帶回單號、或接回新的出貨單時）。`tracking` 是寫在
    出貨單上的單號（綠界 7-ELEVEN 交貨便的出貨單記寄貨編號，託運單記寄貨編號加驗證碼；官網的
    `order.shipped` 以出貨單與它的單號去重，兩邊要一致）；沒給時用託運單的單號。"""
    events.emit(
        ctx,
        TRACKING_ATTACHED,
        _doc(row),
        {
            "schema": 1,
            "consignment_id": str(row.id),
            "channel_order_id": str(row.channel_order_id) if row.channel_order_id else None,
            "sales_order_id": str(row.sales_order_id) if row.sales_order_id else None,
            "shipment_id": str(row.shipment_id),
            "carrier": row.carrier,
            "tracking_number": tracking or row.tracking_number,
        },
    )


def attach_tracking(ctx: CommandContext, body: dict[str, Any], *, source: str = "manual") -> str:
    """帶回託運單號（規則見模組說明），回傳託運單 id。"""
    master.only_keys(body, ATTACH_KEYS)
    carrier = _carrier(body.get("carrier"))
    tracking = normalize_tracking(body.get("tracking_number"))
    resolved = order_ref.resolve(ctx, body.get("order_ref"))
    existing = find_by_tracking(ctx, carrier, tracking)
    if existing is not None:
        if not same_order(existing, resolved):
            raise _taken(ctx, existing)
        if existing.shipment_id is not None:
            audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(existing.id), changes=None)
            return str(existing.id)
        # 出貨單作廢後只被清掉出貨單的託運單（物流商或平台正在追蹤）：照常出貨（草稿就過帳、
        # 沒有草稿就 ship_order），接回新的出貨單，並以新出貨單再發一次帶回單號的事件
        # （分派的 dedup 鍵帶出貨單 id，官網每張出貨單只收到一次 order.shipped）
        channel = _channel_order(ctx, resolved.channel_order_id)
        shipment_id = ship(ctx, resolved, channel, carrier, tracking)
        existing.shipment_id = shipment_id
        if existing.sales_order_id is None:
            existing.sales_order_id = resolved.sales_order_id
        _bump(ctx, existing)
        ctx.db.flush()
        emit_attached(ctx, existing)
        audit.note(
            ctx,
            target_kind=AUDIT_TARGET,
            target_id=str(existing.id),
            changes={"shipment_id": {"from": None, "to": str(shipment_id)}},
        )
        return str(existing.id)
    channel = _channel_order(ctx, resolved.channel_order_id)
    shipment_id = ship(ctx, resolved, channel, carrier, tracking)
    unified = channel.unified if channel is not None else None
    row = ConsignmentRow(
        workspace_id=ctx.require_workspace().id,
        id=uuid.uuid4(),
        channel_order_id=resolved.channel_order_id,
        sales_order_id=resolved.sales_order_id,
        shipment_id=shipment_id,
        provider=carrier if carrier in FILE_PROVIDERS else "manual",
        carrier=carrier,
        service="cvs_c2c" if is_pickup(unified, carrier) else "home",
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
    emit_attached(ctx, row)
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


def carrier_events(ctx: CommandContext, row: ConsignmentRow) -> bool:
    """有沒有物流商或平台的貨態（帶回單號那一筆以外的任何紀錄）。"""
    found = ctx.db.execute(
        select(ConsignmentEventRow.id)
        .where(
            ConsignmentEventRow.workspace_id == row.workspace_id,
            ConsignmentEventRow.consignment_id == row.id,
            ConsignmentEventRow.provider_status_code != ATTACHED_CODE,
        )
        .limit(1)
    ).first()
    return found is not None


def voidable(ctx: CommandContext, row: ConsignmentRow, *, has_events: bool | None = None) -> bool:
    """可以作廢：還沒交寄（`requested`、`created`）；或沒有物流商 API 的託運單（自行輸入、檔案
    帶回，不含平台物流）在運送中但還沒有任何貨態——也就是單號帶錯時的更正，作廢後單號釋放。
    物流商或平台正在追蹤的單號一律不能由本系統作廢。`has_events` 是已經查好的「有沒有貨態」
    （清單一次查好時傳入）。"""
    if row.status in VOIDABLE:
        return True
    if row.status != "in_transit" or row.provider == "platform":
        return False
    adapter = find_logistics_adapter(row.provider)
    if adapter is not None and adapter.capabilities & CARRIER_API:
        return False
    return not (carrier_events(ctx, row) if has_events is None else has_events)


def _with_carrier_events(ctx: CommandContext, ids: set[uuid.UUID]) -> set[uuid.UUID]:
    """這些託運單中有物流商或平台貨態的（一次查詢）。"""
    if not ids:
        return set()
    rows = ctx.db.execute(
        select(ConsignmentEventRow.consignment_id)
        .where(
            ConsignmentEventRow.workspace_id == ctx.require_workspace().id,
            ConsignmentEventRow.consignment_id.in_(ids),  # type: ignore[attr-defined]
            ConsignmentEventRow.provider_status_code != ATTACHED_CODE,
        )
        .distinct()
    ).scalars()
    return set(rows)


def _void_row(ctx: CommandContext, row: ConsignmentRow, source: str) -> None:
    before = row.status
    add_event(ctx, row, StatusEvent(row.provider_ref, "void", "void", ctx.now, None), source)
    row.status = "void"
    row.closed_at = ctx.now
    _bump(ctx, row)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"status": {"from": before, "to": "void"}},
    )


def void(ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None) -> str:
    expected = parse_record_version(header)
    master.only_keys(body, frozenset())
    row = load_consignment(ctx, rid, lock=True)
    if row.row_version != expected:
        raise master.stale(row.row_version)
    if not voidable(ctx, row):
        raise Problem(
            409,
            "consignment_status",
            f"這張託運單目前是『{labels.status_label(row.status, row.service)}』，不能作廢",
            detail={"status": row.status},
        )
    _void_row(ctx, row, "manual")
    return str(row.id)


# --- 出貨單作廢 → 託運單一起作廢 ----------------------------------------------------------


def _open_of_shipment(
    db: Any, company_id: uuid.UUID, shipment_id: uuid.UUID, *, lock: bool = False
) -> list[ConsignmentRow]:
    stmt = select(ConsignmentRow).where(
        ConsignmentRow.workspace_id == company_id,
        ConsignmentRow.shipment_id == shipment_id,
        ConsignmentRow.status.not_in(TERMINAL),  # type: ignore[attr-defined]
    )
    if lock:
        stmt = stmt.with_for_update()
    return list(db.execute(stmt).scalars())


def release_shipment(ctx: CommandContext, shipment_id: uuid.UUID) -> str:
    """命令 `consignment.release_shipment` 的內容：出貨單已作廢。指向它而還沒結案的託運單中，
    可以作廢的（`voidable`：還沒交寄、或沒有物流商追蹤的帶錯單號）一起作廢，單號釋放；其他的
    （平台物流、物流商 API 建的寄件單、已經有貨態的）只把 `shipment_id` 清成 NULL，保留託運單與
    單號，由物流商或平台之後的貨態決定結果。"""
    for row in _open_of_shipment(ctx.db, ctx.require_workspace().id, shipment_id, lock=True):
        if voidable(ctx, row):
            _void_row(ctx, row, "manual")
            continue
        row.shipment_id = None
        _bump(ctx, row)
        audit.note(
            ctx,
            target_kind=AUDIT_TARGET,
            target_id=str(row.id),
            changes={"shipment_id": {"from": str(shipment_id), "to": None}},
        )
    return str(shipment_id)


def handle_shipment_event(db: Any, event: Any, settings: Settings) -> None:
    """讀取方 `logistics.shipments`：`sales.shipment_posted` 的反向事件（出貨單作廢）且有指向它
    的未結案託運單時，以系統身分執行 `consignment.release_shipment`（讀取方的 session 只唯讀查詢，
    寫入在 `events.run_system` 的命令交易內）。"""
    if not (event.payload or {}).get("reversal") or event.doc_id is None:
        return
    if not _open_of_shipment(db, event.company_id, event.doc_id):
        return
    shipment_id = event.doc_id

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        return release_shipment(ctx, shipment_id)

    events.run_system(
        db.get_bind(),
        settings,
        event,
        action=RELEASE,
        handler=handler,
        payload={"event_id": event.id},
        key=f"{SHIPMENT_CONSUMER}:{event.id}",
    )


events.register_consumer(
    SHIPMENT_CONSUMER,
    handle_shipment_event,
    event_types=frozenset({sales_shipments.EVENT_TYPE}),
    with_settings=True,
)


# --- 讀取 ---------------------------------------------------------------------------------


def _invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _full_pii(ctx: CommandContext) -> bool:
    return permissions.has(ctx.roles, WRITE)


def _recipient_name(recipient: object, buyer: object, full: bool) -> str | None:
    name = recipient if isinstance(recipient, str) and recipient.strip() else buyer
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip() if full else mask_name(name)


def _group_expr() -> Any:
    """出貨方式分組（SQL）：`platform_logistics` → platform；`seller_cvs` 或收件人有超商門市 →
    cvs；`seller_home` → home；其他（買家自取）不列。"""
    unified = ChannelOrderRow.__table__.c.unified  # type: ignore[attr-defined]
    kind = unified["fulfillment"]["kind"].astext
    cvs = unified["recipient"]["cvs"]
    return case(
        (kind == "platform_logistics", literal("platform")),
        (
            (kind == "seller_cvs") | (cvs.is_not(None) & (func.jsonb_typeof(cvs) == "object")),
            literal("cvs"),
        ),
        (kind == "seller_home", literal("home")),
        else_=None,
    )


def to_ship(ctx: CommandContext, group: str | None) -> dict[str, Any]:
    """`GET /api/v1/logistics/to-ship?group=cvs|home|platform`：已轉成銷售訂單而還沒出完的平台
    訂單（銷售訂單是已確認或部分出貨），依出貨方式分組（見 `_group_expr`）。依建立時間舊到新，
    最多 500 筆。分組、篩選與筆數都在 SQL 內完成，只取需要的 JSON 欄位。"""
    if group is not None and group != "" and group not in GROUPS:
        raise _invalid()
    company_id = ctx.require_workspace().id
    unified = ChannelOrderRow.__table__.c.unified  # type: ignore[attr-defined]
    kind = _group_expr().label("grp")
    stmt = (
        select(
            ChannelOrderRow.id,
            ChannelOrderRow.external_order_id,
            ChannelOrderRow.sales_order_id,
            SalesOrderRow.doc_no,
            ChannelAccountRow.display_name,
            kind,
            unified["recipient"]["name"].astext,
            unified["buyer"]["name"].astext,
            unified["recipient"]["cvs"],
            unified["fulfillment"]["cod_amount"],
        )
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
            _group_expr() == group if group else _group_expr().is_not(None),
        )
        .order_by(ChannelOrderRow.created_at, ChannelOrderRow.id)  # type: ignore[arg-type]
        .limit(TO_SHIP_MAX)
    )
    full = _full_pii(ctx)
    items = []
    for cid, ext, so_id, doc_no, label, grp, r_name, b_name, cvs, cod in ctx.db.execute(stmt):
        items.append(
            {
                "channel_order_id": str(cid),
                "external_order_id": ext,
                "account_label": label,
                "group": grp,
                "recipient_name": _recipient_name(r_name, b_name, full),
                "cvs_store": cvs_store({"recipient": {"cvs": cvs}}),
                "cod_amount": cod if isinstance(cod, int) and not isinstance(cod, bool) else None,
                "sales_order": {"id": str(so_id), "doc_no": doc_no},
            }
        )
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
    row: ConsignmentRow,
    doc_no: str | None,
    external_order_id: str | None,
    *,
    can_void: bool = False,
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
        "status_label": labels.status_label(row.status, row.service),
        "label": labels.consignment_label(row),
        "tracking_url": labels.TRACKING_URLS.get(row.carrier),
        "created_at": clock.iso(row.created_at),
        "closed_at": clock.iso(row.closed_at) if row.closed_at else None,
        # 建立失敗的白話原因，或作廢後仍要處理的提醒（例如到綠界後台取消）
        "last_error": row.last_error,
        "label_printed_at": clock.iso(row.label_printed_at) if row.label_printed_at else None,
        "can_void": can_void,
        # 還在建立中（綠界建單的背景工作還沒有結果）
        "creating": row.status == "requested",
        # 可以列印標籤：綠界已建立的寄件單（列印依物流帳號、業者與寄送方式分組）
        "can_print": row.provider == "ecpay" and row.status == "created",
        # 可以作廢時畫面顯示的說明（作廢成功後也顯示同一句）
        "void_hint": VOID_HINT if can_void else None,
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
    tracked = _with_carrier_events(ctx, {r.id for r in rows})
    return {
        "items": [
            consignment_out(
                r,
                doc_nos.get(r.sales_order_id) if r.sales_order_id else None,
                externals.get(r.channel_order_id) if r.channel_order_id else None,
                can_void=voidable(ctx, r, has_events=r.id in tracked),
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
                labels.status_label(ev.status, c.service) if ev.status else ev.provider_status_code
            )
            out.append(
                {"at": clock.iso(ev.occurred_at), "kind": "consignment", "text": f"{ref}：{state}"}
            )
    return out


channel_views.register_timeline(_timeline)
