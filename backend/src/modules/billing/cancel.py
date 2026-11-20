"""停止訂閱與恢復訂閱（細部設計 §5.5.5、§5.5.6；命令由 Task 8 宣告，這裡實作）。

- `cancel(ctx, *, confirm_downloaded)`：老闆必須先下載完整資料匯出包並勾選「我已下載並保存
  完整資料」（`confirm_downloaded` 不是 True → 422 `download_confirm_required`）。
  - 付費中、試用中：記下 `cancel_requested_at = now`，本期（試用期）結束時由每日排程
    `billing.tick` 轉為 `cancelled`（唯讀 90 天後刪除）；這段期間照常使用。
  - 逾期、唯讀（沒有可以等的已付期間）：立即轉為 `cancelled`，唯讀到 `purge_after`（已有
    刪除日期時沿用，否則從現在起 90 天）。
  - 轉為 `cancelled` 時（這裡立即轉換，或每日排程在本期結束時轉換），尚未開始的期間（`period_start`
    在生效日當天或之後）未付的帳單由系統作廢（`void_future_bills` → `bills.withdraw`：營運公司的
    出貨單與電子發票依一般流程沖回，修正回合 1 I-2）。
  - 已停用、暫停或已刪除：409 `subscription_status`；已經申請過：409 `cancel_requested`。
- `resume(ctx)`：
  - 尚未生效（付費中或試用中、已申請停止）：取消申請，照常續用；
  - 停用中（`cancelled`）：繳費期限已過 `RESUME_GRACE_DAYS` 天的未付帳單已經過期，由系統作廢
    （同上；期限內的沿用，重複恢復不會每天作廢重開，T10 n-1），沒有未付帳單時再排入今天開始的
    新帳單（Task 9 的 `billing.issue_bill`，與選擇方案相同的期間與去重），付款後由 `apply_paid`
    恢復為付費中；今天的帳單已經有了時不重複開立。刪除日期在 `RESUME_GRACE_DAYS` 天內時延到
    現在起 `RESUME_GRACE_DAYS` 天（刪除日當天恢復也不會被刪，m-2），請在新的刪除日前付款。
  - 其他狀態：409 `subscription_status`。

訂閱的變動寫入公司稽核（`billing_subscription` 的前後值），狀態轉換另寫平台稽核
`billing.status_changed`（與每日排程相同）。
"""

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.billing import bills, subscription
from src.modules.billing.entity import (
    ACTIVE,
    CANCELLED,
    PAST_DUE,
    READ_ONLY,
    TRIALING,
    SubscriptionRow,
)
from src.platform import platform_audit
from src.platform.context import CommandContext

DOWNLOAD_CONFIRM_MESSAGE = "請先下載完整資料匯出包並勾選『我已下載並保存完整資料』"
STATUS_CHANGED = "billing.status_changed"
CANCEL_REQUESTED = "billing.cancel_requested"
CANCEL_WITHDRAWN = "billing.cancel_withdrawn"
RESUME_REQUESTED = "billing.resume_requested"
# 申請後等到本期（試用期）結束才停用
DEFERRED_STATUSES = (ACTIVE, TRIALING)
# 沒有可以等的已付期間，立即停用
IMMEDIATE_STATUSES = (PAST_DUE, READ_ONLY)
# 停用中恢復訂閱時，刪除日期至少留這幾天付款；繳費期限過了這麼多天的未付帳單才算過期
RESUME_GRACE_DAYS = 7
CANCEL_VOID_REASON = "停止訂閱：作廢尚未開始的期間的帳單"
STALE_VOID_REASON = "恢復訂閱：帳單的期間已過，改開新的帳單"

_OPEN_BILL = text("SELECT 1 FROM billing_bill WHERE company_id = :c AND status = 'open' LIMIT 1")


def can_cancel(row: SubscriptionRow) -> bool:
    """`cancel` 會接受的狀態：付費中、試用中（還沒申請過），或逾期、唯讀。"""
    if row.status in DEFERRED_STATUSES:
        return row.cancel_requested_at is None
    return row.status in IMMEDIATE_STATUSES


def can_resume(row: SubscriptionRow) -> bool:
    """`resume` 會接受的狀態：已申請停止、尚未生效，或停用中。"""
    if row.status in DEFERRED_STATUSES:
        return row.cancel_requested_at is not None
    return row.status == CANCELLED


def until(row: SubscriptionRow) -> dict[str, str] | None:
    """「方案與帳單」顯示的到期日 `{label, value}`（value 是 ISO 時刻）：試用中是試用結束、
    停止訂閱或唯讀是資料保留到（刪除日）、其他是這一期結束；沒有日期時 None。"""
    if row.status == TRIALING:
        label, value = "試用到", row.trial_ends_at
    elif row.status in (CANCELLED, READ_ONLY):
        label, value = "資料保留到", row.purge_after
    else:
        label, value = "這一期到", row.current_period_end
    return {"label": label, "value": clock.iso(value)} if value is not None else None


def flags(row: SubscriptionRow) -> dict[str, Any]:
    """`GET /billing` 的 `subscription` 另帶的欄位：可以停止、恢復訂閱與到期日（畫面照用，不自己
    依狀態推導，final wave B5）。"""
    return {"can_cancel": can_cancel(row), "can_resume": can_resume(row), "until": until(row)}


def _locked(ctx: CommandContext) -> SubscriptionRow:
    company_id = ctx.require_workspace().id
    # 鎖序「帳單 → 訂閱」，與付款相同（最終審查 m-1）
    bills.lock_open(ctx.db, company_id)
    row = subscription.lock(ctx.db, company_id)
    if row is None:
        raise subscription.no_subscription()
    return row


def _touch(ctx: CommandContext, row: SubscriptionRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()


def void_future_bills(
    db: Session, company_id: uuid.UUID, effective: date, now: datetime
) -> list[uuid.UUID]:
    """轉為停用時：作廢期間在生效日 `effective`（台北日期）當天或之後的未付帳單（I-2）。"""
    return bills.withdraw_open(db, company_id, reason=CANCEL_VOID_REASON, now=now, since=effective)


def cancel(ctx: CommandContext, *, confirm_downloaded: Any) -> str:
    """命令 `billing.cancel`（唯讀時也可以執行）。"""
    if confirm_downloaded is not True:
        raise Problem(422, "download_confirm_required", DOWNLOAD_CONFIRM_MESSAGE)
    row = _locked(ctx)
    company_id = row.company_id
    if row.status in DEFERRED_STATUSES:
        if row.cancel_requested_at is not None:
            raise Problem(409, "cancel_requested", "已經申請停止訂閱")
        row.cancel_requested_at = ctx.now
        _touch(ctx, row)
        platform_audit.record(
            ctx.db, action=CANCEL_REQUESTED, company_id=company_id, detail={}, at=ctx.now
        )
        return str(company_id)
    if row.status in IMMEDIATE_STATUSES:
        before = row.status
        row.status = CANCELLED
        row.read_only_reason = "cancelled"
        row.cancel_requested_at = ctx.now
        deadline = row.purge_after or ctx.now + timedelta(
            days=subscription.CANCELLED_READ_ONLY_DAYS
        )
        row.read_only_until = row.purge_after = deadline
        _touch(ctx, row)
        void_future_bills(ctx.db, company_id, subscription.taipei_date(ctx.now), ctx.now)
        platform_audit.record(
            ctx.db,
            action=STATUS_CHANGED,
            company_id=company_id,
            detail={"from": before, "to": CANCELLED},
            at=ctx.now,
        )
        return str(company_id)
    raise Problem(409, "subscription_status", "這家公司已經停止訂閱或暫停使用")


def resume(ctx: CommandContext) -> str:
    """命令 `billing.resume`（唯讀時也可以執行）。"""
    row = _locked(ctx)
    company_id = row.company_id
    if row.status in DEFERRED_STATUSES and row.cancel_requested_at is not None:
        row.cancel_requested_at = None
        _touch(ctx, row)
        platform_audit.record(
            ctx.db, action=CANCEL_WITHDRAWN, company_id=company_id, detail={}, at=ctx.now
        )
        return str(company_id)
    if row.status == CANCELLED:
        today = subscription.taipei_date(ctx.now)
        # 繳費期限（`due_date = period_start`）過了 `RESUME_GRACE_DAYS` 天的未付帳單才算過期：
        # 恢復訂閱後沒付款、隔天又按一次，沿用同一張帳單，不會每天作廢再重開（T10 n-1）
        stale = bills.withdraw_open(
            ctx.db,
            company_id,
            reason=STALE_VOID_REASON,
            now=ctx.now,
            before=today - timedelta(days=RESUME_GRACE_DAYS),
        )
        ctx.db.flush()
        if ctx.db.execute(_OPEN_BILL, {"c": company_id}).first() is None:
            subscription.enqueue_bill(ctx.db, company_id, today, ctx.now)
        grace = ctx.now + timedelta(days=RESUME_GRACE_DAYS)
        if row.purge_after is not None and row.purge_after < grace:
            row.read_only_until = row.purge_after = grace
            _touch(ctx, row)
        platform_audit.record(
            ctx.db,
            action=RESUME_REQUESTED,
            company_id=company_id,
            detail={"voided_bills": [str(b) for b in stale]},
            at=ctx.now,
        )
        return str(company_id)
    raise Problem(409, "subscription_status", "目前沒有可以恢復的停止訂閱")
