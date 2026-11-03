"""驗證路由的節流。計數存在 `login_attempt`（鍵是 sha256，不存明文 email 或 IP）與 `account`。

- 登入：同一 email 或同一 IP 連續失敗 5 次後開始指數退避（30 秒起、每次加倍，上限 15 分鐘），
  鎖定期間回 429 `login_throttled` 與 `retry_after_ms`，鎖定中的嘗試不計入也不比對密碼。
  成功登入時清除該 email 與 IP 的計數；24 小時沒有失敗則重新計算。
  登入時以 `SELECT … FOR UPDATE` 鎖住這兩列，並行的嘗試依序比對，無法一次送出大量猜測。
- 沒有工作階段的驗證路由（註冊、登入、忘記密碼、重設密碼、驗證信箱）：每個 IP 每分鐘
  `AUTH_IP_LIMIT` 次，超過回 429 `rate_limit`。
- 已登入的請求：每個帳號每分鐘 `APP__RATE_LIMIT_PER_MINUTE` 次（同一帳號的所有工作階段合計）。
- 寄信：同一個 email 每小時最多 `MAIL_LIMIT` 封，超過時不寄，但回應不變。
"""

import hashlib
import uuid
from datetime import datetime, timedelta

from fastapi import Request
from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem

FAILURE_THRESHOLD = 5
BACKOFF_BASE = timedelta(seconds=30)
BACKOFF_MAX = timedelta(minutes=15)
FAILURE_RESET = timedelta(hours=24)
AUTH_IP_LIMIT = 30
MAIL_LIMIT = 5
MAIL_WINDOW = timedelta(hours=1)
WINDOW = timedelta(minutes=1)


def _ms(delta: timedelta) -> int:
    return max(1, -(-delta // timedelta(milliseconds=1)))


def key(scope: str, value: str) -> str:
    return hashlib.sha256(f"{scope}:{value}".encode()).hexdigest()


def client_ip(request: Request) -> str:
    """連線來源 IP。不讀 X-Forwarded-For（任何人都能偽造）；部署在反向代理後面時，
    由 uvicorn 的 `--proxy-headers --forwarded-allow-ips` 只信任代理送來的值。"""
    return request.client.host if request.client is not None else "unknown"


_COUNT_IN_WINDOW = text(
    """
    INSERT INTO login_attempt (key_hash, scope, window_start, window_count, updated_at)
    VALUES (:key, :scope, :now, 1, :now)
    ON CONFLICT (key_hash) DO UPDATE SET
        window_start = CASE
            WHEN login_attempt.window_start IS NULL
                OR login_attempt.window_start + :window <= :now
                OR login_attempt.window_start > :now
            THEN :now ELSE login_attempt.window_start END,
        window_count = CASE
            WHEN login_attempt.window_start IS NULL
                OR login_attempt.window_start + :window <= :now
                OR login_attempt.window_start > :now
            THEN 1 ELSE login_attempt.window_count + 1 END,
        updated_at = :now
    RETURNING window_start, window_count
    """
)


def _count(db: Session, scope: str, value: str, now: datetime, window: timedelta):
    return db.execute(
        _COUNT_IN_WINDOW, {"key": key(scope, value), "scope": scope, "now": now, "window": window}
    ).one()


def hit_ip(db: Session, ip: str, now: datetime) -> None:
    """沒有工作階段的驗證路由每個 IP 每分鐘的上限。超過時 429 rate_limit；
    呼叫端在失敗時回滾，超過上限的請求不計數。"""
    row = _count(db, "auth_ip", ip, now, WINDOW)
    if row.window_count > AUTH_IP_LIMIT:
        retry = _ms(row.window_start + WINDOW - now)
        raise Problem(429, "rate_limit", "操作較密集，請稍候再試", retry)


def allow_mail(db: Session, email_key: str, now: datetime) -> bool:
    """這個 email 在這一小時內還能不能再寄信。"""
    return _count(db, "mail_email", email_key, now, MAIL_WINDOW).window_count <= MAIL_LIMIT


_ACCOUNT_HIT = text(
    """
    UPDATE account SET
        rate_start = CASE WHEN rate_start + :window <= :now OR rate_start > :now
            THEN :now ELSE rate_start END,
        rate_count = CASE WHEN rate_start + :window <= :now OR rate_start > :now
            THEN 1 ELSE rate_count + 1 END
    WHERE id = :id
    RETURNING rate_start, rate_count
    """
)


def hit_account(db: Session, account_id: uuid.UUID, now: datetime, limit: int) -> None:
    """已登入請求的速率限制（每個帳號每分鐘 limit 次）。超過時 429 rate_limit；
    呼叫端在失敗時回滾，超過上限的請求不計數。"""
    row = db.execute(_ACCOUNT_HIT, {"id": account_id, "now": now, "window": WINDOW}).one()
    if row.rate_count > limit:
        retry = _ms(row.rate_start + WINDOW - now)
        raise Problem(429, "rate_limit", "操作較密集，請稍候再試", retry)


_ENSURE = text(
    """
    INSERT INTO login_attempt (key_hash, scope, updated_at) VALUES (:key, :scope, :now)
    ON CONFLICT (key_hash) DO NOTHING
    """
)
_LOCK = text(
    """
    SELECT key_hash, failures, last_failure_at, locked_until FROM login_attempt
    WHERE key_hash = ANY(:keys) ORDER BY key_hash FOR UPDATE
    """
)


def login_keys(email_key: str, ip: str) -> list[str]:
    return sorted({key("login_email", email_key), key("login_ip", ip)})


def lock_login(db: Session, email_key: str, ip: str, now: datetime) -> list[str]:
    """鎖住這個 email 與 IP 的失敗計數列；任一列仍在鎖定期間時 429 login_throttled。

    回傳鎖住的鍵，供 `record_failure`、`clear` 使用。必須在 SAVEPOINT 之外呼叫：
    回滾到 SAVEPOINT 會一併釋放其後取得的列鎖。"""
    keys = login_keys(email_key, ip)
    for k, scope in (
        (key("login_email", email_key), "login_email"),
        (key("login_ip", ip), "login_ip"),
    ):
        db.execute(_ENSURE, {"key": k, "scope": scope, "now": now})
    rows = db.execute(_LOCK, {"keys": keys}).all()
    waits = [
        r.locked_until - now for r in rows if r.locked_until is not None and r.locked_until > now
    ]
    if waits:
        raise Problem(429, "login_throttled", "嘗試次數過多，請稍候再試", _ms(max(waits)))
    return keys


def _backoff(failures: int) -> timedelta:
    exponent = min(failures - FAILURE_THRESHOLD, 20)
    return min(BACKOFF_MAX, BACKOFF_BASE * (2**exponent))


_FAIL = text(
    """
    UPDATE login_attempt SET
        failures = CASE WHEN last_failure_at IS NULL OR last_failure_at + :reset <= :now
            THEN 1 ELSE failures + 1 END,
        last_failure_at = :now,
        updated_at = :now
    WHERE key_hash = ANY(:keys)
    RETURNING key_hash, failures
    """
)
_SET_LOCK = text("UPDATE login_attempt SET locked_until = :until WHERE key_hash = :key")


def record_failure(db: Session, keys: list[str], now: datetime) -> None:
    for row in db.execute(_FAIL, {"keys": keys, "now": now, "reset": FAILURE_RESET}).all():
        if row.failures >= FAILURE_THRESHOLD:
            db.execute(_SET_LOCK, {"until": now + _backoff(row.failures), "key": row.key_hash})


def clear(db: Session, keys: list[str]) -> None:
    db.execute(text("DELETE FROM login_attempt WHERE key_hash = ANY(:keys)"), {"keys": keys})


def purge(db: Session, now: datetime) -> None:
    """清除 24 小時沒有變動、也不在鎖定期間的計數列。呼叫端負責提交。"""
    db.execute(
        text(
            "DELETE FROM login_attempt WHERE updated_at < :cutoff "
            "AND (locked_until IS NULL OR locked_until < :now)"
        ),
        {"cutoff": now - FAILURE_RESET, "now": now},
    )
