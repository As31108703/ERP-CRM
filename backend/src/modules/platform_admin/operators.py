"""營運人員管理（admin）：第一位管理員（只能由命令列建立）、邀請、停用與清單。

- 第一位管理員：`python -m src.cli platform-operator create --email E --name N`，只能在沒有任何
  有效的 admin 時執行（並行執行時以交易鎖依序檢查），密碼從標準輸入讀取（沒有預設密碼），
  TOTP 金鑰當場產生、只印一次設定網址；
- 邀請：寄出邀請信（連結 72 小時有效、只能使用一次），受邀人開啟連結取得 TOTP 設定網址、設定密碼
  並輸入第一組驗證碼後成為營運人員（`auth.accept`）。同一個 email 再次邀請時，之前未接受的邀請作廢；
- 停用：作廢這位營運人員的所有工作階段與他送出、尚未接受的邀請；不能停用最後一位有效的 admin
  （409 `last_admin`）。停用後不能重新啟用（同一個 email 也不能再邀請，請改用新的 email）。
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem, ensure
from src.middleware.session import hash_token
from src.modules.auth import passwords, throttle, totp
from src.modules.auth import service as auth_service
from src.modules.platform_admin import auth
from src.modules.platform_admin.entity import (
    ADMIN,
    ROLES,
    InviteRow,
    OperatorRow,
    role_label,
    role_options,
)
from src.platform import platform_audit

INVITE_TTL = timedelta(hours=72)
# 前端（平台入口）接受邀請的頁面；權杖放在 URL 片段，不會送到任何伺服器或出現在存取日誌
ACCEPT_PATH = "/platform/accept-invite"
# 第一位管理員與停用檢查的交易鎖（與其他交易鎖不同號）
_ADMIN_LOCK = 7313

# 邀請信這一小時已達寄送上限、沒有寄出時的說明（`POST /operators` 的 `result.mail_hint`）
MAIL_THROTTLED_HINT = (
    "邀請已建立，但這個 email 這一小時寄信已達上限，邀請信沒有寄出。請稍後再邀請一次。"
)

INVITE_GREETING = "你好："

BOOTSTRAP = "operators.bootstrap"
INVITED = "operators.invite"
DISABLED = "operators.disable"


def _operator_exists() -> Problem:
    return Problem(409, "operator_exists", "這個 email 已經是營運人員")


def insert_operator(
    db: Session,
    *,
    email: str,
    name: object,
    password: str,
    role: str,
    secret_enc: str,
    totp_last_step: int | None,
    now: datetime,
) -> OperatorRow:
    """新增營運人員（email 已存在時 409 `operator_exists`）。呼叫端提交。"""
    _address, key = auth_service.parse_email(email)
    display_name = auth_service.parse_display_name(name)
    passwords.check_policy(password)
    ensure(role in ROLES, 422, "payload_invalid", "角色只能是 operator、billing 或 admin")
    operator_id = db.execute(
        pg_insert(OperatorRow)
        .values(
            id=uuid.uuid4(),
            email=key,
            display_name=display_name,
            password_hash=passwords.hash_password(password),
            totp_secret_enc=secret_enc,
            totp_last_step=totp_last_step,
            role=role,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["email"])
        .returning(col(OperatorRow.id))
    ).scalar()
    if operator_id is None:
        raise _operator_exists()
    row = db.get(OperatorRow, operator_id)
    assert row is not None
    return row


_ACTIVE_ADMINS = text(
    "SELECT id FROM platform_operator WHERE role = 'admin' AND disabled_at IS NULL FOR UPDATE"
)


def _lock_admins(db: Session) -> list[uuid.UUID]:
    db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADMIN_LOCK})
    return list(db.execute(_ACTIVE_ADMINS).scalars())


def create_first_admin(
    db: Session, settings: Settings, *, email: str, name: str, password: str
) -> tuple[OperatorRow, str]:
    """命令列建立第一位 admin，回傳 (營運人員, TOTP 設定網址)。已有有效的 admin 時 409
    `admin_exists`。呼叫端提交。"""
    if _lock_admins(db):
        raise Problem(409, "admin_exists", "已有平台管理員，請由管理員邀請")
    now = clock.utcnow()
    secret = totp.new_secret()
    operator = insert_operator(
        db,
        email=email,
        name=name,
        password=password,
        role=ADMIN,
        secret_enc=auth.encrypt_totp(settings, secret),
        totp_last_step=None,
        now=now,
    )
    platform_audit.record(db, action=BOOTSTRAP, operator_id=operator.id, at=now)
    return operator, totp.provisioning_uri(secret, operator.email)


def _ts(value: datetime | None) -> str | None:
    return clock.iso(value) if value is not None else None


def operator_row_out(row: OperatorRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "email": row.email,
        "display_name": row.display_name,
        "role": row.role,
        "role_label": role_label(row.role),
        "disabled_at": _ts(row.disabled_at),
        "created_at": clock.iso(row.created_at),
    }


def invite_out(row: InviteRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "email": row.email,
        "role": row.role,
        "role_label": role_label(row.role),
        "expires_at": clock.iso(row.expires_at),
        "accepted_at": _ts(row.accepted_at),
        "revoked_at": _ts(row.revoked_at),
        "created_at": clock.iso(row.created_at),
    }


def list_all(db: Session, now: datetime) -> dict[str, Any]:
    """營運人員與尚未接受、未過期的邀請，以及邀請時可以選的角色。"""
    operators = db.exec(
        select(OperatorRow).order_by(col(OperatorRow.created_at), col(OperatorRow.email))
    ).all()
    invites = db.exec(
        select(InviteRow)
        .where(
            col(InviteRow.accepted_at).is_(None),
            col(InviteRow.revoked_at).is_(None),
            col(InviteRow.expires_at) > now,
        )
        .order_by(col(InviteRow.created_at))
    ).all()
    return {
        "operators": [operator_row_out(r) for r in operators],
        "invites": [invite_out(r) for r in invites],
        "role_options": role_options(),
    }


def invite_link(settings: Settings, token: str) -> str:
    """邀請連結的網址開頭：有平台專用網域時用第一個（scheme 沿用 `APP__PUBLIC_URL`，沒有時 https），
    否則用 `APP__PUBLIC_URL`。不從請求的 Host 推得（可以由請求者指定）。"""
    public = settings.app.public_url or ""
    hosts = settings.app.platform.allowed_hosts
    if hosts:
        scheme = "http" if public.startswith("http://") else "https"
        origin = f"{scheme}://{hosts[0]}"
    else:
        origin = public
    return f"{origin}{ACCEPT_PATH}#token={token}"


def _invite_mail(settings: Settings, token: str, role: str) -> tuple[str, str]:
    link = invite_link(settings, token)
    return (
        "【星軌 ERP】平台管理後台邀請",
        # 平台後台的用語一律用「你」（地基共用的開頭是「您好」，這封信自己寫）
        f"{INVITE_GREETING}\n\n"
        f"你受邀成為星軌 ERP 平台管理後台的營運人員（角色：{role_label(role)}）。"
        f"\n請在 72 小時內開啟以下連結，設定密碼與兩步驟驗證：\n{link}\n\n"
        "如果你不認識這個邀請，請忽略這封信。\n",
    )


def invite(
    db: Session,
    settings: Settings,
    ctx: auth.OperatorContext,
    body: dict[str, Any],
    mails: list[tuple[str, str, str]],
) -> tuple[InviteRow, bool]:
    """`POST /operators {email, role}`：建立邀請並排入邀請信（提交之後才寄），
    回傳 (邀請, 是否寄信)。
    同一個 email 這一小時寄信已達上限時照樣建立邀請但不寄信（`mail_sent` 為 False，畫面提示
    稍後再邀請一次）。"""
    _address, key = auth_service.parse_email(body.get("email"))
    role = body.get("role")
    ensure(role in ROLES, 422, "payload_invalid", "角色只能是 operator、billing 或 admin")
    assert isinstance(role, str)
    if auth.operator_by_email(db, key) is not None:
        raise _operator_exists()
    now = ctx.now
    # 同一個 email 之前未接受的邀請作廢，只有最新的連結有效
    db.execute(
        update(InviteRow)
        .where(
            col(InviteRow.email) == key,
            col(InviteRow.accepted_at).is_(None),
            col(InviteRow.revoked_at).is_(None),
        )
        .values(revoked_at=now, totp_secret_enc="")
        .execution_options(synchronize_session=False)
    )
    token = token_hex(32)
    row = InviteRow(
        email=key,
        role=role,
        token_hash=hash_token(token),
        totp_secret_enc=auth.encrypt_totp(settings, totp.new_secret()),
        expires_at=now + INVITE_TTL,
        invited_by=ctx.operator_id,
        created_at=now,
    )
    db.add(row)
    db.flush()
    if not throttle.allow_mail(db, key, now):
        return row, False
    subject, content = _invite_mail(settings, token, role)
    mails.append((key, subject, content))
    return row, True


def disable(db: Session, ctx: auth.OperatorContext, operator_id: object) -> OperatorRow:
    """`POST /operators/{id}/disable`：停用並作廢所有工作階段。已停用 409 `operator_disabled`；
    最後一位有效的 admin 409 `last_admin`。"""
    try:
        target_id = uuid.UUID(str(operator_id))
    except ValueError:
        raise _missing() from None
    admins = _lock_admins(db)
    row = db.get(OperatorRow, target_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise _missing()
    if row.disabled_at is not None:
        raise Problem(409, "operator_disabled", "這位營運人員已經停用")
    if row.role == ADMIN and admins == [row.id]:
        raise Problem(409, "last_admin", "不能停用最後一位平台管理員，請先邀請另一位管理員")
    row.disabled_at = ctx.now
    db.add(row)
    auth.drop_sessions(db, row.id)
    # 停用的人送出、尚未接受的邀請一併作廢
    db.execute(
        update(InviteRow)
        .where(
            col(InviteRow.invited_by) == row.id,
            col(InviteRow.accepted_at).is_(None),
            col(InviteRow.revoked_at).is_(None),
        )
        .values(revoked_at=ctx.now, totp_secret_enc="")
        .execution_options(synchronize_session=False)
    )
    db.flush()
    return row


def _missing() -> Problem:
    return Problem(404, "operator_missing", "找不到這位營運人員")
