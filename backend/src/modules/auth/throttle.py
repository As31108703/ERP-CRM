"""驗證路由的節流。計數存在 `login_attempt`（鍵是 sha256，不存明文 email 或 IP）與 `account`。

登入（以及需要再次輸入密碼的操作）：
- 以 **email＋IP** 為鍵、另以 **IP** 為鍵（跨所有 email）各自計算連續失敗：第 5 次失敗後開始
  指數退避（30 秒起、每次加倍，上限 15 分鐘），鎖定期間回 429 `login_throttled` 與
  `retry_after_ms`，不比對密碼。成功時清除這兩個計數；24 小時沒有失敗則重新計算。
  別人從其他 IP 猜你的密碼，只會鎖住他自己的 email＋IP，不會把你鎖在外面。
- 同一個 **email** 跨所有 IP 的失敗數另有上限：滑動一小時 `EMAIL_CAP` 次。超過時只有帶著
  有效「已知裝置」cookie（曾在這個瀏覽器登入成功）的請求能繼續嘗試，其他一律 429
  `login_throttled`；帳號不存在時的處理完全相同，不透露帳號是否存在。
- 三個計數列以 `SELECT … FOR UPDATE` 依鍵排序鎖住，並行的嘗試依序比對。鎖的順序固定為
  「節流列 → 帳號列 → 工作階段列」，所有路由都一樣，避免死結。

其他：
- 沒有工作階段的驗證路由（註冊、登入、忘記密碼、重設密碼、驗證信箱）：每個 IP 每分鐘
  `AUTH_IP_LIMIT` 次，超過回 429 `rate_limit`。
- 已登入的請求：每個帳號每分鐘 `APP__RATE_LIMIT_PER_MINUTE` 次（同一帳號的所有工作階段合計）。
- 寄信：同一個 email 每小時最多 `MAIL_LIMIT` 封，超過時不寄，但回應不變。
- 個資查找（`privacy_lookup`）：每個帳號在每家公司每小時的次數上限（`hit_window`）。
- 邀請：每個發起帳號每小時 `INVITE_SENDER_LIMIT` 次（公司成員邀請、事務所同仁邀請、委任邀請
  合計）；邀請信每個（發起的公司或事務所, 收件 email）每小時 `INVITE_MAIL_LIMIT` 封，另外每個
  收件 email 全域每小時 `INVITE_MAIL_GLOBAL_LIMIT` 封（與驗證、重設密碼信分開計數）。
"""

import hashlib
import ipaddress
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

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


UNKNOWN_IP = "unknown"


def client_ip(request: Request) -> str:
    """連線來源 IP（全系統共用這一個：節流、同意紀錄、開放 API 的白名單與 R-48 節流）。不讀
    X-Forwarded-For（任何人都能偽造）；部署在反向代理後面時，由 uvicorn 的 `--proxy-headers
    --forwarded-allow-ips` 只信任代理送來的值。沒有連線來源時是 `unknown`（同一個節流桶）。"""
    return request.client.host if request.client is not None else UNKNOWN_IP


def ip_bucket(ip: str) -> str:
    """節流用的 IP 桶：IPv6 以 /64 為單位（一個用戶端通常拿到整段 /64，可以任意換位址），IPv4
    對映的 IPv6 位址當成 IPv4；其他（IPv4、無法解析的值）原樣。"""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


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


def hit_window(
    db: Session, scope: str, value: str, now: datetime, window: timedelta, limit: int
) -> None:
    """以 `(scope, value)` 為鍵、每 `window` 最多 `limit` 次（例如個資查找每個帳號每小時的上限）。
    超過時 429 rate_limit；呼叫端在失敗時回滾，超過上限的請求不計數。`scope` 須在
    `login_attempt_scope_check` 裡。"""
    row = _count(db, scope, value, now, window)
    if row.window_count > limit:
        retry = _ms(row.window_start + window - now)
        raise Problem(429, "rate_limit", "操作較密集，請稍候再試", retry)


def allow_mail(db: Session, email_key: str, now: datetime) -> bool:
    """這個 email 在這一小時內還能不能再寄信。"""
    return _count(db, "mail_email", email_key, now, MAIL_WINDOW).window_count <= MAIL_LIMIT


# 邀請（細部設計 §9 第 6 點的委任邀請、事務所同仁邀請、公司成員邀請）
INVITE_SENDER_LIMIT = 20
INVITE_MAIL_LIMIT = 5
INVITE_MAIL_GLOBAL_LIMIT = 30


def allow_invite(db: Session, account_id: uuid.UUID, now: datetime) -> bool:
    """發起帳號這一小時還能不能送出邀請（公司成員邀請、委任邀請與事務所同仁邀請合計 20 次）。
    委任與同仁邀請超過時照常回應，但不建立任何紀錄、不寄信；公司成員邀請回 429
    （邀請人是公司的 owner，不需要隱藏）。"""
    row = _count(db, "invite_sender", str(account_id), now, MAIL_WINDOW)
    return row.window_count <= INVITE_SENDER_LIMIT


def _pair_value(sender_scope: uuid.UUID, email_key: str) -> str:
    return f"{sender_scope}|{len(email_key)}:{email_key}"


def allow_invite_mail(
    db: Session,
    sender_scope: uuid.UUID,
    email_key: str,
    now: datetime,
    *,
    bypass_global: bool = False,
) -> bool:
    """這個 email 這一小時還能不能收到這個發起方（公司或事務所的 id）寄的邀請信。

    - 每個（發起方, 收件 email）每小時 `INVITE_MAIL_LIMIT` 封：一家事務所寄滿了，
      別家公司寄給同一個人仍寄得出；
    - 每個收件 email 全域每小時 `INVITE_MAIL_GLOBAL_LIMIT` 封。只有通過發起方額度的邀請才計入，
      單一發起方最多用掉全域額度的 `INVITE_MAIL_LIMIT` 封。`bypass_global`（發起的公司訂閱為
      付費中，子專案 6 計畫裁定 19）不檢查也不計入全域額度：別人大量寄送不會擋住付費客戶
      邀請自己的同仁。
    與 `allow_mail`（驗證信、重設密碼信）分開計數，別人大量邀請也不會用完收件人自己的
    驗證與重設密碼額度。不能寄時由呼叫端照樣建立邀請，並排入延後寄送（`invite_mail`）。"""
    pair = _count(db, "invite_mail", _pair_value(sender_scope, email_key), now, MAIL_WINDOW)
    if pair.window_count > INVITE_MAIL_LIMIT:
        return False
    if bypass_global:
        return True
    total = _count(db, "invite_mail_email", email_key, now, MAIL_WINDOW)
    return total.window_count <= INVITE_MAIL_GLOBAL_LIMIT


_PEEK = text(
    "SELECT window_start, window_count FROM login_attempt WHERE key_hash = :key AND scope = :scope"
)


def _peek_exceeds(
    db: Session, scope: str, value: str, now: datetime, window: timedelta, limit: int
) -> timedelta | None:
    """只讀取：這個視窗的計數已達上限時回傳距離視窗結束的時間，否則 None（不計數）。"""
    row = db.execute(_PEEK, {"key": key(scope, value), "scope": scope}).first()
    if row is None or row.window_start is None:
        return None
    if row.window_start > now or row.window_start + window <= now:
        return None
    return row.window_start + window - now if row.window_count >= limit else None


# 統一編號申請（子專案 6 計畫裁定 17）：每個帳號每天 3 次
TAX_ID_CLAIM_LIMIT = 3
TAX_ID_CLAIM_WINDOW = timedelta(days=1)


def hit_tax_id_claim(db: Session, account_id: uuid.UUID, now: datetime) -> None:
    """記一次統一編號申請；這個帳號 24 小時內超過上限時 429 rate_limit（呼叫端回滾，
    超過上限的請求不計數）。"""
    row = _count(db, "tax_id_claim", str(account_id), now, TAX_ID_CLAIM_WINDOW)
    if row.window_count > TAX_ID_CLAIM_LIMIT:
        retry = _ms(row.window_start + TAX_ID_CLAIM_WINDOW - now)
        raise Problem(
            429,
            "rate_limit",
            f"每個帳號每天最多提出 {TAX_ID_CLAIM_LIMIT} 次申請，請明天再試",
            retry,
        )


# 開放 API 的金鑰驗證失敗（preflight R-48）：每個 IP 每分鐘 `AUTH_IP_LIMIT` 次 401，與沒有
# 工作階段的驗證路由同一個速率。只計失敗；超過時在解析金鑰之前回 429（不論金鑰是否存在）


def check_api_key_ip(db: Session, ip: str, now: datetime) -> None:
    """只讀取：這個 IP（IPv6 以 /64 計，見 `ip_bucket`）這一分鐘的金鑰驗證失敗已達上限時
    429 rate_limit。"""
    wait = _peek_exceeds(db, "api_key_ip", ip_bucket(ip), now, WINDOW, AUTH_IP_LIMIT)
    if wait is not None:
        raise Problem(429, "rate_limit", "驗證失敗的次數過多，請稍候再試", _ms(wait))


def hit_api_key_ip(db: Session, ip: str, now: datetime) -> None:
    """記一次金鑰驗證失敗（呼叫端提交）。鍵是 IP 的 sha256，計數列由 `purge` 清除。"""
    _count(db, "api_key_ip", ip_bucket(ip), now, WINDOW)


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


EMAIL_CAP = 50
EMAIL_WINDOW = timedelta(hours=1)
_BACKOFF_SCOPES = ("login_pair", "login_ip")

_ENSURE = text(
    """
    INSERT INTO login_attempt (key_hash, scope, updated_at) VALUES (:key, :scope, :now)
    ON CONFLICT (key_hash) DO NOTHING
    """
)
_LOCK = text(
    """
    SELECT key_hash, scope, failures, last_failure_at, locked_until,
           window_start, window_count, prev_window_count
    FROM login_attempt WHERE key_hash = ANY(:keys) ORDER BY key_hash FOR UPDATE
    """
)


@dataclass(frozen=True)
class LoginKeys:
    """一次登入嘗試鎖住的三個計數列。"""

    pair: str
    ip: str
    email: str

    def all(self) -> list[str]:
        return sorted({self.pair, self.ip, self.email})


def login_keys(email_key: str, ip: str) -> LoginKeys:
    # email 以長度前綴，與 IP 的組合不會有歧義
    return LoginKeys(
        pair=key("login_pair", f"{len(email_key)}:{email_key}|{ip}"),
        ip=key("login_ip", ip),
        email=key("login_email", email_key),
    )


def _roll(row: Any, now: datetime) -> tuple[datetime, int, int]:
    """滑動視窗：回傳 (本窗起點, 本窗計數, 前一窗計數)。"""
    start = row.window_start
    if start is None or start > now or now - start >= 2 * EMAIL_WINDOW:
        return now, 0, 0
    if now - start >= EMAIL_WINDOW:
        return start + EMAIL_WINDOW, 0, row.window_count
    return start, row.window_count, row.prev_window_count


def _estimate(start: datetime, current: int, previous: int, now: datetime) -> float:
    remaining = 1 - (now - start) / EMAIL_WINDOW
    return previous * max(0.0, remaining) + current


def _throttled(retry: timedelta) -> Problem:
    return Problem(429, "login_throttled", "嘗試次數過多，請稍候再試", _ms(retry))


def lock_login(
    db: Session, email_key: str, ip: str, now: datetime, *, known_device: bool
) -> LoginKeys:
    """鎖住這次嘗試的三個計數列；鎖定或超過上限時 429 login_throttled。

    必須在 SAVEPOINT 之外、帳號列之前呼叫：回滾到 SAVEPOINT 會釋放其後取得的列鎖。
    `known_device`：請求帶著屬於這個帳號的已知裝置 cookie（或已登入），可越過 email 上限。"""
    keys = login_keys(email_key, ip)
    scopes = {keys.pair: "login_pair", keys.ip: "login_ip", keys.email: "login_email"}
    for k in keys.all():
        db.execute(_ENSURE, {"key": k, "scope": scopes[k], "now": now})
    rows = db.execute(_LOCK, {"keys": keys.all()}).all()
    waits = [
        r.locked_until - now
        for r in rows
        if r.scope in _BACKOFF_SCOPES and r.locked_until is not None and r.locked_until > now
    ]
    if waits:
        raise _throttled(max(waits))
    if not known_device:
        for r in rows:
            if r.scope != "login_email":
                continue
            start, current, previous = _roll(r, now)
            if _estimate(start, current, previous, now) >= EMAIL_CAP:
                raise _throttled(start + EMAIL_WINDOW - now)
    return keys


def _backoff(failures: int) -> timedelta:
    exponent = min(failures - FAILURE_THRESHOLD, 20)
    return min(BACKOFF_MAX, BACKOFF_BASE * (2**exponent))


_UPDATE_BACKOFF = text(
    """
    UPDATE login_attempt SET failures = :failures, last_failure_at = :now,
        locked_until = :until, updated_at = :now
    WHERE key_hash = :key
    """
)
_UPDATE_WINDOW = text(
    """
    UPDATE login_attempt SET window_start = :start, window_count = :current,
        prev_window_count = :previous, last_failure_at = :now, updated_at = :now
    WHERE key_hash = :key
    """
)


def record_failure(db: Session, keys: LoginKeys, now: datetime) -> None:
    """記一次失敗。呼叫端已以 lock_login 鎖住這些列。"""
    for r in db.execute(_LOCK, {"keys": keys.all()}).all():
        if r.scope == "login_email":
            start, current, previous = _roll(r, now)
            db.execute(
                _UPDATE_WINDOW,
                {
                    "start": start,
                    "current": current + 1,
                    "previous": previous,
                    "now": now,
                    "key": r.key_hash,
                },
            )
            continue
        stale = r.last_failure_at is None or r.last_failure_at + FAILURE_RESET <= now
        failures = 1 if stale else r.failures + 1
        until = now + _backoff(failures) if failures >= FAILURE_THRESHOLD else r.locked_until
        db.execute(
            _UPDATE_BACKOFF, {"failures": failures, "now": now, "until": until, "key": r.key_hash}
        )


def clear(db: Session, keys: LoginKeys) -> None:
    """成功後清除 email＋IP 與 IP 的連續失敗；email 的跨 IP 計數只隨時間遞減。"""
    db.execute(
        text("DELETE FROM login_attempt WHERE key_hash = ANY(:keys)"),
        {"keys": [keys.pair, keys.ip]},
    )


def purge(db: Session, now: datetime) -> None:
    """清除 24 小時沒有變動、也不在鎖定期間的計數列。呼叫端負責提交。"""
    db.execute(
        text(
            "DELETE FROM login_attempt WHERE updated_at < :cutoff "
            "AND (locked_until IS NULL OR locked_until < :now)"
        ),
        {"cutoff": now - FAILURE_RESET, "now": now},
    )
