"""平台支援人員的唯讀身分（細部設計 §5.5.7，preflight R-27）。

進入流程（平台與主網站可以在不同網域）：
1. 平台後台 `POST /api/v1/platform/support/grants/{id}/enter`（`enter`）：營運人員（operator、
   admin）對有效、未指定或指定給自己的授權產生一次性入口權杖（60 秒、只能用一次），回
   `url: "/?support_token=…"`；寫平台稽核 `support.entered`。
2. 主網站 `POST /api/v1/support/session/start {token}`（`start`）：兌換入口權杖，設定 cookie
   `erpcrm_support`（HttpOnly、Path=`/api/v1`、SameSite=Strict，`APP__PUBLIC_URL` 是 https 時
   Secure），到期時間是授權到期與營運人員工作階段 8 小時上限的較早者；寫平台稽核
   `support.session_started`。
3. 之後的讀取帶 cookie 與 `X-Support-Grant: <授權 id>`、`X-Company-Id`（`support_read`）。

每個讀取請求（`support_read`，`pipeline.company_read` 的支援分支）：
- 只接受 GET，其他方法 Origin 檢查之後 403 `support_read_only`；只在雲端正式模式；
- 支援工作階段存在、未過期（閒置 30 分鐘或到期）；授權存在、未撤銷、`starts_at <= now <
  expires_at`、屬於 `X-Company-Id` 的公司、未指定或指定給這位營運人員；營運人員未停用；
  公司未封存。任何一項不符一律 404 `support_grant_missing`（撤銷、到期立刻生效）；
- 速率：每個支援授權每分鐘 `RATE_PER_GRANT` 次（不論幾位營運人員、幾個工作階段；超過 429，
  不寫稽核）；
- 權限：虛擬角色 `platform_support`（`permissions` 的 `:read` 權限，不含 `audit:read`），不符
  403 `permission_denied`；回應是檔案的路由（下載、匯出，回傳型別是 JSON 以外的 Response）
  403 `support_read_only`。兩者都寫公司的 `audit_log` 與平台稽核 `support.denied`（`changes`
  多記錯誤碼 `code`，老闆看得到支援人員試過什麼）；
- 通過之後、**handler 執行之前**，在獨立的交易寫：公司的 `audit_log`（`support.viewed`、
  `actor_kind = platform_operator`、`platform_operator_id`、`support_grant_id`，目標由
  `audit.route_target(路由樣板)` 與路徑參數推得，`changes = {route, grant_id}`，有登記單號時加
  `doc_no`；不含查詢字串與回應內容）與平台稽核 `support.viewed`。先記錄再交資料：稽核寫不進去
  時請求失敗，不會有沒留下紀錄的查看；
- 之後以 REPEATABLE READ 交出唯讀的 context（沒有帳號與工作階段）。

`SupportGuardMiddleware`（正式模式，路由比對之前）：帶 `X-Support-Grant` 的請求，GET 以外的
方法一律 403 `support_read_only`（`pipeline.reject_support_write`，支援工作階段的開始與結束除外），
回應不是 JSON（檔案下載、匯出）時改回 403 `support_read_only`，不送出內容。
"""

import re
import typing
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import delete, text
from sqlmodel import Session, col, select
from starlette.datastructures import Headers
from starlette.responses import Response as StarletteResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem
from src.middleware import request_log
from src.middleware.errors import problem_response
from src.middleware.session import cookie_secure, hash_token
from src.modules.platform_admin.auth import ABSOLUTE_TIMEOUT, OperatorContext
from src.modules.platform_admin.entity import OperatorRow
from src.modules.support.entity import SupportGrantRow, SupportSessionRow, parse_grant_id
from src.platform import audit, commands, permissions, platform_audit
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.pipeline import (
    SUPPORT_HEADER,
    check_origin,
    company_header,
    load_company,
    parse_body,
    production_limits,
    reject_support_write,
    retry_on_lock_conflict,
    support_read_only,
)

COOKIE = "erpcrm_support"
COOKIE_PATH = "/api/v1"
ENTRY_TTL = timedelta(seconds=60)
IDLE_TIMEOUT = timedelta(minutes=30)
RATE_WINDOW = timedelta(seconds=60)
# 每個支援授權每分鐘最多幾次讀取（每次讀取寫兩筆只能新增的稽核紀錄，上限比帳號低）
RATE_PER_GRANT = 120
START_PATH = "/api/v1/support/session/start"
END_PATH = "/api/v1/support/session/end"
_TOKEN_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SAFE_METHODS = frozenset({"GET", "HEAD"})

# 稽核事件
VIEWED = "support.viewed"
DENIED = "support.denied"
ENTERED = "support.entered"
ENTER_FAILED = "support.enter.failed"
SESSION_STARTED = "support.session_started"
SESSION_ENDED = "support.session_ended"
GRANTS_LISTED = "support.grants.list"

audit.register_event(VIEWED, "support", "平台支援人員查看")
audit.register_event(DENIED, "support", "平台支援人員查看被拒絕")


def grant_missing() -> Problem:
    return Problem(404, "support_grant_missing", "找不到有效的支援授權，請公司重新授權")


def _token_invalid() -> Problem:
    return Problem(410, "token_invalid", "進入連結已失效，請回平台後台重新進入")


def file_blocked() -> Problem:
    return Problem(403, "support_read_only", "平台支援人員只能查看畫面，不能下載或匯出檔案")


def available(settings: Settings) -> bool:
    return settings.app.mode == "production" and settings.app.deployment == "cloud"


def parse_grant_header(request: Request) -> int:
    key = parse_grant_id(request.headers.get(SUPPORT_HEADER, "").strip())
    if key is None:
        raise grant_missing()
    return key


def _cookie_token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE)
    if token is None or _TOKEN_RE.fullmatch(token) is None:
        return None
    return token


# --- 授權與工作階段的檢查 ------------------------------------------------------------------


@dataclass
class Support:
    session: SupportSessionRow
    grant: SupportGrantRow
    operator: OperatorRow
    company: WorkspaceRow


def _session_expired(row: SupportSessionRow, now: datetime) -> bool:
    if row.started_at is None or now >= row.expires_at:
        return True
    seen = row.last_seen_at or row.started_at
    return max(now, seen) - seen >= IDLE_TIMEOUT


def _grant_usable(grant: SupportGrantRow | None, operator_id: uuid.UUID, now: datetime) -> bool:
    return (
        grant is not None
        and grant.live(now)
        and (grant.operator_id is None or grant.operator_id == operator_id)
    )


def _operator_usable(db: Session, operator_id: uuid.UUID) -> OperatorRow | None:
    row = db.get(OperatorRow, operator_id, populate_existing=True)
    return row if row is not None and row.disabled_at is None else None


def resolve(
    db: Session,
    request: Request,
    now: datetime,
    *,
    grant_id: int | None = None,
    company_id: uuid.UUID | None = None,
    lock: bool = False,
) -> Support:
    """cookie 對應的支援工作階段與它的授權、營運人員、公司；任何一項不符 404
    `support_grant_missing`。`lock` 時鎖住工作階段列（計入速率與最後存取時間）。"""
    token = _cookie_token(request)
    if token is None:
        raise grant_missing()
    stmt = select(SupportSessionRow).where(SupportSessionRow.session_hash == hash_token(token))
    if lock:
        stmt = stmt.with_for_update()
    session = db.exec(stmt.execution_options(populate_existing=True)).first()
    if session is None or _session_expired(session, now):
        raise grant_missing()
    grant = db.get(SupportGrantRow, session.grant_id, populate_existing=True)
    if not _grant_usable(grant, session.operator_id, now):
        raise grant_missing()
    assert grant is not None
    if grant_id is not None and grant.id != grant_id:
        raise grant_missing()
    if company_id is not None and grant.company_id != company_id:
        raise grant_missing()
    operator = _operator_usable(db, session.operator_id)
    if operator is None:
        raise grant_missing()
    try:
        company = load_company(db, grant.company_id)
    except Problem:
        raise grant_missing() from None
    return Support(session=session, grant=grant, operator=operator, company=company)


_LOCK_GRANT = text("SELECT id FROM support_grant WHERE id = :id FOR UPDATE")

# 以授權列計數（原子更新，同一個授權的並行讀取依序計數）；視窗過了就重新開始
_RATE_HIT = text(
    "UPDATE support_grant SET "
    "rate_count = CASE WHEN rate_start IS NULL OR rate_start <= :since THEN 1 "
    "ELSE rate_count + 1 END, "
    "rate_start = CASE WHEN rate_start IS NULL OR rate_start <= :since THEN :now "
    "ELSE rate_start END "
    "WHERE id = :id RETURNING rate_start, rate_count"
)


def _hit(db: Session, support: Support, now: datetime) -> None:
    """支援授權的速率（每分鐘 `RATE_PER_GRANT` 次）與工作階段的最後存取時間；超過時 429
    （呼叫端回滾，不計數）。"""
    row = db.execute(
        _RATE_HIT, {"id": support.grant.id, "now": now, "since": now - RATE_WINDOW}
    ).one()
    if row.rate_count > RATE_PER_GRANT:
        retry = max(1, int((row.rate_start + RATE_WINDOW - now).total_seconds() * 1000))
        raise Problem(429, "rate_limit", "操作較密集，請稍候再試", min(retry, 60_000))
    session = support.session
    session.last_seen_at = max(now, session.last_seen_at or now)
    db.add(session)


# --- 讀取 ------------------------------------------------------------------------------


def _file_route(request: Request) -> bool:
    """路由的回傳型別是 JSON 以外的 Response（檔案下載、匯出）。取不到型別時不判斷（回應另由
    `SupportGuardMiddleware` 依內容類型擋下）。"""
    endpoint = getattr(request.scope.get("route"), "endpoint", None)
    if endpoint is None:
        return False
    try:
        returned = typing.get_type_hints(endpoint).get("return")
    except Exception:  # 型別註記無法解析：交給回應的檢查
        return False
    return (
        isinstance(returned, type)
        and issubclass(returned, StarletteResponse)
        and not issubclass(returned, JSONResponse)
    )


@dataclass
class _Actor:
    """寫公司稽核紀錄用的身分（`audit.record` 依屬性取值）。"""

    db: Session
    now: datetime
    request: Request
    platform_operator_id: uuid.UUID
    support_grant_id: int
    actor_kind: str = "platform_operator"


def _target(db: Session, request: Request, path: str | None, company_id: uuid.UUID) -> tuple:
    """(target_kind, target_id, doc_no)：由路由樣板登記的目標與路徑參數推得。"""
    target = audit.route_target(path)
    if target is None:
        return None, None, None
    target_id = None
    if target.param is not None:
        raw = request.path_params.get(target.param)
        if isinstance(raw, str) and 0 < len(raw) <= audit.TARGET_ID_MAX:
            target_id = raw
    label = None
    if target_id is not None and target.describe is not None:
        label = target.describe(db, company_id, target_id)
    return target.kind, target_id, label


def _record(
    db: Session,
    request: Request,
    support: Support,
    path: str | None,
    now: datetime,
    *,
    event: str = VIEWED,
    code: str | None = None,
) -> None:
    """公司的 `audit_log` 與平台稽核各一筆：查看（`support.viewed`）或被拒絕
    （`support.denied`，另記錯誤碼）。"""
    company_id = support.company.id
    kind, target_id, label = _target(db, request, path, company_id)
    changes: dict[str, Any] = {"route": path, "grant_id": support.grant.id}
    if label is not None:
        changes["doc_no"] = label
    if code is not None:
        changes["code"] = code
    actor = _Actor(
        db=db,
        now=now,
        request=request,
        platform_operator_id=support.operator.id,
        support_grant_id=support.grant.id,  # type: ignore[arg-type]
    )
    audit.record(
        actor,
        event,
        kind,
        target_id,
        changes,
        company_id=company_id,
        account_id=None,
        firm_id=None,
    )
    detail: dict[str, Any] = {
        "grant_id": support.grant.id,
        "route": path,
        "target_kind": kind,
        "target_id": target_id,
    }
    if code is not None:
        detail["code"] = code
    platform_audit.record(
        db,
        action=event,
        operator_id=support.operator.id,
        company_id=company_id,
        detail=detail,
        at=now,
    )


def support_read(request: Request, settings: Settings, permission: str) -> Iterator[CommandContext]:
    """`pipeline.company_read` 的支援分支（順序見模組說明）。"""
    if request.method not in _SAFE_METHODS:
        check_origin(request, settings)
        raise support_read_only()
    if not available(settings):
        raise grant_missing()
    grant_id = parse_grant_header(request)
    company_id = company_header(request)
    path = commands.route_path(request)
    engine = request.app.state.engine
    denied: Problem | None = None
    with retry_on_lock_conflict(), Session(engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            # 鎖的順序與撤銷（`service.revoke`）相同：先授權列、再支援工作階段列，兩者並行時
            # 撤銷等這次讀取提交（或反過來），不會互相鎖死
            if db.execute(_LOCK_GRANT, {"id": grant_id}).first() is None:
                raise grant_missing()
            support = resolve(db, request, now, grant_id=grant_id, company_id=company_id, lock=True)
            _hit(db, support, now)
            roles = frozenset({permissions.PLATFORM_SUPPORT})
            if not permissions.has(roles, permission):
                denied = Problem(403, "permission_denied", "平台支援人員不能查看這項資料")
            elif _file_route(request):
                denied = file_blocked()
            if denied is not None:
                _record(db, request, support, path, now, event=DENIED, code=denied.code)
            else:
                _record(db, request, support, path, now)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    if denied is not None:
        raise denied
    request_log.note(request, company_id=company_id)
    request_log.note_actor(
        request,
        "platform_operator",
        platform_operator_id=support.operator.id,
        support_grant_id=support.grant.id,
    )
    with Session(engine, expire_on_commit=False) as db:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        workspace = load_company(db, company_id)
        ctx = CommandContext(
            db=db,
            session_row=None,
            workspace=workspace,
            now=clock.utcnow(),
            settings=settings,
            mode="production",
            roles=frozenset({permissions.PLATFORM_SUPPORT}),
            actor_kind="platform_operator",
            platform_operator_id=support.operator.id,
            support_grant_id=support.grant.id,
        )
        production_limits(ctx)
        yield ctx


# --- 平台後台：有效授權與進入 ---------------------------------------------------------------

_OPERATOR_GRANTS = text(
    "SELECT g.id, g.company_id, w.company_name, g.expires_at FROM support_grant g "
    "JOIN workspace w ON w.id = g.company_id "
    "WHERE g.revoked_at IS NULL AND g.starts_at <= :now AND g.expires_at > :now "
    "AND (g.operator_id IS NULL OR g.operator_id = :op) "
    "AND w.archived_at IS NULL AND w.tax_id IS NOT NULL "
    "ORDER BY g.expires_at, g.id"
)


def operator_grants(db: Session, operator_id: uuid.UUID, now: datetime) -> list[dict[str, Any]]:
    """營運人員現在可以進入的授權 `[{id, company_id, company_name, expires_at}]`。"""
    return [
        {
            "id": r.id,
            "company_id": str(r.company_id),
            "company_name": r.company_name,
            "expires_at": clock.iso(r.expires_at),
        }
        for r in db.execute(_OPERATOR_GRANTS, {"now": now, "op": operator_id})
    ]


def _absolute_url(settings: Settings, path: str) -> str | None:
    public = (settings.app.public_url or "").rstrip("/")
    return f"{public}{path}" if public else None


def enter(
    db: Session, settings: Settings, ctx: OperatorContext, raw_id: str
) -> tuple[dict[str, Any], uuid.UUID]:
    """產生一次性入口（60 秒）：授權有效、未指定或指定給自己、公司未封存，否則 404
    `support_grant_missing`。回傳 `({grant_id, company_id, url, app_url}, company_id)`；
    權杖只在回應出現一次，資料庫只存雜湊，平台稽核不記。"""
    key = parse_grant_id(raw_id)
    grant = db.get(SupportGrantRow, key, populate_existing=True) if key is not None else None
    if not _grant_usable(grant, ctx.operator_id, ctx.now):
        raise grant_missing()
    assert grant is not None and grant.id is not None
    try:
        load_company(db, grant.company_id)
    except Problem:
        raise grant_missing() from None
    token = token_hex(32)
    ends = min(grant.expires_at, ctx.session.created_at + ABSOLUTE_TIMEOUT)
    db.add(
        SupportSessionRow(
            grant_id=grant.id,
            operator_id=ctx.operator_id,
            platform_session_id=ctx.session.id,
            entry_hash=hash_token(token),
            entry_expires_at=ctx.now + ENTRY_TTL,
            expires_at=ends,
            created_at=ctx.now,
        )
    )
    db.flush()
    path = f"/?support_token={token}"
    out = {
        "grant_id": grant.id,
        "company_id": str(grant.company_id),
        "url": path,
        "app_url": _absolute_url(settings, path),
    }
    return out, grant.company_id


# --- 主網站：開始、目前與結束 ----------------------------------------------------------------


def _secure(settings: Settings, request: Request) -> bool:
    return cookie_secure(settings, request.scope, request.headers)


def _set_cookie(settings: Settings, request: Request, response: Response, token: str, age: int):
    value = f"{COOKIE}={token}; Path={COOKIE_PATH}; HttpOnly; SameSite=Strict; Max-Age={age}"
    if _secure(settings, request):
        value += "; Secure"
    response.headers.append("set-cookie", value)


_PLATFORM_SESSION = text("SELECT 1 FROM platform_session WHERE id = :id")


def start(request: Request, raw: bytes, response: Response) -> dict[str, Any]:
    """`POST /api/v1/support/session/start {token}`：兌換入口權杖並設定 `erpcrm_support`。
    權杖不存在、已用過、超過 60 秒，或授權與營運人員已不符時 410 `token_invalid`。"""
    settings: Settings = request.app.state.settings
    check_origin(request, settings)
    body = parse_body(raw)
    token = body.get("token")
    if set(body) != {"token"} or not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise _token_invalid()
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            now = clock.utcnow()
            row = db.exec(
                select(SupportSessionRow)
                .where(SupportSessionRow.entry_hash == hash_token(token))
                .with_for_update()
                .execution_options(populate_existing=True)
            ).first()
            if row is None or row.started_at is not None or now >= row.entry_expires_at:
                raise _token_invalid()
            grant = db.get(SupportGrantRow, row.grant_id, populate_existing=True)
            operator = _operator_usable(db, row.operator_id)
            platform_alive = db.execute(_PLATFORM_SESSION, {"id": row.platform_session_id}).first()
            if (
                not _grant_usable(grant, row.operator_id, now)
                or operator is None
                or platform_alive is None
                or now >= row.expires_at
            ):
                raise _token_invalid()
            assert grant is not None
            try:
                company = load_company(db, grant.company_id)
            except Problem:
                raise _token_invalid() from None
            previous = _cookie_token(request)
            if previous is not None:
                # 同一個瀏覽器原本的支援工作階段一併結束
                db.execute(
                    delete(SupportSessionRow).where(
                        col(SupportSessionRow.session_hash) == hash_token(previous)
                    )
                )
            session_token = token_hex(32)
            row.entry_hash = None
            row.session_hash = hash_token(session_token)
            row.started_at = now
            row.last_seen_at = now
            db.add(row)
            platform_audit.record(
                db,
                action=SESSION_STARTED,
                operator_id=row.operator_id,
                company_id=grant.company_id,
                detail={"grant_id": grant.id},
                at=now,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    age = max(1, int((row.expires_at - now).total_seconds()))
    _set_cookie(settings, request, response, session_token, age)
    logger.info("平台支援人員開始支援工作階段")
    return {
        "grant_id": grant.id,
        "company_id": str(company.id),
        "company_name": company.company_name,
        "expires_at": clock.iso(row.expires_at),
    }


def current(request: Request) -> dict[str, Any]:
    """`GET /api/v1/support/session`：目前的支援身分（前端以它取代 `/auth/me`）。"""
    roles = frozenset({permissions.PLATFORM_SUPPORT})
    with Session(request.app.state.engine) as db:
        try:
            support = resolve(db, request, clock.utcnow())
            return {
                "grant_id": support.grant.id,
                "company_id": str(support.company.id),
                "company_name": support.company.company_name,
                "operator_name": support.operator.display_name,
                "expires_at": clock.iso(min(support.session.expires_at, support.grant.expires_at)),
                "role": permissions.PLATFORM_SUPPORT,
                "role_label": permissions.role_label(permissions.PLATFORM_SUPPORT),
                "permissions": sorted(permissions.permissions_of(roles)),
            }
        finally:
            db.rollback()


def end(request: Request, response: Response) -> dict[str, str]:
    """`POST /api/v1/support/session/end`：結束目前的支援工作階段並清除 cookie。"""
    settings: Settings = request.app.state.settings
    check_origin(request, settings)
    token = _cookie_token(request)
    if token is not None:
        with Session(request.app.state.engine) as db:
            try:
                row = db.exec(
                    select(SupportSessionRow)
                    .where(SupportSessionRow.session_hash == hash_token(token))
                    .with_for_update()
                ).first()
                if row is not None:
                    grant = db.get(SupportGrantRow, row.grant_id)
                    db.execute(delete(SupportSessionRow).where(col(SupportSessionRow.id) == row.id))
                    platform_audit.record(
                        db,
                        action=SESSION_ENDED,
                        operator_id=row.operator_id,
                        company_id=grant.company_id if grant is not None else None,
                        detail={"grant_id": row.grant_id},
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise
    _set_cookie(settings, request, response, "", 0)
    return {"status": "ok"}


# --- 入口與回應的檢查 --------------------------------------------------------------------------


def _json_response(message: Message) -> bool:
    for name, value in message.get("headers", []):
        if name.lower() == b"content-type":
            return value.split(b";", 1)[0].strip().lower() == b"application/json"
    return False


class SupportGuardMiddleware:
    """帶 `X-Support-Grant` 的請求：GET 以外一律 403 `support_read_only`（支援工作階段的開始與
    結束除外）；回應不是 JSON 時改回 403，不送出原本的內容（檔案下載與匯出）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or SUPPORT_HEADER not in Headers(scope=scope):
            await self.app(scope, receive, send)
            return
        if scope["method"] not in _SAFE_METHODS and scope["path"] not in (START_PATH, END_PATH):
            request = Request(scope)
            try:
                reject_support_write(request, request.app.state.settings)
            except Problem as exc:
                await problem_response(exc)(scope, receive, send)
                return
        blocked = False

        async def guarded(message: Message) -> None:
            nonlocal blocked
            if message["type"] == "http.response.start" and not _json_response(message):
                blocked = True
                await problem_response(file_blocked())(scope, receive, send)
                return
            if blocked:
                return
            await send(message)

        await self.app(scope, receive, guarded)
