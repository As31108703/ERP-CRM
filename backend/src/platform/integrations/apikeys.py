"""API 金鑰身分（子專案 5 §5.11）：外部系統（例如官網）以 `Authorization: Bearer <金鑰>`
呼叫開放 API。

金鑰字串 `erp_live_<public_id>_<secret>`（正式環境）或 `erp_test_<public_id>_<secret>`（模擬模式的
沙盒）：`public_id` 是 12 字元 base62，用來找到資料列；`secret` 是 32 位元組隨機值的 base62
（固定 43 字元）。資料庫只存 `sha256(secret)` 與末四碼，以 `hmac.compare_digest` 比對；
原文只在建立當下回給使用者一次（`CommandContext.reveal`），不寫入日誌、收據與稽核。

每次請求都查資料庫（撤銷立即生效，不快取）。驗證失敗的原因（不存在、密鑰不符、已撤銷、
已過期）一律回同一個 401 `api_key_invalid`；找不到資料列時仍對固定的假雜湊做一次比對，
不因提早返回而洩漏時間差。驗證失敗不記任何日誌（`Authorization` 標頭不出現在任何地方）。

速率：每把金鑰 60 秒視窗（`ApiKeyLimits.per_minute`，預設 120 次），在獨立的短交易鎖金鑰列
更新，於鎖公司列之前提交（見 `pipeline.run_api_key`）。方案限制（子專案 6）以
`register_limits` 掛上；沒有登記時用預設值。
"""

import hashlib
import hmac
import ipaddress
import re
import secrets
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import ARRAY, CHAR, Column, DateTime, LargeBinary, Text, text
from sqlalchemy.dialects.postgresql import CIDR
from sqlmodel import Field, Session, SQLModel, select

from src.config.settings import Settings
from src.core.problem import Problem

Environment = Literal["live", "test"]

SCOPES = (
    "orders:write",
    "orders:read",
    "products:read",
    "inventory:read",
    "logistics:cvs_map",
    "events:read",
)
DEFAULT_SCOPES = SCOPES[:4]

_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
PUBLIC_ID_LENGTH = 12
SECRET_BYTES = 32
# 62^43 > 2^256，32 位元組固定寫成 43 字元（不足時左補 0）
SECRET_LENGTH = 43
_TOKEN_RE = re.compile(
    rf"erp_(live|test)_([0-9A-Za-z]{{{PUBLIC_ID_LENGTH}}})_([0-9A-Za-z]{{{SECRET_LENGTH}}})",
    re.ASCII,
)
_BEARER_RE = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr] +(\S+)", re.ASCII)
# 找不到資料列時比對的假雜湊（與真的雜湊同長度）
_DUMMY_HASH = hashlib.sha256(b"erp-api-key-dummy").digest()

RATE_WINDOW = timedelta(seconds=60)

_INVALID_MESSAGE = "API 金鑰無效、已撤銷或已過期，請到『開發者』頁確認"
_WRONG_ENVIRONMENT = {
    # 正式環境收到沙盒金鑰
    "test": "這是模擬環境（沙盒）的金鑰，不能用在正式環境",
    # 模擬環境收到正式金鑰
    "live": "這是正式環境的金鑰，不能用在模擬環境（沙盒）",
}


def _tz(nullable: bool = True) -> Any:
    return Column(DateTime(timezone=True), nullable=nullable)


class ApiKeyRow(SQLModel, table=True):
    """一把 API 金鑰。正式環境屬於公司，模擬模式屬於沙盒工作區（`workspace_id`）。"""

    __tablename__ = "api_key"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    public_id: str = Field(sa_column=Column(CHAR(PUBLIC_ID_LENGTH), nullable=False, unique=True))
    environment: str
    secret_hash: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    last4: str = Field(sa_column=Column(CHAR(4), nullable=False))
    name: str
    scopes: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(Text), nullable=False))
    ip_allowlist: list[Any] = Field(
        default_factory=list, sa_column=Column(ARRAY(CIDR), nullable=False)
    )
    return_url_hosts: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(Text), nullable=False)
    )
    channel_account_id: uuid.UUID | None = None
    expires_at: datetime | None = Field(default=None, sa_column=_tz())
    created_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz(nullable=False))
    last_used_at: datetime | None = Field(default=None, sa_column=_tz())
    revoked_at: datetime | None = Field(default=None, sa_column=_tz())
    revoked_by: uuid.UUID | None = None
    rate_window_start: datetime | None = Field(default=None, sa_column=_tz())
    rate_count: int = 0

    def __repr_args__(self) -> Any:
        # 雜湊也不出現在 repr（例如 CommandContext 的 repr 會帶出 ctx.api_key）
        return [(k, v) for k, v in super().__repr_args__() if k != "secret_hash"]


# --- 產生與解析 -------------------------------------------------------------------------


def _base62(value: int, width: int) -> str:
    out: list[str] = []
    for _ in range(width):
        value, digit = divmod(value, 62)
        out.append(_ALPHABET[digit])
    if value:
        raise ValueError("數值超過指定的長度")
    return "".join(reversed(out))


def hash_secret(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("ascii")).digest()


@dataclass(frozen=True)
class GeneratedKey:
    # 金鑰原文：只回給使用者一次，不得寫入日誌、收據或資料庫
    token: str
    public_id: str
    secret_hash: bytes
    last4: str

    def __repr__(self) -> str:  # 避免原文意外出現在日誌或錯誤訊息
        return f"GeneratedKey(public_id={self.public_id!r}, last4={self.last4!r})"


def generate(environment: Environment) -> GeneratedKey:
    if environment not in ("live", "test"):
        raise ValueError("environment 只能是 live 或 test")
    public_id = "".join(secrets.choice(_ALPHABET) for _ in range(PUBLIC_ID_LENGTH))
    secret = _base62(int.from_bytes(secrets.token_bytes(SECRET_BYTES), "big"), SECRET_LENGTH)
    return GeneratedKey(
        token=f"erp_{environment}_{public_id}_{secret}",
        public_id=public_id,
        secret_hash=hash_secret(secret),
        last4=secret[-4:],
    )


@dataclass(frozen=True)
class ParsedKey:
    environment: Environment
    public_id: str
    secret: str

    def __repr__(self) -> str:
        return f"ParsedKey(environment={self.environment!r}, public_id={self.public_id!r})"


def parse(token: str) -> ParsedKey | None:
    """金鑰字串的格式檢查；不符時為 None。"""
    m = _TOKEN_RE.fullmatch(token)
    if m is None:
        return None
    environment: Environment = "live" if m.group(1) == "live" else "test"
    return ParsedKey(environment=environment, public_id=m.group(2), secret=m.group(3))


def insert_key(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    environment: Environment,
    name: str,
    now: datetime,
    scopes: Sequence[str] = DEFAULT_SCOPES,
    ip_allowlist: Sequence[str] = (),
    return_url_hosts: Sequence[str] = (),
    channel_account_id: uuid.UUID | None = None,
    expires_at: datetime | None = None,
    created_by: uuid.UUID | None = None,
) -> tuple[ApiKeyRow, GeneratedKey]:
    """產生並寫入一把金鑰（呼叫端負責權限、數量上限與提交）。回傳資料列與只能顯示一次的
    `GeneratedKey.token`。`scopes` 必須是 `SCOPES` 的子集合。"""
    unknown = [s for s in scopes if s not in SCOPES]
    if unknown or not scopes:
        raise Problem(422, "payload_invalid", "API 金鑰的權限範圍不正確")
    networks = []
    for cidr in ip_allowlist:
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            raise Problem(422, "payload_invalid", "IP 白名單的格式不正確") from None
    generated = generate(environment)
    row = ApiKeyRow(
        workspace_id=workspace_id,
        public_id=generated.public_id,
        environment=environment,
        secret_hash=generated.secret_hash,
        last4=generated.last4,
        name=name,
        scopes=list(dict.fromkeys(scopes)),
        ip_allowlist=networks,
        return_url_hosts=list(return_url_hosts),
        channel_account_id=channel_account_id,
        expires_at=expires_at,
        created_by=created_by,
        created_at=now,
    )
    db.add(row)
    db.flush()
    return row, generated


# --- 驗證 ------------------------------------------------------------------------------


def invalid() -> Problem:
    return Problem(401, "api_key_invalid", _INVALID_MESSAGE)


def expected_environment(settings: Settings) -> Environment:
    return "live" if settings.app.mode == "production" else "test"


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    m = _BEARER_RE.fullmatch(authorization.strip())
    return m.group(1) if m is not None else None


def _key_query(public_id: str):  # SQLModel select 的型別冗長，交給推論
    return (
        select(ApiKeyRow)
        .where(ApiKeyRow.public_id == public_id)
        .execution_options(populate_existing=True)
    )


def _ip_allowed(allowlist: Sequence[Any], client_ip: str) -> bool:
    if not allowlist:
        return True
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    # IPv4 對映的 IPv6 位址（::ffff:a.b.c.d）以 IPv4 比對
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    for entry in allowlist:
        network = ipaddress.ip_network(entry, strict=False)
        if address.version == network.version and address in network:
            return True
    return False


def usable(key: ApiKeyRow, now: datetime) -> bool:
    """未撤銷、未過期。"""
    return key.revoked_at is None and (key.expires_at is None or key.expires_at > now)


def authenticate(
    db: Session,
    settings: Settings,
    authorization: str | None,
    client_ip: str,
    now: datetime,
) -> ApiKeyRow:
    """解析 → 環境 → 以 `public_id` 查列 → 常數時間比對 → 撤銷、過期 → IP 白名單。

    環境不符 401 `api_key_wrong_environment`；其他驗證失敗一律 401 `api_key_invalid`（訊息相同）；
    IP 不在白名單 403 `ip_not_allowed`。不加鎖、不寫入。"""
    token = _bearer(authorization)
    parsed = parse(token) if token is not None else None
    if parsed is None:
        hmac.compare_digest(_DUMMY_HASH, _DUMMY_HASH)
        raise invalid()
    if parsed.environment != expected_environment(settings):
        raise Problem(401, "api_key_wrong_environment", _WRONG_ENVIRONMENT[parsed.environment])
    row = db.exec(_key_query(parsed.public_id)).first()
    stored = row.secret_hash if row is not None else _DUMMY_HASH
    matched = hmac.compare_digest(hash_secret(parsed.secret), bytes(stored))
    if row is None or not matched or row.environment != parsed.environment:
        raise invalid()
    if not usable(row, now):
        raise invalid()
    if not _ip_allowed(row.ip_allowlist, client_ip):
        raise Problem(
            403, "ip_not_allowed", f"這把金鑰只允許從白名單的 IP 呼叫，這次來自 {client_ip}"
        )
    return row


# --- 速率與方案限制 --------------------------------------------------------------------


@dataclass(frozen=True)
class ApiKeyLimits:
    # 每家公司（或沙盒工作區）最多幾把未撤銷的金鑰；None 表示不限制
    max_keys: int | None = None
    # 每把金鑰每 60 秒最多幾次呼叫
    per_minute: int = 120


_LIMITS: list[Callable[[Session, uuid.UUID], ApiKeyLimits]] = []


def register_limits(fn: Callable[[Session, uuid.UUID], ApiKeyLimits]) -> None:
    """登記方案限制（子專案 6）；再次登記時取代原本的。"""
    _LIMITS[:] = [fn]


def limits_for(db: Session, workspace_id: uuid.UUID) -> ApiKeyLimits:
    return _LIMITS[0](db, workspace_id) if _LIMITS else ApiKeyLimits()


_LOCK_KEY = text(
    "SELECT rate_window_start, rate_count FROM api_key "
    "WHERE workspace_id = :w AND id = :id FOR UPDATE"
)
_UPDATE_RATE = text(
    "UPDATE api_key SET rate_window_start = :start, rate_count = :count, last_used_at = :now "
    "WHERE workspace_id = :w AND id = :id"
)


def _ms(delta: timedelta) -> int:
    return delta // timedelta(milliseconds=1)


def hit(db: Session, key: ApiKeyRow, now: datetime) -> None:
    """記一次呼叫並更新 `last_used_at`：鎖金鑰列，60 秒視窗超過 `per_minute` 時 429
    `rate_limit`（`detail.retry_after_ms`），超過上限的呼叫不計數。呼叫端負責提交。"""
    params = {"w": key.workspace_id, "id": key.id}
    locked = db.execute(_LOCK_KEY, params).first()
    if locked is None:
        raise invalid()
    start, count = locked.rate_window_start, locked.rate_count
    if start is None or now - start >= RATE_WINDOW or now < start:
        start, count = now, 0
    limit = limits_for(db, key.workspace_id).per_minute
    if count >= limit:
        retry = min(_ms(RATE_WINDOW), max(1, _ms(start + RATE_WINDOW - now)))
        raise Problem(
            429,
            "rate_limit",
            f"這把金鑰每分鐘最多呼叫 {limit} 次，請稍候再試",
            retry,
            detail={"retry_after_ms": retry},
        )
    db.execute(_UPDATE_RATE, {**params, "start": start, "count": count + 1, "now": now})


def require_scope(key: ApiKeyRow, scope: str) -> None:
    if scope not in key.scopes:
        raise Problem(
            403,
            "scope_missing",
            f"這把金鑰沒有 {scope} 權限，請建立一把有這個權限的新金鑰",
            detail={"missing": scope},
        )
