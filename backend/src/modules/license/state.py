"""自架版的授權狀態（細部設計 §5.4.1、§5.4.2）：試用、到期提醒、寬限、唯讀與時鐘倒退保護。

授權來源依序是老闆上傳、存在資料庫的 `license_state.license_text`，以及 `APP__LICENSE_FILE`
指向的檔案；兩者都驗證通過時取 `issued_at` 較晚的一份。驗證完全離線（`payload.verify` 與
`keys.load_keys`），不連任何網址，也不綁硬體或主機識別碼。

`evaluate` 的判斷（以 `effective_now` 的時間、台北日曆日比較到期日）：
- 沒有授權：啟動後 14 天內 `trial`（可寫）；之後 `missing`（唯讀，`license_expired`）。
  試用起點是狀態列、公司建立時間與公司最早稽核紀錄中最早的；還沒有公司也沒有狀態列時視為
  試用中（preflight R-8）。
- 驗證失敗，或 `licensee_tax_id` 不是自架版唯一那家公司的統一編號：`invalid`（唯讀）。
- 到期前 30 天起 `warning`；到期後 14 天內 `grace`（可寫，「授權已過期，N 天後轉為唯讀」）；
  之後 `expired`（唯讀）。
- 還沒有公司（`create-owner` 之前）一律可寫。

時鐘倒退：`max_seen_at` 是看過的最晚時間（每日排程 `license.daily` 與啟動時更新，另外計入
公司最晚一筆稽核紀錄的時間）。目前時間比它
早超過 `CLOCK_SKEW`（48 小時）時，改以 `max_seen_at` 判斷，並提示「伺服器時間異常」；不鎖死、
不刪資料。容許範圍遠大於 WSL 等環境常見的約 1 秒倒退。時鐘曾被調到未來又改回來時，維運人員以
`reset_clock` 把看過的最晚時間重設為現在（寫平台稽核）。

`limits_for` 是 `limits.register_source("self_hosted", …)` 的來源：試用中回 None（地基與子專案
2–5 的自架版行為不變，preflight R-8）；`missing`／`invalid` 是地基預設值加上唯讀；有授權時人數、
筆數、模組與 API 金鑰數取授權內容，`expired` 另外唯讀。
"""

import os
import stat
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from loguru import logger
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.clock import TAIPEI
from src.core.problem import Problem
from src.modules.license.keys import load_keys
from src.modules.license.payload import (
    MAX_TEXT_LENGTH,
    LicenseError,
    LicensePayload,
    parse,
    verify,
)
from src.platform import audit, jobs, limits, platform_audit
from src.platform.context import CommandContext

TRIAL_DAYS = 14
WARN_DAYS = 30
GRACE_DAYS = 14
CLOCK_SKEW = timedelta(hours=48)

DAILY_KIND = "license.daily"
DAILY_AT = time(3, 10)
MODULE = "license"
MANAGE = "license:manage"
UPLOAD = "license.upload"
READ_ONLY_REASON = "license_expired"

StateName = Literal["trial", "valid", "warning", "grace", "expired", "missing", "invalid"]
READ_ONLY_STATES: frozenset[str] = frozenset({"expired", "missing", "invalid"})
# 「系統授權」頁的狀態名稱（畫面照登）
STATE_LABELS: dict[str, str] = {
    "trial": "試用中",
    "valid": "有效",
    "warning": "即將到期",
    "grace": "已過期（寬限期）",
    "expired": "已過期（唯讀）",
    "missing": "沒有授權（唯讀）",
    "invalid": "授權檔無效（唯讀）",
}
# 授權內容（人數、模組…）適用的狀態
LICENSED_STATES: frozenset[str] = frozenset({"valid", "warning", "grace", "expired"})

INVALID_MESSAGE = (
    "授權檔無法驗證，或不是給本系統公司的授權，目前只能查詢與匯出。"
    "請老闆到『系統授權』上傳正確的授權檔"
)
CLOCK_SKEW_MESSAGE = "伺服器時間異常：比先前記錄的時間早，已依先前記錄的時間判斷授權期限"
UPLOAD_INVALID_MESSAGE = "授權檔無法驗證，請確認上傳的是我們提供的授權檔，內容沒有被修改"

audit.register_target("license", "系統授權")


@dataclass
class LicenseStatus:
    state: StateName
    payload: LicensePayload | None
    days_left: int | None
    read_only: bool
    clock_skew: bool
    message: str


@dataclass(frozen=True)
class StateRow:
    """判斷用的狀態（`read_row` 已合併公司與稽核紀錄的時間）：
    - `first_started_at`：試用起點＝狀態列、公司建立時間與公司最早一筆稽核時間中最早的；
    - `max_seen_at`：看過的最晚時間＝狀態列與公司最晚一筆稽核時間（`reset_clock` 之後寫入的）
      中較晚的。刪掉狀態列不會重新開始試用，也不會清掉時鐘倒退的保護。"""

    license_text: str | None = None
    first_started_at: datetime | None = None
    max_seen_at: datetime | None = None
    last_verified_at: datetime | None = None
    company_tax_id: str | None = None


# 一次查詢：授權狀態列（可能沒有）、自架版唯一那家公司（可能還沒有公司）與它的稽核時間。
# 稽核紀錄以 trigger 拒絕刪除與 TRUNCATE；兩個子查詢都走 (company_id, at, id) 索引
_READ = text(
    "WITH c AS (SELECT w.id, w.tax_id, w.created_at FROM workspace w "
    "  WHERE w.tax_id IS NOT NULL AND w.archived_at IS NULL ORDER BY w.created_at LIMIT 1), "
    "s AS (SELECT * FROM license_state WHERE id = 1) "
    "SELECT s.license_text, s.last_verified_at, c.tax_id AS company_tax_id, "
    "LEAST(s.first_started_at, c.created_at, "
    "  (SELECT a.at FROM audit_log a WHERE a.company_id = c.id ORDER BY a.at ASC LIMIT 1)"
    ") AS first_started_at, "
    "GREATEST(s.max_seen_at, "
    "  (SELECT a.at FROM audit_log a WHERE a.company_id = c.id "
    "   AND a.id > COALESCE(s.audit_floor_id, 0) ORDER BY a.at DESC LIMIT 1)"
    ") AS max_seen_at "
    "FROM (SELECT 1) AS one LEFT JOIN s ON true LEFT JOIN c ON true"
)

# 時間被調到未來又改回來之後，由維運人員重設看過的最晚時間（`reset_clock`）。之前寫入的稽核
# 紀錄（時間在未來）不再計入：`audit_floor_id` 記下重設當下最大的稽核紀錄 id
_RESET = text(
    "INSERT INTO license_state (id, first_started_at, max_seen_at, audit_floor_id) "
    "VALUES (1, :now, :now, :floor) ON CONFLICT (id) DO UPDATE SET "
    "first_started_at = COALESCE(license_state.first_started_at, :now), "
    "max_seen_at = :now, audit_floor_id = :floor"
)

# 啟動與每日排程：第一次啟動時記下試用的起點；max_seen_at 只往後移（時鐘倒退時保留原值）
_TOUCH = text(
    "INSERT INTO license_state (id, first_started_at, max_seen_at, last_verified_at) "
    "VALUES (1, :now, :now, :now) ON CONFLICT (id) DO UPDATE SET "
    "first_started_at = COALESCE(license_state.first_started_at, :now), "
    "max_seen_at = GREATEST(license_state.max_seen_at, :now), "
    "last_verified_at = :now"
)

_SAVE = text(
    "INSERT INTO license_state (id, license_text, uploaded_by, uploaded_at) "
    "VALUES (1, :text, :by, :now) ON CONFLICT (id) DO UPDATE SET "
    "license_text = :text, uploaded_by = :by, uploaded_at = :now"
)


def read_row(db: Session) -> StateRow:
    row = db.execute(_READ).one()
    return StateRow(
        license_text=row.license_text,
        first_started_at=row.first_started_at,
        max_seen_at=row.max_seen_at,
        last_verified_at=row.last_verified_at,
        company_tax_id=row.company_tax_id,
    )


def effective_now(state_row: Any, now: datetime) -> tuple[datetime, bool]:
    """判斷到期用的時間：`now` 比 `max_seen_at` 早超過 48 小時時是 `(max_seen_at, True)`。"""
    seen = getattr(state_row, "max_seen_at", None) if state_row is not None else None
    if seen is not None and now < seen - CLOCK_SKEW:
        return seen, True
    return now, False


def _taipei_date(value: datetime) -> date:
    return value.astimezone(TAIPEI).date()


def _file_text(settings: Settings) -> str | None:
    """`APP__LICENSE_FILE` 的內容；沒有設定、讀不到或不是一般檔案（目錄、具名管道、裝置）時
    None（等同沒有這份授權）。

    每個請求都會讀，所以最多讀 `MAX_TEXT_LENGTH + 1` 位元組：超過的一定不是合格的授權，截斷後
    的內容驗證不會通過（狀態是 `invalid`），不會把整個大檔讀進記憶體。以 `O_NONBLOCK` 開啟，
    指到具名管道時不會卡住請求；開啟後以 `fstat` 判斷檔案種類。"""
    path = settings.app.license_file
    if not path:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = b""
        while len(raw) <= MAX_TEXT_LENGTH:
            chunk = os.read(fd, MAX_TEXT_LENGTH + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_TEXT_LENGTH:
        return raw.decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _chosen(settings: Settings, row: StateRow) -> tuple[LicensePayload | None, bool]:
    """(驗證通過、統一編號是本系統的公司（還沒有公司時不比對）、`issued_at` 最晚的授權,
    是否有任何授權)。"""
    texts = [t for t in (row.license_text, _file_text(settings)) if t and t.strip()]
    if not texts:
        return None, False
    keys = load_keys(settings)
    verified: list[LicensePayload] = []
    for candidate in texts:
        try:
            verified.append(verify(candidate, keys))
        except LicenseError:
            continue
    if row.company_tax_id is not None:
        verified = [p for p in verified if p.licensee_tax_id == row.company_tax_id]
    if not verified:
        return None, True
    return max(verified, key=lambda p: p.issued_at), True


def _with_skew(message: str, skew: bool) -> str:
    if not skew:
        return message
    return f"{message}。{CLOCK_SKEW_MESSAGE}" if message else CLOCK_SKEW_MESSAGE


def _unlicensed(row: StateRow, eff: datetime) -> tuple[StateName, int | None, str]:
    first = row.first_started_at
    if first is None:
        return "trial", TRIAL_DAYS, _trial_message(TRIAL_DAYS)
    remaining = first + timedelta(days=TRIAL_DAYS) - eff
    if remaining > timedelta(0):
        days = -(-remaining // timedelta(days=1))
        return "trial", days, _trial_message(days)
    return "missing", None, limits.READ_ONLY_MESSAGES[READ_ONLY_REASON]


def _trial_message(days: int) -> str:
    return f"試用期還有 {days} 天。到期後只能查詢與匯出，請老闆到『系統授權』上傳授權檔"


def _licensed(payload: LicensePayload, eff: datetime) -> tuple[StateName, int | None, str]:
    today = _taipei_date(eff)
    left = (payload.expires_at - today).days
    if left > WARN_DAYS:
        return "valid", left, ""
    if left >= 0:
        message = (
            f"授權還有 {left} 天到期（有效至 {payload.expires_at.isoformat()}），"
            "請老闆聯絡我們續約並上傳新的授權檔"
        )
        return "warning", left, message
    over = -left
    if over <= GRACE_DAYS:
        until_read_only = GRACE_DAYS - over + 1
        return "grace", until_read_only, f"授權已過期，{until_read_only} 天後轉為唯讀"
    return "expired", None, limits.READ_ONLY_MESSAGES[READ_ONLY_REASON]


def status_of(settings: Settings, row: StateRow, now: datetime) -> LicenseStatus:
    """依已讀出的狀態列判斷（`evaluate` 的計算部分，不查資料庫）。"""
    eff, skew = effective_now(row, now)
    payload, present = _chosen(settings, row)
    name: StateName
    if payload is not None:
        name, days, message = _licensed(payload, eff)
    elif present:
        name, days, message = "invalid", None, INVALID_MESSAGE
    else:
        name, days, message = _unlicensed(row, eff)
    # 還沒有公司（create-owner 之前）一律可寫
    read_only = name in READ_ONLY_STATES and row.company_tax_id is not None
    return LicenseStatus(
        state=name,
        payload=payload,
        days_left=days,
        read_only=read_only,
        clock_skew=skew,
        message=_with_skew(message, skew),
    )


def evaluate(db: Session, settings: Settings, now: datetime) -> LicenseStatus:
    """自架版目前的授權狀態（一次查詢，加上授權檔的簽章驗證）。"""
    return status_of(settings, read_row(db), now)


# --- 限制來源與說明 ------------------------------------------------------------------


def limits_for(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime
) -> limits.Limits | None:
    """`limits.register_source("self_hosted", …)`：試用中（與還沒有公司時）回 None，沿用地基
    設定（preflight R-8）；其他狀態依授權內容與唯讀。"""
    del company_id  # 自架版只有一家公司，`evaluate` 自己取它的統一編號
    status = evaluate(db, settings, now)
    if status.state == "trial" or (status.payload is None and not status.read_only):
        return None
    found = limits.defaults(settings)
    if status.payload is not None and status.state in LICENSED_STATES:
        p = status.payload
        found = replace(
            found,
            seats=p.seats,
            record_limit=p.record_limit,
            modules=frozenset(p.modules),
            api_keys=p.api_keys,
        )
    if status.read_only:
        found = replace(found, write_allowed=False, read_only_reason=READ_ONLY_REASON)
    return found


def describe(
    db: Session,
    settings: Settings,
    company_id: uuid.UUID,
    now: datetime,
    found: limits.Limits,
) -> limits.Description:
    """`GET /api/v1/limits` 的訊息、剩餘天數與方案名稱（`limits.register_describer`）。"""
    del company_id, found
    status = evaluate(db, settings, now)
    plan = status.payload.plan if status.payload is not None else None
    return limits.Description(status.message or None, status.days_left, plan)


def footer(payload: LicensePayload) -> str:
    """每個畫面頁尾的授權說明（防止一份授權給多家公司用，細部設計 §5.4.1）。"""
    return (
        f"授權給：{payload.licensee_name}（統一編號 {payload.licensee_tax_id}），"
        f"{payload.plan}，有效至 {payload.expires_at.isoformat()}"
    )


def status_out(status: LicenseStatus) -> dict[str, Any]:
    p = status.payload
    return {
        "state": status.state,
        "state_label": STATE_LABELS[status.state],
        "licensee_name": p.licensee_name if p else None,
        "licensee_tax_id": p.licensee_tax_id if p else None,
        "plan": p.plan if p else None,
        "expires_at": p.expires_at.isoformat() if p else None,
        "updates_until": p.updates_until.isoformat() if p else None,
        "days_left": status.days_left,
        "clock_skew": status.clock_skew,
        "message": status.message,
        "footer": footer(p) if p else None,
    }


# --- 上傳授權 ------------------------------------------------------------------------


def _summary(license_text: str | None) -> dict[str, Any]:
    """稽核只記授權編號與到期日（不記授權內容）。"""
    if not license_text:
        return {"license_id": None, "expires_at": None}
    try:
        payload = parse(license_text)[0]
    except LicenseError:
        return {"license_id": None, "expires_at": None}
    return {"license_id": payload.license_id, "expires_at": payload.expires_at}


def upload(ctx: CommandContext, license_text: object) -> str:
    """命令 `license.upload`（唯讀時也可以執行）：驗證後存進 `license_state`，立刻生效。"""
    if not isinstance(license_text, str):
        raise Problem(422, "license_invalid", UPLOAD_INVALID_MESSAGE, detail={"code": "format"})
    try:
        payload = verify(license_text, load_keys(ctx.settings))
    except LicenseError as exc:
        raise Problem(
            422, "license_invalid", UPLOAD_INVALID_MESSAGE, detail={"code": exc.code}
        ) from None
    company = ctx.require_workspace()
    if payload.licensee_tax_id != company.tax_id:
        raise Problem(
            422,
            "license_tax_id_mismatch",
            f"這份授權是給統一編號 {payload.licensee_tax_id} 的公司，與本系統的公司不同",
        )
    before = ctx.db.execute(
        text("SELECT license_text FROM license_state WHERE id = 1 FOR UPDATE")
    ).scalar()
    account = ctx.account
    ctx.db.execute(
        _SAVE,
        {
            "text": license_text.strip(),
            "by": account.id if account is not None else None,
            "now": ctx.now,
        },
    )
    after = {"license_id": payload.license_id, "expires_at": payload.expires_at}
    audit.note(
        ctx,
        target_kind="license",
        target_id=payload.license_id,
        changes=audit.diff(_summary(before), after, frozenset()),
    )
    # 同一個請求之後的檢查要看到新的授權
    ctx.db.info.pop(limits.LIMITS_KEY, None)
    return payload.license_id


# --- 啟動與每日排程 ------------------------------------------------------------------


def applies(settings: Settings) -> bool:
    return settings.app.mode == "production" and settings.app.deployment == "self_hosted"


def touch(db: Session, now: datetime) -> None:
    db.execute(_TOUCH, {"now": now})


def run_daily(engine: Engine, settings: Settings, now: datetime) -> LicenseStatus | None:
    """每日驗證（啟動時也執行一次）：`last_verified_at = now`、`max_seen_at` 只往後移，第一次
    啟動時記下 `first_started_at`。只記狀態名稱（不記授權內容）。"""
    if not applies(settings):
        return None
    with Session(engine) as db:
        touch(db, now)
        db.commit()
        status = evaluate(db, settings, now)
    logger.info("自架版授權狀態：{}", status.state)
    return status


CLOCK_RESET = "license.clock_reset"


def reset_clock(db: Session, now: datetime | None = None) -> None:
    """把看過的最晚時間重設為現在（伺服器時鐘曾被調到未來、已改正，系統卻以未來的時間判斷授權
    而唯讀時，由維運人員執行；命令列由 Task 16 接上）。寫一筆平台稽核 `license.clock_reset`
    `{from, to}`。呼叫端提交。"""
    at = now or clock.utcnow()
    before = read_row(db).max_seen_at
    floor = db.execute(text("SELECT COALESCE(max(id), 0) FROM audit_log")).scalar_one()
    db.execute(_RESET, {"now": at, "floor": floor})
    company = db.execute(
        text(
            "SELECT id FROM workspace WHERE tax_id IS NOT NULL AND archived_at IS NULL "
            "ORDER BY created_at LIMIT 1"
        )
    ).scalar()
    platform_audit.record(
        db,
        action=CLOCK_RESET,
        company_id=company,
        detail={"from": clock.iso(before) if before else None, "to": clock.iso(at)},
        at=at,
    )
    logger.warning("已重設自架版授權看過的最晚時間")


def _daily(job: jobs.JobContext) -> None:
    run_daily(job.engine, job.settings, job.now)


jobs.register_kind(DAILY_KIND, _daily)
jobs.schedule(DAILY_KIND, daily_at=DAILY_AT)
