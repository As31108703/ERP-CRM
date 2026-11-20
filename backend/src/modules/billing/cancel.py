"""停止訂閱與恢復訂閱（細部設計 §5.5.5、§5.5.6；命令由 Task 8 宣告，這裡實作）。

- `cancel(ctx, *, confirm_downloaded)`：老闆必須先下載完整資料匯出包並勾選「我已下載並保存
  完整資料」（`confirm_downloaded` 不是 True → 422 `download_confirm_required`）。
  - 付費中、試用中：記下 `cancel_requested_at = now`，本期（試用期）結束時由每日排程
    `billing.tick` 轉為 `cancelled`（唯讀 90 天後刪除）；這段期間照常使用。
  - 逾期、唯讀（沒有可以等的已付期間）：立即轉為 `cancelled`，唯讀到 `purge_after`（已有
    刪除日期時沿用，否則從現在起 90 天）。
  - 已停用、暫停或已刪除：409 `subscription_status`；已經申請過：409 `cancel_requested`。
- `resume(ctx)`：
  - 尚未生效（付費中或試用中、已申請停止）：取消申請，照常續用；
  - 停用中（`cancelled`）：排入新帳單（Task 9 的 `billing.issue_bill`，與選擇方案相同的期間與
    去重），付款後由 `apply_paid` 恢復為付費中；已有待付款的帳單時不重複開立。
  - 其他狀態：409 `subscription_status`。

訂閱的變動寫入公司稽核（`billing_subscription` 的前後值），狀態轉換另寫平台稽核
`billing.status_changed`（與每日排程相同）。
"""

from datetime import timedelta
from typing import Any

from sqlalchemy import text

from src.core.problem import Problem
from src.modules.billing import subscription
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

_OPEN_BILL = text("SELECT 1 FROM billing_bill WHERE company_id = :c AND status = 'open' LIMIT 1")


def _locked(ctx: CommandContext) -> SubscriptionRow:
    row = subscription.lock(ctx.db, ctx.require_workspace().id)
    if row is None:
        raise subscription.no_subscription()
    return row


def _touch(ctx: CommandContext, row: SubscriptionRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()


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
        if ctx.db.execute(_OPEN_BILL, {"c": company_id}).first() is None:
            subscription.enqueue_bill(
                ctx.db, company_id, subscription.taipei_date(ctx.now), ctx.now
            )
        platform_audit.record(
            ctx.db, action=RESUME_REQUESTED, company_id=company_id, detail={}, at=ctx.now
        )
        return str(company_id)
    raise Problem(409, "subscription_status", "目前沒有可以恢復的停止訂閱")
