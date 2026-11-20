"""帳號、登入與工作階段的業務邏輯（只在正式模式）。

工作階段：cookie `erpcrm_auth` 的權杖只存 sha256；閒置 12 小時或建立後 7 天失效。
- logout 只作廢目前的工作階段；logout-all 與啟用兩步驟驗證作廢其他工作階段；
- 改密碼作廢其他工作階段，目前的也換新權杖與 csrf；重設密碼作廢全部。

已知裝置：登入成功時發 cookie `erpcrm_device`（90 天，只存 sha256），只在某個 email 的
跨 IP 失敗數超過上限時，讓本人的瀏覽器仍能登入（見 `throttle`）。

鎖的順序固定為「節流列 → 帳號列 → 工作階段列」。

敏感值：密碼、權杖、TOTP 金鑰與備用碼不寫進日誌、錯誤訊息或回應；唯一的例外是
`totp/setup` 回傳的 `secret_uri` 與 `totp/enable` 回傳的備用碼，那是交付給使用者本人的地方。
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NoReturn

from fastapi import Request, Response
from loguru import logger
from sqlalchemy import delete, func, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem
from src.middleware import request_log
from src.middleware.session import (
    auth_cookie_header,
    auth_token,
    cookie_secure,
    hash_token,
)
from src.modules.auth import mailer, passwords, throttle, tokens, totp
from src.modules.auth.entity import AccountRow, AuthSessionRow, AuthTokenRow, KnownDeviceRow
from src.platform import audit, metrics, secretbox

IDLE_TIMEOUT = timedelta(hours=12)
ABSOLUTE_TIMEOUT = timedelta(days=7)
DISPLAY_NAME_MAX = 100
EMAIL_MAX = 254
USER_AGENT_MAX = 300
DEVICE_COOKIE = "erpcrm_device"
DEVICE_TTL = timedelta(days=90)
# 只在登入路由送出，其他請求不帶
DEVICE_COOKIE_PATH = "/api/v1/auth"
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# 信件不放使用者自填的名稱：任何人都能用別人的 email 註冊，名稱可被拿來塞釣魚內容
MAIL_GREETING = "你好："
# 邀請信（由其他使用者觸發）的結尾：寄件者名稱只以純文字呈現
INVITE_FOOTER = "\n本信由平台代寄，若不認識寄件者請忽略。\n"
# 只做最基本的形狀檢查（有 @、兩邊非空、沒有空白），能不能收信由驗證信決定
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+")
LOGIN_FAILED_MESSAGE = "帳號或密碼錯誤"
# 同一個工作階段累計幾次再次驗證失敗就作廢（不分 IP）
REAUTH_FAILURE_LIMIT = 5


def email_key(raw: str) -> str:
    """email 比對鍵：去除前後空白後 casefold。通用的機械正規化，不維護任何對照表。"""
    return raw.strip().casefold()


def parse_email(raw: object) -> tuple[str, str]:
    """回傳 (去除前後空白的 email, 比對鍵)；格式不符時 422 payload_invalid。"""
    if not isinstance(raw, str):
        raise Problem(422, "payload_invalid", "請填寫有效的 email")
    email = raw.strip()
    if len(email) > EMAIL_MAX or _EMAIL_RE.fullmatch(email) is None:
        raise Problem(422, "payload_invalid", "請填寫有效的 email")
    return email, email_key(email)


def parse_display_name(raw: object) -> str:
    """1 到 100 個字元，不可含控制字元（\\x00–\\x1f、\\x7f）。"""
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw.strip()) <= DISPLAY_NAME_MAX
        or _CONTROL_RE.search(raw) is not None
    ):
        raise Problem(
            422, "payload_invalid", f"名稱需為 1 到 {DISPLAY_NAME_MAX} 個字元，不可含控制字元"
        )
    return raw.strip()


def public_origin(settings: Settings) -> str:
    """信件與命令列連結的網址開頭：`APP__PUBLIC_URL`（寄信時為必填）。

    不從請求的 Host、X-Forwarded-Host 或 Origin 推得：那些值可以由請求者指定，
    寄給別人的重設密碼連結會因此指向攻擊者的網站。沒有設定時（只可能是不寄信的自架版，
    例如命令列印出的連結）只輸出路徑。"""
    return settings.app.public_url or ""


@dataclass
class AuthContext:
    """`CommandPipeline.auth_write` 交給 handler 的 context。"""

    db: Session
    now: datetime
    settings: Settings
    request: Request
    response: Response
    ip: str
    account: AccountRow | None = None
    auth_session: AuthSessionRow | None = None
    # 提交之後才寄出的信：(收件者, 主旨, 內容)
    mails: list[tuple[str, str, str]] = field(default_factory=list)
    # handler 失敗、SAVEPOINT 回滾之後執行並提交（例如登入失敗計數）
    after_failure: list[Callable[[], None]] = field(default_factory=list)
    # lock_login／lock_reauth 鎖住的節流鍵
    throttle_keys: throttle.LoginKeys | None = None

    def require(self) -> tuple[AccountRow, AuthSessionRow]:
        if self.account is None or self.auth_session is None:
            raise RuntimeError("此操作需要登入")
        return self.account, self.auth_session


def new_context(request: Request, db: Session, now: datetime, response: Response) -> AuthContext:
    return AuthContext(
        db=db,
        now=now,
        settings=request.app.state.settings,
        request=request,
        response=response,
        ip=throttle.client_ip(request),
    )


# --- 工作階段 ------------------------------------------------------------------------


def _auth_required() -> Problem:
    return Problem(401, "auth_required", "請先登入")


def _find_session(
    db: Session, token: str | None, now: datetime
) -> tuple[AccountRow, AuthSessionRow] | None:
    """只讀取，不寫入也不加鎖（鎖的順序見模組說明）。"""
    if token is None:
        return None
    row = db.exec(
        select(AuthSessionRow, AccountRow)
        .join(AccountRow, AccountRow.id == AuthSessionRow.account_id)  # type: ignore[arg-type]
        .where(AuthSessionRow.token_hash == hash_token(token))
        .execution_options(populate_existing=True)
    ).first()
    if row is None:
        return None
    session, account = row
    if account.disabled_at is not None or account.email_verified_at is None:
        return None
    # 時鐘可能小幅倒退；以較晚者為準
    seen = max(now, session.last_seen_at)
    if seen - session.last_seen_at >= IDLE_TIMEOUT or seen >= session.expires_at:
        return None
    return account, session


def touch(
    db: Session,
    account: AccountRow,
    session: AuthSessionRow,
    now: datetime,
    rate_limit: int | None,
) -> None:
    """計入帳號速率（鎖帳號列）後更新最後存取時間（鎖工作階段列）。呼叫端提交。

    工作階段在讀取之後可能已被並行的請求作廢（登出、改密碼、再次驗證失敗過多）：
    以條件式 `UPDATE … RETURNING` 更新，比對不到列時 401 auth_required，不會變成 500。"""
    if rate_limit is not None:
        throttle.hit_account(db, account.id, now, rate_limit)
    seen = max(now, session.last_seen_at)
    updated = db.execute(
        update(AuthSessionRow)
        .where(AuthSessionRow.id == session.id)  # type: ignore[arg-type]
        .values(last_seen_at=seen)
        .returning(AuthSessionRow.id)  # type: ignore[arg-type]
        .execution_options(synchronize_session=False)
    ).first()
    if updated is None:
        raise _auth_required()
    # 只同步記憶體中的值，不讓 ORM 再送一次 UPDATE
    set_committed_value(session, "last_seen_at", seen)


def current_account(request: Request, db: Session) -> AccountRow | None:
    """目前登入的帳號；沒有登入、工作階段過期或帳號停用時為 None。

    會更新最後存取時間，由呼叫端提交。"""
    now = clock.utcnow()
    found = _find_session(db, auth_token(request), now)
    if found is None:
        return None
    touch(db, found[0], found[1], now, None)
    return found[0]


def require_account(
    request: Request,
    db: Session,
    *,
    now: datetime | None = None,
    rate_limit: int | None = None,
    touch_session: bool = True,
) -> tuple[AccountRow, AuthSessionRow]:
    """目前登入的帳號與工作階段；沒有登入時 401 auth_required。

    `touch_session` 時依序計入帳號速率（`rate_limit` 不是 None 時，超過 429 rate_limit）
    並更新最後存取時間，由呼叫端提交；為 False 時只讀取，由呼叫端在取得節流列鎖之後
    再呼叫 `touch`。"""
    now = now or clock.utcnow()
    found = _find_session(db, auth_token(request), now)
    if found is None:
        raise _auth_required()
    if touch_session:
        touch(db, found[0], found[1], now, rate_limit)
    # 請求日誌的帳號 id（只有 id）
    request_log.note(request, account_id=found[0].id)
    return found


def _set_cookie(ctx: AuthContext, token: str, max_age: int) -> None:
    secure = cookie_secure(ctx.settings, ctx.request.scope, ctx.request.headers)
    ctx.response.headers.append("set-cookie", auth_cookie_header(token, max_age, secure))


def _create_session(ctx: AuthContext, account: AccountRow) -> AuthSessionRow:
    """建立新的工作階段並寫入 cookie；同一個瀏覽器原本的工作階段一併作廢。

    csrf 每次登入都重新產生。"""
    previous = auth_token(ctx.request)
    if previous is not None:
        ctx.db.execute(
            delete(AuthSessionRow).where(AuthSessionRow.token_hash == hash_token(previous))
        )
    token = token_hex(32)
    user_agent = ctx.request.headers.get("user-agent", "")[:USER_AGENT_MAX]
    session = AuthSessionRow(
        token_hash=hash_token(token),
        account_id=account.id,
        csrf=token_hex(32),
        created_at=ctx.now,
        last_seen_at=ctx.now,
        expires_at=ctx.now + ABSOLUTE_TIMEOUT,
        ip=ctx.ip,
        user_agent=user_agent or None,
    )
    ctx.db.add(session)
    ctx.db.flush()
    _set_cookie(ctx, token, int(ABSOLUTE_TIMEOUT.total_seconds()))
    return session


def start_session(ctx: AuthContext, account: AccountRow) -> AuthSessionRow:
    """登入這個瀏覽器（新的工作階段與 csrf），並把它記為帳號的已知裝置。
    用於能證明擁有信箱的流程（例如以邀請連結設定密碼）。"""
    session = _create_session(ctx, account)
    _remember_device(ctx, account)
    return session


def _drop_sessions(db: Session, account_id: uuid.UUID, keep: uuid.UUID | None = None) -> None:
    stmt = delete(AuthSessionRow).where(AuthSessionRow.account_id == account_id)
    if keep is not None:
        stmt = stmt.where(AuthSessionRow.id != keep)
    db.execute(stmt)


def _account_out(account: AccountRow) -> dict[str, Any]:
    return {
        "id": str(account.id),
        "email": account.email,
        "display_name": account.display_name,
        "email_verified": account.email_verified_at is not None,
        "totp_enabled": account.totp_enabled,
    }


def _memberships(
    db: Session, account: AccountRow, settings: Settings
) -> tuple[list[dict], list[dict]]:
    """帳號可進入的公司（有效成員資格）與事務所（有效成員，只在雲端版）。

    事務所的客戶公司不列在 companies：記帳士由事務所的客戶清單進入（`/firm/{id}/clients`）。"""
    # 公司與事務所模組依賴本模組（帳號與工作階段），在函式內匯入避免循環
    from src.modules.company import service as company_service
    from src.modules.firm import service as firm_service

    deployment = settings.app.deployment
    companies = company_service.companies_of(db, account.id, deployment)
    firms = firm_service.firms_of(db, account.id) if deployment == "cloud" else []
    return companies, firms


def session_payload(
    db: Session, account: AccountRow, session: AuthSessionRow, settings: Settings
) -> dict[str, Any]:
    """login 與 me 共用的回應。除了 csrf 之外不含任何機密。"""
    companies, firms = _memberships(db, account, settings)
    out = {
        "account": _account_out(account),
        "csrf": session.csrf,
        # 工作階段的 id（不是權杖）：前端以它判斷暫存的寫入是不是這個工作階段送出的
        "session_id": str(session.id),
        "companies": companies,
        "firms": firms,
        "active_company_id": (
            str(session.active_company_id) if session.active_company_id is not None else None
        ),
    }
    # 條款的重新同意（只在雲端版）：重大變更的新版生效後，先顯示差異摘要再請使用者同意；
    # 沒有同意照樣可以登入、查詢與匯出
    from src.modules.legal import service as legal_service

    if legal_service.enabled(settings):
        out["pending_legal"] = legal_service.pending(db, account.id, clock.utcnow())
    return out


def invitations(request: Request, db: Session) -> dict[str, Any]:
    """`GET /api/v1/auth/invitations`：寄給目前帳號（已驗證的 email）、尚未接受的邀請（公司成員、
    雲端版另有事務所同仁），`[{kind, id, inviter_name, company_or_firm_name, roles, role_labels,
    expires_at}]`。邀請信因收件人額度延後或沒收到時，受邀人登入後照樣看得到並可以接受。"""
    from src.modules.company import service as company_service
    from src.modules.firm import service as firm_service

    settings = request.app.state.settings
    account, _session = require_account(request, db, rate_limit=settings.app.rate_limit_per_minute)
    now = clock.utcnow()
    items = company_service.inbox(db, account, now)
    if settings.app.deployment == "cloud":
        items += firm_service.inbox(db, account, now)
    return {"invitations": items}


def accept_invitation(ctx: AuthContext, kind: str, invitation_id: str) -> dict[str, Any]:
    """`POST /api/v1/auth/invitations/{kind}/{id}/accept`：接受收件匣裡的邀請（`company`：公司成員；
    `firm`：事務所同仁，只在雲端版）。不存在、email 不符或過期一律 404 invitation_missing。"""
    from src.modules.company import service as company_service
    from src.modules.firm import service as firm_service

    if kind == company_service.INVITATION_KIND:
        return company_service.accept_by_id(ctx, invitation_id)
    if kind == firm_service.MEMBER_INVITATION_KIND and ctx.settings.app.deployment == "cloud":
        return firm_service.accept_by_id(ctx, invitation_id)
    raise company_service.invitation_missing()


def me(request: Request, db: Session) -> dict[str, Any]:
    limit = request.app.state.settings.app.rate_limit_per_minute
    account, session = require_account(request, db, rate_limit=limit)
    return session_payload(db, account, session, request.app.state.settings)


# --- 已知裝置 ------------------------------------------------------------------------


def known_device_account(db: Session, request: Request, now: datetime) -> uuid.UUID | None:
    """請求帶的已知裝置 cookie 屬於哪個帳號；沒有、格式不符或過期時為 None。"""
    token = request.cookies.get(DEVICE_COOKIE)
    if token is None or _HEX64_RE.fullmatch(token) is None:
        return None
    row = db.exec(
        select(KnownDeviceRow).where(
            KnownDeviceRow.token_hash == hash_token(token),
            KnownDeviceRow.expires_at > now,  # type: ignore[operator]
        )
    ).first()
    return row.account_id if row is not None else None


def _remember_device(ctx: AuthContext, account: AccountRow) -> None:
    """登入成功後，這個瀏覽器還不是此帳號的已知裝置時發一個新的。"""
    if known_device_account(ctx.db, ctx.request, ctx.now) == account.id:
        return
    token = token_hex(32)
    ctx.db.add(
        KnownDeviceRow(
            token_hash=hash_token(token),
            account_id=account.id,
            created_at=ctx.now,
            expires_at=ctx.now + DEVICE_TTL,
        )
    )
    secure = cookie_secure(ctx.settings, ctx.request.scope, ctx.request.headers)
    cookie = (
        f"{DEVICE_COOKIE}={token}; Path={DEVICE_COOKIE_PATH}; HttpOnly; SameSite=Strict; "
        f"Max-Age={int(DEVICE_TTL.total_seconds())}"
    )
    ctx.response.headers.append("set-cookie", cookie + "; Secure" if secure else cookie)


# --- 寄信 ----------------------------------------------------------------------------


def _queue_mail(ctx: AuthContext, account_email: str, key: str, subject: str, body: str) -> None:
    """排入提交後寄出的信；同一個 email 每小時超過上限時不寄，回應不變。"""
    if throttle.allow_mail(ctx.db, key, ctx.now):
        ctx.mails.append((account_email, subject, body))


def deliver(settings: Settings, to: str, subject: str, body: str) -> None:
    """在回應送出後寄信（背景工作）。失敗時只記錄不含內容的訊息。"""
    try:
        mailer.send(settings, to, subject, body)
    except mailer.MailError as exc:
        logger.warning("寄信失敗：{}", str(exc))


def _verify_mail(ctx: AuthContext, token: str) -> tuple[str, str]:
    link = tokens.link(public_origin(ctx.settings), "verify_email", token)
    return (
        "請驗證你的 email",
        f"{MAIL_GREETING}\n\n請在 48 小時內開啟以下連結，完成 email 驗證：\n{link}\n\n"
        "如果你沒有申請帳號，請忽略這封信。\n",
    )


def _exists_mail() -> tuple[str, str]:
    return (
        "有人以你的 email 申請帳號",
        "這個 email 已經有帳號。如果是你本人，請直接登入；忘記密碼時可以在登入頁申請重設。\n"
        "如果不是你本人，請忽略這封信，你的帳號不受影響。\n",
    )


def _reset_mail(ctx: AuthContext, token: str) -> tuple[str, str]:
    link = tokens.link(public_origin(ctx.settings), "reset_password", token)
    return (
        "重設密碼",
        f"{MAIL_GREETING}\n\n請在 1 小時內開啟以下連結重設密碼：\n{link}\n\n"
        "如果你沒有申請重設密碼，請忽略這封信，原本的密碼仍然有效。\n",
    )


# --- 註冊與驗證 ----------------------------------------------------------------------


def account_by_key(db: Session, key: str, *, lock: bool = False) -> AccountRow | None:
    stmt = (
        select(AccountRow)
        .where(AccountRow.email_key == key)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    return db.exec(stmt).first()


def _account_by_id(db: Session, account_id: uuid.UUID, *, lock: bool = False) -> AccountRow | None:
    stmt = (
        select(AccountRow)
        .where(AccountRow.id == account_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    return db.exec(stmt).first()


def insert_account(
    db: Session,
    now: datetime,
    *,
    email: str,
    key: str,
    display_name: str,
    password_hash: str,
    verified: bool,
) -> uuid.UUID | None:
    """新增帳號；email 已存在時回 None（並行註冊同一個 email 也只會有一筆）。"""
    account_id = uuid.uuid4()
    inserted = db.execute(
        pg_insert(AccountRow.__table__)
        .values(
            id=account_id,
            email=email,
            email_key=key,
            display_name=display_name,
            password_hash=password_hash,
            totp_enabled=False,
            backup_code_hashes=[],
            email_verified_at=now if verified else None,
            rate_start=now,
            rate_count=0,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["email_key"])
        .returning(AccountRow.__table__.c.id)
    ).first()
    return inserted[0] if inserted is not None else None


def register(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    """任何人都能註冊；email 已存在時回應完全相同（一律 202 sent），改寄一封提醒信。

    有生效的服務條款與隱私權政策時必須帶 `accept: {terms: 版本, privacy: 版本}`（子專案 6
    §5.6.7），缺少或不是目前版本 409 legal_acceptance_required（這個檢查與 email 是否存在無關）；
    同意的版本跟著驗證信的連結存，驗證 email 時才寫同意紀錄（別人對未驗證的帳號重新註冊不會
    留下記在那個帳號名下的紀錄）。"""
    from src.modules.legal import service as legal_service

    email, key = parse_email(body.get("email"))
    password = passwords.check_policy(body.get("password"))
    name = parse_display_name(body.get("display_name"))
    documents = (
        legal_service.check_register(ctx.db, body.get("accept"), ctx.now)
        if legal_service.enabled(ctx.settings)
        else []
    )
    # 不論 email 是否存在都做一次雜湊，回應時間不透露帳號是否存在
    password_hash = passwords.hash_password(password)
    account_id = insert_account(
        ctx.db,
        ctx.now,
        email=email,
        key=key,
        display_name=name,
        password_hash=password_hash,
        verified=False,
    )
    existing = None if account_id is not None else account_by_key(ctx.db, key)
    if account_id is not None or (
        existing is not None and existing.email_verified_at is None and existing.disabled_at is None
    ):
        target = account_id if account_id is not None else existing.id  # type: ignore[union-attr]
        token = tokens.issue(
            ctx.db,
            "verify_email",
            ctx.now,
            account_id=target,
            password_hash=password_hash,
            display_name=name,
            legal_accept=legal_service.pack(documents, ctx.now, ctx.ip),
        )
        _queue_mail(ctx, email, key, *_verify_mail(ctx, token))
    elif existing is not None and existing.disabled_at is None:
        _queue_mail(ctx, existing.email, key, *_exists_mail())
    return {"status": "sent"}


def verify(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    row = tokens.consume(ctx.db, "verify_email", body.get("token"), ctx.now)
    account = _account_by_id(ctx.db, row.account_id, lock=True) if row.account_id else None
    if account is None or account.disabled_at is not None:
        raise Problem(410, "token_invalid", "連結已失效，請重新申請")
    if account.email_verified_at is None:
        account.email_verified_at = ctx.now
        # 套用這個連結那次註冊所填的密碼與名稱
        if row.password_hash is not None:
            account.password_hash = row.password_hash
        if row.display_name is not None:
            account.display_name = row.display_name
        # 這個連結那次註冊同意的條款（證明是信箱的主人之後才記在帳號名下）
        if row.legal_accept is not None:
            from src.modules.legal import service as legal_service

            legal_service.record_packed(ctx.db, row.legal_accept, account.id)
    # 驗證完成後，其他尚未使用的驗證連結一律作廢，不能再改寫密碼
    tokens.revoke(ctx.db, "verify_email", account.id, ctx.now)
    ctx.db.add(account)
    return {"status": "verified"}


# --- 登入與登出 ----------------------------------------------------------------------


def _login_key(body: dict[str, Any]) -> str:
    raw = body.get("email")
    if not isinstance(raw, str) or len(raw) > EMAIL_MAX * 2:
        raise Problem(422, "payload_invalid", "請填寫 email 與密碼")
    return email_key(raw)


def lock_login(ctx: AuthContext, body: dict[str, Any]) -> None:
    """登入前鎖住節流列（SAVEPOINT 之外、帳號列之前），鎖定或超過上限時 429 login_throttled。

    已知裝置的判斷：cookie 屬於這個 email 的帳號。帳號不存在時一律不是已知裝置，
    與「帳號存在但換了裝置」的處理相同，不透露帳號是否存在。"""
    key = _login_key(body)
    account = account_by_key(ctx.db, key)
    device = known_device_account(ctx.db, ctx.request, ctx.now)
    known = account is not None and device is not None and device == account.id
    ctx.throttle_keys = throttle.lock_login(ctx.db, key, ctx.ip, ctx.now, known_device=known)


def lock_reauth(ctx: AuthContext, _body: dict[str, Any] | None = None) -> None:
    """已登入但需要再次輸入密碼的操作（改密碼、兩步驟驗證的設定、啟用與關閉），與登入共用
    email＋IP 的失敗計數。已登入的瀏覽器視同已知裝置。"""
    account, _ = ctx.require()
    ctx.throttle_keys = throttle.lock_login(
        ctx.db, account.email_key, ctx.ip, ctx.now, known_device=True
    )


_REAUTH_FAILED = text(
    "UPDATE auth_session SET reauth_failures = reauth_failures + 1 WHERE id = :id "
    "RETURNING reauth_failures"
)


def _count_reauth_failure(db: Session, session_id: uuid.UUID) -> None:
    """工作階段的再次驗證失敗加一；達到上限時刪除這個工作階段（下一個請求 401）。
    成功不會歸零：計數只隨工作階段結束而消失。"""
    failures = db.execute(_REAUTH_FAILED, {"id": session_id}).scalar()
    if failures is not None and failures >= REAUTH_FAILURE_LIMIT:
        db.execute(delete(AuthSessionRow).where(AuthSessionRow.id == session_id))
        logger.info("工作階段再次驗證失敗次數過多，已作廢")


def _reauth(ctx: AuthContext, body: dict[str, Any], field_name: str = "password") -> None:
    """確認再次輸入的密碼；錯誤時記一次失敗（email＋IP、IP 與這個工作階段）並 401 login_failed。"""
    account, session = ctx.require()
    if not passwords.verify(account.password_hash, body.get(field_name)):
        db, session_id = ctx.db, session.id
        ctx.after_failure.append(lambda: _count_reauth_failure(db, session_id))
        _fail(ctx)


def _fail(
    ctx: AuthContext,
    code: str = "login_failed",
    message: str = LOGIN_FAILED_MESSAGE,
    *,
    audit_account: AccountRow | None = None,
) -> NoReturn:
    """記一次失敗並 401。`audit_account` 是登入失敗的帳號（存在時才寫稽核紀錄），
    稽核紀錄排在節流計數之後寫入。"""
    keys, now, db = ctx.throttle_keys, ctx.now, ctx.db
    if keys is None:
        raise RuntimeError("需要先以 lock_login 或 lock_reauth 鎖住節流列")
    ctx.after_failure.append(lambda: throttle.record_failure(db, keys, now))
    if audit_account is not None:
        account_id = audit_account.id
        ctx.after_failure.append(lambda: _audit_login_failed(ctx, account_id))
    raise Problem(401, code, message)


def _second_factor(ctx: AuthContext, account: AccountRow, code: object) -> bool:
    """TOTP（不可重複使用同一期）或尚未用過的備用碼；通過時更新帳號（呼叫端已鎖住該列）。"""
    if not isinstance(code, str) or not code.strip() or len(code) > 64:
        return False
    code = code.strip()
    if totp.is_code_format(code):
        if account.totp_secret_enc is None:
            return False
        secret = totp.decrypt_secret(ctx.settings, account.totp_secret_enc)
        step = totp.match_step(secret, code, ctx.now, account.totp_last_step)
        if step is None:
            return False
        account.totp_last_step = step
        return True
    remaining = totp.take_backup_code(ctx.settings, account.backup_code_hashes, code)
    if remaining is None:
        return False
    account.backup_code_hashes = remaining
    return True


def _audit_login_failed(ctx: AuthContext, account_id: uuid.UUID) -> None:
    """登入失敗的稽核紀錄：在 handler 的 SAVEPOINT 回滾之後執行並提交，才不會隨失敗一起消失。

    排在節流的失敗計數之後，並包在自己的 SAVEPOINT 裡：寫入出錯時只記一筆不含任何資料的
    警告，節流計數照常提交。只記帳號 id，不記輸入的 email、密碼或驗證碼。"""
    try:
        with ctx.db.begin_nested():
            audit.record(
                ctx, "auth.login_failed", None, None, None, account_id=account_id, company_id=None
            )
    except Exception as exc:
        logger.warning("登入失敗的稽核紀錄寫入失敗（{}）", type(exc).__name__)


def login(ctx: AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    key = _login_key(body)
    password = body.get("password")
    account = account_by_key(ctx.db, key, lock=True)
    ok = passwords.verify(account.password_hash if account is not None else None, password)
    if not ok or account is None or account.disabled_at is not None:
        metrics.count_login_failure()
        # 帳號不存在時不記稽核紀錄：沒有任何公司讀得到，只會讓人灌爆只能新增的資料表
        _fail(ctx, audit_account=account)
    if account.email_verified_at is None:
        raise Problem(403, "email_unverified", "請先完成 email 驗證")
    if account.totp_enabled:
        code = body.get("totp")
        if code is None or code == "":
            raise Problem(401, "totp_required", "請輸入兩步驟驗證碼")
        if not _second_factor(ctx, account, code):
            metrics.count_login_failure()
            _fail(ctx, "totp_invalid", "驗證碼不正確", audit_account=account)
    if passwords.needs_rehash(account.password_hash):
        account.password_hash = passwords.hash_password(password)  # type: ignore[arg-type]
    ctx.db.add(account)
    assert ctx.throttle_keys is not None
    throttle.clear(ctx.db, ctx.throttle_keys)
    session = _create_session(ctx, account)
    _remember_device(ctx, account)
    _audit(ctx, "auth.login", account)
    logger.info("帳號登入成功")
    return session_payload(ctx.db, account, session, ctx.settings)


def _audit(ctx: AuthContext, event: str, account: AccountRow) -> None:
    """驗證事件的稽核紀錄（屬於帳號，不屬於任何公司），在 handler 的交易內寫入：
    操作失敗時隨 SAVEPOINT 一起回滾。不記任何密碼、權杖、金鑰、備用碼或 csrf。"""
    audit.record(ctx, event, None, None, None, account_id=account.id, company_id=None)


def _clear_cookie(ctx: AuthContext) -> None:
    _set_cookie(ctx, "", 0)


def logout(ctx: AuthContext, _body: dict[str, Any]) -> dict[str, str]:
    account, session = ctx.require()
    ctx.db.execute(delete(AuthSessionRow).where(AuthSessionRow.id == session.id))
    _clear_cookie(ctx)
    _audit(ctx, "auth.logout", account)
    return {"status": "logged_out"}


def logout_all(ctx: AuthContext, _body: dict[str, Any]) -> dict[str, str]:
    """作廢這個帳號的其他工作階段，目前的保留。"""
    account, session = ctx.require()
    _drop_sessions(ctx.db, account.id, keep=session.id)
    _audit(ctx, "auth.logout_all", account)
    return {"status": "ok"}


# --- 個人資料 ------------------------------------------------------------------------


def update_profile(ctx: AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`PATCH /auth/me {display_name}`：修改自己的顯示名稱，回傳與 me 相同的內容。
    顯示名稱是個資，稽核紀錄只記已變更；名稱沒有變時不寫稽核。"""
    account, session = ctx.require()
    if set(body) != {"display_name"}:
        raise Problem(422, "payload_invalid", "請填寫顯示名稱")
    name = parse_display_name(body["display_name"])
    locked = _account_by_id(ctx.db, account.id, lock=True)
    assert locked is not None
    if locked.display_name != name:
        changes = audit.diff(
            {"display_name": locked.display_name},
            {"display_name": name},
            frozenset({"display_name"}),
        )
        locked.display_name = name
        ctx.db.add(locked)
        ctx.db.flush()
        audit.record(
            ctx,
            "auth.profile_updated",
            "account",
            str(locked.id),
            changes,
            account_id=locked.id,
            company_id=None,
        )
    return session_payload(ctx.db, locked, session, ctx.settings)


# --- 密碼 ----------------------------------------------------------------------------


def forgot_password(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    """一律 202 sent；帳號存在且未停用時才寄出重設連結。"""
    _email, key = parse_email(body.get("email"))
    account = account_by_key(ctx.db, key)
    if account is not None and account.disabled_at is None:
        token = tokens.issue(ctx.db, "reset_password", ctx.now, account_id=account.id)
        _queue_mail(ctx, account.email, key, *_reset_mail(ctx, token))
    return {"status": "sent"}


def set_password(db: Session, account: AccountRow, password: str, now: datetime) -> None:
    account.password_hash = passwords.hash_password(password)
    # 能收到重設信就證明擁有這個 email
    if account.email_verified_at is None:
        account.email_verified_at = now
    tokens.revoke(db, "verify_email", account.id, now)
    tokens.revoke(db, "reset_password", account.id, now)
    db.add(account)


def reset_password(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    """以一次性連結重設密碼，並作廢該帳號所有工作階段（含目前的）。不會自動登入。"""
    password = passwords.check_policy(body.get("password"))
    row = tokens.consume(ctx.db, "reset_password", body.get("token"), ctx.now)
    account = _account_by_id(ctx.db, row.account_id, lock=True) if row.account_id else None
    if account is None or account.disabled_at is not None:
        raise Problem(410, "token_invalid", "連結已失效，請重新申請")
    set_password(ctx.db, account, password, ctx.now)
    _drop_sessions(ctx.db, account.id)
    # 帳號可能已被別人登入過：已知裝置一併作廢；重設權杖證明擁有信箱，這個瀏覽器成為已知裝置
    ctx.db.execute(delete(KnownDeviceRow).where(KnownDeviceRow.account_id == account.id))
    _remember_device(ctx, account)
    _audit(ctx, "auth.password_reset", account)
    logger.info("帳號已重設密碼")
    return {"status": "reset"}


def change_password(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    """改密碼：作廢其他工作階段，目前的工作階段換新的權杖與 csrf。

    回傳新的 csrf 與新工作階段的 id（不是權杖），前端以它更新暫存寫入所屬的工作階段。"""
    account, _session = ctx.require()
    password = passwords.check_policy(body.get("password"))
    _reauth(ctx, body, "current")
    set_password(ctx.db, account, password, ctx.now)
    _drop_sessions(ctx.db, account.id)
    assert ctx.throttle_keys is not None
    throttle.clear(ctx.db, ctx.throttle_keys)
    session = _create_session(ctx, account)
    _audit(ctx, "auth.password_changed", account)
    logger.info("帳號已修改密碼")
    return {"status": "changed", "csrf": session.csrf, "session_id": str(session.id)}


# --- 兩步驟驗證 ----------------------------------------------------------------------


def totp_setup(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    """產生新的 TOTP 金鑰（尚未啟用），回傳給前端產生 QR code 的 otpauth URI。需要再次輸入密碼。"""
    account, _ = ctx.require()
    _reauth(ctx, body)
    if account.totp_enabled:
        raise Problem(409, "totp_already_enabled", "已啟用兩步驟驗證，請先關閉再重新設定")
    secret = totp.new_secret()
    account.totp_secret_enc = totp.encrypt_secret(ctx.settings, secret)
    account.totp_last_step = None
    ctx.db.add(account)
    return {"secret_uri": totp.provisioning_uri(secret, account.email)}


def totp_enable(ctx: AuthContext, body: dict[str, Any]) -> dict[str, list[str]]:
    """以驗證器產生的碼確認設定，啟用後回傳 10 組備用碼（只顯示這一次）。

    需要再次輸入密碼；啟用後作廢這個帳號的其他工作階段。"""
    account, session = ctx.require()
    _reauth(ctx, body)
    if account.totp_enabled:
        raise Problem(409, "totp_already_enabled", "已啟用兩步驟驗證")
    if account.totp_secret_enc is None:
        raise Problem(409, "totp_not_set_up", "請先產生兩步驟驗證的金鑰")
    code = body.get("code")
    secret = totp.decrypt_secret(ctx.settings, account.totp_secret_enc)
    step = totp.match_step(secret, code, ctx.now, None) if isinstance(code, str) else None
    if step is None:
        raise Problem(401, "totp_invalid", "驗證碼不正確")
    codes = totp.new_backup_codes()
    account.totp_enabled = True
    account.totp_last_step = step
    account.backup_code_hashes = [totp.hash_backup_code(ctx.settings, c) for c in codes]
    account.backup_codes_key_id = secretbox.key_id(ctx.settings)
    ctx.db.add(account)
    _drop_sessions(ctx.db, account.id, keep=session.id)
    _audit(ctx, "auth.totp_enabled", account)
    logger.info("帳號已啟用兩步驟驗證")
    return {"backup_codes": codes}


def totp_disable(ctx: AuthContext, body: dict[str, Any]) -> dict[str, str]:
    account, _ = ctx.require()
    _reauth(ctx, body)
    account.totp_enabled = False
    account.totp_secret_enc = None
    account.totp_last_step = None
    account.backup_code_hashes = []
    ctx.db.add(account)
    assert ctx.throttle_keys is not None
    throttle.clear(ctx.db, ctx.throttle_keys)
    _audit(ctx, "auth.totp_disabled", account)
    logger.info("帳號已關閉兩步驟驗證")
    return {"status": "disabled"}


# --- 保留排程 ------------------------------------------------------------------------


def purge(db: Session, now: datetime) -> None:
    """清除失效的工作階段、過期一天以上的一次性權杖與閒置的節流計數。呼叫端負責提交。"""
    db.execute(
        delete(AuthSessionRow).where(
            (AuthSessionRow.expires_at <= now)  # type: ignore[operator]
            | (AuthSessionRow.last_seen_at <= now - IDLE_TIMEOUT)  # type: ignore[operator]
        )
    )
    db.execute(
        delete(AuthTokenRow).where(
            func.coalesce(AuthTokenRow.used_at, AuthTokenRow.expires_at)  # type: ignore[arg-type]
            < now - timedelta(days=1)
        )
    )
    db.execute(delete(KnownDeviceRow).where(KnownDeviceRow.expires_at <= now))  # type: ignore[arg-type]
    throttle.purge(db, now)
