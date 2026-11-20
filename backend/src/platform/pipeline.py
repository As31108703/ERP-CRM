"""命令管線：所有寫入 API 共用的檢查、冪等收據、版本鎖、模組閘、一致性檢查與歷史紀錄。

同一個 session 的寫入以 `SELECT … FOR UPDATE` 鎖住 session 列而依序執行；
速率計數在鎖內先寫入，其餘步驟包在 SAVEPOINT 裡，任何一步失敗都只回滾 SAVEPOINT，
因此失敗的請求仍會計入速率限制，但業務資料、版本號、history 與收據完全不變。

正式模式（`APP__MODE=production`）走另一條分支，模擬模式的順序與行為不變：
1. 功能可用性（命令表，`commands.require_available`）；
2. `erpcrm_auth` → `auth_session` → 帳號（401 auth_required）；
3. 帳號速率（`APP__RATE_LIMIT_PER_MINUTE`）；2–3 在獨立的交易提交，之後失敗也計入速率；
4. 寫入：Origin 與 CSRF（`auth_session.csrf`）；
5. `X-Company-Id`：缺少或不是 UUID 時 422 company_required；
6. 有效角色（`permissions.effective_roles`），不是成員時 404 company_missing；
7. 寫入：`SELECT … FOR UPDATE` 鎖住公司的 workspace 列（同一家公司的寫入依序執行），
   取得鎖之後重新計算有效角色（並行的成員異動同樣鎖這一列，已經提交）；
8. 權限（命令宣告的 permission，讀取依賴指定的 permission），403 permission_denied；
9. Idempotency-Key：收據範圍 `(auth_session, company, key)`，保留 24 小時、沒有張數上限；
10. body；重送在這裡直接回原本的結果；之後是方案檢查（`limits.check_command`：唯讀 403
    read_only、方案模組 403 plan_module、公司寫入速率 429 rate_limit）與模組閘（只對業務模組，
    403 module_disabled）；11. handler，之後是方案的筆數上限（`limits_counted.check_plan_records`，
    403 plan_record_limit）；12. `workspace.seq` 加 1，history 的 seq 與 version 都記這個值；
13. 一致性檢查：略過工作區大小，集合筆數上限改用 `APP__RECORD_LIMIT`（預設不限制；有方案或
    授權來源時不檢查，改由第 11 步的方案上限）；
14. 稽核紀錄（`audit.command`）；15. 收據。全部在同一個交易，任何一步失敗整筆回滾。
提交之後才以背景工作寄出 handler 排入的信（`ctx.mails`）。

系統身分（`run_system`，子專案 2 §5.18 第 3 項）：背景工作寫入業務資料時以 `actor_kind="system"`
進入同一套步驟，差別只在身分：沒有帳號、工作階段、Origin 與 CSRF；權限改為命令是否宣告
`allow_system=True`；收據範圍 `(system, company, key)`；稽核紀錄 `actor_kind="system"`、
`account_id` 為空並記下代表的帳號。帳號身分的分支與模擬模式行為不變。

API 金鑰身分（`run_api_key`／`api_key_read`，子專案 5 §5.11）：外部系統以
`Authorization: Bearer <金鑰>` 呼叫開放 API。可用性 → 驗證金鑰（`apikeys.authenticate`）→
金鑰速率（`apikeys.hit`，獨立短交易，在鎖公司列之前提交，避免與撤銷命令「公司列 → 金鑰列」
的鎖順序相反）→ 公司＝金鑰所屬的公司，鎖公司列（模擬模式鎖擁有沙盒的 session 列），鎖內重新確認
金鑰仍有效 → 權限範圍（scope）→ Idempotency-Key（收據範圍 `(api_key, key)`、24 小時，回放
原本的狀態碼與本文）→ 正式模式的模組閘 → handler → 正式模式：序號與 history；模擬模式
（沙盒）：不寫 history、不動 `workspace.seq`，只遞增 session 版本 → 一致性檢查（兩種模式，
模擬模式含工作區大小上限）→ 正式模式寫稽核（`actor_kind="api_key"`、`account_id` 為空、
記下 `api_key_id`）→ 收據。模擬模式鎖的是擁有沙盒的 `workspace_session` 列，與畫面上的
命令同一把鎖。

平台支援人員（子專案 6 Task 12，preflight R-27）：請求帶 `X-Support-Grant` 時，
- 讀取（`company_read`／`touch_session`）改走支援身分（`support.identity.support_read`）：只在
  雲端正式模式、只接受 GET，需要 cookie `erpcrm_support` 與有效的支援授權，角色是
  `platform_support`（只有 `:read` 權限），每次查看都寫公司與平台的稽核紀錄；
- 寫入（命令、偏好、驗證路由）在 Origin 檢查之後、身分檢查之前一律 403 `support_read_only`
  （`reject_support_write`）。
"""

import functools
import hmac
import json
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NoReturn, NotRequired, TypedDict, TypeVar

import psycopg
from fastapi import BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import Engine, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core import clock
from src.core.canonical import digest
from src.core.ids import token_hex
from src.core.problem import Problem, ensure
from src.middleware import request_log
from src.middleware.session import hash_token, request_scheme, session_token
from src.modules.auth import service as auth_service
from src.modules.auth import throttle as auth_throttle
from src.modules.auth.entity import AccountRow, AuthSessionRow
from src.platform import (
    audit,
    commands,
    invariants,
    limits,
    limits_counted,
    metrics,
    permissions,
    ratelimit,
    receipts,
    records,
    registry,
)
from src.platform.context import CommandContext, HistoryRow, WorkspaceRow, WorkspaceSessionRow
from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyRow
from src.platform.receipts import RECEIPT_CAP, ReceiptOut, ReceiptRow

BODY_LIMIT = 32_768
IMPORT_BODY_LIMIT = 3 * 1024 * 1024
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,100}", re.ASCII)
# 系統身分的 key 由程式產生（例如 `posting:{event.id}`、`recurring:{id}:{yyyymm}`），
# 多允許 `.` 與 `:`
# 長度上限與收據的 `receipt.key VARCHAR(100)` 相同
_SYSTEM_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,100}", re.ASCII)
_VERSION_RE = re.compile(r"[0-9]+", re.ASCII)
# 版本號存在 int 欄位，超過這個長度的數字不可能相符，直接視為過期，避免轉換超長字串
_VERSION_MAX_DIGITS = 18
# 正式模式每個請求以 `X-Company-Id` 指定公司（標準的 8-4-4-4-12 UUID 寫法）
COMPANY_HEADER = "x-company-id"
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII | re.IGNORECASE
)
# 沒有指定權限的讀取（touch_session）在正式模式需要的權限
READ_PERMISSION = "company:read"
# 平台支援人員的請求以這個標頭帶支援授權 id（子專案 6 Task 12）
SUPPORT_HEADER = "x-support-grant"

Handler = Callable[[CommandContext, dict[str, Any]], str | None]
AuthHandler = Callable[[auth_service.AuthContext, dict[str, Any]], Any]
T = TypeVar("T")


def _outcome(out: object) -> str:
    """命令結果的監控分類：重送（收據回放）為 replayed，其他為 ok。"""
    if isinstance(out, dict):
        replayed = out.get("replayed")
    elif isinstance(out, JSONResponse):
        replayed = out.headers.get(REPLAYED_HEADER) == "true"
    else:
        replayed = getattr(out, "replayed", False)
    return "replayed" if replayed else "ok"


def _counted[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """命令的監控計數 `erpcrm_commands_total{action,outcome}`（子專案 6 Task 17）：`action` 是
    命令表宣告的名稱（關鍵字參數）；Problem 記為 rejected，其他例外記為 error。"""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        action = str(kwargs.get("action", ""))
        try:
            out = fn(*args, **kwargs)
        except Problem:
            metrics.count_command(action, "rejected")
            raise
        except Exception:
            metrics.count_command(action, "error")
            raise
        metrics.count_command(action, _outcome(out))
        return out

    return wrapper


class MutationResponse(TypedDict):
    result: str | None
    receipt: ReceiptOut
    csrf: str
    version: int
    replayed: bool
    # 正式模式：命令加入的提醒（`ctx.warnings`）；重送（replayed）時是空清單
    warnings: NotRequired[list[dict[str, Any]]]
    # 只回一次的值（`ctx.reveal`，例如新建金鑰的原文）：只在第一次執行時出現，
    # 不寫入收據與 history，重送（replayed）時沒有這個欄位
    reveal: NotRequired[dict[str, str]]
    # 邀請信因收件人額度延後寄出（`ctx.mail_deferred`）；只在第一次執行時出現
    mail_deferred: NotRequired[bool]


async def raw_body(request: Request) -> bytes:
    """FastAPI 依賴：讀取原始 body。

    最多讀到備份匯入上限多 1 byte 就停，超過上限的請求由管線的 body_limit 檢查回 413。
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        chunks.append(chunk)
        size += len(chunk)
        if size > IMPORT_BODY_LIMIT:
            break
    return b"".join(chunks)


def _session_query(token_hash: str):  # SQLModel select 的型別冗長，交給推論
    return (
        select(WorkspaceSessionRow)
        .where(WorkspaceSessionRow.token_hash == token_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_session(db: Session, token: str, now: datetime) -> WorkspaceSessionRow:
    """取得並鎖住權杖對應的 session 列；不存在就建立（同權杖並行建立時只會有一筆）。"""
    token_hash = hash_token(token)
    row = db.exec(_session_query(token_hash)).first()
    if row is None:
        db.execute(
            pg_insert(WorkspaceSessionRow.__table__)
            .values(
                id=uuid.uuid4(),
                token_hash=token_hash,
                csrf=token_hex(32),
                version=0,
                last_seen_at=now,
                rate_start=now,
                rate_count=0,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=["token_hash"])
        )
        row = db.exec(_session_query(token_hash)).one()
    return row


def session_now(row: WorkspaceSessionRow) -> datetime:
    """取得鎖之後讀取的目前時間，且不早於該 session 最後存取時間。

    系統時鐘可能倒退（WSL 實測約 1.5 秒）；同一 session 的請求依鎖序執行，
    取最大值讓時間對每個工作區單調不減，更正與申請紀錄的時間順序規則才不會誤判。
    """
    now = clock.utcnow()
    last = row.last_seen_at
    return max(now, last) if last is not None else now


def load_workspace(db: Session, session_id: uuid.UUID) -> WorkspaceRow | None:
    stmt = (
        select(WorkspaceRow)
        .where(WorkspaceRow.session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return db.exec(stmt).first()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def begin_consistent_read(db: Session, row: WorkspaceSessionRow) -> None:
    """在 db 目前沒有交易時，以 REPEATABLE READ 開始下一個交易，並在交易內重新讀取 session 列。

    GET 的讀取分成多個查詢（各模組快照、報表、工作台）；預設的 READ COMMITTED 每個查詢各自
    取快照，並行命令在讀取途中提交就會讀到前後不一致的資料。REPEATABLE READ 讓整次讀取
    共用第一個查詢時的快照，也不會擋住命令寫入。交易結束後連線歸還連線池時隔離等級會還原。

    session 列（版本號、csrf）是在前一個交易鎖住讀取的，提交後到這裡之間可能有命令提交；
    refresh 是交易內的第一個查詢，版本號因此與之後讀到的業務資料出自同一份快照。
    `db.get(WorkspaceSessionRow, …)` 取得的是同一個物件，也會看到更新後的值。"""
    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    db.refresh(row)


def touch_session(request: Request) -> Iterator[CommandContext]:
    """GET 用的 FastAPI 依賴：計入速率限制、更新最後存取時間並提交，
    再以單一 REPEATABLE READ 交易交出唯讀用的 context。

    正式模式改走 `company_read(READ_PERMISSION)`：以 `erpcrm_auth` 確認帳號與公司，
    不建立模擬 session。"""
    if _settings(request).app.mode == "production":
        yield from _production_read(request, READ_PERMISSION)
        return
    with Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            row = lock_session(db, session_token(request), clock.utcnow())
            # 速率與存取時間以取得鎖之後為準，且同一 session 單調不減
            now = session_now(row)
            ratelimit.hit(row, now)
            db.commit()
        except BaseException:
            db.rollback()
            raise
        begin_consistent_read(db, row)
        yield CommandContext(
            db=db,
            session_row=row,
            workspace=load_workspace(db, row.id),
            now=now,
            settings=_settings(request),
        )


def _origin_ok(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    origin = origin.lower()
    allowed = [o.rstrip("/").lower() for o in settings.app.allowed_origins]
    if allowed:
        return origin in allowed
    forwarded_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = forwarded_host or request.headers.get("host", "")
    if not host:
        return False
    scheme = request_scheme(request.scope, request.headers)
    return origin == f"{scheme}://{host}".lower()


def _json_invalid() -> NoReturn:
    raise Problem(422, "json_invalid", "JSON 格式不符")


def _reject_constant(_name: str) -> NoReturn:
    # NaN、Infinity 不是合法 JSON
    _json_invalid()


def _parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        _json_invalid()


def check_origin_csrf(request: Request, settings: Settings, row: WorkspaceSessionRow) -> None:
    """寫入請求的 Origin 與 CSRF 檢查（命令管線第 4–5 步，偏好寫入共用）。"""
    check_origin(request, settings)
    check_csrf(request, row.csrf)


def check_origin(request: Request, settings: Settings) -> None:
    ensure(_origin_ok(request, settings), 403, "origin_invalid", "拒絕跨來源寫入")


def check_csrf(request: Request, expected: str) -> None:
    csrf = request.headers.get("x-csrf-token", "")
    ensure(
        hmac.compare_digest(csrf.encode("utf-8"), expected.encode("utf-8")),
        403,
        "csrf_invalid",
        "工作區驗證失敗",
    )


# 交易因鎖衝突被資料庫中止：請求本身沒有錯，稍後重試即可
_RETRYABLE = (psycopg.errors.DeadlockDetected, psycopg.errors.LockNotAvailable)
_RETRY_AFTER_MS = 1000


@contextmanager
def retry_on_lock_conflict() -> Iterator[None]:
    """死結或鎖逾時轉成 429 rate_limit（稍後再試），不會變成 500。"""
    try:
        yield
    except DBAPIError as exc:
        if isinstance(exc.orig, _RETRYABLE):
            # 只記錯誤類型，不記 SQL、參數或任何請求資料
            logger.warning("資料庫鎖衝突（{}），回 429 請稍後再試", type(exc.orig).__name__)
            raise Problem(429, "rate_limit", "操作較密集，請稍候再試", _RETRY_AFTER_MS) from None
        raise


def support_requested(request: Request) -> bool:
    """請求帶 `X-Support-Grant`（平台支援人員）。"""
    return SUPPORT_HEADER in request.headers


def support_read_only() -> Problem:
    return Problem(403, "support_read_only", "平台支援人員只能查看，不能修改資料")


def reject_support_write(request: Request, settings: Settings) -> None:
    """寫入請求帶 `X-Support-Grant`：Origin 檢查之後、任何身分檢查之前一律 403
    `support_read_only`（平台支援人員只能查看）。不帶標頭的請求不受影響。"""
    if support_requested(request):
        check_origin(request, settings)
        raise support_read_only()


def company_header(request: Request) -> uuid.UUID:
    """`X-Company-Id`；缺少或不是 UUID 時 422 company_required。"""
    raw = request.headers.get(COMPANY_HEADER, "").strip()
    if _UUID_RE.fullmatch(raw) is None:
        raise Problem(422, "company_required", "請先選擇公司")
    return uuid.UUID(raw)


def _production_account(request: Request, settings: Settings) -> tuple[AccountRow, AuthSessionRow]:
    """正式模式第 2–3 步：帳號（401 auth_required）與帳號速率。在獨立的交易提交，
    之後的步驟失敗也計入速率；超過上限（429）的請求不計數。"""
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            account, auth_session = auth_service.require_account(
                request, db, rate_limit=settings.app.rate_limit_per_minute
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return account, auth_session


def load_company(
    db: Session, company_id: uuid.UUID, *, lock: bool = False, include_archived: bool = False
) -> WorkspaceRow:
    """正式模式的公司（未封存）；`lock` 時以 `SELECT … FOR UPDATE` 鎖住。不存在時 404。

    `include_archived` 只給 `run_system` 執行 `module_exempt` 的保存期限命令（例如個資遮蔽）：
    已封存公司的法定義務照樣要執行。其他路徑一律不帶，已封存的公司照樣 404。"""
    conditions = [
        WorkspaceRow.id == company_id,
        WorkspaceRow.tax_id.is_not(None),  # type: ignore[union-attr]
    ]
    if not include_archived:
        conditions.append(WorkspaceRow.archived_at.is_(None))  # type: ignore[union-attr]
    stmt = select(WorkspaceRow).where(*conditions).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    workspace = db.exec(stmt).first()
    if workspace is None:
        raise permissions.company_missing()
    return workspace


def company_context(
    db: Session,
    settings: Settings,
    account: AccountRow,
    auth_session: AuthSessionRow,
    company_id: uuid.UUID,
    *,
    lock: bool,
    request: Request | None = None,
) -> CommandContext:
    """正式模式第 6–7 步：有效角色（不是成員時 404 company_missing），寫入時鎖住公司列。

    先確認是成員才加鎖，非成員無法藉由請求鎖住別人的公司；取得鎖之後重新計算角色，
    讓同時進行的成員異動（同樣鎖公司列）在權限檢查之前生效。"""
    deployment = settings.app.deployment
    roles, firm_id = permissions.effective_roles(db, account.id, company_id, deployment=deployment)
    workspace = load_company(db, company_id, lock=lock)
    if lock:
        roles, firm_id = permissions.effective_roles(
            db, account.id, company_id, deployment=deployment
        )
    ctx = CommandContext(
        db=db,
        session_row=None,
        workspace=workspace,
        now=clock.utcnow(),
        settings=settings,
        mode="production",
        account=account,
        auth_session=auth_session,
        roles=roles,
        firm_id=firm_id,
    )
    production_limits(ctx)
    if request is not None:
        # 請求日誌的公司 id：確認是成員之後才記（只有 id，不記標頭原文或公司名稱）
        request_log.note(request, company_id=workspace.id)
    return ctx


def production_limits(ctx: CommandContext) -> None:
    """正式模式命令與讀取的模式標記（見 `records.session_mode`）與筆數上限（見
    `records.record_limit`）：有方案或授權來源時地基的 422 record_limit 不檢查，改由
    `limits_counted.check_plan_records` 擋（403 plan_record_limit）；沒有來源時沿用
    `APP__RECORD_LIMIT`。"""
    db = ctx.db
    db.info[records.PRODUCTION_LIMIT_KEY] = (
        None if limits.sourced(ctx) else ctx.settings.app.record_limit
    )
    db.info[records.MODE_KEY] = records.PRODUCTION


def module_gate(workspace: WorkspaceRow, module: str | None) -> None:
    """模組閘：只對業務模組（有 ModuleSpec 的模組）檢查公司是否啟用（preflight R-1）；
    平台功能（例如匯入的 `migration`）沒有 ModuleSpec，不在 `workspace.modules`，不檢查。"""
    if module is not None and registry.get_spec(module, registry.PRODUCTION) is not None:
        ensure(module in workspace.modules, 403, "module_disabled", "模組未啟用")


_SESSION_UNDER_LOCK = text("SELECT csrf FROM auth_session WHERE id = :id FOR SHARE")


def recheck_session(db: Session, request: Request, auth_session: AuthSessionRow) -> None:
    """寫入時在公司列鎖之內重新確認工作階段（鎖的順序：公司列 → 工作階段列）。

    第 2–3 步在另一個交易提交，之後工作階段可能被並行的請求作廢（登出、改密碼、再次驗證
    失敗過多）或輪換 csrf（切換公司）。以 `FOR SHARE` 讀取：不存在時 401 auth_required，
    並以最新的 csrf 重新比對；作廢工作階段的請求會等到這個命令提交之後才刪除它。"""
    row = db.execute(_SESSION_UNDER_LOCK, {"id": auth_session.id}).first()
    if row is None:
        raise Problem(401, "auth_required", "請先登入")
    check_csrf(request, row.csrf)


def _production_read(request: Request, permission: str) -> Iterator[CommandContext]:
    """正式模式的讀取：帳號 → 帳號速率 → `X-Company-Id` → 有效角色 → 權限，
    之後以單一 REPEATABLE READ 交易交出唯讀用的 context（不加鎖、不寫入）。

    請求帶 `X-Support-Grant` 時改走平台支援人員的唯讀身分（`support.identity.support_read`），
    不看 `erpcrm_auth`。"""
    settings = _settings(request)
    if support_requested(request):
        from src.modules.support import identity

        yield from identity.support_read(request, settings, permission)
        return
    account, auth_session = _production_account(request, settings)
    company_id = company_header(request)
    with Session(request.app.state.engine, expire_on_commit=False) as db:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        ctx = company_context(
            db, settings, account, auth_session, company_id, lock=False, request=request
        )
        permissions.check(ctx, permission)
        yield ctx


def company_read(permission: str) -> Callable[[Request], Iterator[CommandContext]]:
    """讀取路由的 FastAPI 依賴：正式模式依上列順序檢查並要求 `permission`；
    模擬模式與 `touch_session` 相同。
    用法：`ctx: CommandContext = Depends(company_read("crm:read"))`。

    功能可用性由路由或 router 的 `available(...)` 依賴負責（在這個依賴之前執行）。"""

    def dependency(request: Request) -> Iterator[CommandContext]:
        if _settings(request).app.mode != "production":
            yield from touch_session(request)
            return
        yield from _production_read(request, permission)

    return dependency


def _deliver_mails(
    settings: Settings, mails: list[tuple[str, str, str]], background: BackgroundTasks | None
) -> None:
    """提交之後寄出 handler 排入的信；有背景工作時在回應送出後才寄。"""
    for to, subject, content in mails:
        if background is not None:
            background.add_task(auth_service.deliver, settings, to, subject, content)
        else:
            auth_service.deliver(settings, to, subject, content)


def parse_body(raw: bytes, body_limit: int = BODY_LIMIT) -> dict[str, Any]:
    """body 大小與 JSON 物件檢查（命令管線第 8–9 步）。"""
    ensure(len(raw) <= body_limit, 413, "body_limit", "請求太大")
    body = _parse_json(raw)
    ensure(isinstance(body, dict), 422, "payload_invalid", "參數不符")
    return body


def _precheck_access(
    request: Request,
    settings: Settings,
    account: AccountRow,
    auth_session: AuthSessionRow,
    company_id: uuid.UUID,
    action: str,
    module: str | None,
    *,
    limits_check: bool = True,
) -> None:
    """`before_lock` 之前的唯讀檢查（不加鎖）：成員資格（不是成員 404 company_missing）、
    命令權限（403 permission_denied）、方案（唯讀與方案模組，不計速率）與模組閘（403
    module_disabled）。鎖內照常重新檢查。重送（`limits_check=False`）不做方案檢查：重送不寫入
    任何資料，鎖內直接回原本的結果（preflight R-3）。"""
    with Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            ctx = company_context(
                db, settings, account, auth_session, company_id, lock=False, request=request
            )
            command = commands.get(action)
            permissions.check(ctx, command.permission)
            if limits_check:
                limits.check_command(ctx, command, _plan_module(action, module), count_rate=False)
            module_gate(ctx.require_workspace(), module)
        finally:
            db.rollback()


def _has_receipt(request: Request, auth_session: AuthSessionRow, company_id: uuid.UUID) -> bool:
    """`before_lock` 之前的唯讀查詢：這個工作階段、公司與 Idempotency-Key 已經有收據（重送）。
    只用來省掉重送時的準備工作；鎖內照常比對收據與參數摘要。"""
    key = request.headers.get("idempotency-key", "")
    if _KEY_RE.fullmatch(key) is None:
        return False
    with Session(request.app.state.engine) as db:
        try:
            return receipts.find_production(db, auth_session.id, company_id, key) is not None
        finally:
            db.rollback()


def _plan_module(action: str, module: str | None) -> str | None:
    """方案檢查的模組：管線的模組閘；沒有時是宣告命令的模組。"""
    return module if module is not None else commands.module_of(action)


class CommandPipeline:
    def preference(
        self,
        request: Request,
        raw: bytes,
        *,
        action: str,
        handler: Callable[[CommandContext, dict[str, Any]], T],
        body_limit: int = BODY_LIMIT,
    ) -> T:
        """不影響業務資料的偏好寫入（例如教學畫面設定）：同樣鎖住 session 列、計入速率限制，
        並檢查 Origin、CSRF 與 body，但不需要 Idempotency-Key 與 If-Match-Version，
        也不增加版本號、不寫 history 與收據。handler 失敗時只回滾 SAVEPOINT。

        `action` 是命令表宣告的偏好命令；正式模式下先確認可用，再鎖 session 與檢查 Origin、CSRF。"""
        settings = _settings(request)
        # 正式模式下關閉的功能在任何資料庫動作之前回 404：不建立 session、不計入速率，
        # 也不會被 429、Origin 或 CSRF 蓋掉；模擬模式不檢查
        commands.require_available(settings, action, None, path=commands.route_path(request))
        if settings.app.mode == "production":
            return self._production_preference(
                request,
                raw,
                settings=settings,
                action=action,
                handler=handler,
                body_limit=body_limit,
            )
        token = session_token(request)
        with Session(request.app.state.engine, expire_on_commit=False) as db:
            try:
                row = lock_session(db, token, clock.utcnow())
                now = session_now(row)
                ratelimit.hit(row, now)
                db.flush()
            except BaseException:
                db.rollback()
                raise

            savepoint = db.begin_nested()
            try:
                check_origin_csrf(request, settings, row)
                body = parse_body(raw, body_limit)
                workspace = load_workspace(db, row.id)
                ensure(workspace is not None, 409, "workspace_missing", "請先建立工作區")
                ctx = CommandContext(
                    db=db, session_row=row, workspace=workspace, now=now, settings=settings
                )
                out = handler(ctx, body)
                db.flush()
                savepoint.commit()
            except BaseException:
                savepoint.rollback()
                db.commit()
                raise
            db.commit()
            return out

    @_counted
    def mutate(
        self,
        request: Request,
        raw: bytes,
        *,
        action: str,
        handler: Handler,
        needs_workspace: bool = True,
        module: str | None = None,
        body_limit: int = BODY_LIMIT,
        prunes_receipts: bool = False,
        bypass_receipt_cap: bool = False,
        background: BackgroundTasks | None = None,
        before_lock: Callable[[uuid.UUID], None] | None = None,
    ) -> MutationResponse:
        """業務命令。`background` 只用於正式模式寄信（handler 排入 `ctx.mails`）。

        `before_lock(company_id)`：在取得公司列鎖之前執行的準備工作（例如解析上傳檔），
        只在正式模式提供。先以不加鎖的唯讀交易確認成員資格（有效角色）、命令權限與模組閘，
        都通過、而且 Idempotency-Key 格式正確（否則 422 key_required）才呼叫，參數是已驗證的
        公司 id；鎖內照常重新檢查。不碰業務資料，拋出的 Problem 照常回給客戶端；結果由呼叫端
        自己帶進 handler。同一個 Idempotency-Key 已有收據（重送）時不呼叫（鎖內直接回原本的
        結果，handler 也不執行）。"""
        settings = _settings(request)
        # 同 preference：關閉的命令在鎖 session 與速率計數之前回 404；模擬模式不檢查
        commands.require_available(settings, action, module, path=commands.route_path(request))
        if settings.app.mode == "production":
            return self._production_mutate(
                request,
                raw,
                settings=settings,
                action=action,
                handler=handler,
                module=module,
                body_limit=body_limit,
                background=background,
                before_lock=before_lock,
            )
        if before_lock is not None:
            raise RuntimeError("before_lock 只用於正式模式的命令")
        token = session_token(request)
        with Session(request.app.state.engine, expire_on_commit=False) as db:
            try:
                # 1–2：解析並鎖住 session 列
                row = lock_session(db, token, clock.utcnow())
                # 鎖可能等了一段時間，之後的步驟以取得鎖之後的時間為準
                now = session_now(row)
                # 3：速率限制；計數在 SAVEPOINT 之外，後續步驟失敗也會保留
                ratelimit.hit(row, now)
                db.flush()
            except BaseException:
                db.rollback()
                raise

            savepoint = db.begin_nested()
            try:
                response = self._run(
                    db,
                    row,
                    request,
                    raw,
                    now=now,
                    settings=settings,
                    action=action,
                    handler=handler,
                    needs_workspace=needs_workspace,
                    module=module,
                    body_limit=body_limit,
                    prunes_receipts=prunes_receipts,
                    bypass_receipt_cap=bypass_receipt_cap,
                )
                savepoint.commit()
            except BaseException:
                savepoint.rollback()
                # 21：只提交速率計數與最後存取時間
                db.commit()
                raise
            db.commit()
            return response

    def _production_preference(
        self,
        request: Request,
        raw: bytes,
        *,
        settings: Settings,
        action: str,
        handler: Callable[[CommandContext, dict[str, Any]], T],
        body_limit: int,
    ) -> T:
        """正式模式的偏好寫入：帳號、速率、Origin＋CSRF、公司、角色、公司列鎖、權限、body、
        handler。不需要 Idempotency-Key，不增加序號，不寫 history 與收據。"""
        reject_support_write(request, settings)
        account, auth_session = _production_account(request, settings)
        check_origin(request, settings)
        check_csrf(request, auth_session.csrf)
        company_id = company_header(request)
        with (
            retry_on_lock_conflict(),
            Session(request.app.state.engine, expire_on_commit=False) as db,
        ):
            try:
                ctx = company_context(
                    db, settings, account, auth_session, company_id, lock=True, request=request
                )
                recheck_session(db, request, auth_session)
                permissions.check(ctx, commands.get(action).permission)
                body = parse_body(raw, body_limit)
                out = handler(ctx, body)
                db.flush()
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return out

    def _production_mutate(
        self,
        request: Request,
        raw: bytes,
        *,
        settings: Settings,
        action: str,
        handler: Handler,
        module: str | None,
        body_limit: int,
        background: BackgroundTasks | None,
        before_lock: Callable[[uuid.UUID], None] | None = None,
    ) -> MutationResponse:
        """正式模式的業務命令（順序見模組說明）。整個命令在同一個交易，失敗時整筆回滾；
        速率計數在第 3 步已另外提交。平台支援人員（帶 `X-Support-Grant`）在 Origin 檢查之後、
        身分檢查之前一律 403 `support_read_only`。"""
        reject_support_write(request, settings)
        account, auth_session = _production_account(request, settings)
        # 4：Origin 與 CSRF
        check_origin(request, settings)
        check_csrf(request, auth_session.csrf)
        # 5：公司
        company_id = company_header(request)
        # 鎖外的準備工作（例如解析上傳檔），不佔公司列鎖；先確認成員、權限與模組閘
        if before_lock is not None:
            # 重送（已有同一個 Idempotency-Key 的收據）時鎖內直接回原本的結果，不必做準備工作，
            # 也不做方案檢查（唯讀或降級之後重送照樣拿到原本的結果）
            replay = _has_receipt(request, auth_session, company_id)
            _precheck_access(
                request,
                settings,
                account,
                auth_session,
                company_id,
                action,
                module,
                limits_check=not replay,
            )
            # 準備工作可能呼叫外部服務（例如加值中心）：沒有合格的 Idempotency-Key 時先擋下，
            # 不讓一個鎖內才會被拒絕（422 key_required）的請求在外部留下結果
            key = request.headers.get("idempotency-key", "")
            ensure(_KEY_RE.fullmatch(key) is not None, 422, "key_required", "請提供操作識別")
            if not replay:
                before_lock(company_id)
        with (
            retry_on_lock_conflict(),
            Session(request.app.state.engine, expire_on_commit=False) as db,
        ):
            try:
                # 6–7：有效角色與公司列鎖
                ctx = company_context(
                    db, settings, account, auth_session, company_id, lock=True, request=request
                )
                # 7 之後：工作階段仍有效、csrf 仍相符（並行的登出或輪換）
                recheck_session(db, request, auth_session)
                workspace = ctx.require_workspace()
                # 8：權限，之後是方案檢查與模組閘
                command = commands.get(action)
                permissions.check(ctx, command.permission)
                # 9：Idempotency-Key
                key = request.headers.get("idempotency-key", "")
                ensure(_KEY_RE.fullmatch(key) is not None, 422, "key_required", "請提供操作識別")
                # 10：body；摘要綁定路徑與 body（正式模式沒有工作區版本）
                body = parse_body(raw, body_limit)
                request_hash = digest({"path": request.url.path, "body": body})
                prior = receipts.find_production(db, auth_session.id, workspace.id, key)
                if prior is not None:
                    ensure(
                        prior["hash"] == request_hash,
                        409,
                        "idempotency_conflict",
                        "相同識別不能使用不同參數",
                    )
                    db.rollback()
                    return {
                        "result": prior["result"],
                        "receipt": receipts.production_out(prior),
                        "csrf": auth_session.csrf,
                        "version": workspace.seq,
                        "replayed": True,
                        "warnings": [],
                    }
                # 方案檢查（唯讀、方案模組、公司寫入速率），重送不檢查（不寫入任何資料）
                limits.check_command(ctx, command, _plan_module(action, module))
                module_gate(workspace, module)
                # 11：業務邏輯；稽核紀錄從這裡開始記下資料列的變動
                expected = workspace.seq
                audit.track(db, request)
                result = handler(ctx, body)
                db.flush()
                # 方案的筆數上限（只計這次新增了列的集合）
                limits_counted.check_plan_records(ctx)
                # 12：序號與 history
                workspace.seq = expected + 1
                db.add(
                    HistoryRow(
                        workspace_id=workspace.id,
                        action=action,
                        result=result,
                        version=workspace.seq,
                        seq=workspace.seq,
                        created_at=ctx.now,
                    )
                )
                # 13：一致性檢查
                invariants.check_all(ctx)
                # 14：稽核紀錄
                audit_hook(ctx, action, result)
                # 15：收據
                receipt = receipts.record_production(
                    db,
                    auth_session_id=auth_session.id,
                    company_id=workspace.id,
                    key=key,
                    hash=request_hash,
                    expected_version=expected,
                    version=workspace.seq,
                    action=action,
                    result=result,
                    created_at=ctx.now,
                )
                db.flush()
                db.commit()
            except BaseException:
                db.rollback()
                raise
        _deliver_mails(settings, ctx.mails, background)
        response: MutationResponse = {
            "result": result,
            "receipt": receipts.production_out(receipt),
            "csrf": auth_session.csrf,
            "version": workspace.seq,
            "replayed": False,
            "warnings": ctx.warnings,
        }
        if ctx.reveal is not None:
            response["reveal"] = ctx.reveal
        if ctx.mail_deferred:
            response["mail_deferred"] = True
        return response

    def auth_write(
        self,
        request: Request,
        raw: bytes,
        *,
        action: str,
        handler: AuthHandler,
        response: Response,
        background: BackgroundTasks,
        requires_session: bool,
        lock: AuthHandler | None = None,
        body_limit: int = BODY_LIMIT,
    ) -> Any:
        """正式模式驗證路由的寫入（註冊、登入、登出、密碼、兩步驟驗證）。

        1. 功能可用性（命令表）；2. Origin；
        3. 有工作階段的路由：`erpcrm_auth` 對應的帳號（401 auth_required）、帳號速率限制；
           沒有工作階段的五個路由（register、verify、login、password/forgot、password/reset）：
           每個 IP 的速率限制。這一步失敗時整筆回滾，超過上限的請求不計數；
        4. 有工作階段的路由檢查 CSRF（`auth_session.csrf`）；5. body；
        6. `lock`（例如登入節流）在 SAVEPOINT 之外鎖住計數列，回滾 SAVEPOINT 不會釋放。
           鎖的順序固定為「節流列 → 帳號列 → 工作階段列」：有工作階段的路由先只讀取帳號，
           取得節流列鎖之後才計入帳號速率（鎖帳號列）並更新工作階段；
        7. handler 在 SAVEPOINT 內執行；失敗時只回滾 SAVEPOINT，再執行 `ctx.after_failure`
           （例如登入失敗計數）並提交，速率與失敗計數因此保留；
        8. 提交之後才排入寄信（背景工作，在回應送出後執行），寄信耗時不影響回應時間，
           也不會寄出交易沒有成功的連結。
        死結或鎖逾時回 429 rate_limit（見 `retry_on_lock_conflict`）。"""
        settings = _settings(request)
        commands.require_available(settings, action, None, path=commands.route_path(request))
        check_origin(request, settings)
        reject_support_write(request, settings)
        with retry_on_lock_conflict():
            return self._auth_write(
                request,
                raw,
                settings=settings,
                handler=handler,
                response=response,
                background=background,
                requires_session=requires_session,
                lock=lock,
                body_limit=body_limit,
            )

    def _auth_write(
        self,
        request: Request,
        raw: bytes,
        *,
        settings: Settings,
        handler: AuthHandler,
        response: Response,
        background: BackgroundTasks,
        requires_session: bool,
        lock: AuthHandler | None,
        body_limit: int,
    ) -> Any:
        with Session(request.app.state.engine, expire_on_commit=False) as db:
            now = clock.utcnow()
            ctx = auth_service.new_context(request, db, now, response)
            locked = False
            try:
                if requires_session:
                    account, session = auth_service.require_account(
                        request, db, now=now, touch_session=False
                    )
                    ctx.account, ctx.auth_session = account, session
                    if lock is not None:
                        # 再次輸入密碼的操作：先鎖節流列，再鎖帳號列與工作階段列
                        lock(ctx, {})
                        locked = True
                    auth_service.touch(
                        db, account, session, now, settings.app.rate_limit_per_minute
                    )
                    if lock is None:
                        # 沒有節流列鎖的路由：速率與最後存取時間先提交，釋放帳號列與工作階段列，
                        # handler 才能依「公司列 → 邀請 → 帳號」的順序上鎖（例如接受邀請）。
                        # 失敗時原本也會提交這兩項，結果相同
                        db.commit()
                else:
                    auth_throttle.hit_ip(db, ctx.ip, now)
                db.flush()
            except BaseException:
                db.rollback()
                raise

            savepoint = None
            try:
                if ctx.auth_session is not None:
                    check_csrf(request, ctx.auth_session.csrf)
                body = parse_body(raw, body_limit)
                if lock is not None and not locked:
                    lock(ctx, body)
                savepoint = db.begin_nested()
                out = handler(ctx, body)
                db.flush()
                savepoint.commit()
            except BaseException:
                if savepoint is not None and savepoint.is_active:
                    savepoint.rollback()
                for after in ctx.after_failure:
                    after()
                db.commit()
                raise
            db.commit()
        for to, subject, content in ctx.mails:
            background.add_task(auth_service.deliver, settings, to, subject, content)
        return out

    def _run(
        self,
        db: Session,
        row: WorkspaceSessionRow,
        request: Request,
        raw: bytes,
        *,
        now: datetime,
        settings: Settings,
        action: str,
        handler: Handler,
        needs_workspace: bool,
        module: str | None,
        body_limit: int,
        prunes_receipts: bool,
        bypass_receipt_cap: bool,
    ) -> MutationResponse:
        headers = request.headers
        # 4–5：Origin 與 CSRF
        check_origin_csrf(request, settings, row)
        # 6：Idempotency-Key
        key = headers.get("idempotency-key", "")
        ensure(_KEY_RE.fullmatch(key) is not None, 422, "key_required", "請提供操作識別")
        # 7：If-Match-Version
        expected = headers.get("if-match-version", "")
        ensure(
            _VERSION_RE.fullmatch(expected) is not None, 428, "version_required", "請提供工作區版本"
        )
        # 8–9：body 大小與 JSON
        body = parse_body(raw, body_limit)
        # 10：請求摘要綁定路徑、body 與預期版本字串
        request_hash = digest({"path": request.url.path, "body": body, "expected": expected})
        # 11：重播（必須在版本比對之前：前端重送時帶的是原本的版本號）
        prior = receipts.find(db, row.id, key)
        if prior is not None:
            ensure(
                prior.hash == request_hash,
                409,
                "idempotency_conflict",
                "相同識別不能使用不同參數",
            )
            return {
                "result": prior.result,
                "receipt": receipts.to_out(prior),
                "csrf": row.csrf,
                "version": row.version,
                "replayed": True,
            }
        # 12：版本鎖
        expected_version = int(expected) if len(expected) <= _VERSION_MAX_DIGITS else -1
        ensure(expected_version == row.version, 412, "version_stale", "工作區版本已更新")
        # 13：收據上限
        if not bypass_receipt_cap:
            ensure(
                receipts.count(db, row.id) < RECEIPT_CAP,
                429,
                "receipt_limit",
                "操作數已達試用上限，請先備份，再清除或還原工作區",
            )
        # 14：工作區
        workspace = load_workspace(db, row.id)
        if needs_workspace:
            ensure(workspace is not None, 409, "workspace_missing", "請先建立工作區")
        # 15：模組閘
        if module is not None:
            ensure(
                workspace is not None and module in workspace.modules,
                403,
                "module_disabled",
                "模組未啟用",
            )
        # 16：業務邏輯
        ctx = CommandContext(
            db=db, session_row=row, workspace=workspace, now=now, settings=settings
        )
        result = handler(ctx, body)
        db.flush()
        # handler 可能建立或刪除工作區（setup、clear、import），以資料庫現況為準
        ctx.workspace = load_workspace(db, row.id)
        # 17：版本號
        row.version += 1
        # 18：history 只記業務命令（setup、clear、import 不記）
        if needs_workspace and ctx.workspace is not None:
            db.add(
                HistoryRow(
                    workspace_id=ctx.workspace.id,
                    action=action,
                    result=result,
                    version=row.version,
                    created_at=now,
                )
            )
        # 19：一致性檢查在版本號與 history 寫入之後，檢查的是命令完成後的完整工作區
        # （工作區大小含新的 history 與版本號）；失敗時兩者隨 SAVEPOINT 一起回滾
        invariants.check_all(ctx)
        # 20：收據；已達上限時，可修剪的操作先修剪到最近 100 筆
        if prunes_receipts and receipts.count(db, row.id) >= RECEIPT_CAP:
            receipts.prune(db, row.id)
        receipt = ReceiptRow(
            session_id=row.id,
            key=key,
            hash=request_hash,
            expected_version=expected_version,
            version=row.version,
            action=action,
            result=result,
            created_at=now,
        )
        receipts.record(db, receipt)
        db.flush()
        response: MutationResponse = {
            "result": result,
            "receipt": receipts.to_out(receipt),
            "csrf": row.csrf,
            "version": row.version,
            "replayed": False,
        }
        if ctx.reveal is not None:
            response["reveal"] = ctx.reveal
        return response


def audit_hook(ctx: CommandContext, action: str, result: str | None) -> None:
    """正式模式命令的稽核紀錄（命令管線第 14 步），與命令的效果在同一個交易。"""
    audit.command(ctx, action, result)


@dataclass(frozen=True)
class SystemResult:
    result: str | None
    replayed: bool


@_counted
def run_system(
    engine: Engine,
    settings: Settings,
    *,
    company_id: uuid.UUID,
    action: str,
    handler: Handler,
    payload: dict[str, Any],
    key: str,
    on_behalf_of_account_id: uuid.UUID | None = None,
) -> SystemResult:
    """以系統身分執行命令（背景工作用）：可用性 → 鎖公司列（已封存的公司只有 `module_exempt`
    的保存期限命令可以執行，其餘 404 company_missing）→ `allow_system`（403
    permission_denied）→ 收據 `(system, company, key)`、24 小時 → 模組閘（`module_exempt` 的
    保存期限命令略過）→ handler →
    `workspace.seq` 與 history → 一致性檢查 → 稽核（`actor_kind="system"`）→ 收據。
    全部在同一個交易，任何一步失敗整筆回滾；死結或鎖逾時回 429 rate_limit。

    `payload` 與 `action` 構成請求摘要：同一把 key 帶不同內容回 409 idempotency_conflict。
    `on_behalf_of_account_id` 是觸發這項工作的人（例如上傳檔案的人），只用於稽核與事件的顯示，
    不影響權限；必須是這家公司目前的成員（含事務所委任），否則 403 permission_denied。
    handler 排入的信（`ctx.mails`）在提交之後才寄出，失敗時不寄。

    背景工作與事件讀取方不要直接呼叫這個函式：分別用 `JobContext.run_system` 與
    `events.run_system`，它們把公司限定在工作或事件所屬的公司。"""
    if settings.app.mode != "production":
        raise RuntimeError("系統身分只用於正式模式")
    ensure(_SYSTEM_KEY_RE.fullmatch(key) is not None, 422, "key_required", "請提供操作識別")
    commands.require_available(settings, action, None)
    command = commands.get(action)
    with retry_on_lock_conflict(), Session(engine, expire_on_commit=False) as db:
        try:
            # 已封存的公司只能執行保存期限的義務（`module_exempt` 的系統命令），其餘照樣 404
            workspace = load_company(
                db,
                company_id,
                lock=True,
                include_archived=command.allow_system and command.module_exempt,
            )
            ensure(command.allow_system, 403, "permission_denied", "沒有權限執行這項操作")
            request_hash = digest({"action": action, "payload": payload})
            prior = receipts.find_system(db, workspace.id, key)
            if prior is not None:
                ensure(
                    prior["hash"] == request_hash,
                    409,
                    "idempotency_conflict",
                    "相同識別不能使用不同參數",
                )
                db.rollback()
                return SystemResult(result=prior["result"], replayed=True)
            if on_behalf_of_account_id is not None:
                try:
                    permissions.effective_roles(
                        db,
                        on_behalf_of_account_id,
                        workspace.id,
                        deployment=settings.app.deployment,
                    )
                except Problem:
                    raise Problem(
                        403, "permission_denied", "代表的帳號不是這家公司的成員"
                    ) from None
            owner = commands.module_of(action)
            ctx = CommandContext(
                db=db,
                session_row=None,
                workspace=workspace,
                now=clock.utcnow(),
                settings=settings,
                mode="production",
                actor_kind="system",
                on_behalf_of_account_id=on_behalf_of_account_id,
            )
            production_limits(ctx)
            # 方案檢查：唯讀與方案模組（系統身分不計公司寫入速率；保存期限的義務不檢查方案模組）
            limits.check_command(ctx, command, None if command.module_exempt else owner)
            if not command.module_exempt:
                module_gate(workspace, owner)
            expected = workspace.seq
            audit.track(db, None)
            result = handler(ctx, dict(payload))
            db.flush()
            limits_counted.check_plan_records(ctx)
            workspace.seq = expected + 1
            db.add(
                HistoryRow(
                    workspace_id=workspace.id,
                    action=action,
                    result=result,
                    version=workspace.seq,
                    seq=workspace.seq,
                    created_at=ctx.now,
                )
            )
            invariants.check_all(ctx)
            audit_hook(ctx, action, result)
            receipts.record_system(
                db,
                company_id=workspace.id,
                key=key,
                hash=request_hash,
                expected_version=expected,
                version=workspace.seq,
                action=action,
                result=result,
                created_at=ctx.now,
            )
            db.flush()
            db.commit()
        except BaseException:
            db.rollback()
            raise
    # 提交之後才寄信（與帳號身分的命令相同）；沒有請求可掛背景工作，直接寄出
    _deliver_mails(settings, ctx.mails, None)
    return SystemResult(result=result, replayed=False)


# --- API 金鑰身分 ----------------------------------------------------------------------

ApiKeyHandler = Callable[[CommandContext, dict[str, Any]], tuple[int, dict[str, Any]]]
REPLAYED_HEADER = "Idempotent-Replayed"
# 外部系統的 Idempotency-Key：比工作階段的格式寬鬆（1–100 字元，多允許 `.` 與 `:`）
_API_KEY_IDEMPOTENCY_RE = _SYSTEM_KEY_RE


def _client_ip(request: Request) -> str:
    # 與稽核、登入節流相同：不讀 X-Forwarded-For（代理後面由 uvicorn 的 proxy headers 處理）
    return request.client.host if request.client is not None else ""


def _api_key_identity(request: Request, settings: Settings) -> ApiKeyRow:
    """驗證金鑰並計入金鑰速率，在獨立的短交易提交（之後的步驟失敗也計入速率；超過上限的
    請求不計數）。驗證失敗不記日誌。

    無效金鑰的節流（preflight R-48）：每次 401 以另一個短交易計入這個 IP 的失敗數
    （`login_attempt` 範圍 `api_key_ip`，與沒有工作階段的驗證路由同一個速率）；這一分鐘的失敗數
    已達上限時，在解析金鑰之前就回 429 `rate_limit`。不論金鑰存不存在，失敗的回應與計數都相同，
    計數只依 IP（鍵是 sha256），由 `throttle.purge` 清除。"""
    ip = _client_ip(request)
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            auth_throttle.check_api_key_ip(db, ip, now)
            key = apikeys.authenticate(db, settings, request.headers.get("authorization"), ip, now)
            apikeys.hit(db, key, now)
            db.commit()
        except Problem as exc:
            db.rollback()
            if exc.status == 401:
                auth_throttle.hit_api_key_ip(db, ip, now)
                db.commit()
            raise
        except BaseException:
            db.rollback()
            raise
    request_log.note(request, company_id=key.workspace_id)
    return key


def _sandbox_workspace(db: Session, workspace_id: uuid.UUID) -> WorkspaceRow:
    stmt = (
        select(WorkspaceRow)
        .where(
            WorkspaceRow.id == workspace_id,
            WorkspaceRow.session_id.is_not(None),  # type: ignore[union-attr]
        )
        .execution_options(populate_existing=True)
    )
    found = db.exec(stmt).first()
    if found is None:
        raise apikeys.invalid()
    return found


def _api_key_scope(
    db: Session, settings: Settings, key: ApiKeyRow, now: datetime, *, lock: bool
) -> tuple[WorkspaceRow, ApiKeyRow, WorkspaceSessionRow | None]:
    """金鑰所屬的公司（模擬模式是沙盒工作區），`lock` 時鎖住；之後重新讀取金鑰列，確認仍未
    撤銷、未過期（撤銷命令同樣先鎖公司列，已經提交）。公司已封存或金鑰失效一律 401
    api_key_invalid。

    模擬模式鎖的是擁有沙盒的 `workspace_session` 列（與畫面上的命令 `mutate` 相同的鎖，
    同一個沙盒的 API 寫入與畫面寫入依序執行），取得鎖之後重新讀取工作區列；回傳鎖住的
    session 列（讀取與正式模式為 None）。"""
    session_row: WorkspaceSessionRow | None = None
    if settings.app.mode == "production":
        try:
            workspace = load_company(db, key.workspace_id, lock=lock)
        except Problem:
            raise apikeys.invalid() from None
    else:
        workspace = _sandbox_workspace(db, key.workspace_id)
        if lock:
            session_row = db.exec(
                select(WorkspaceSessionRow)
                .where(WorkspaceSessionRow.id == workspace.session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).first()
            if session_row is None:
                raise apikeys.invalid()
            # 等鎖期間工作區可能被清除或重建：以取得鎖之後的資料為準
            workspace = _sandbox_workspace(db, key.workspace_id)
            if workspace.session_id != session_row.id:
                raise apikeys.invalid()
    fresh = db.exec(
        select(ApiKeyRow)
        .where(ApiKeyRow.workspace_id == key.workspace_id, ApiKeyRow.id == key.id)
        .execution_options(populate_existing=True)
    ).first()
    if fresh is None or not apikeys.usable(fresh, now):
        raise apikeys.invalid()
    return workspace, fresh, session_row


def _api_key_context(
    db: Session,
    settings: Settings,
    workspace: WorkspaceRow,
    key: ApiKeyRow,
    now: datetime,
    session_row: WorkspaceSessionRow | None = None,
) -> CommandContext:
    production = settings.app.mode == "production"
    ctx = CommandContext(
        db=db,
        session_row=session_row,
        workspace=workspace,
        now=now,
        settings=settings,
        mode="production" if production else "simulation",
        actor_kind="api_key",
        api_key_id=key.id,
        api_key=key,
    )
    if production:
        production_limits(ctx)
    return ctx


def _api_key_result(body: dict[str, Any]) -> str | None:
    """history 與稽核的命令結果：回應本文的 `id`（字串）；沒有時為 None。"""
    value = body.get("id")
    return value if isinstance(value, str) else None


@_counted
def run_api_key(
    request: Request,
    raw: bytes,
    *,
    action: str,
    scope: str,
    handler: ApiKeyHandler,
    body_limit: int = BODY_LIMIT,
) -> JSONResponse:
    """以 API 金鑰身分執行寫入命令（順序見模組說明）。`handler` 回傳 `(狀態碼, 回應本文)`，
    本文必須可以轉成 JSON，而且不放密鑰與收件人個資（會存進收據供回放）。

    同一把金鑰、同一個 Idempotency-Key：內容相同時回放原本的狀態碼與本文，並加上標頭
    `Idempotent-Replayed: true`（handler 不再執行）；內容不同 409 idempotency_conflict。
    死結或鎖逾時回 429 rate_limit。"""
    settings = _settings(request)
    commands.require_available(settings, action, None, path=commands.route_path(request))
    production = settings.app.mode == "production"
    key_row = _api_key_identity(request, settings)
    with (
        retry_on_lock_conflict(),
        Session(request.app.state.engine, expire_on_commit=False) as db,
    ):
        try:
            now = clock.utcnow()
            workspace, key_row, session_row = _api_key_scope(db, settings, key_row, now, lock=True)
            apikeys.require_scope(key_row, scope)
            idem = request.headers.get("idempotency-key", "")
            ensure(
                _API_KEY_IDEMPOTENCY_RE.fullmatch(idem) is not None,
                422,
                "idempotency_key_required",
                "請在 Idempotency-Key 標頭帶一個 1–100 字元的識別（英數字或 _ . : -），"
                "重送同一個請求時帶相同的值",
            )
            body = parse_body(raw, body_limit) if raw.strip() else {}
            request_hash = digest(
                {"method": request.method, "path": request.url.path, "body": body}
            )
            prior = receipts.find_api_key(db, key_row.id, idem)
            if prior is not None:
                ensure(
                    prior["hash"] == request_hash,
                    409,
                    "idempotency_conflict",
                    "相同的 Idempotency-Key 不能用在內容不同的請求",
                )
                db.rollback()
                return JSONResponse(
                    prior["response_body"],
                    status_code=prior["status_code"],
                    headers={REPLAYED_HEADER: "true"},
                )
            ctx = _api_key_context(db, settings, workspace, key_row, now, session_row)
            if production:
                owner = commands.module_of(action)
                limits.check_command(ctx, commands.get(action), owner)
                module_gate(workspace, owner)
            expected = workspace.seq
            if production:
                audit.track(db, request)
            status_code, out = handler(ctx, body)
            db.flush()
            if production:
                limits_counted.check_plan_records(ctx)
            if production:
                result = _api_key_result(out)
                workspace.seq = expected + 1
                db.add(
                    HistoryRow(
                        workspace_id=workspace.id,
                        action=action,
                        result=result,
                        version=workspace.seq,
                        seq=workspace.seq,
                        created_at=ctx.now,
                    )
                )
            elif session_row is not None:
                # 沙盒：不寫 history、不動 workspace.seq，但遞增 session 版本，開著的畫面
                # 會發現沙盒被 API 改過（If-Match-Version 也擋下依舊畫面送出的修改）
                session_row.version += 1
            # 一致性檢查兩種模式都執行（模擬模式包含工作區大小上限 workspace_limit）
            invariants.check_all(ctx)
            if production:
                audit_hook(ctx, action, _api_key_result(out))
            receipts.record_api_key(
                db,
                api_key_id=key_row.id,
                company_id=workspace.id,
                key=idem,
                request_hash=request_hash,
                status_code=status_code,
                body=out,
                now=ctx.now,
                action=action,
                expected_version=expected,
                version=workspace.seq,
            )
            db.flush()
            db.commit()
        except BaseException:
            db.rollback()
            raise
    _deliver_mails(settings, ctx.mails, None)
    return JSONResponse(out, status_code=status_code)


def api_key_read(
    scope: str, *, module: str | None = None
) -> Callable[[Request], Iterator[CommandContext]]:
    """API 金鑰身分的讀取依賴：驗證金鑰 → 金鑰速率 → 金鑰所屬的公司（不加鎖）→ 權限範圍 →
    正式模式的模組閘（`module` 有 ModuleSpec 而公司沒有啟用時 403 module_disabled，與
    `run_api_key` 相同），之後以單一 REPEATABLE READ 交易交出唯讀用的 context。不寫收據。
    功能可用性由路由的 `available(...)` 依賴負責。"""

    def dependency(request: Request) -> Iterator[CommandContext]:
        settings = _settings(request)
        key_row = _api_key_identity(request, settings)
        with Session(request.app.state.engine, expire_on_commit=False) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            now = clock.utcnow()
            workspace, key_row, _ = _api_key_scope(db, settings, key_row, now, lock=False)
            apikeys.require_scope(key_row, scope)
            if settings.app.mode == "production":
                module_gate(workspace, module)
            yield _api_key_context(db, settings, workspace, key_row, now)

    return dependency


_PIPELINE = CommandPipeline()


def get_pipeline() -> CommandPipeline:
    """FastAPI 依賴：命令管線本身沒有狀態，共用同一個實例。"""
    return _PIPELINE
