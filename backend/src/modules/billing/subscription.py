"""訂閱（`billing_subscription`，細部設計 §5.5.2）：試用、方案限制來源、選擇方案與狀態轉換規則。

**啟用條件（preflight R-6）**：只有雲端正式模式、而且設定了 `APP__BILLING__OPERATOR_COMPANY_ID`
時才啟用（`billing_active`）。沒有啟用時新公司不建立訂閱列、`limits_for` 回 None，地基與
子專案 2–5 的行為不變。營運公司自己永遠回 None（不會進入試用或唯讀）。

- 試用：建立公司的掛鉤 `"billing.trial"`（只在啟用時執行）寫入 `trialing`、`plan_code="trial"`、
  `trial_ends_at = 建立時間 + 30 天`，`created_by` 是建立公司的帳號（建立當下唯一的成員，R-7）。
- 建立前檢查 `check_trial_quota`：同一個帳號建立、仍在試用中的公司已有 3 家時 409 trial_limit。
- `limits_for`：方案限制來源（`limits.register_source("cloud", …)`）。管線每個正式模式的讀取與
  寫入都會呼叫（同一個請求內由 `limits.resolve` 快取），所以只做一次查詢（訂閱 JOIN 方案）。
- `choose_plan`：試用、唯讀、停用中選方案時立即排入開帳單（Task 9 的平台工作
  `billing.issue_bill`，R-21；`dedup_key = bill:{公司}:{本期開始日}`，同一天重複點選只排一筆，
  工作執行時才讀 `pending_*`）；付費中或逾期時寫 `pending_*`，下一期生效。
- 帳單的期間（Task 9）：`next_bill_start`、`bill_terms`；期間從台北午夜開始（`taipei_midnight`）。
- `apply_paid`：帳單已付的效果（preflight R-22，沖帳與平台後台的人工登記共用）。
- `step`：每日排程（`tick.py`）的狀態轉換規則（細部設計 §5.5.2 的圖），一次轉換一步。
- `register_paid_check`：「下一期已付帳單的條件」（`PaidTerms`，Task 9 依 `billing_bill` 登記）；
  換期照帳單的方案、週期、人數與期間套用（`apply_paid`），沒有登記或沒有已付帳單時視為未付。
- 有待付款的帳單時不能選方案（409 `bill_open`）。
"""

import calendar
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.billing import plans
from src.modules.billing.entity import (
    ACTIVE,
    CANCELLED,
    CLOSED,
    CYCLE_LABELS,
    CYCLES,
    MONTHLY,
    PAST_DUE,
    READ_ONLY,
    READ_ONLY_STATUSES,
    SUSPENDED,
    TAX_ID_RELEASED,
    TRIALING,
    YEARLY,
    SubscriptionRow,
)
from src.modules.company import hooks
from src.platform import commands, events, jobs, limits
from src.platform.commands import Command
from src.platform.context import CommandContext, WorkspaceRow

TRIAL_DAYS = 30
GRACE_DAYS = 14
CANCELLED_READ_ONLY_DAYS = 90
MAX_TRIALS_PER_ACCOUNT = 3

HOOK_NAME = "billing.trial"
PRECHECK_NAME = "billing.trial_quota"
MODULE = "billing"
MANAGE = "billing:manage"
CHOOSE_PLAN = "billing.choose_plan"
CANCEL = "billing.cancel"
RESUME = "billing.resume"
STATUS_CHANGE = "billing.status_change"
# Task 9 的開帳單工作（平台工作，`company_id` 為空；R-21）
ISSUE_BILL = "billing.issue_bill"
EXTRA_SEATS_MAX = 1000

TRIAL_LIMIT_MESSAGE = "每個帳號同時最多 3 家試用中的公司。請先為其中一家選擇方案，或停止不用的試用"

commands.register_production(
    MODULE,
    Command(
        CHOOSE_PLAN,
        MANAGE,
        "update",
        label="選擇方案",
        cloud_only=True,
        allowed_when_read_only=True,
    ),
    # 停止與恢復訂閱（實作在 `cancel.py`）；唯讀時也要能停止或恢復（`limits.READ_ONLY_REQUIRED`）
    Command(
        CANCEL, MANAGE, "update", label="停止訂閱", cloud_only=True, allowed_when_read_only=True
    ),
    Command(
        RESUME, MANAGE, "update", label="恢復訂閱", cloud_only=True, allowed_when_read_only=True
    ),
    # 每日排程的狀態轉換，以系統身分在該公司留一筆稽核紀錄
    Command(
        STATUS_CHANGE,
        MANAGE,
        "system",
        label="方案狀態變更",
        cloud_only=True,
        allow_system=True,
        allowed_when_read_only=True,
    ),
)


# --- 啟用條件 --------------------------------------------------------------------------


def billing_active(settings: Settings) -> bool:
    """雲端正式模式而且設定了營運公司（preflight R-6）。"""
    return (
        settings.app.mode == "production"
        and settings.app.deployment == "cloud"
        and settings.app.billing.operator_company_id is not None
    )


def is_operator(settings: Settings, company_id: uuid.UUID) -> bool:
    return settings.app.billing.operator_company_id == company_id


# --- 試用 ------------------------------------------------------------------------------

_CREATOR = text(
    "SELECT account_id FROM membership WHERE company_id = :c ORDER BY joined_at LIMIT 1"
)


def _start_trial(db: Session, company: WorkspaceRow, now: datetime) -> None:
    """建立公司的掛鉤：開始 30 天試用。建立者是建立當下唯一的成員（R-7）。"""
    creator = db.execute(_CREATOR, {"c": company.id}).scalar()
    db.add(
        SubscriptionRow(
            company_id=company.id,
            plan_code=plans.TRIAL,
            cycle=MONTHLY,
            status=TRIALING,
            created_by=creator,
            trial_ends_at=now + timedelta(days=TRIAL_DAYS),
            updated_at=now,
        )
    )


# 同一個帳號並行建立公司時依序檢查（交易鎖，與自架版單一公司的鎖不同號）
_TRIAL_QUOTA_LOCK = 7312
_TRIALS_OF = text(
    "SELECT count(*) FROM billing_subscription WHERE created_by = :a AND status = 'trialing'"
)


def check_trial_quota(db: Session, account_id: uuid.UUID) -> None:
    """帳號建立、仍在試用中的公司已有 3 家時 409 trial_limit。"""
    db.execute(
        text("SELECT pg_advisory_xact_lock(:k, hashtext(:a))"),
        {"k": _TRIAL_QUOTA_LOCK, "a": str(account_id)},
    )
    count = int(db.execute(_TRIALS_OF, {"a": account_id}).scalar_one())
    if count >= MAX_TRIALS_PER_ACCOUNT:
        raise Problem(409, "trial_limit", TRIAL_LIMIT_MESSAGE)


def _trial_precheck(db: Session, settings: Settings, account_id: uuid.UUID) -> None:
    if billing_active(settings):
        check_trial_quota(db, account_id)


hooks.register(HOOK_NAME, _start_trial, applies=billing_active)
hooks.register_precheck(PRECHECK_NAME, _trial_precheck)


def _paying(db: Session, company_id: uuid.UUID) -> bool:
    """付費中（`active`）的公司：寄邀請信不受收件人的全域額度限制（計畫裁定 19）。沒有訂閱列
    （未啟用方案與帳單）時 False。"""
    status = db.execute(
        text("SELECT status FROM billing_subscription WHERE company_id = :c"), {"c": company_id}
    ).scalar()
    return status == ACTIVE


hooks.register_paying(_paying)


# --- 限制來源 --------------------------------------------------------------------------

_LIMITS = text(
    "SELECT s.status, s.read_only_reason, s.extra_seats, p.seats, p.record_limit, "
    "p.rate_limit_per_minute, p.modules, p.api_keys "
    "FROM billing_subscription s JOIN billing_plan p ON p.code = s.plan_code "
    "WHERE s.company_id = :c"
)
# 不能寫入的狀態 → 唯讀原因（`read_only` 取欄位值）
_STATUS_REASON = {CANCELLED: "cancelled", SUSPENDED: "suspended", CLOSED: "cancelled"}


def read_only_reason(status: str, stored: str | None) -> str | None:
    if status not in READ_ONLY_STATUSES:
        return None
    if status == READ_ONLY:
        return stored
    return _STATUS_REASON[status]


def limits_for(
    db: Session, settings: Settings, company_id: uuid.UUID, _now: datetime
) -> limits.Limits | None:
    """公司目前的方案限制；沒有啟用、營運公司或沒有訂閱列時 None（沿用地基設定）。"""
    if not billing_active(settings) or is_operator(settings, company_id):
        return None
    row = db.execute(_LIMITS, {"c": company_id}).first()
    if row is None:
        return None
    return limits.Limits(
        write_allowed=row.status not in READ_ONLY_STATUSES,
        read_only_reason=read_only_reason(row.status, row.read_only_reason),
        seats=row.seats + row.extra_seats if row.seats is not None else None,
        record_limit=row.record_limit,
        rate_limit_per_minute=row.rate_limit_per_minute,
        modules=frozenset(row.modules),
        api_keys=row.api_keys,
    )


def taipei_date(value: datetime) -> date:
    return value.astimezone(clock.TAIPEI).date()


def days_until(deadline: datetime, now: datetime) -> int:
    """距離期限還有幾天，以台北的日曆日計算（期限當天是 0、前一天是 1）。每日排程在台北 02:00
    執行，期限、提醒信與畫面的剩餘天數都以日期比較，不受建立公司的時刻影響。"""
    return (taipei_date(deadline) - taipei_date(now)).days


def reached(deadline: datetime | None, now: datetime) -> bool:
    """已到期限的台北日期（期限當天的排程就轉換）。"""
    return deadline is not None and days_until(deadline, now) <= 0


def _days_until(deadline: datetime | None, now: datetime) -> int | None:
    if deadline is None:
        return None
    return max(0, days_until(deadline, now))


def describe(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime, found: limits.Limits
) -> limits.Description | None:
    """`GET /api/v1/limits` 的訊息、剩餘天數與方案名稱（`limits.register_describer`）。"""
    if not billing_active(settings) or is_operator(settings, company_id):
        return None
    row = db.get(SubscriptionRow, company_id)
    if row is None:
        return None
    plan = plans.get(db, row.plan_code)
    plan_name = plan.name if plan is not None else None
    if not found.write_allowed:
        deadline = row.purge_after if row.status in (READ_ONLY, CANCELLED) else None
        message = limits.read_only_message(found.read_only_reason)
        return limits.Description(message, _days_until(deadline, now), plan_name)
    if row.status == TRIALING:
        days = _days_until(row.trial_ends_at, now)
        message = f"試用期還有 {days} 天。到期後只能查詢與匯出，請老闆到『方案與帳單』選擇方案"
        return limits.Description(message, days, plan_name)
    if row.status == PAST_DUE:
        days = _days_until(row.grace_ends_at, now)
        message = f"帳單已逾期，{days} 天後只能查詢與匯出。請老闆到『方案與帳單』查看帳單"
        return limits.Description(message, days, plan_name)
    if row.cancel_requested_at is not None:
        days = _days_until(row.current_period_end, now)
        message = (
            f"已申請停止訂閱，{days} 天後只能查詢與匯出。要繼續使用請老闆到『方案與帳單』恢復訂閱"
        )
        return limits.Description(message, days, plan_name)
    return limits.Description(None, None, plan_name)


# --- 選擇方案 --------------------------------------------------------------------------


# 訂閱未啟用時建立的公司，補上與 migration 回填相同的訂閱（計畫裁定 12；不會事後變成試用）
BACKFILL_PLAN = "standard"
_BACKFILL = text(
    "INSERT INTO billing_subscription (company_id, plan_code, cycle, status, "
    "current_period_start, current_period_end, updated_at) "
    "SELECT w.id, :plan, 'yearly', 'active', :now, :end, :now FROM workspace w "
    "WHERE w.tax_id IS NOT NULL AND w.archived_at IS NULL AND NOT EXISTS "
    "(SELECT 1 FROM billing_subscription s WHERE s.company_id = w.id) "
    "ON CONFLICT (company_id) DO NOTHING RETURNING company_id"
)


def backfill_missing(db: Session, now: datetime) -> list[uuid.UUID]:
    """為沒有訂閱列的公司（未封存）補上標準方案、年繳、付費中的訂閱，回傳補上的公司。"""
    rows = db.execute(_BACKFILL, {"plan": BACKFILL_PLAN, "now": now, "end": add_cycle(now, YEARLY)})
    return sorted(rows.scalars())


def lock(db: Session, company_id: uuid.UUID) -> SubscriptionRow | None:
    return db.get(SubscriptionRow, company_id, with_for_update=True, populate_existing=True)


def no_subscription() -> Problem:
    return Problem(409, "subscription_status", "這家公司沒有訂閱資料，請聯絡客服")


def _parse_choice(plan_code: object, cycle: object, extra_seats: object) -> tuple[str, str, int]:
    ensure(isinstance(plan_code, str), 422, "payload_invalid", "請選擇方案")
    ensure(cycle in CYCLES, 422, "payload_invalid", "請選擇月繳或年繳")
    ensure(
        isinstance(extra_seats, int)
        and not isinstance(extra_seats, bool)
        and 0 <= extra_seats <= EXTRA_SEATS_MAX,
        422,
        "payload_invalid",
        f"加購人數需為 0 到 {EXTRA_SEATS_MAX} 的整數",
    )
    return plan_code, cycle, extra_seats  # type: ignore[return-value]


BILL_OPEN_MESSAGE = "已有待付款的帳單，請先付款，或請我們作廢這張帳單後再改方案"
# 待付款（未付、未作廢）的帳單（`billing_bill` 屬於 Task 9 的 `bills`，這裡只讀，避免循環匯入）
_OPEN_BILL = text("SELECT 1 FROM billing_bill WHERE company_id = :c AND status = 'open' LIMIT 1")


def choose_plan(ctx: CommandContext, plan_code: object, cycle: object, extra_seats: object) -> str:
    """命令 `billing.choose_plan`（唯讀時也可以執行）。"""
    company_id = ctx.require_workspace().id
    choose(ctx.db, company_id, plan_code, cycle, extra_seats, ctx.now)
    return str(company_id)


def choose(
    db: Session,
    company_id: uuid.UUID,
    plan_code: object,
    cycle: object,
    extra_seats: object,
    now: datetime,
    *,
    operator_id: uuid.UUID | None = None,
) -> SubscriptionRow:
    """選擇方案的效果（公司端的 `billing.choose_plan` 與平台後台改方案共用）：寫入 `pending_*`；
    試用、唯讀、停用中立即排入開帳單。`operator_id` 是平台後台操作的營運人員（帶進開帳單工作，
    失敗時一律寫平台稽核）。呼叫端提交。"""
    code, chosen_cycle, seats = _parse_choice(plan_code, cycle, extra_seats)
    row = lock(db, company_id)
    if row is None:
        raise no_subscription()
    plan = plans.get(db, code)
    if plan is None or not plan.active or plan.code == plans.TRIAL:
        raise Problem(422, "payload_invalid", "沒有這個方案，請重新選擇")
    if row.status in (SUSPENDED, CLOSED):
        raise Problem(409, "subscription_status", "這家公司目前暫停使用，不能變更方案。請聯絡客服")
    if db.execute(_OPEN_BILL, {"c": company_id}).first() is not None:
        # 一家公司同時只有一張待付款的帳單（不重複開出電子發票，Task 9 I-1）
        raise Problem(409, "bill_open", BILL_OPEN_MESSAGE)
    if plan.seats is not None:
        used = limits.seats_used(db, company_id)
        allowed = plan.seats + seats
        if used > allowed:
            raise Problem(
                409,
                "plan_seats_below_usage",
                f"目前有 {used} 位成員（記帳士不佔名額），{plan.name}加上加購最多 {allowed} 人。"
                "請先移除成員，或增加加購人數",
                detail={"used": used, "seats": allowed},
            )
    row.pending_plan_code = plan.code
    row.pending_cycle = chosen_cycle
    row.pending_extra_seats = seats
    row.row_version += 1
    row.updated_at = now
    db.add(row)
    db.flush()
    if row.status in (TRIALING, READ_ONLY, CANCELLED):
        # 立即開帳單（Task 9）：平台工作，不屬於任何公司（R-21）。同一天重複選方案只排一筆
        # （去重鍵是公司與本期開始日）；工作執行時才讀 `pending_*`，所以開出的是最後的選擇
        enqueue_bill(db, company_id, taipei_date(now), now, operator_id=operator_id)
    return row


# --- 平台後台的訂閱操作（Task 11）：延長試用、停權與解除 ------------------------------------

TRIAL_EXTEND_MAX_DAYS = 30


def extend_trial(row: SubscriptionRow, days: object, now: datetime) -> tuple[str, str]:
    """延長試用 `days`（1–30）天，直接改 `row`（呼叫端已鎖住並提交），回傳 `(原狀態, 新狀態)`。

    - 試用中：`trial_ends_at` 往後延；
    - 試用到期轉唯讀（`trial_expired`）：回到試用中，從現在起算 `days` 天，清掉刪除日期。
    其他狀態 409 `subscription_status`。"""
    ensure(
        isinstance(days, int) and not isinstance(days, bool) and 1 <= days <= TRIAL_EXTEND_MAX_DAYS,
        422,
        "payload_invalid",
        f"延長天數需為 1 到 {TRIAL_EXTEND_MAX_DAYS} 的整數",
    )
    assert isinstance(days, int)
    before = row.status
    if row.status == TRIALING and row.trial_ends_at is not None:
        row.trial_ends_at = max(row.trial_ends_at, now) + timedelta(days=days)
    elif row.status == READ_ONLY and row.read_only_reason == "trial_expired":
        row.status = TRIALING
        row.trial_ends_at = now + timedelta(days=days)
        row.read_only_reason = None
        row.purge_after = None
    else:
        raise Problem(
            409, "subscription_status", "只有試用中或試用到期的公司可以延長試用，請改用改方案"
        )
    row.row_version += 1
    row.updated_at = now
    return before, row.status


SUSPEND_REASON_MAX = 200


def suspend(row: SubscriptionRow, reason: object, now: datetime) -> tuple[str, str]:
    """平台停權（濫用等）：轉為 `suspended`（唯讀，需人工解除），記下原本的狀態、唯讀原因與停權
    時間。已停權或已刪除 409 `subscription_status`。呼叫端已鎖住並提交。"""
    ensure(
        isinstance(reason, str) and 0 < len(reason.strip()) <= SUSPEND_REASON_MAX,
        422,
        "payload_invalid",
        f"請填停權原因，{SUSPEND_REASON_MAX} 字以內",
    )
    assert isinstance(reason, str)
    if row.status in (SUSPENDED, CLOSED):
        raise Problem(409, "subscription_status", "這家公司已經暫停使用或已刪除")
    before = row.status
    row.suspended_from_status = row.status
    row.suspended_from_reason = row.read_only_reason
    row.suspended_at = now
    row.status = SUSPENDED
    row.suspended_reason = reason.strip()
    row.row_version += 1
    row.updated_at = now
    return before, row.status


def release_tax_id(row: SubscriptionRow, now: datetime) -> tuple[str, str]:
    """平台釋出被先佔的統一編號（計畫裁定 17b，`platform_admin.tax_id_claims`）：轉為 `suspended`
    （`suspended_reason = "tax_id_released"`，唯讀：仍可登入、查詢與匯出），`purge_after` 為
    90 天後（期滿由 `billing.purge` 刪除）。不是平台停權：不記停權前的狀態，`unsuspend` 一律
    409。已刪除 409 `subscription_status`。呼叫端已鎖住並提交。"""
    if row.status == CLOSED:
        raise Problem(409, "subscription_status", "這家公司已刪除")
    before = row.status
    row.status = SUSPENDED
    row.suspended_reason = TAX_ID_RELEASED
    row.suspended_from_status = row.suspended_from_reason = None
    row.suspended_at = now
    row.purge_after = now + timedelta(days=CANCELLED_READ_ONLY_DAYS)
    row.read_only_until = row.purge_after
    row.row_version += 1
    row.updated_at = now
    return before, row.status


# 停權期間付清的帳單（`billing_bill` 屬於 Task 9 的 `bills`，這裡只讀，避免循環匯入）
_PAID_SINCE = text(
    "SELECT id, period_start, period_end, plan_code, cycle, extra_seats FROM billing_bill "
    "WHERE company_id = :c AND status = 'paid' AND paid_at >= :since "
    "ORDER BY period_start, paid_at"
)


@dataclass(frozen=True)
class Unsuspended:
    """解除停權的結果：前後狀態、順延的天數（秒數）與補套用的帳單。"""

    before: str
    after: str
    shifted_seconds: int
    applied_bills: list[str]


def unsuspend(db: Session, row: SubscriptionRow, now: datetime) -> Unsuspended:
    """解除平台停權（preflight 之後的 Task 11 裁定 I-3：停權不應該讓客戶吃虧）：

    1. 還原停權前的狀態與唯讀原因；
    2. 試用到期、寬限、唯讀保留與刪除日期依停權的時間長度順延（停權期間每日排程不處理這家公司）；
    3. 停權期間付清的帳單依期間先後以 `apply_paid` 補套用（R-22 同一條路徑；停權中付款時
       `apply_paid` 不會改訂閱）。
    不是平台停權的公司（例如統一編號已釋出）409 `subscription_status`。呼叫端已鎖住並提交。"""
    if row.status != SUSPENDED or row.suspended_from_status is None:
        raise Problem(409, "subscription_status", "這家公司不是由平台停權，不能在這裡解除")
    since = row.suspended_at or now
    shift = max(now - since, timedelta(0))
    before = row.status
    row.status = row.suspended_from_status
    row.read_only_reason = row.suspended_from_reason
    for name in ("trial_ends_at", "grace_ends_at", "read_only_until", "purge_after"):
        value = getattr(row, name)
        if value is not None:
            setattr(row, name, value + shift)
    row.suspended_from_status = row.suspended_from_reason = None
    row.suspended_at = None
    row.suspended_reason = None
    applied: list[str] = []
    for bill in db.execute(_PAID_SINCE, {"c": row.company_id, "since": since}).all():
        moved = apply_paid(
            row,
            period_start=bill.period_start,
            period_end=bill.period_end,
            plan_code=bill.plan_code,
            cycle=bill.cycle,
            extra_seats=bill.extra_seats,
            now=now,
            bump=False,
        )
        if moved is not None:
            applied.append(str(bill.id))
    # 停權期間事件讀取方的暫停與延後的工作一併解除（Task 10、m-6）
    events.resume_company(db, row.company_id, now)
    row.row_version += 1
    row.updated_at = now
    return Unsuspended(before, row.status, int(shift.total_seconds()), applied)


# --- 帳單（Task 9）的期間與排入 ------------------------------------------------------------


def taipei_midnight(day: date) -> datetime:
    """台北 `day` 的 00:00（UTC 時刻）。帳單的期間從台北的午夜開始，訂閱的 `current_period_*`
    與以日期比較的狀態轉換（`reached`）因此一致，不會少算已付費的時間。"""
    return datetime.combine(day, time(0), tzinfo=clock.TAIPEI).astimezone(UTC)


def bill_dedup_key(company_id: uuid.UUID, period_start: date) -> str:
    return f"bill:{company_id}:{period_start.isoformat()}"


def enqueue_bill(
    db: Session,
    company_id: uuid.UUID,
    period_start: date,
    now: datetime,
    *,
    operator_id: uuid.UUID | None = None,
    dedup: bool = True,
) -> int | None:
    """排入開帳單的平台工作 `billing.issue_bill`（R-21）；`dedup=False` 給營運人員手動開立
    （前一筆同期的工作可能已失敗或完成，工作本身以「同期已有帳單」去重）。"""
    return jobs.insert_job(
        db,
        ISSUE_BILL,
        {
            "company_id": str(company_id),
            "operator_id": str(operator_id) if operator_id is not None else None,
            "period_start": period_start.isoformat(),
        },
        company_id=None,
        dedup_key=bill_dedup_key(company_id, period_start) if dedup else None,
        now=now,
    )


IMMEDIATE_STATUSES = (TRIALING, READ_ONLY, CANCELLED)
RENEWING_STATUSES = (ACTIVE, PAST_DUE)


def next_bill_start(row: SubscriptionRow, now: datetime) -> date | None:
    """下一張帳單的期間開始日：試用、唯讀、停用中是今天（立即開帳單）；付費中與逾期是本期
    結束日（下一期）。暫停與已刪除的公司不開帳單（None）。"""
    if row.status in IMMEDIATE_STATUSES:
        return taipei_date(now)
    if row.status in RENEWING_STATUSES:
        end = row.current_period_end
        return taipei_date(end) if end is not None else taipei_date(now)
    return None


def bill_matches(row: SubscriptionRow, period_start: date, now: datetime) -> bool:
    """排入的工作仍然適用：付費中與逾期只開「本期結束日開始」的那一期；其他狀態（立即開帳單）
    任何日期都可以。暫停與已刪除的公司不開。"""
    if row.status in IMMEDIATE_STATUSES:
        return True
    if row.status in RENEWING_STATUSES:
        return next_bill_start(row, now) == period_start
    return False


def bill_terms(row: SubscriptionRow, period_start: date) -> tuple[str, str, int, date]:
    """這一期帳單的 `(方案, 週期, 加購人數, 期間結束日)`：有 `pending_*` 時用下一期的選擇。
    結束日以 `add_cycle` 從台北午夜計算；接續本期時沿用本期的計費日（月底截短後回到原日子）。"""
    plan_code = row.pending_plan_code or row.plan_code
    cycle = row.pending_cycle or row.cycle
    seats = row.pending_extra_seats if row.pending_extra_seats is not None else row.extra_seats
    anchor = None
    end = row.current_period_end
    if row.status in RENEWING_STATUSES and end is not None and taipei_date(end) == period_start:
        anchor = anchor_day(row.current_period_start, end)
    period_end = taipei_date(add_cycle(taipei_midnight(period_start), cycle, anchor))
    return plan_code, cycle, seats, period_end


def apply_paid(
    row: SubscriptionRow,
    *,
    period_start: date,
    period_end: date,
    plan_code: str,
    cycle: str,
    extra_seats: int,
    now: datetime,
    bump: bool = True,
) -> tuple[str, str] | None:
    """帳單已付的效果（preflight R-22；沖帳讀取方與平台後台的人工登記共用），直接改 `row`，
    回傳 `(原狀態, 新狀態)`；接續的一期是 `(active, "renewed")`。沒有變化時 None：
    - 暫停與已刪除的公司不恢復；
    - 本期已經涵蓋這段期間（重複登記）；
    - 付費中提早付了下一期：等本期結束時由每日排程換期（`register_paid_check` 查到已付）。

    每日排程的換期也走這裡（`bump=False`，`advance` 統一加版本），套用的是已付帳單凍結的條件
    （`PaidTerms`），不是 `pending_*`。

    其餘情況：轉為付費中、方案依帳單、期間是帳單的期間（台北午夜起算），清掉唯讀、寬限、
    停止訂閱與刪除的日期；`pending_*` 與帳單相同時清掉（之後又改的選擇留給下一期）。"""
    if row.status in (SUSPENDED, CLOSED):
        return None
    start, end = taipei_midnight(period_start), taipei_midnight(period_end)
    current_end = row.current_period_end
    if row.status in RENEWING_STATUSES and current_end is not None and end <= current_end:
        return None
    if row.status == ACTIVE and not reached(start, now):
        return None
    before = row.status
    row.status = ACTIVE
    row.plan_code, row.cycle, row.extra_seats = plan_code, cycle, extra_seats
    if (
        row.pending_plan_code in (None, plan_code)
        and row.pending_cycle in (None, cycle)
        and row.pending_extra_seats in (None, extra_seats)
    ):
        row.pending_plan_code = row.pending_cycle = None
        row.pending_extra_seats = None
    row.current_period_start, row.current_period_end = start, end
    row.read_only_reason = None
    row.grace_ends_at = row.read_only_until = row.purge_after = None
    row.cancel_requested_at = None
    if bump:
        row.row_version += 1
        row.updated_at = now
    return before, RENEWED if before == ACTIVE else ACTIVE


# --- 狀態轉換 --------------------------------------------------------------------------


@dataclass(frozen=True)
class PaidTerms:
    """已付帳單凍結的條件：換期時照這些條件套用（`pending_*` 只影響下一張帳單）。"""

    period_start: date
    period_end: date
    plan_code: str
    cycle: str
    extra_seats: int


PaidCheck = Callable[[Session, uuid.UUID, datetime], PaidTerms | None]
_PAID_CHECK: list[PaidCheck] = []


def register_paid_check(fn: PaidCheck) -> None:
    """登記「從 `period_start` 開始的那一期已付帳單的條件」的查詢（Task 9 依 `billing_bill`）；
    沒有已付帳單時回 None。再次登記時取代。"""
    _PAID_CHECK[:] = [fn]


def unregister_paid_check() -> None:
    _PAID_CHECK.clear()


def paid_terms(db: Session, company_id: uuid.UUID, period_start: datetime) -> PaidTerms | None:
    return _PAID_CHECK[0](db, company_id, period_start) if _PAID_CHECK else None


def add_cycle(start: datetime, cycle: str, anchor_day: int | None = None) -> datetime:
    """加一期（月繳加一個月、年繳加一年），以台北的日曆計算、保留台北的時刻。`anchor_day` 是
    計費的日子（例如 31）：對不到的月份取該月最後一天，下一期再回到 `anchor_day`
    （01-31 → 02-28 → 03-31）；沒有給時用 `start` 在台北的日子。"""
    local = start.astimezone(clock.TAIPEI)
    months = 12 if cycle == YEARLY else 1
    total = local.month - 1 + months
    year, month = local.year + total // 12, total % 12 + 1
    day = min(anchor_day or local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day).astimezone(start.tzinfo)


def anchor_day(start: datetime | None, end: datetime) -> int:
    """本期的計費日：本期開始與結束在台北的日子取大者（被月底截短的一端較小，例如
    01-31 → 02-28 的計費日是 31）。"""
    days = [taipei_date(end).day]
    if start is not None:
        days.append(taipei_date(start).day)
    return max(days)


RENEWED = "renewed"


def step(db: Session, row: SubscriptionRow, now: datetime) -> tuple[str, str] | None:
    """依 `now` 做一步狀態轉換（直接改 `row`），回傳 `(原狀態, 新狀態)`；換期時新狀態是
    `"renewed"`。沒有可做的轉換時 None。刪除（`billing.purge`）不在這裡，由排程依 `purge_after`
    排入。"""
    before = row.status
    if row.status == TRIALING and reached(row.trial_ends_at, now):
        assert row.trial_ends_at is not None
        row.purge_after = row.trial_ends_at + timedelta(days=CANCELLED_READ_ONLY_DAYS)
        if row.cancel_requested_at is not None:
            # 試用中申請停止訂閱（Task 10）：試用結束時停用，同樣 90 天後刪除
            row.status = CANCELLED
            row.read_only_reason = "cancelled"
            row.read_only_until = row.purge_after
            return before, row.status
        row.status = READ_ONLY
        row.read_only_reason = "trial_expired"
        return before, row.status
    end = row.current_period_end
    if row.status == ACTIVE and end is not None and reached(end, now):
        if row.cancel_requested_at is not None:
            row.status = CANCELLED
            row.read_only_reason = "cancelled"
            row.read_only_until = end + timedelta(days=CANCELLED_READ_ONLY_DAYS)
            row.purge_after = row.read_only_until
            return before, row.status
        terms = paid_terms(db, row.company_id, end)
        if terms is not None:
            # 換期照已付帳單凍結的條件（R-22 同一條路徑）；之後才改的 `pending_*` 留給下一張帳單
            moved = apply_paid(
                row,
                period_start=terms.period_start,
                period_end=terms.period_end,
                plan_code=terms.plan_code,
                cycle=terms.cycle,
                extra_seats=terms.extra_seats,
                now=now,
                bump=False,
            )
            if moved is not None:
                return before, RENEWED
        row.status = PAST_DUE
        # 寬限期從本期結束與這次轉換較晚的那個算起：暫停跨過本期結束、解除後才轉逾期的公司，
        # 照樣有完整的寬限期（T11 m-11）
        row.grace_ends_at = max(end, now) + timedelta(days=GRACE_DAYS)
        return before, row.status
    if row.status == PAST_DUE and reached(row.grace_ends_at, now):
        row.status = READ_ONLY
        row.read_only_reason = "past_due"
        return before, row.status
    return None


# 一次排程最多連續轉換幾步（例如排程停了幾天：付費中 → 逾期 → 唯讀）
MAX_STEPS = 6


def advance(db: Session, row: SubscriptionRow, now: datetime) -> list[tuple[str, str]]:
    """連續做到沒有可做的轉換為止，回傳每一步。"""
    done: list[tuple[str, str]] = []
    for _ in range(MAX_STEPS):
        moved = step(db, row, now)
        if moved is None:
            break
        done.append(moved)
    if done:
        row.row_version += 1
        row.updated_at = now
    return done


# 訂閱狀態與繳費週期的白話名稱（畫面照登，前端不另外維護對照表）
STATUS_LABELS = {
    TRIALING: "試用中",
    ACTIVE: "使用中",
    PAST_DUE: "帳單逾期",
    READ_ONLY: "唯讀中",
    CANCELLED: "已停止訂閱",
    SUSPENDED: "已暫停",
    CLOSED: "已結束",
}


def subscription_out(row: SubscriptionRow) -> dict[str, Any]:
    def ts(value: datetime | None) -> str | None:
        return clock.iso(value) if value is not None else None

    return {
        "plan_code": row.plan_code,
        "cycle": row.cycle,
        "extra_seats": row.extra_seats,
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "cycle_label": CYCLE_LABELS.get(row.cycle, row.cycle),
        "read_only_reason": read_only_reason(row.status, row.read_only_reason),
        "trial_ends_at": ts(row.trial_ends_at),
        "current_period_start": ts(row.current_period_start),
        "current_period_end": ts(row.current_period_end),
        "grace_ends_at": ts(row.grace_ends_at),
        "cancel_requested_at": ts(row.cancel_requested_at),
        "read_only_until": ts(row.read_only_until),
        "purge_after": ts(row.purge_after),
        "pending_plan_code": row.pending_plan_code,
        "pending_cycle": row.pending_cycle,
        "pending_extra_seats": row.pending_extra_seats,
        "row_version": row.row_version,
    }
