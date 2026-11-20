"""平台健康（operator、admin，細部設計 §5.5.7）：只有跨公司的聚合計數，不含任何公司資料。

- `jobs`：每個種類排隊中（含等待重試）的背景工作數，與最早一筆可以領取的工作到期後等了多久
  （秒；沒有的為 0）；
- `consumers`：每個事件讀取方落後的最大事件數（各公司「最後事件序號 − 游標」的最大值），與最近
  24 小時的處理失敗數（`failures_24h`，preflight R-45）；
- `restore_drill`：最近一次還原演練（Task 18，`ops_drill_log`）。畫面照登後端的文字，不另外維護
  對照表：`{status: "ok"|"failed"|"none", status_label, message, warnings, finished_at, last_ok_at,
  items: [{label, value}]}`。從來沒有演練過時 `status` 是 `none`（沒有項目，但有提醒）。
  `warnings` 是提醒：48 小時內沒有成功的演練、最近一次演練用的備份沒有加密；`items` 是演練時間、
  最近一次成功、備份檔名、備份加密、一致性檢查與列數比對的白話摘要（只有代碼、計數與表名）；
- `error_rate_5m`：這個 API 程序最近 5 分鐘 5xx 回應的比例（`metrics.error_rate_5m`，程序內計數）；
  這段時間沒有任何請求時為 None。

查詢與 `/api/ready`、`/api/metrics` 共用（`platform.metrics`）。
"""

from datetime import datetime, timedelta
from pathlib import PurePath
from typing import Any

from sqlmodel import Session

from src.core import clock
from src.platform import metrics

FAILURE_WINDOW = timedelta(hours=24)
DRILL_STATUS_LABELS = {"ok": "成功", "failed": "失敗", "none": "沒有演練紀錄"}
UNENCRYPTED_WARNING = (
    "最近一次還原演練用的每日備份沒有加密，備份檔是明文的公司資料；"
    "請設定 PROD_BACKUP_ENCRYPTION_KEY（APP__BACKUP__ENCRYPTION_KEY）"
)
DRILL_STALE_WARNING = (
    f"超過 {int(metrics.DRILL_STALE.total_seconds() // 3600)} 小時沒有成功的還原演練，"
    "請確認備份與還原演練服務（--profile ops）有在執行"
)


def jobs_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    return metrics.job_stats(db, now)


def consumers_out(db: Session, now: datetime) -> list[dict[str, Any]]:
    return [
        {"name": c["name"], "max_lag": c["max_lag"], "failures_24h": c["failures"]}
        for c in metrics.consumer_stats(db, now, FAILURE_WINDOW)
    ]


def _taipei(at: datetime | None) -> str:
    return at.astimezone(clock.TAIPEI).strftime("%Y/%m/%d %H:%M") if at is not None else "沒有"


def _checks_text(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return "沒有執行"
    failed = [f"{c['code']}（{c['count']}）" for c in checks if not c.get("ok")]
    if failed:
        return "不通過：" + "、".join(failed)
    return f"{len(checks)} 項全部通過"


def _counts_text(checks: list[dict[str, Any]], diff: dict[str, Any]) -> str:
    if diff:
        return f"{len(diff)} 張表與備份當下不同：" + "、".join(sorted(diff))
    return "全部相符" if checks else "沒有執行"


def _encryption_text(encrypted: bool | None) -> str:
    if encrypted is None:
        return "還沒有演練過備份"
    return "已加密" if encrypted else "沒有加密"


def drill_out(db: Session, now: datetime) -> dict[str, Any]:
    stats = metrics.drill_stats(db)
    last = stats["last"]
    last_ok = stats["last_ok_at"]
    encrypted = stats["backup_encrypted"]
    warnings: list[str] = []
    if last_ok is None or last_ok < now - metrics.DRILL_STALE:
        warnings.append(DRILL_STALE_WARNING)
    if encrypted is False:
        warnings.append(UNENCRYPTED_WARNING)
    if last is None:
        return {
            "status": "none",
            "status_label": DRILL_STATUS_LABELS["none"],
            "message": "",
            "warnings": warnings,
            "finished_at": None,
            "last_ok_at": None,
            "items": [],
        }
    checks = list(last["checks"] or [])
    diff = dict(last["count_diff"] or {})
    backup_file = PurePath(last["backup_file"]).name if last["backup_file"] else "沒有"
    return {
        "status": last["status"],
        "status_label": DRILL_STATUS_LABELS.get(last["status"], last["status"]),
        "message": last["message"] or "",
        "warnings": warnings,
        "finished_at": clock.iso(last["finished_at"]) if last["finished_at"] else None,
        "last_ok_at": clock.iso(last_ok) if last_ok is not None else None,
        "items": [
            {"label": "演練時間", "value": _taipei(last["finished_at"])},
            {"label": "最近一次成功", "value": _taipei(last_ok)},
            {"label": "備份檔", "value": backup_file},
            {"label": "備份加密", "value": _encryption_text(encrypted)},
            {"label": "一致性檢查", "value": _checks_text(checks)},
            {"label": "列數比對", "value": _counts_text(checks, diff)},
        ],
    }


def health(db: Session, now: datetime) -> dict[str, Any]:
    return {
        "jobs": jobs_out(db, now),
        "consumers": consumers_out(db, now),
        "restore_drill": drill_out(db, now),
        "error_rate_5m": metrics.error_rate_5m(),
    }
