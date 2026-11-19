"""背景工作 `logistics.create_consignment {consignment_id}`：向綠界建立一張超商寄件單（三段式，
細部設計 §5.10，子專案 5 Task 15）。

1. `run_system(action="consignment.begin_create")`：託運單還是 `requested` 時標記
   `needs_query = true`、`attempts + 1`（不是 `requested`，例如已作廢或已建立 → 什麼都不做）。
2. 交易外：讀出託運單、物流帳號（含解開的憑證）與平台訂單的收件資料（唯讀交易，呼叫綠界前結束），
   然後呼叫綠界。
   - 之前的嘗試沒有確定結果（標記時 `needs_query` 已是真、而且不是第一次）→ 先
     `adapter.query(merchant_trade_no)`，查到就用查到的結果，否則 `adapter.create`。
   - 這種情況下建單被綠界拒絕時（例如「交易編號重複」：前一次其實已經成立），先再查一次，查到就
     照常記錄，查不到才算失敗（T13 審查帶出項）。
   - 建單回來沒有寄貨編號（綠界 B2C 的寄貨編號要以查詢的 `ShipmentNo` 取得）→ 再查一次補上；
     仍然沒有時，之後由貨態查詢補上（`poll`）。
3. `run_system(action="consignment.record_created", key=f"consignment_created:{id}")`（system，
   「記錄寄件單建立結果」）：`status="created"`、`provider_ref`、`tracking_number`、
   `cvs_payment_no`，寫一筆貨態；有單號時出貨（`consignments.ship`：有草稿出貨單就過帳那一張，
   否則 `ship_order(..., carrier=超商品牌, tracking_no=寄貨編號)`），出貨單寫回託運單並發
   `consignment.tracking_attached`。出貨在 SAVEPOINT 內：庫存不足時回滾出貨、平台訂單設待處理
   `stock_insufficient`（重新比對或補庫存後刷單號出貨），寄件單照樣記錄；其他 4xx 只記在
   `last_error`。

失敗：
- 綠界明確拒絕（`rejected`）或送出前的檢查不過（4xx 的 `Problem`，例如商品名稱、寄件人手機）→
  `consignment.record_create_error`：`status="failed"`、`last_error` 是白話訊息（已遮蔽），
  工作結束；要重送就再建一張新的寄件單（`MerchantTradeNo` 綁在託運單上）。
- 沒有確定結果（`ambiguous`）或連不上（`retryable`）→ 記下 `last_error`，`needs_query` 在
  「可能已經送到綠界」時保持為真（`ambiguous`，或這次本來就先查詢），然後拋出，由背景工作依退避
  重試。
- 查詢本身的錯誤（`safe_query`）一律當成 `retryable`，不會把寄件單記成失敗（審查 I-1）。
- 重試用完仍停在 `requested`＋`needs_query` 的，由貨態查詢的補救（`poll`）只查詢、不建立。
- 建單途中被作廢、或已被補救查詢記成失敗（審查 T15 M-5），而綠界已成立：託運單記下綠界的編號，
  `last_error` 提醒到綠界後台取消（狀態不變）。
綠界的呼叫一律在交易外；`MerchantTradeNo` 由託運單 id 決定，重送永遠用同一個。
"""

import uuid
from dataclasses import dataclass, replace
from typing import Any

from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.channels.entity import ChannelOrderRow
from src.modules.erp.sales.entity import SalesOrderRow
from src.modules.logistics import consignments, order_ref
from src.modules.logistics.adapters.base import ConsignmentCreated, ConsignmentIn, StatusEvent
from src.modules.logistics.consignments import AUDIT_TARGET, WRITE, _bump, load_consignment
from src.modules.logistics.entity import MODULE, ConsignmentRow, LogisticsAccountRow
from src.modules.logistics.providers.ecpay import codes
from src.modules.logistics.providers.ecpay.adapter import EcpayAccount, EcpayLogisticsAdapter
from src.modules.logistics.providers.ecpay.client import EcpayLogisticsError
from src.platform import audit, commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext

KIND = "logistics.create_consignment"
MAX_ATTEMPTS = 8
BEGIN = "consignment.begin_create"
RECORD_CREATED = "consignment.record_created"
RECORD_ERROR = "consignment.record_create_error"
CREATED_CODE = "created"
FAILED_CODE = "create_failed"
ERROR_MAX = 500
GOODS_NAME_FALLBACK = "商品"
VOIDED_BUT_CREATED = "綠界已建立這張寄件單，作廢不會取消綠界的訂單，請到綠界後台取消"
# 補救查詢記成失敗之後，延遲的建單工作才把綠界的結果送回來（審查 T15 M-5）
FAILED_BUT_CREATED = "這張寄件單已記為建立失敗，但綠界其實已建立；請到綠界後台取消，以免重複寄送"

commands.register_production(
    MODULE,
    Command(BEGIN, WRITE, "system", allow_system=True, label="送出超商寄件單"),
    Command(RECORD_CREATED, WRITE, "system", allow_system=True, label="記錄寄件單建立結果"),
    Command(RECORD_ERROR, WRITE, "system", allow_system=True, label="記錄寄件單建立失敗"),
)


def enqueue(ctx: CommandContext, consignment_id: uuid.UUID) -> None:
    jobs.enqueue(
        ctx, KIND, {"consignment_id": str(consignment_id)}, dedup_key=f"{KIND}:{consignment_id}"
    )


@dataclass(frozen=True)
class _Prior:
    status: str
    needs_query: bool
    attempts: int


# --- 第 2 步：讀出呼叫綠界需要的資料 ------------------------------------------------------


def _goods_name(unified: dict[str, Any]) -> str:
    """商品名稱：第一個品項的名稱，多個品項時加「等 N 項」（綠界的長度與符號限制在轉接器處理）。"""
    lines = [ln for ln in unified.get("lines") or [] if isinstance(ln, dict)]
    first = str((lines[0].get("name") if lines else "") or GOODS_NAME_FALLBACK).strip()
    return f"{first} 等 {len(lines)} 項" if len(lines) > 1 else first


def load_inputs(
    db: Session, settings: Settings, row: ConsignmentRow
) -> tuple[EcpayAccount, ConsignmentIn]:
    """託運單 → 綠界的物流帳號（含憑證）與建單內容。物流帳號或憑證不見了 409（記成失敗）。"""
    if row.logistics_account_id is None:
        raise Problem(409, "logistics_not_configured", "寄件單沒有對應的物流帳號")
    account_row = db.get(
        LogisticsAccountRow, {"workspace_id": row.workspace_id, "id": row.logistics_account_id}
    )
    if account_row is None:
        raise Problem(409, "logistics_not_configured", "寄件單的物流帳號已不存在")
    account = EcpayAccount.load(db, settings, account_row)
    channel = (
        db.get(ChannelOrderRow, {"workspace_id": row.workspace_id, "id": row.channel_order_id})
        if row.channel_order_id is not None
        else None
    )
    unified: dict[str, Any] = (channel.unified if channel is not None else None) or {}
    recipient = unified.get("recipient") or {}
    amount = (unified.get("amounts") or {}).get("order_total")
    c = ConsignmentIn(
        merchant_trade_no=row.merchant_trade_no or "",
        service=row.service,
        sub_type=codes.sub_type_for(row.carrier, row.service),
        receiver_name=str(recipient.get("name") or "").strip(),
        receiver_phone=str(recipient.get("phone") or "").strip(),
        receiver_address=None,
        cvs_store_id=(row.cvs_store or {}).get("store_id"),
        goods_amount=amount if isinstance(amount, int) else 0,
        cod_amount=row.cod_amount,
        goods_name=_goods_name(unified),
    )
    return account, c


# --- 第 1、3 步與失敗：系統命令 ------------------------------------------------------------


def _begin(job: jobs.JobContext, company_id: uuid.UUID, cid: uuid.UUID) -> _Prior | None:
    seen: list[_Prior] = []

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_consignment(ctx, cid, lock=True)
        seen.append(_Prior(row.status, row.needs_query, row.attempts))
        if row.status == "requested":
            row.needs_query = True
            row.attempts += 1
            _bump(ctx, row)
        return str(row.id)

    result = job.run_system(
        company_id=company_id,
        action=BEGIN,
        handler=handler,
        payload={"consignment_id": str(cid), "attempt": job.job.attempts},
        key=f"consignment_try:{cid}:{job.job.attempts}",
    )
    if result.replayed or not seen:
        # 同一次嘗試已經標記過（不會發生在正常的工作流程）：保守地先查詢
        return _Prior("requested", True, 1)
    return seen[0]


def record_error(
    job: jobs.JobContext,
    company_id: uuid.UUID,
    cid: uuid.UUID,
    message: str,
    *,
    failed: bool,
    needs_query: bool,
    key: str | None = None,
) -> None:
    """`consignment.record_create_error`：還是 `requested` 時記下錯誤；`failed` 時結案為失敗。"""
    text = message[:ERROR_MAX]

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_consignment(ctx, cid, lock=True)
        if row.status != "requested":
            return str(row.id)
        row.last_error = text
        if failed:
            row.status = "failed"
            row.needs_query = False
            consignments.add_event(
                ctx, row, StatusEvent(None, FAILED_CODE, "failed", ctx.now, text), "manual"
            )
            audit.note(
                ctx,
                target_kind=AUDIT_TARGET,
                target_id=str(row.id),
                changes={"status": {"from": "requested", "to": "failed"}},
            )
        else:
            row.needs_query = needs_query
        _bump(ctx, row)
        return str(row.id)

    job.run_system(
        company_id=company_id,
        action=RECORD_ERROR,
        handler=handler,
        payload={"consignment_id": str(cid), "failed": failed},
        key=key or f"consignment_error:{cid}:{job.job.attempts}",
    )


def _set_stock_attention(ctx: CommandContext, row: ConsignmentRow, problem: Problem) -> None:
    """出貨時庫存不足：平台訂單設待處理 `stock_insufficient`（`params` 是子專案 2 的 detail）。"""
    if row.channel_order_id is None:
        return
    channel = ctx.db.get(
        ChannelOrderRow,
        {"workspace_id": row.workspace_id, "id": row.channel_order_id},
        with_for_update=True,
    )
    if channel is None:
        return
    channel.attention = "stock_insufficient"
    channel.attention_params = dict(problem.detail) if isinstance(problem.detail, dict) else {}
    channel.row_version += 1
    channel.updated_at = ctx.now
    ctx.db.add(channel)


def ship_consignment(ctx: CommandContext, row: ConsignmentRow, tracking: str) -> bool:
    """以寄貨編號出貨（SAVEPOINT 內；規則見模組說明第 3 步），成功時把出貨單寫回託運單並發
    `consignment.tracking_attached`。回傳是否已出貨。"""
    if row.sales_order_id is None or row.shipment_id is not None:
        return False
    order = ctx.db.get(SalesOrderRow, {"workspace_id": row.workspace_id, "id": row.sales_order_id})
    channel = (
        ctx.db.get(ChannelOrderRow, {"workspace_id": row.workspace_id, "id": row.channel_order_id})
        if row.channel_order_id is not None
        else None
    )
    resolved = order_ref.ResolvedOrder(
        channel_order_id=row.channel_order_id,
        sales_order_id=row.sales_order_id,
        shipment_id=None,
        sales_doc_no=order.doc_no if order is not None else "",
    )
    ctx.db.flush()
    savepoint = ctx.db.begin_nested()
    try:
        shipment_id = consignments.ship(ctx, resolved, channel, row.carrier, tracking)
        ctx.db.flush()
    except Problem as exc:
        savepoint.rollback()
        if not 400 <= exc.status < 500:
            raise
        row.last_error = exc.message[:ERROR_MAX]
        if exc.code == "stock_insufficient":
            _set_stock_attention(ctx, row, exc)
        _bump(ctx, row)
        return False
    except BaseException:
        savepoint.rollback()
        raise
    savepoint.commit()
    row.shipment_id = shipment_id
    row.last_error = None
    _bump(ctx, row)
    ctx.db.flush()
    consignments.emit_attached(ctx, row, tracking)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"shipment_id": {"from": None, "to": str(shipment_id)}},
    )
    return True


def ship_tracking(created: ConsignmentCreated) -> str | None:
    """出貨單上的單號：寄貨編號（超商的代碼）；沒有時用託運單號（B2C 的 ShipmentNo）。"""
    return created.cvs_payment_no or created.tracking_number


def _keep_voided(ctx: CommandContext, row: ConsignmentRow, created: ConsignmentCreated) -> None:
    """建單途中被作廢（審查 M-1）或已被補救查詢記成失敗（審查 T15 M-5：工作積壓時，補救查詢
    在綠界還沒成立前查無資料而記成失敗，延遲的建單工作才成立），綠界卻已成立：在託運單記下綠界
    的物流交易編號與單號，`last_error` 提醒到綠界後台取消；狀態與出貨不變（不自動出貨）。之後的
    貨態通知找得到這張託運單，照常回 `1|OK` 並記下貨態，不會一直重試：作廢是終結狀態不再改變；
    記成失敗的，綠界那張是真的寄件單，貨態照 `entity.advances` 往前推進（沒有取消而真的寄出時，
    畫面看得到實際的貨態）。"""
    if row.provider_ref is not None or created.provider_ref is None:
        return
    row.provider_ref = created.provider_ref
    row.tracking_number = created.tracking_number
    row.cvs_payment_no = created.cvs_payment_no
    row.needs_query = False
    row.last_error = VOIDED_BUT_CREATED if row.status == "void" else FAILED_BUT_CREATED
    _bump(ctx, row)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"provider_ref": {"from": None, "to": row.provider_ref}},
    )


def record_created(
    job: jobs.JobContext, company_id: uuid.UUID, cid: uuid.UUID, created: ConsignmentCreated
) -> None:
    """`consignment.record_created`（收據 key `consignment_created:{id}`；建單工作與貨態查詢的
    補救共用，內容相同時回放）。"""

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_consignment(ctx, cid, lock=True)
        if row.status in ("void", "failed"):
            _keep_voided(ctx, row, created)
            return str(row.id)
        if row.status != "requested":
            return str(row.id)
        row.status = "created"
        row.provider_ref = created.provider_ref
        row.tracking_number = created.tracking_number
        row.cvs_payment_no = created.cvs_payment_no
        row.needs_query = False
        row.last_error = None
        _bump(ctx, row)
        ctx.db.flush()
        consignments.add_event(
            ctx,
            row,
            StatusEvent(created.provider_ref, CREATED_CODE, "created", ctx.now, None),
            "poll",
        )
        audit.note(
            ctx,
            target_kind=AUDIT_TARGET,
            target_id=str(row.id),
            changes={
                "status": {"from": "requested", "to": "created"},
                "tracking_number": {"from": None, "to": row.tracking_number},
            },
        )
        tracking = ship_tracking(created)
        if tracking:
            ship_consignment(ctx, row, tracking)
        return str(row.id)

    job.run_system(
        company_id=company_id,
        action=RECORD_CREATED,
        handler=handler,
        payload={"consignment_id": str(cid)},
        key=f"consignment_created:{cid}",
    )


# --- 工作 ---------------------------------------------------------------------------------


def _with_tracking(
    adapter: EcpayLogisticsAdapter, account: EcpayAccount, trade_no: str, got: ConsignmentCreated
) -> ConsignmentCreated:
    """建單回來沒有單號（B2C）時再查一次補上；查詢失敗就照原樣（之後由貨態查詢補）。"""
    if got.tracking_number:
        return got
    try:
        found = adapter.query(account, trade_no)
    except EcpayLogisticsError:
        return got
    if found is None or not found.tracking_number:
        return got
    return replace(
        got,
        tracking_number=found.tracking_number,
        cvs_payment_no=got.cvs_payment_no or found.cvs_payment_no,
    )


def safe_query(
    adapter: EcpayLogisticsAdapter, account: EcpayAccount, trade_no: str
) -> ConsignmentCreated | None:
    """以 `MerchantTradeNo` 查詢；只有綠界明確回「查無資料」（`0|…`）才是 None。查詢本身的任何
    錯誤（連不上、看不懂、HTTP 4xx、檢查碼不符）一律轉成 `retryable`：查不清楚不能當成建單被拒，
    否則前一次其實已經成立的寄件單會被標成失敗，重送後綠界就有兩張（審查 I-1）。"""
    try:
        return adapter.query(account, trade_no)
    except EcpayLogisticsError as exc:
        raise EcpayLogisticsError("retryable", exc.code, exc.message) from None


def _call(
    adapter: EcpayLogisticsAdapter, account: EcpayAccount, c: ConsignmentIn, query_first: bool
) -> ConsignmentCreated:
    trade_no = c.merchant_trade_no
    created = safe_query(adapter, account, trade_no) if query_first else None
    if created is None:
        try:
            created = adapter.create(account, c)
        except EcpayLogisticsError as exc:
            if exc.kind != "rejected" or not query_first:
                raise
            # 之前送出過而沒有確定結果：被拒絕可能是因為前一次其實已經成立，先再查一次；
            # 只有再查詢明確查無資料時，才照綠界的拒絕記成失敗
            created = safe_query(adapter, account, trade_no)
            if created is None:
                raise
    return _with_tracking(adapter, account, trade_no, created)


def run(job: jobs.JobContext) -> None:
    cid = uuid.UUID(str(job.job.payload["consignment_id"]))
    company_id = job.job.company_id
    if company_id is None:
        raise RuntimeError("建立寄件單的工作沒有公司")
    prior = _begin(job, company_id, cid)
    if prior is None or prior.status != "requested":
        return
    query_first = prior.needs_query and prior.attempts > 0
    try:
        with Session(job.engine, expire_on_commit=False) as db:
            row = db.get(ConsignmentRow, {"workspace_id": company_id, "id": cid})
            if row is None:
                return
            account, c = load_inputs(db, job.settings, row)
            db.rollback()
        created = _call(EcpayLogisticsAdapter(job.settings), account, c, query_first)
    except EcpayLogisticsError as exc:
        if exc.kind == "rejected":
            record_error(job, company_id, cid, exc.message, failed=True, needs_query=False)
            return
        record_error(
            job,
            company_id,
            cid,
            exc.message,
            failed=False,
            needs_query=query_first or exc.kind == "ambiguous",
        )
        raise
    except Problem as exc:
        if not 400 <= exc.status < 500:
            raise
        record_error(job, company_id, cid, exc.message, failed=True, needs_query=False)
        return
    record_created(job, company_id, cid, created)


jobs.register_kind(KIND, run, max_attempts=MAX_ATTEMPTS)
