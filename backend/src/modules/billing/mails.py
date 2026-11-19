"""訂閱的提醒信（細部設計 §5.5.2）：收件人是公司所有有效的 owner，以 `billing_reminder_log`
去重（同一家公司、同一種提醒、同一個期間只寄一次）。

提醒的日子一律以台北的日曆日計算（`subscription.days_until`），每日排程在台北 02:00 執行。
排程漏跑某一天時，之後的排程補寄（主旨寫實際剩下的天數）；去重鍵是種類加期限日期，所以
每封最多寄一次：

- 試用到期前 7 天與 1 天（`trial_7d`、`trial_1d`）；
- 帳單開立時（Task 9 以 `send` 寄出，種類 `bill_issued`）；
- 帳單逾期、轉為唯讀前 7 天（`grace_7d`；細部設計的「到期前 7 天」：寬限期結束就轉唯讀）；
- 轉為唯讀時（`read_only`，含試用到期、逾期與停止訂閱）；
- 停用後每 30 天（`stopped_30d`）與刪除前 7 天（`purge_7d`）。

寄信一律走既有的寄信路徑（`auth.service.deliver` → `mailer.send`）：先在自己的交易寫入去重紀錄並
提交，再寄出（最多寄一次；寄失敗只記不含收件者與內容的日誌）。日誌不記 email 或公司名稱。
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.auth import service as auth_service
from src.modules.billing.entity import CANCELLED, PAST_DUE, READ_ONLY, TRIALING, SubscriptionRow
from src.modules.billing.subscription import CANCELLED_READ_ONLY_DAYS, days_until
from src.platform import permissions

SUBJECT_PREFIX = "【星軌 ERP】"
TRIAL_7D = "trial_7d"
TRIAL_1D = "trial_1d"
BILL_ISSUED = "bill_issued"
GRACE_7D = "grace_7d"
READ_ONLY_MAIL = "read_only"
STOPPED_30D = "stopped_30d"
PURGE_7D = "purge_7d"

NEXT_STEP = "請老闆登入後到『方案與帳單』"


@dataclass(frozen=True)
class Reminder:
    kind: str
    period_key: str
    subject: str
    body: str


_LOG = text(
    "INSERT INTO billing_reminder_log (company_id, kind, period_key, sent_at) "
    "VALUES (:c, :k, :p, :at) ON CONFLICT DO NOTHING RETURNING kind"
)


def send(
    engine: Engine,
    settings: Settings,
    company_id: uuid.UUID,
    *,
    kind: str,
    period_key: str,
    subject: str,
    body: str,
    now: datetime | None = None,
) -> bool:
    """寄給公司所有 owner；同一個 `(kind, period_key)` 已寄過時不寄，回傳是否寄出。"""
    with Session(engine) as db:
        logged = db.execute(
            _LOG, {"c": company_id, "k": kind, "p": period_key, "at": now or clock.utcnow()}
        ).first()
        if logged is None:
            db.rollback()
            return False
        recipients = permissions.owner_emails(db, company_id)
        db.commit()
    for email in recipients:
        auth_service.deliver(settings, email, f"{SUBJECT_PREFIX}{subject}", body)
    return True


def _day(value: datetime) -> str:
    """台北日期，例如 2026/12/04。"""
    return value.astimezone(clock.TAIPEI).strftime("%Y/%m/%d")


def _key(value: datetime) -> str:
    return value.astimezone(clock.TAIPEI).date().isoformat()


def _body(company: str, text_: str) -> str:
    return f"{auth_service.MAIL_GREETING}\n\n「{company}」{text_}\n"


def due(row: SubscriptionRow, company: str, now: datetime) -> list[Reminder]:
    """依訂閱目前的狀態，`now` 這一刻該寄的提醒（是否寄過由 `send` 的去重決定）。"""
    out: list[Reminder] = []
    if row.status == TRIALING and row.trial_ends_at is not None:
        left = days_until(row.trial_ends_at, now)
        ends = _day(row.trial_ends_at)
        # 排程漏跑時補寄（去重鍵不變，最多寄一次）；同時符合時只寄較緊急的一封
        for low, high, kind in ((1, 1, TRIAL_1D), (2, 7, TRIAL_7D)):
            if low <= left <= high:
                out.append(
                    Reminder(
                        kind,
                        _key(row.trial_ends_at),
                        f"試用還有 {left} 天到期",
                        _body(
                            company,
                            f"的試用期到 {ends} 結束，當天起資料都會保留，但只能查詢與匯出。"
                            f"要繼續使用，{NEXT_STEP}選擇方案。",
                        ),
                    )
                )
                break
    if row.status == PAST_DUE and row.grace_ends_at is not None:
        grace_left = days_until(row.grace_ends_at, now)
        if 0 < grace_left <= 7:
            out.append(
                Reminder(
                    GRACE_7D,
                    _key(row.grace_ends_at),
                    f"帳單逾期，{grace_left} 天後轉為唯讀",
                    _body(
                        company,
                        f"的訂閱帳單尚未付款，{_day(row.grace_ends_at)} 起只能查詢與匯出。"
                        f"{NEXT_STEP}查看帳單與繳費方式。",
                    ),
                )
            )
    if row.status in (READ_ONLY, CANCELLED):
        out.extend(_read_only(row, company, now))
    return out


def _read_only_since(row: SubscriptionRow) -> datetime | None:
    """轉為唯讀的時間：試用到期是 `trial_ends_at`、逾期是 `grace_ends_at`、停止訂閱是本期結束。"""
    if row.status == CANCELLED:
        return row.current_period_end
    if row.read_only_reason == "trial_expired":
        return row.trial_ends_at
    if row.read_only_reason == "past_due":
        return row.grace_ends_at
    return None


def _read_only(row: SubscriptionRow, company: str, now: datetime) -> list[Reminder]:
    out: list[Reminder] = []
    since = _read_only_since(row)
    if since is not None:
        out.append(
            Reminder(
                READ_ONLY_MAIL,
                f"{row.status}:{row.read_only_reason}:{_key(since)}",
                "公司已轉為唯讀",
                _body(
                    company,
                    "目前只能查詢與匯出，資料都還在。"
                    f"{NEXT_STEP}選擇方案或查看帳單，付款後立即恢復。",
                ),
            )
        )
    purge = row.purge_after
    if purge is None:
        return out
    stopped = purge - timedelta(days=CANCELLED_READ_ONLY_DAYS)
    left = days_until(purge, now)
    if 0 < left <= 7:
        out.append(
            Reminder(
                PURGE_7D,
                _key(purge),
                f"公司資料將在 {left} 天後刪除",
                _body(
                    company,
                    f"的資料將在 {_day(purge)} 刪除，刪除後無法復原。請先下載完整資料匯出包；"
                    f"要繼續使用，{NEXT_STEP}選擇方案。",
                ),
            )
        )
    elif left > 0:
        periods = -days_until(stopped, now) // 30
        if periods >= 1:
            out.append(
                Reminder(
                    STOPPED_30D,
                    f"{_key(stopped)}:{periods}",
                    "公司資料保留中，請記得下載完整資料",
                    _body(
                        company,
                        f"目前只能查詢與匯出，資料將保留到 {_day(purge)}，之後會刪除。"
                        f"請先下載完整資料匯出包；要繼續使用，{NEXT_STEP}選擇方案。",
                    ),
                )
            )
    return out
