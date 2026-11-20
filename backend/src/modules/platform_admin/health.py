"""平台健康（operator、admin，細部設計 §5.5.7）：只有跨公司的聚合計數，不含任何公司資料。

- `jobs`：每個種類排隊中（含等待重試）的背景工作數，與最早一筆可以領取的工作到期後等了多久
  （秒；沒有的為 0）；
- `consumers`：每個事件讀取方落後的最大事件數（各公司「最後事件序號 − 游標」的最大值），與最近
  24 小時的處理失敗數（`failures_24h`，preflight R-45）；
- `restore_drill`：還原演練結果，Task 18 填入；
- `error_rate_5m`：這個 API 程序最近 5 分鐘 5xx 回應的比例（`metrics.error_rate_5m`，程序內計數）；
  這段時間沒有任何請求時為 None。

查詢與 `/api/ready`、`/api/metrics` 共用（`platform.metrics`）。
"""

from datetime import datetime, timedelta
from typing import Any

from sqlmodel import Session

from src.platform import metrics

FAILURE_WINDOW = timedelta(hours=24)


def jobs_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    return metrics.job_stats(db, now)


def consumers_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    return [
        {"name": c["name"], "max_lag": c["max_lag"], "failures_24h": c["failures"]}
        for c in metrics.consumer_stats(db, now, FAILURE_WINDOW)
    ]


def health(db: Session, now: datetime) -> dict[str, Any]:
    return {
        "jobs": jobs_out(db, now),
        "consumers": consumers_out(db, now),
        "restore_drill": None,
        "error_rate_5m": metrics.error_rate_5m(),
    }
