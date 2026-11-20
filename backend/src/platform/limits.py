"""方案與授權共用的「限制」介面（細部設計 §5.1、§5.5.3，藍圖 #10、#11）。

管線不需要知道是雲端（`billing` 依訂閱與方案計算）還是自架（`license` 依授權檔計算）：
各部署以 `register_source(deployment, fn)` 登記來源，`for_company(ctx)` 取得公司目前的 `Limits`。

- 來源回傳 None（例如沒有訂閱或授權資料、試用中的自架版）時用 `defaults(settings)`：地基原本的
  `APP__RECORD_LIMIT`、`APP__RATE_LIMIT_PER_MINUTE`，全部模組開放、可寫入。這時管線維持地基
  行為：筆數上限 422 `record_limit`，不計公司寫入速率（`sourced` 為 False）。
- `for_company` 的結果存在 `ctx.db.info["limits"]`：同一個請求（同一個資料庫 Session）內快取，
  不跨請求（與地基「每次請求重新計算存取權」一致）。
- `check_command`：命令管線在權限檢查之後、模組閘之前呼叫（帳號、API 金鑰與系統身分；偏好命令
  不呼叫）。順序：唯讀 403 `read_only` → 方案模組 403 `plan_module` → 公司寫入速率 429
  `rate_limit`（只在有來源時、只計帳號與 API 金鑰身分，系統工作不計，preflight R-9）。
- `check_seats`：邀請與接受邀請時，有效成員數（不含記帳士）加上新增的人數超過 `seats` 時 403
  `plan_seats`（preflight R-10：事務所委任不是成員；只有 bookkeeper 角色的成員不佔名額）。
- `READ_ONLY_REQUIRED`：唯讀時必須放行的命令（計畫裁定 10、preflight R-5），是產品規則
  （法定義務與取回資料）；`commands.validate_all` 在正式模式啟動時以 `validate_read_only` 檢查。

模擬模式不使用 `Limits`。
"""

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Literal

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.platform import registry
from src.platform.commands import Command
from src.platform.context import CommandContext

ReadOnlyReason = Literal["trial_expired", "past_due", "cancelled", "license_expired", "suspended"]
Deployment = Literal["cloud", "self_hosted"]


@dataclass(frozen=True)
class Limits:
    write_allowed: bool  # False＝唯讀（試用到期、欠費、停用、授權到期）
    # "trial_expired" | "past_due" | "cancelled" | "license_expired" | "suspended"
    read_only_reason: str | None
    seats: int | None  # 有效成員數上限（不含記帳士）；None＝不限
    record_limit: int | None  # 每個集合的筆數上限；取代地基 APP__RECORD_LIMIT
    rate_limit_per_minute: int  # 取代地基 APP__RATE_LIMIT_PER_MINUTE
    modules: frozenset[str]  # 方案開放的模組鍵，例如 manufacturing
    api_keys: int | None  # 子專案 5 的開放 API 金鑰數


READ_ONLY_MESSAGES: dict[ReadOnlyReason, str] = {
    "trial_expired": "試用已結束，目前只能查詢與匯出。請老闆到『方案與帳單』選擇方案",
    "past_due": "帳單逾期未付，目前只能查詢與匯出。請老闆到『方案與帳單』查看帳單",
    "cancelled": "已停止訂閱，目前只能查詢與匯出。要恢復使用，請老闆到『方案與帳單』重新訂閱",
    "license_expired": "授權已過期，目前只能查詢與匯出。請老闆到『系統授權』上傳新的授權檔",
    "suspended": "這家公司已暫停使用，目前只能查詢與匯出。請聯絡客服",
}
PLAN_MODULE_GENERIC = "這個功能不在目前的方案內，請老闆到『方案與帳單』升級"
# 自架版沒有『方案與帳單』（雲端的方案也不適用），模組與人數來自授權檔
PLAN_MODULE_SELF_HOSTED = "這個功能不在目前的授權內，請老闆聯絡我們更新授權檔"

# 唯讀時必須放行的命令（`*` 為萬用字元）。清單是產品規則：法定義務（發票、入帳、個資）與
# 取回資料（匯出、授權、方案選擇）不能因為欠費而停
READ_ONLY_REQUIRED: tuple[str, ...] = (
    "posting.post_event",
    "einvoice.job.*",
    "sales.invoice_issued",
    "sales.invoice_voided",
    "sales.invoice_adjusted",
    "license.upload",
    "billing.choose_plan",
    "billing.cancel",
    "billing.resume",
    "billing.status_change",
    "billing.mark_paid",
    "company_export.request",
    "support_grant.*",
    "privacy.*",
    "legal.accept",
    "import.*.recheck",
    "pii.reveal",
    "diagnostics.generate",
    "channel_order.mask_pii",
    # 會計年度封存包的匯出（取回資料）
    "archive.export_all",
    # 只減少存取權（離職同仁、未接受的邀請），與安全有關
    "company.member_remove",
    "company.invitation_revoke",
)

LIMITS_KEY = "limits"
_META_KEY = "limits_meta"
RATE_WINDOW = timedelta(seconds=60)

Source = Callable[[Session, Settings, uuid.UUID, datetime], Limits | None]
PlanLookup = Callable[[Session, str], str | None]


@dataclass(frozen=True)
class Description:
    """`GET /api/v1/limits` 給畫面的說明（由部署的來源登記，preflight R-42）。"""

    message: str | None  # 橫幅文字；None 時畫面不顯示
    days_left: int | None  # 距離下一個期限（試用到期、轉唯讀、刪除）的天數
    plan_name: str | None


Describer = Callable[[Session, Settings, uuid.UUID, datetime, Limits], Description | None]

_SOURCES: dict[str, Source] = {}
# 部署 → 方案查詢：雲端版的方案名稱不能出現在自架版的訊息裡（自架版只有授權檔）
_PLAN_LOOKUP: dict[str, PlanLookup] = {}
_DESCRIBERS: dict[str, Describer] = {}


def register_source(deployment: Deployment, fn: Source) -> None:
    """登記部署的限制來源；同一部署再次登記時取代原本的。"""
    _SOURCES[deployment] = fn


def unregister_source(deployment: Deployment) -> None:
    _SOURCES.pop(deployment, None)


def register_plan_lookup(fn: PlanLookup, deployment: Deployment = "cloud") -> None:
    """登記部署的「最便宜且含此模組的有效方案名稱」查詢（雲端版由 `billing` 登記；自架版沒有，
    訊息改說授權）；同一部署再次登記時取代。"""
    _PLAN_LOOKUP[deployment] = fn


def unregister_plan_lookup(deployment: Deployment | None = None) -> None:
    """移除部署的方案查詢；不指定部署時全部移除。"""
    if deployment is None:
        _PLAN_LOOKUP.clear()
    else:
        _PLAN_LOOKUP.pop(deployment, None)


def register_describer(deployment: Deployment, fn: Describer) -> None:
    """登記部署的說明（訊息、剩餘天數、方案名稱）：雲端版是 `billing`，自架版是授權（Task 15）。"""
    _DESCRIBERS[deployment] = fn


def unregister_describer(deployment: Deployment) -> None:
    _DESCRIBERS.pop(deployment, None)


def describe(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime, found: Limits
) -> Description:
    """公司目前限制的說明；沒有登記或回傳 None 時只依 `found` 給唯讀訊息。"""
    fn = _DESCRIBERS.get(settings.app.deployment)
    described = fn(db, settings, company_id, now, found) if fn is not None else None
    if described is not None:
        return described
    message = None if found.write_allowed else read_only_message(found.read_only_reason)
    return Description(message=message, days_left=None, plan_name=None)


def defaults(settings: Settings) -> Limits:
    """沒有方案或授權資料時的限制：地基的設定值，全部模組開放、可寫入。"""
    return Limits(
        write_allowed=True,
        read_only_reason=None,
        seats=None,
        record_limit=settings.app.record_limit,
        rate_limit_per_minute=settings.app.rate_limit_per_minute,
        modules=frozenset(registry.PRODUCTION_MODULES),
        api_keys=None,
    )


def _from_source(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime
) -> Limits | None:
    fn = _SOURCES.get(settings.app.deployment)
    return fn(db, settings, company_id, now) if fn is not None else None


def for_company_db(db: Session, settings: Settings, company_id: uuid.UUID, now: datetime) -> Limits:
    """公司目前的限制（不快取）；沒有來源或來源回傳 None 時是 `defaults(settings)`。"""
    return _from_source(db, settings, company_id, now) or defaults(settings)


def has_source(db: Session, settings: Settings, company_id: uuid.UUID, now: datetime) -> bool:
    """來源有回傳限制（不是 None）；False 時管線維持地基行為。"""
    return _from_source(db, settings, company_id, now) is not None


def resolve(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime
) -> tuple[Limits, bool]:
    """(限制, 是否有來源)，存在 `db.info` 供同一個請求重複使用（換公司時重新計算）。"""
    meta = db.info.get(_META_KEY)
    if isinstance(meta, tuple) and meta[0] == company_id and LIMITS_KEY in db.info:
        return db.info[LIMITS_KEY], meta[1]
    found = _from_source(db, settings, company_id, now)
    out = found or defaults(settings)
    db.info[LIMITS_KEY] = out
    db.info[_META_KEY] = (company_id, found is not None)
    return out, found is not None


def _company_id(ctx: CommandContext) -> uuid.UUID:
    return ctx.require_workspace().id


def for_company(ctx: CommandContext) -> Limits:
    """命令或讀取的公司目前的限制（同一個請求內快取）。"""
    return resolve(ctx.db, ctx.settings, _company_id(ctx), ctx.now)[0]


def sourced(ctx: CommandContext) -> bool:
    """公司的限制來自方案或授權來源（不是地基預設值）。"""
    return resolve(ctx.db, ctx.settings, _company_id(ctx), ctx.now)[1]


# --- 命令檢查 --------------------------------------------------------------------------


def _reason_key(reason: str | None) -> ReadOnlyReason:
    return reason if reason in READ_ONLY_MESSAGES else "suspended"  # type: ignore[return-value]


def read_only_message(reason: str | None) -> str:
    """唯讀原因的白話訊息（不認得的原因用「暫停使用」）。"""
    return READ_ONLY_MESSAGES[_reason_key(reason)]


def read_only_problem(reason: str | None) -> Problem:
    key = _reason_key(reason)
    return Problem(403, "read_only", READ_ONLY_MESSAGES[key], detail={"reason": key})


def _plan_module_message(db: Session, settings: Settings, module: str) -> str:
    if settings.app.deployment == "self_hosted":
        return PLAN_MODULE_SELF_HOSTED
    spec = registry.get_spec(module, registry.PRODUCTION)
    label = spec.label if spec is not None else ""
    lookup = _PLAN_LOOKUP.get(settings.app.deployment)
    plan = lookup(db, module) if lookup is not None else None
    if not label or not plan:
        return PLAN_MODULE_GENERIC
    return f"{label}模組包含在{plan}"


def plan_module_message(db: Session, settings: Settings, module: str) -> str:
    """方案（或授權）不含模組時的白話訊息，與管線的 403 `plan_module` 相同（公司資料的「啟用
    模組」也用它說明為什麼不能啟用）。"""
    return _plan_module_message(db, settings, module)


def is_business_module(module: str | None) -> bool:
    """方案可以開關的業務模組：正式模式的模組清單中、而且有 ModuleSpec。"""
    return (
        module is not None
        and module in registry.PRODUCTION_MODULES
        and registry.get_spec(module, registry.PRODUCTION) is not None
    )


_RATE_HIT = text(
    "INSERT INTO company_write_rate (company_id, window_start, count) VALUES (:c, :now, 1) "
    "ON CONFLICT (company_id) DO UPDATE SET "
    "window_start = CASE WHEN company_write_rate.window_start <= :expired "
    "  THEN :now ELSE company_write_rate.window_start END, "
    "count = CASE WHEN company_write_rate.window_start <= :expired "
    "  THEN 1 ELSE company_write_rate.count + 1 END "
    "RETURNING count, window_start"
)


def _hit_rate(ctx: CommandContext, limit: int) -> None:
    """公司寫入速率（在公司列鎖內）；超過時 429 rate_limit。被擋下的命令隨交易回滾，不計數。"""
    row = ctx.db.execute(
        _RATE_HIT,
        {"c": _company_id(ctx), "now": ctx.now, "expired": ctx.now - RATE_WINDOW},
    ).one()
    count, start = row
    if count > limit:
        remaining = max(start + RATE_WINDOW - ctx.now, timedelta(seconds=1))
        raise Problem(
            429,
            "rate_limit",
            "這家公司這一分鐘的操作較多，請稍候再試",
            int(remaining.total_seconds() * 1000),
        )


def check_command(
    ctx: CommandContext,
    cmd: Command,
    owner_module: str | None,
    *,
    count_rate: bool = True,
) -> None:
    """方案檢查（順序見模組說明）。`owner_module` 是命令作用的模組（管線的模組閘，沒有時是
    宣告命令的模組）；不是業務模組時不做方案模組檢查。`count_rate=False` 用於鎖外的預先檢查。"""
    if cmd.kind == "preference":
        return
    found, has = resolve(ctx.db, ctx.settings, _company_id(ctx), ctx.now)
    if not found.write_allowed and not cmd.allowed_when_read_only:
        raise read_only_problem(found.read_only_reason)
    if is_business_module(owner_module) and owner_module not in found.modules:
        assert owner_module is not None
        raise Problem(
            403,
            "plan_module",
            _plan_module_message(ctx.db, ctx.settings, owner_module),
            detail={"module": owner_module},
        )
    if count_rate and has and ctx.actor_kind in ("account", "api_key"):
        _hit_rate(ctx, found.rate_limit_per_minute)


# --- 成員數 ----------------------------------------------------------------------------

BOOKKEEPER = "bookkeeper"

# 有效成員（未移除），只有 bookkeeper 角色的成員不佔名額（自架版直接指派的記帳士）；
# 雲端版的事務所委任不是 membership，本來就不計
_SEATS_USED = text(
    "SELECT count(*) FROM membership m "
    "WHERE m.company_id = :c AND m.status = 'active' AND NOT ("
    "  EXISTS (SELECT 1 FROM membership_role r WHERE r.company_id = m.company_id "
    "          AND r.account_id = m.account_id AND r.role = :bk) "
    "  AND NOT EXISTS (SELECT 1 FROM membership_role r WHERE r.company_id = m.company_id "
    "          AND r.account_id = m.account_id AND r.role <> :bk))"
)


def takes_seat(roles: Iterable[str]) -> bool:
    """角色是否佔用成員名額（只有 bookkeeper 的不佔）。"""
    return any(r != BOOKKEEPER for r in roles)


def seats_used(db: Session, company_id: uuid.UUID) -> int:
    return int(db.execute(_SEATS_USED, {"c": company_id, "bk": BOOKKEEPER}).scalar_one())


def check_seats(
    db: Session, settings: Settings, company_id: uuid.UUID, now: datetime, *, adding: int = 1
) -> None:
    """有效成員數加上 `adding` 超過方案的 `seats` 時 403 plan_seats；
    不限或 `adding <= 0` 時不檢查。"""
    if adding <= 0 or settings.app.mode != "production":
        return
    seats = for_company_db(db, settings, company_id, now).seats
    if seats is None:
        return
    if seats_used(db, company_id) + adding > seats:
        message = (
            f"成員已達授權上限 {seats} 人（記帳士不佔名額），請老闆聯絡我們增加授權人數"
            if settings.app.deployment == "self_hosted"
            else f"成員已達方案上限 {seats} 人（記帳士不佔名額），請老闆到『方案與帳單』加購人數"
        )
        raise Problem(403, "plan_seats", message, detail={"seats": seats})


# --- 啟動檢查 --------------------------------------------------------------------------


def required_read_only(action: str) -> bool:
    return any(fnmatchcase(action, pattern) for pattern in READ_ONLY_REQUIRED)


def unmatched_patterns(commands: Iterable[tuple[str, Command]]) -> list[str]:
    """還沒有任何已登記命令符合的樣式（之後的子專案才會登記的命令，例如 `billing.*`）。"""
    actions = [cmd.action for _, cmd in commands]
    return [p for p in READ_ONLY_REQUIRED if not any(fnmatchcase(a, p) for a in actions)]


def validate_read_only(commands: Iterable[tuple[str, Command]]) -> list[str]:
    """符合 `READ_ONLY_REQUIRED` 而且已登記的命令都必須 `allowed_when_read_only=True`；
    回傳不合規的說明（空清單表示通過）。"""
    return [
        f"{module} 的命令 {cmd.action} 在唯讀時必須放行（allowed_when_read_only=True）"
        for module, cmd in commands
        if required_read_only(cmd.action) and not cmd.allowed_when_read_only
    ]


# --- 掛鉤 ------------------------------------------------------------------------------


def install(settings: Settings) -> None:
    """啟動時登記依方案的掛鉤（`create_app` 與背景工作程序呼叫，preflight R-11）：
    子專案 5 的 API 金鑰數上限（`Limits.api_keys`；每分鐘次數維持子專案 5 的預設）。
    模擬模式（沙盒）用子專案 5 的預設值。"""
    from src.core import clock
    from src.platform.integrations import apikeys

    def api_key_limits(db: Session, workspace_id: uuid.UUID) -> apikeys.ApiKeyLimits:
        if settings.app.mode != "production":
            return apikeys.ApiKeyLimits()
        found = for_company_db(db, settings, workspace_id, clock.utcnow())
        return apikeys.ApiKeyLimits(max_keys=found.api_keys)

    apikeys.register_limits(api_key_limits)
