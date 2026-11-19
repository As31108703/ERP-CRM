"""貨態查詢補漏（細部設計 §5.10，子專案 5 Task 15）：排程 `logistics.poll_tracking` 每 6 小時。

對每個綠界物流帳號（有 `status_poll` 能力、已設定憑證；暫停的帳號照樣查，貨還在路上），
查詢它的未結案託運單（狀態不是終結狀態、`created_at` 在 30 天內）：
- 已有物流交易編號的 → `adapter.poll_status`；查詢 API 沒有貨態時間，`occurred_at` 是查詢當下，
  所以**代碼與這張託運單最新一筆貨態相同時略過**（否則每次查詢都多一筆貨態）。其他的逐筆
  `run_system(action="consignment.apply_status", key=f"poll:{consignment_id}:{code}:
  {occurred_at:%Y%m%d%H%M%S}")`。
- 已建立而還沒有寄貨編號的（綠界 B2C 的 `ShipmentNo` 要以查詢取得）→ `adapter.query`，查到就以
  `consignment.fill_tracking`（system，「補上寄件單號」）寫上單號並出貨（同建單的出貨規則）。
- 查過的託運單以 `consignment.record_polled`（system，「記錄貨態查詢時間」）更新
  `last_polled_at`。
- 補救（`sweep_stuck`）：停在 `requested`＋`needs_query` 超過 2 小時的寄件單只查詢、不建立：查到就
  記錄建立結果並出貨，綠界明確查無資料就記成失敗，查詢錯誤就留到下一輪。
- 每個帳號一次最多 200 張，最久沒查過的先查（`last_polled_at` 空的最先），超過的下一輪輪到；
  一張託運單補單號的查詢失敗只略過那一張。
呼叫綠界一律在交易外（讀取的交易先結束）。一個帳號查詢失敗（連不上、憑證錯）只略過那個帳號；
一家公司停用物流模組時，那家公司的寫入回 403，同樣略過。
"""

import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import func, select
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.logistics import consignments, create_job
from src.modules.logistics.adapters.base import (
    ConsignmentCreated,
    StatusEvent,
    find_logistics_adapter,
    has_capability,
)
from src.modules.logistics.consignments import AUDIT_TARGET, WRITE, _bump, load_consignment
from src.modules.logistics.entity import (
    MODULE,
    STATUS_POLL_EVERY,
    TERMINAL,
    ConsignmentEventRow,
    ConsignmentRow,
    LogisticsAccountRow,
)
from src.modules.logistics.providers.ecpay.adapter import (
    PROVIDER,
    EcpayAccount,
    EcpayLogisticsAdapter,
)
from src.modules.logistics.providers.ecpay.client import EcpayLogisticsError
from src.platform import audit, commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext

KIND = "logistics.poll_tracking"
EVERY = STATUS_POLL_EVERY
WINDOW = timedelta(days=30)
# 一個帳號一次最多查這麼多張（綠界呼叫太頻繁會被暫停 30 分鐘）；最久沒查的先查，超過的下一輪輪到
PER_ACCOUNT_MAX = 200
# 建立中的寄件單停在「需要先查詢」超過這麼久（建單工作已不再重試）→ 只查詢的補救
STUCK_AFTER = timedelta(hours=2)
STUCK_MAX = 50
MSG_NOT_FOUND = "綠界沒有這張寄件單（建立時沒有成功），請重新建立寄件單"
RECORD_POLLED = "consignment.record_polled"
FILL_TRACKING = "consignment.fill_tracking"
# 還不需要查貨態的狀態（還沒向綠界建立）
_NOT_YET = frozenset({"requested", "failed"})

commands.register_production(
    MODULE,
    Command(RECORD_POLLED, WRITE, "system", allow_system=True, label="記錄貨態查詢時間"),
    Command(FILL_TRACKING, WRITE, "system", allow_system=True, label="補上寄件單號"),
)


def _accounts(db: Session) -> list[LogisticsAccountRow]:
    adapter = find_logistics_adapter(PROVIDER)
    if not has_capability(adapter, "status_poll"):
        return []
    return list(
        db.execute(
            select(LogisticsAccountRow)
            .where(LogisticsAccountRow.provider == PROVIDER)
            .order_by(LogisticsAccountRow.workspace_id, LogisticsAccountRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )


def _open(db: Session, account: LogisticsAccountRow, since: Any) -> list[ConsignmentRow]:
    return list(
        db.execute(
            select(ConsignmentRow)
            .where(
                ConsignmentRow.workspace_id == account.workspace_id,
                ConsignmentRow.logistics_account_id == account.id,
                ConsignmentRow.status.not_in(TERMINAL | _NOT_YET),  # type: ignore[attr-defined]
                ConsignmentRow.created_at >= since,  # type: ignore[operator]
            )
            .order_by(
                ConsignmentRow.last_polled_at.asc().nulls_first(),  # type: ignore[union-attr]
                ConsignmentRow.created_at,
                ConsignmentRow.id,
            )
            .limit(PER_ACCOUNT_MAX)
        ).scalars()
    )


def latest_codes(
    db: Session, company_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """每張託運單最新一筆貨態的代碼（依發生時間，再依寫入順序）。"""
    if not ids:
        return {}
    ranked = (
        select(
            ConsignmentEventRow.consignment_id,
            ConsignmentEventRow.provider_status_code,
            func.row_number()
            .over(
                partition_by=ConsignmentEventRow.consignment_id,
                order_by=(
                    ConsignmentEventRow.occurred_at.desc(),  # type: ignore[attr-defined]
                    ConsignmentEventRow.id.desc(),  # type: ignore[union-attr]
                ),
            )
            .label("n"),
        )
        .where(
            ConsignmentEventRow.workspace_id == company_id,
            ConsignmentEventRow.consignment_id.in_(ids),  # type: ignore[attr-defined]
        )
        .subquery()
    )
    rows = db.execute(
        select(ranked.c.consignment_id, ranked.c.provider_status_code).where(ranked.c.n == 1)
    ).all()
    return {cid: code for cid, code in rows}


def _record_polled(
    job: jobs.JobContext, company_id: uuid.UUID, account_id: uuid.UUID, ids: list[uuid.UUID]
) -> None:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        for cid in ids:
            row = load_consignment(ctx, cid, lock=True)
            row.last_polled_at = ctx.now
            ctx.db.add(row)
        return str(len(ids))

    job.run_system(
        company_id=company_id,
        action=RECORD_POLLED,
        handler=handler,
        payload={"account_id": str(account_id), "consignment_ids": [str(i) for i in ids]},
        key=f"polled:{account_id}:{job.job.id}:{job.job.attempts}",
    )


def fill_tracking(
    job: jobs.JobContext, company_id: uuid.UUID, cid: uuid.UUID, found: ConsignmentCreated
) -> None:
    """寫上查詢到的單號並出貨（建單時沒有單號的 B2C 寄件單）。"""

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_consignment(ctx, cid, lock=True)
        if row.tracking_number is not None or row.status in TERMINAL:
            return str(row.id)
        row.tracking_number = found.tracking_number
        row.cvs_payment_no = row.cvs_payment_no or found.cvs_payment_no
        _bump(ctx, row)
        ctx.db.flush()
        audit.note(
            ctx,
            target_kind=AUDIT_TARGET,
            target_id=str(row.id),
            changes={"tracking_number": {"from": None, "to": row.tracking_number}},
        )
        tracking = create_job.ship_tracking(found)
        if tracking:
            create_job.ship_consignment(ctx, row, tracking)
        return str(row.id)

    job.run_system(
        company_id=company_id,
        action=FILL_TRACKING,
        handler=handler,
        payload={"consignment_id": str(cid), "tracking_number": found.tracking_number},
        key=f"fill_tracking:{cid}",
    )


def _apply(job: jobs.JobContext, company_id: uuid.UUID, cid: uuid.UUID, ev: StatusEvent) -> None:
    job.run_system(
        company_id=company_id,
        action=consignments.APPLY_STATUS,
        handler=consignments.apply_handler(cid, ev, "poll"),
        payload=consignments.status_payload(cid, ev, "poll"),
        key=f"poll:{cid}:{ev.provider_status_code}:{ev.occurred_at:%Y%m%d%H%M%S}",
    )


def poll_account(job: jobs.JobContext, adapter: EcpayLogisticsAdapter, account_id: Any) -> int:
    """查詢一個物流帳號的未結案託運單，回傳套用的貨態筆數。"""
    since = clock.utcnow() - WINDOW
    with Session(job.engine, expire_on_commit=False) as db:
        account_row = db.get(LogisticsAccountRow, account_id)
        if account_row is None:
            return 0
        rows = _open(db, account_row, since)
        if not rows:
            return 0
        latest = latest_codes(db, account_row.workspace_id, [r.id for r in rows])
        account = EcpayAccount.load(db, job.settings, account_row)
        # 讀到的列在交易結束後照樣要用（呼叫綠界），先從 session 拿出來，交易在呼叫前結束
        db.expunge_all()
        db.rollback()
    company_id = account_row.workspace_id
    by_ref = {r.provider_ref: r for r in rows if r.provider_ref}
    for row in rows:
        if row.tracking_number is None and row.merchant_trade_no:
            try:
                found = adapter.query(account, row.merchant_trade_no)
            except EcpayLogisticsError:
                # 一張查不到不影響同帳號的其他託運單（審查 M-2）
                continue
            if found is not None and found.tracking_number:
                fill_tracking(job, company_id, row.id, found)
    applied = 0
    for ev in adapter.poll_status(account, [r for r in rows if r.provider_ref]):
        row = by_ref.get(ev.provider_ref)
        if row is None or latest.get(row.id) == ev.provider_status_code:
            continue
        _apply(job, company_id, row.id, ev)
        applied += 1
    _record_polled(job, company_id, account_row.id, [r.id for r in rows])
    return applied


def sweep_stuck(job: jobs.JobContext, adapter: EcpayLogisticsAdapter, account_id: Any) -> int:
    """停在 `requested`＋`needs_query`、超過 `STUCK_AFTER` 沒有動靜的寄件單（建單工作的重試
    已用完）：只查詢、不建立（審查 I-2）。查到 → `record_created`（與建單工作同一個收據
    key，同樣出貨）；綠界明確回查無資料（`0|`）→ 記成失敗（可以重新建立）；查詢錯誤 →
    不動，下一輪再查。回傳處理的張數。"""
    before = clock.utcnow() - STUCK_AFTER
    with Session(job.engine, expire_on_commit=False) as db:
        account_row = db.get(LogisticsAccountRow, account_id)
        if account_row is None:
            return 0
        rows = list(
            db.execute(
                select(ConsignmentRow)
                .where(
                    ConsignmentRow.workspace_id == account_row.workspace_id,
                    ConsignmentRow.logistics_account_id == account_row.id,
                    ConsignmentRow.status == "requested",
                    ConsignmentRow.needs_query.is_(True),  # type: ignore[attr-defined]
                    ConsignmentRow.updated_at < before,  # type: ignore[operator]
                )
                .order_by(ConsignmentRow.updated_at, ConsignmentRow.id)  # type: ignore[arg-type]
                .limit(STUCK_MAX)
            ).scalars()
        )
        if not rows:
            return 0
        account = EcpayAccount.load(db, job.settings, account_row)
        db.expunge_all()
        db.rollback()
    company_id = account_row.workspace_id
    done = 0
    for row in rows:
        if not row.merchant_trade_no:
            continue
        try:
            found = adapter.query(account, row.merchant_trade_no)
        except EcpayLogisticsError:
            continue
        if found is None:
            create_job.record_error(
                job,
                company_id,
                row.id,
                MSG_NOT_FOUND,
                failed=True,
                needs_query=False,
                key=f"consignment_sweep:{row.id}",
            )
        else:
            create_job.record_created(job, company_id, row.id, found)
        done += 1
    return done


def run(job: jobs.JobContext) -> None:
    with Session(job.engine) as db:
        ids = [(a.workspace_id, a.id) for a in _accounts(db)]
    if not ids:
        return
    adapter = EcpayLogisticsAdapter(job.settings)
    for company_id, account_id in ids:
        if job.lease_lost:
            return
        key = {"workspace_id": company_id, "id": account_id}
        try:
            sweep_stuck(job, adapter, key)
        except (EcpayLogisticsError, Problem):
            logger.info("logistics sweep skipped account {}", account_id)
        try:
            poll_account(job, adapter, key)
        except (EcpayLogisticsError, Problem):
            # 只記帳號 id；錯誤內容可能帶著綠界的原文
            logger.info("logistics poll skipped account {}", account_id)
        job.extend_lease()


jobs.register_kind(KIND, run, max_attempts=3)
jobs.schedule(KIND, every=EVERY)
