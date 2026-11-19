"""呼叫平台 API 的速率限制（細部設計 §5.4 `rate_per_second`，子專案 5 Task 17）。

- `take(db, channel_account_id, rate_per_second, burst, now) -> timedelta`：每個通路帳號一個令牌桶
  （`channel_rate_bucket`，多個工作程序共用）。鎖住桶列、依經過的時間補充令牌（上限 `burst`）；
  有一個令牌就取走並回 0，否則不取、回傳還要等多久。呼叫端負責提交（請在只做這件事的短交易裡
  呼叫，不要在業務命令的交易裡呼叫）。
- `RateLimited(retry_after)`：轉接器收到平台的 429 或限流錯誤時拋出；抓單與推播的工作把
  `channel_connection.backoff_until` 設成 `now + retry_after`，在那之前不再呼叫這個帳號的 API。
"""

import math
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlmodel import Session

_ENSURE = text(
    "INSERT INTO channel_rate_bucket (channel_account_id, tokens, updated_at) "
    "VALUES (:id, :burst, :now) ON CONFLICT (channel_account_id) DO NOTHING"
)
_LOCK = text(
    "SELECT tokens, updated_at FROM channel_rate_bucket WHERE channel_account_id = :id FOR UPDATE"
)
_SAVE = text(
    "UPDATE channel_rate_bucket SET tokens = :tokens, updated_at = :now "
    "WHERE channel_account_id = :id"
)


class RateLimited(Exception):
    """平台要求稍後再呼叫（429 或平台的限流錯誤）。訊息不帶任何回應內容。"""

    def __init__(self, retry_after: timedelta) -> None:
        super().__init__("平台 API 呼叫太頻繁，稍後再試")
        self.retry_after = retry_after


def take(
    db: Session,
    channel_account_id: uuid.UUID,
    rate_per_second: float,
    burst: int,
    now: datetime,
) -> timedelta:
    """取一個令牌：有就回 `timedelta(0)`，沒有就回需要等待的時間（不取）。"""
    if rate_per_second <= 0:
        raise ValueError("rate_per_second 必須大於 0")
    if burst < 1:
        raise ValueError("burst 至少是 1")
    rate = Decimal(str(rate_per_second))
    cap = Decimal(burst)
    params = {"id": channel_account_id, "burst": cap, "now": now}
    db.execute(_ENSURE, params)
    tokens, updated_at = db.execute(_LOCK, params).one()
    # 時鐘往回走（例如多台主機的時間不一致）時不補也不扣
    elapsed = max((now - updated_at).total_seconds(), 0.0)
    tokens = min(cap, Decimal(tokens) + rate * Decimal(str(elapsed)))
    refilled_at = max(now, updated_at)
    if tokens >= 1:
        db.execute(_SAVE, {"id": channel_account_id, "tokens": tokens - 1, "now": refilled_at})
        return timedelta(0)
    db.execute(_SAVE, {"id": channel_account_id, "tokens": tokens, "now": refilled_at})
    missing = float((Decimal(1) - tokens) / rate)
    # 無條件進位到毫秒，避免算出 0 而立刻重試
    return timedelta(milliseconds=max(1, math.ceil(missing * 1000)))
