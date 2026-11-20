"""營運人員的登入、工作階段、重新驗證與接受邀請（細部設計 §5.5.7）。

- 帳號只在 `platform_operator`，與一般帳號（`account`）沒有關聯：一般帳號的 email／密碼登入這裡
  一律失敗，`erpcrm_auth` 對平台路由無效；平台的 cookie 也不會被一般路由接受。
- 登入要 email、密碼與 TOTP 三者都正確；任何一項不符（含帳號不存在或已停用）一律 401
  `platform_auth_required`「帳號、密碼或驗證碼不正確」。沿用地基的登入節流（`auth.throttle`：
  每個 IP 每分鐘上限、email＋IP 與 IP 的連續失敗退避、email 跨 IP 上限），email 的計數鍵加上
  `platform:` 前綴，與一般帳號的計數分開。帳號不存在時照樣做一次同樣成本的密碼雜湊。
- 同一組 TOTP（同一個時間步）不能重複使用（`totp_last_step`，preflight R-28）。
- cookie `erpcrm_platform`：HttpOnly、SameSite=Strict、Path=`/api/v1/platform`，`APP__PUBLIC_URL`
  是 https（或請求本身是 https）時加 Secure。權杖只存 sha256。
- 工作階段閒置 30 分鐘或建立後 8 小時失效；寫入另外檢查 Origin 與 `X-CSRF-Token`
  （工作階段的 csrf）。
- 敏感操作（`require_reauth`）要求 5 分鐘內輸入過 TOTP（登入或 `POST /auth/reauth`），否則 401
  `platform_reauth_required`。同一個工作階段重新驗證失敗 5 次就作廢。

鎖的順序固定為「節流列 → 營運人員列 → 工作階段列」。

敏感值：密碼、權杖、TOTP 金鑰與驗證碼不寫進日誌、錯誤訊息、回應或平台稽核紀錄；唯一的例外是
接受邀請前的 `secret_uri`（交付給受邀人本人）與命令列建立第一位管理員時印出的設定網址。
"""

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import Request, Response
from loguru import logger
from sqlalchemy import delete, text, update
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem
from src.middleware.session import cookie_secure, hash_token
from src.modules.auth import passwords, throttle, totp
from src.modules.auth import service as auth_service
from src.modules.platform_admin.entity import (
    InviteRow,
    OperatorRow,
    PlatformSessionRow,
    capabilities_of,
    role_label,
)
from src.modules.platform_admin.guard import check_platform_origin
from src.platform import platform_audit, secretbox
from src.platform.pipeline import check_csrf as _check_csrf
from src.platform.pipeline import parse_body, retry_on_lock_conflict

COOKIE = "erpcrm_platform"
COOKIE_PATH = "/api/v1/platform"
IDLE_TIMEOUT = timedelta(minutes=30)
ABSOLUTE_TIMEOUT = timedelta(hours=8)
REAUTH_WINDOW = timedelta(minutes=5)
REAUTH_FAILURE_LIMIT = 5
TOTP_PURPOSE = b"platform operator totp"
# 金鑰輪換（`rotate-secret`）：營運人員與尚未接受的邀請的 TOTP 金鑰（接受或撤回後是空字串）
for _table in ("platform_operator", "platform_invite"):
    secretbox.register_column(
        secretbox.EncryptedColumn(table=_table, column="totp_secret_enc", purpose=TOTP_PURPOSE)
    )
# 平台登入的節流鍵加前綴，與一般帳號同一個 email 的計數分開
THROTTLE_PREFIX = "platform:"
LOGIN_FAILED_MESSAGE = "帳號、密碼或驗證碼不正確"
_TOKEN_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)

# 平台稽核的動作
LOGIN = "platform.login"
LOGIN_FAILED = "platform.login_failed"
LOGOUT = "platform.logout"
REAUTH = "platform.reauth"
REAUTH_FAILED = "platform.reauth_failed"
INVITE_ACCEPTED = "operators.accepted"


# --- 錯誤 ------------------------------------------------------------------------------


def auth_required(message: str = "請先登入平台管理後台") -> Problem:
    return Problem(401, "platform_auth_required", message)


def forbidden() -> Problem:
    return Problem(403, "platform_forbidden", "你的角色不能使用這項功能，請洽平台管理員")


def reauth_required() -> Problem:
    return Problem(401, "platform_reauth_required", "這項操作需要再次輸入兩步驟驗證碼")


# --- TOTP ------------------------------------------------------------------------------


def encrypt_totp(settings: Settings, secret: str) -> str:
    return secretbox.encrypt_text(settings, TOTP_PURPOSE, secret)


def decrypt_totp(settings: Settings, enc: str) -> str:
    try:
        return secretbox.decrypt_text(settings, TOTP_PURPOSE, enc)
    except secretbox.DecryptError:
        # APP__SECRET_KEY 換過或資料毀損；訊息不帶任何值
        raise RuntimeError("營運人員的 TOTP 金鑰無法解密，APP__SECRET_KEY 可能已更換") from None


def match_totp(settings: Settings, secret_enc: str, code: object, now: datetime, last: int | None):
    """符合時回傳時間步（晚於 `last`）；否則 None。只接受 6 位數字，不接受備用碼。"""
    if not isinstance(code, str) or not totp.is_code_format(code.strip()):
        return None
    return totp.match_step(decrypt_totp(settings, secret_enc), code.strip(), now, last)


# --- 工作階段 ----------------------------------------------------------------------------


@dataclass
class OperatorContext:
    """目前登入的營運人員與工作階段（`require_operator` 的結果）。"""

    operator: OperatorRow
    session: PlatformSessionRow
    now: datetime

    @property
    def operator_id(self) -> uuid.UUID:
        return self.operator.id

    @property
    def role(self) -> str:
        return self.operator.role


def session_token(request: Request) -> str | None:
    """`erpcrm_platform` cookie 的權杖；沒有或格式不符時 None。只讀這個 cookie，
    一般帳號的 `erpcrm_auth` 一律不看。"""
    token = request.cookies.get(COOKIE)
    if token is None or _TOKEN_RE.fullmatch(token) is None:
        return None
    return token


def _expired(session: PlatformSessionRow, now: datetime) -> bool:
    # 時鐘可能小幅倒退；以較晚者為準
    seen = max(now, session.last_seen_at)
    return (
        seen - session.last_seen_at >= IDLE_TIMEOUT or seen - session.created_at >= ABSOLUTE_TIMEOUT
    )


def find_session(
    db: Session, token: str | None, now: datetime
) -> tuple[OperatorRow, PlatformSessionRow] | None:
    """只讀取，不寫入也不加鎖。工作階段過期、營運人員停用時 None。"""
    if token is None:
        return None
    row = db.exec(
        select(PlatformSessionRow, OperatorRow)
        .join(OperatorRow, col(OperatorRow.id) == col(PlatformSessionRow.operator_id))
        .where(PlatformSessionRow.token_hash == hash_token(token))
        .execution_options(populate_existing=True)
    ).first()
    if row is None:
        return None
    session, operator = row
    if operator.disabled_at is not None or _expired(session, now):
        return None
    return operator, session


def touch(db: Session, session: PlatformSessionRow, now: datetime) -> None:
    """更新最後存取時間（鎖工作階段列）。工作階段在讀取之後被並行的請求作廢（登出、停用、
    重新驗證失敗過多）時 401，不會變成 500。呼叫端提交。"""
    seen = max(now, session.last_seen_at)
    updated = db.execute(
        update(PlatformSessionRow)
        .where(col(PlatformSessionRow.id) == session.id)
        .values(last_seen_at=seen)
        .returning(col(PlatformSessionRow.id))
        .execution_options(synchronize_session=False)
    ).first()
    if updated is None:
        raise auth_required()
    set_committed_value(session, "last_seen_at", seen)


def _resolve(
    request: Request,
    db: Session,
    roles: tuple[str, ...],
    now: datetime,
    touch_session: bool,
) -> OperatorContext:
    found = find_session(db, session_token(request), now)
    if found is None:
        raise auth_required()
    operator, session = found
    if roles and operator.role not in roles:
        raise forbidden()
    if touch_session:
        touch(db, session, now)
    return OperatorContext(operator=operator, session=session, now=now)


def require_operator(
    request: Request,
    *roles: str,
    db: Session | None = None,
    now: datetime | None = None,
    touch_session: bool = True,
) -> OperatorContext:
    """目前登入的營運人員：沒有登入、工作階段過期或已停用 401 `platform_auth_required`；
    給了 `roles` 而角色不在其中 403 `platform_forbidden`。

    傳入 `db` 時在呼叫端的交易內更新最後存取時間（呼叫端提交）；沒有傳入時自己開一個短交易並提交
    （例如 Task 12 的支援讀取）。"""
    now = now or clock.utcnow()
    if db is not None:
        return _resolve(request, db, roles, now, touch_session)
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as own:
        try:
            ctx = _resolve(request, own, roles, now, touch_session)
            own.commit()
        except BaseException:
            own.rollback()
            raise
    return ctx


def require_reauth(ctx: OperatorContext) -> None:
    """敏感操作：5 分鐘內沒有輸入過 TOTP 時 401 `platform_reauth_required`。"""
    at = ctx.session.reauth_at
    if at is None or ctx.now - at > REAUTH_WINDOW or at - ctx.now > REAUTH_WINDOW:
        raise reauth_required()


def check_csrf(request: Request, ctx: OperatorContext) -> None:
    _check_csrf(request, ctx.session.csrf)


def _secure(settings: Settings, request: Request) -> bool:
    return cookie_secure(settings, request.scope, request.headers)


def _set_cookie(settings: Settings, request: Request, response: Response, token: str, age: int):
    value = f"{COOKIE}={token}; Path={COOKIE_PATH}; HttpOnly; SameSite=Strict; Max-Age={age}"
    if _secure(settings, request):
        value += "; Secure"
    response.headers.append("set-cookie", value)


def operator_out(ctx: OperatorContext) -> dict[str, Any]:
    """登入與 `GET /me` 的回應：身分、角色、依權限表的能力與 csrf（寫入時帶在 `X-CSRF-Token`）。"""
    return {
        # 營運人員編號：前端換 csrf 後確認還是同一位；公司指定支援人員時也用它
        "id": str(ctx.operator.id),
        "email": ctx.operator.email,
        "display_name": ctx.operator.display_name,
        "role": ctx.operator.role,
        "role_label": role_label(ctx.operator.role),
        "capabilities": capabilities_of(ctx.operator.role),
        "csrf": ctx.session.csrf,
    }


@contextmanager
def _transaction(request: Request) -> Iterator[Session]:
    """寫入的交易：例外時回滾。鎖衝突回 429（`retry_on_lock_conflict`）。"""
    with retry_on_lock_conflict(), Session(request.app.state.engine, expire_on_commit=False) as db:
        try:
            yield db
        except BaseException:
            db.rollback()
            raise


def _hit_ip(request: Request, db: Session, now: datetime) -> str:
    """沒有工作階段的路由（登入、接受邀請）：每個 IP 每分鐘的上限，先提交；超過上限的請求不計數。"""
    ip = throttle.client_ip(request)
    try:
        throttle.hit_ip(db, ip, now)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return ip


def _lock_operator(db: Session, operator_id: uuid.UUID) -> OperatorRow | None:
    return db.get(OperatorRow, operator_id, with_for_update=True, populate_existing=True)


def operator_by_email(db: Session, key: str, *, lock: bool = False) -> OperatorRow | None:
    stmt = select(OperatorRow).where(OperatorRow.email == key)
    if lock:
        stmt = stmt.with_for_update()
    return db.exec(stmt.execution_options(populate_existing=True)).first()


def _login_email(body: dict[str, Any]) -> str:
    raw = body.get("email")
    if not isinstance(raw, str) or len(raw) > auth_service.EMAIL_MAX * 2:
        raise Problem(422, "payload_invalid", "請填寫 email、密碼與驗證碼")
    return auth_service.email_key(raw)


# --- 登入、重新驗證、登出 -------------------------------------------------------------------


def login(request: Request, raw: bytes, response: Response) -> dict[str, Any]:
    """`POST /api/v1/platform/auth/login {email, password, totp}`。"""
    settings: Settings = request.app.state.settings
    check_platform_origin(request, settings)
    with _transaction(request) as db:
        now = clock.utcnow()
        ip = _hit_ip(request, db, now)
        body = parse_body(raw)
        key = _login_email(body)
        keys = throttle.lock_login(db, THROTTLE_PREFIX + key, ip, now, known_device=False)
        operator = operator_by_email(db, key, lock=True)
        password = body.get("password")
        ok = passwords.verify(operator.password_hash if operator is not None else None, password)
        step = None
        if ok and operator is not None and operator.disabled_at is None:
            step = match_totp(
                settings, operator.totp_secret_enc, body.get("totp"), now, operator.totp_last_step
            )
        if step is None or operator is None:
            throttle.record_failure(db, keys, now)
            # 帳號不存在時不記：只會讓人灌爆只能新增的平台稽核紀錄
            if operator is not None:
                platform_audit.record(db, action=LOGIN_FAILED, operator_id=operator.id, at=now)
            db.commit()
            raise auth_required(LOGIN_FAILED_MESSAGE)
        operator.totp_last_step = step
        if passwords.needs_rehash(operator.password_hash):
            operator.password_hash = passwords.hash_password(password)  # type: ignore[arg-type]
        db.add(operator)
        throttle.clear(db, keys)
        previous = session_token(request)
        if previous is not None:
            # 同一個瀏覽器原本的工作階段一併作廢
            db.execute(
                delete(PlatformSessionRow).where(
                    col(PlatformSessionRow.token_hash) == hash_token(previous)
                )
            )
        # 這位營運人員已過期的工作階段順便清掉（平台的工作階段很少，不另外排程清除）
        db.execute(
            delete(PlatformSessionRow).where(
                col(PlatformSessionRow.operator_id) == operator.id,
                (col(PlatformSessionRow.last_seen_at) <= now - IDLE_TIMEOUT)
                | (col(PlatformSessionRow.created_at) <= now - ABSOLUTE_TIMEOUT),
            )
        )
        token = token_hex(32)
        session = PlatformSessionRow(
            token_hash=hash_token(token),
            operator_id=operator.id,
            csrf=token_hex(32),
            created_at=now,
            last_seen_at=now,
            # 登入時已輸入 TOTP，視同剛完成重新驗證
            reauth_at=now,
        )
        db.add(session)
        db.flush()
        platform_audit.record(db, action=LOGIN, operator_id=operator.id, at=now)
        db.commit()
    _set_cookie(settings, request, response, token, int(ABSOLUTE_TIMEOUT.total_seconds()))
    logger.info("平台營運人員登入成功")
    return operator_out(OperatorContext(operator=operator, session=session, now=now))


_REAUTH_FAILED = text(
    "UPDATE platform_session SET reauth_failures = reauth_failures + 1 WHERE id = :id "
    "RETURNING reauth_failures"
)


def reauth(request: Request, raw: bytes) -> dict[str, Any]:
    """`POST /api/v1/platform/auth/reauth {totp}`：敏感操作前再次輸入 TOTP。失敗時與登入共用
    email＋IP 的失敗計數，並累計這個工作階段的失敗（5 次作廢）；401 `totp_invalid`。"""
    settings: Settings = request.app.state.settings
    check_platform_origin(request, settings)
    with _transaction(request) as db:
        now = clock.utcnow()
        ctx = require_operator(request, db=db, now=now, touch_session=False)
        check_csrf(request, ctx)
        body = parse_body(raw)
        ip = throttle.client_ip(request)
        keys = throttle.lock_login(
            db, THROTTLE_PREFIX + ctx.operator.email, ip, now, known_device=True
        )
        operator = _lock_operator(db, ctx.operator_id)
        if operator is None:
            raise auth_required()
        touch(db, ctx.session, now)
        step = match_totp(
            settings, operator.totp_secret_enc, body.get("totp"), now, operator.totp_last_step
        )
        if step is None:
            throttle.record_failure(db, keys, now)
            failures = db.execute(_REAUTH_FAILED, {"id": ctx.session.id}).scalar()
            if failures is not None and failures >= REAUTH_FAILURE_LIMIT:
                db.execute(
                    delete(PlatformSessionRow).where(col(PlatformSessionRow.id) == ctx.session.id)
                )
                logger.info("平台工作階段重新驗證失敗次數過多，已作廢")
            platform_audit.record(db, action=REAUTH_FAILED, operator_id=operator.id, at=now)
            db.commit()
            raise Problem(401, "totp_invalid", "驗證碼不正確，請確認手機時間後再輸入")
        operator.totp_last_step = step
        db.add(operator)
        throttle.clear(db, keys)
        db.execute(
            update(PlatformSessionRow)
            .where(col(PlatformSessionRow.id) == ctx.session.id)
            .values(reauth_at=now)
            .execution_options(synchronize_session=False)
        )
        platform_audit.record(db, action=REAUTH, operator_id=operator.id, at=now)
        db.commit()
    return {"reauth_until": clock.iso(now + REAUTH_WINDOW)}


def logout(request: Request, response: Response) -> dict[str, str]:
    """`POST /api/v1/platform/auth/logout`：作廢目前的工作階段並清除 cookie。"""
    settings: Settings = request.app.state.settings
    check_platform_origin(request, settings)
    with _transaction(request) as db:
        now = clock.utcnow()
        ctx = require_operator(request, db=db, now=now, touch_session=False)
        check_csrf(request, ctx)
        db.execute(delete(PlatformSessionRow).where(col(PlatformSessionRow.id) == ctx.session.id))
        # 從這個工作階段進入的支援工作階段一併結束（子專案 6 Task 12）
        db.execute(_DROP_SUPPORT_OF_SESSION, {"id": ctx.session.id})
        platform_audit.record(db, action=LOGOUT, operator_id=ctx.operator_id, at=now)
        db.commit()
    _set_cookie(settings, request, response, "", 0)
    return {"status": "ok"}


def me(request: Request) -> dict[str, Any]:
    """`GET /api/v1/platform/me`：目前的營運人員（重新整理頁面後前端用它取回 csrf 與能力）。"""
    ctx = require_operator(request)
    return operator_out(ctx)


# 支援工作階段（`support_session`，子專案 6 Task 12）跟著營運人員的工作階段結束
_DROP_SUPPORT_OF_SESSION = text("DELETE FROM support_session WHERE platform_session_id = :id")
_DROP_SUPPORT_OF_OPERATOR = text("DELETE FROM support_session WHERE operator_id = :op")


def drop_sessions(db: Session, operator_id: uuid.UUID) -> None:
    """作廢營運人員所有的工作階段，連同支援工作階段（停用時）。"""
    db.execute(delete(PlatformSessionRow).where(col(PlatformSessionRow.operator_id) == operator_id))
    db.execute(_DROP_SUPPORT_OF_OPERATOR, {"op": operator_id})


# --- 接受邀請 --------------------------------------------------------------------------


def _token_invalid() -> Problem:
    return Problem(410, "token_invalid", "連結已失效，請請平台管理員重新邀請")


def live_invite(db: Session, token: object, now: datetime, *, lock: bool) -> InviteRow:
    """未接受、未撤銷、未過期的邀請；否則 410 `token_invalid`。"""
    if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
        raise _token_invalid()
    stmt = select(InviteRow).where(
        InviteRow.token_hash == hash_token(token),
        col(InviteRow.accepted_at).is_(None),
        col(InviteRow.revoked_at).is_(None),
        col(InviteRow.expires_at) > now,
    )
    if lock:
        stmt = stmt.with_for_update()
    row = db.exec(stmt.execution_options(populate_existing=True)).first()
    if row is None:
        raise _token_invalid()
    return row


def accept_setup(request: Request, raw: bytes) -> dict[str, str]:
    """`POST /api/v1/platform/auth/accept/setup {token}`：受邀人開啟邀請連結後取得 TOTP 設定網址
    （金鑰在邀請時產生並加密保存，不放進信件）。不取用權杖。"""
    settings: Settings = request.app.state.settings
    check_platform_origin(request, settings)
    with _transaction(request) as db:
        now = clock.utcnow()
        _hit_ip(request, db, now)
        body = parse_body(raw)
        invite = live_invite(db, body.get("token"), now, lock=False)
        out = {
            "email": invite.email,
            "role": invite.role,
            "role_label": role_label(invite.role),
            "secret_uri": totp.provisioning_uri(
                decrypt_totp(settings, invite.totp_secret_enc), invite.email
            ),
        }
        db.rollback()
    return out


def accept(request: Request, raw: bytes) -> dict[str, str]:
    """`POST /api/v1/platform/auth/accept {token, password, totp, display_name?}`：設定密碼並以
    第一組驗證碼確認 TOTP，建立營運人員（角色依邀請）。之後以 email、密碼與驗證碼登入。"""
    from src.modules.platform_admin import operators

    settings: Settings = request.app.state.settings
    check_platform_origin(request, settings)
    with _transaction(request) as db:
        now = clock.utcnow()
        _hit_ip(request, db, now)
        body = parse_body(raw)
        invite = live_invite(db, body.get("token"), now, lock=True)
        password = passwords.check_policy(body.get("password"))
        raw_name = body.get("display_name")
        name = invite.email.split("@", 1)[0] if raw_name in (None, "") else raw_name
        step = match_totp(settings, invite.totp_secret_enc, body.get("totp"), now, None)
        if step is None:
            raise Problem(422, "totp_invalid", "驗證碼不正確，請確認手機時間後再輸入")
        operator = operators.insert_operator(
            db,
            email=invite.email,
            name=name,
            password=password,
            role=invite.role,
            secret_enc=invite.totp_secret_enc,
            totp_last_step=step,
            now=now,
        )
        invite.accepted_at = now
        # 不留營運人員 TOTP 金鑰的副本（只剩 `platform_operator` 那一份）
        invite.totp_secret_enc = ""
        db.add(invite)
        platform_audit.record(
            db,
            action=INVITE_ACCEPTED,
            operator_id=operator.id,
            detail={"invite_id": str(invite.id), "role": invite.role},
            at=now,
        )
        db.commit()
    return {"email": operator.email, "role": operator.role}
