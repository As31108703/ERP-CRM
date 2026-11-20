"""一次性權杖：驗證信箱（48 小時）、重設密碼（1 小時）、邀請。資料庫只存 sha256。

權杖以單一 `UPDATE … WHERE used_at IS NULL AND expires_at > now RETURNING` 取用，
並行的兩次取用只有一次成功。"""

import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import update
from sqlmodel import Session

from src.core.ids import token_hex
from src.core.problem import Problem
from src.middleware.session import hash_token
from src.modules.auth.entity import AuthTokenRow

Purpose = Literal["verify_email", "reset_password", "invite"]

TTL: dict[str, timedelta] = {
    "verify_email": timedelta(hours=48),
    "reset_password": timedelta(hours=1),
    "invite": timedelta(days=7),
}

# 前端的頁面路徑。連結 = 公開網址 + 路徑 + `#token=`：權杖放在 URL 片段，瀏覽器不會把片段
# 送給任何伺服器，因此不會出現在前端網頁伺服器或反向代理的存取日誌，也不會隨 Referer 外流
LINK_PATHS: dict[str, str] = {
    "verify_email": "/verify",
    "reset_password": "/reset-password",
    "invite": "/accept-invite",
}


def issue(
    db: Session,
    purpose: Purpose,
    now: datetime,
    *,
    account_id: uuid.UUID | None = None,
    email: str | None = None,
    password_hash: str | None = None,
    display_name: str | None = None,
    legal_accept: dict[str, Any] | None = None,
) -> str:
    """建立權杖並回傳明文（只用來組連結，不得寫進日誌）。

    重設密碼：同一帳號尚未用過的舊權杖一併作廢，只有最新的連結有效。
    驗證信箱：不作廢舊的，每個連結各自帶著那次註冊的密碼（見 migration 說明）。"""
    if account_id is not None and purpose == "reset_password":
        revoke(db, purpose, account_id, now)
    token = token_hex(32)
    db.add(
        AuthTokenRow(
            token_hash=hash_token(token),
            purpose=purpose,
            account_id=account_id,
            email=email,
            password_hash=password_hash,
            display_name=display_name,
            legal_accept=legal_accept,
            expires_at=now + TTL[purpose],
            created_at=now,
        )
    )
    db.flush()
    return token


def revoke(db: Session, purpose: Purpose, account_id: uuid.UUID, now: datetime) -> None:
    db.execute(
        update(AuthTokenRow)
        .where(
            AuthTokenRow.account_id == account_id,
            AuthTokenRow.purpose == purpose,
            AuthTokenRow.used_at.is_(None),  # type: ignore[union-attr]
        )
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )


def _invalid() -> Problem:
    return Problem(410, "token_invalid", "連結已失效，請重新申請")


def consume(db: Session, purpose: Purpose, token: object, now: datetime) -> AuthTokenRow:
    """取用權杖；不存在、用途不符、已用過或過期時 410 token_invalid。"""
    if not isinstance(token, str) or len(token) != 64:
        raise _invalid()
    try:
        token_hash = hash_token(token)
    except UnicodeEncodeError:
        raise _invalid() from None
    row = db.execute(
        update(AuthTokenRow)
        .where(
            AuthTokenRow.token_hash == token_hash,
            AuthTokenRow.purpose == purpose,
            AuthTokenRow.used_at.is_(None),  # type: ignore[union-attr]
            AuthTokenRow.expires_at > now,  # type: ignore[operator]
        )
        .values(used_at=now)
        .returning(
            AuthTokenRow.account_id,
            AuthTokenRow.email,
            AuthTokenRow.password_hash,
            AuthTokenRow.display_name,
            AuthTokenRow.legal_accept,
        )
        .execution_options(synchronize_session=False)
    ).first()
    if row is None:
        raise _invalid()
    return AuthTokenRow(
        token_hash=token_hash,
        purpose=purpose,
        account_id=row.account_id,
        email=row.email,
        password_hash=row.password_hash,
        display_name=row.display_name,
        legal_accept=row.legal_accept,
        expires_at=now,
        used_at=now,
    )


def link(settings_origin: str, purpose: Purpose, token: str) -> str:
    return f"{settings_origin}{LINK_PATHS[purpose]}#token={token}"
