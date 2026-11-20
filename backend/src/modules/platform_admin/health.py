"""平台健康（operator、admin，細部設計 §5.5.7）：只有跨公司的聚合計數，不含任何公司資料。

- `jobs`：每個種類排隊中的背景工作數，與最早一筆已到期工作等待了多久（秒；沒有到期的為 0）；
- `consumers`：每個事件讀取方落後的最大事件數（各公司「最後事件序號 − 游標」的最大值），與最近
  24 小時的處理失敗數（`failures_24h`，preflight R-45）；
- `restore_drill`：還原演練結果，Task 18 填入；
- `error_rate_5m`：最近 5 分鐘的錯誤率，監控指標（Task 17）完成前為 None。
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.platform import events

FAILURE_WINDOW = timedelta(hours=24)

_JOBS = text(
    "SELECT kind, count(*) AS queued, "
    "COALESCE(EXTRACT(EPOCH FROM (:now - min(run_after) FILTER (WHERE run_after <= :now))), 0) "
    "AS oldest_age "
    "FROM bg_job WHERE status = 'queued' GROUP BY kind ORDER BY kind"
)
_LAG = text(
    "SELECT n.name, COALESCE(max(s.last_seq - COALESCE(c.last_seq, 0)), 0) AS max_lag "
    "FROM unnest(CAST(:names AS text[])) AS n(name) "
    "CROSS JOIN evt_company_seq s "
    "LEFT JOIN evt_consumer_cursor c ON c.consumer = n.name AND c.company_id = s.company_id "
    "GROUP BY n.name"
)
_FAILURES = text(
    "SELECT consumer, count(*) AS failures FROM evt_consumer_failure "
    "WHERE at >= :since GROUP BY consumer"
)
_KNOWN_CONSUMERS = text(
    "SELECT DISTINCT consumer FROM evt_consumer_cursor "
    "UNION SELECT DISTINCT consumer FROM evt_consumer_failure WHERE at >= :since"
)


def jobs_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    return [
        {"kind": r.kind, "queued": int(r.queued), "oldest_age_seconds": max(0, int(r.oldest_age))}
        for r in db.execute(_JOBS, {"now": now})
    ]


def consumers_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    since = now - FAILURE_WINDOW
    names = sorted(
        set(events.consumers()) | set(db.execute(_KNOWN_CONSUMERS, {"since": since}).scalars())
    )
    if not names:
        return []
    lag = {r.name: int(r.max_lag) for r in db.execute(_LAG, {"names": names})}
    failures = {r.consumer: int(r.failures) for r in db.execute(_FAILURES, {"since": since})}
    return [
        {"name": n, "max_lag": max(0, lag.get(n, 0)), "failures_24h": failures.get(n, 0)}
        for n in names
    ]


def health(db: Session, now: datetime) -> dict[str, Any]:
    return {
        "jobs": jobs_out(db, now),
        "consumers": consumers_out(db, now),
        "restore_drill": None,
        "error_rate_5m": None,
    }
