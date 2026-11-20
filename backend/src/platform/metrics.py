"""Prometheus 監控指標（子專案 6 Task 17，`GET /api/metrics`）。

- 程序內的計數（每個 API 程序各自累計，重新啟動歸零）：
  - `erpcrm_http_requests_total{route,method,status}` 與
    `erpcrm_http_request_duration_seconds{route}`：`RequestLogMiddleware` 每個請求記一次；
    `route` 是路由樣板（沒有比對到時為 `unmatched`），
    方法只有標準的幾種（其他記成 `OTHER`），標籤數量有上限；
  - `erpcrm_commands_total{action,outcome}`：命令管線（`pipeline`）每個命令記一次，`outcome` 是
    `ok`、`replayed`、`rejected`（Problem）或 `error`（其他例外）；背景工作程序的系統命令記在它
    自己的程序裡，不會出現在 API 程序的輸出；
  - `erpcrm_login_failures_total`：帳號登入失敗（密碼、驗證碼）；
  - `erpcrm_log_write_failures_total`：錯誤日誌檔寫入失敗而丟掉的行數。
- 讀取時才查資料庫的數值（`render`）：
  - `erpcrm_jobs_queued{kind}`、`erpcrm_jobs_oldest_age_seconds{kind}`（`job_stats`）；
  - `erpcrm_consumer_failures_total{consumer}`：事件讀取方的處理失敗紀錄數（preflight R-45）；
  - `erpcrm_einvoice_storage_overdue`：開立超過 48 小時仍未存證（`stored`）的發票張數；
  - `erpcrm_db_pool_checked_out`：這個程序的連線池借出中的連線數；
  - `erpcrm_companies`：未封存的正式公司數；
  - `erpcrm_restore_drill_last_success_timestamp_seconds`：最近一次成功的還原演練（Task 18）。
  標籤一律不含公司 id 或名稱。
- `GET /api/metrics`（只在正式模式掛載）：沒有設定 `APP__METRICS_TOKEN`，或請求的
  `Authorization: Bearer …` 不符時一律 404（與不存在的網址相同，預設關閉）；GET 以外的方法
  也一律 404。
- `error_rate_5m()`：最近 5 分鐘 5xx 回應占全部回應的比例（程序內，平台健康頁使用）。

這個模組只用 SQL 讀平台的資料表，不匯入任何業務模組。
"""

import hmac
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import Engine, text
from sqlmodel import Session
from starlette.exceptions import HTTPException

from src.config.settings import Settings
from src.core import clock
from src.platform import events

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
UNMATCHED = "unmatched"
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
STORAGE_OVERDUE = timedelta(hours=48)
ERROR_WINDOW_SECONDS = 300

REGISTRY = CollectorRegistry()
HTTP_REQUESTS = Counter(
    "erpcrm_http_requests",
    "HTTP 請求數",
    ["route", "method", "status"],
    registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "erpcrm_http_request_duration_seconds",
    "HTTP 請求處理時間（秒）",
    ["route"],
    registry=REGISTRY,
)
COMMANDS = Counter(
    "erpcrm_commands", "命令管線執行的命令數", ["action", "outcome"], registry=REGISTRY
)
LOGIN_FAILURES = Counter("erpcrm_login_failures", "帳號登入失敗次數", registry=REGISTRY)
LOG_WRITE_FAILURES = Counter(
    "erpcrm_log_write_failures", "錯誤日誌檔寫入失敗次數（丟掉的行數）", registry=REGISTRY
)

# 最近 5 分鐘的回應數與 5xx 數：每秒一格（秒, 全部, 5xx），只保留視窗內的格子
_window: deque[list[int]] = deque()
_window_lock = threading.Lock()


def method_label(method: str) -> str:
    method = method.upper()
    return method if method in METHODS else "OTHER"


def observe_request(route: str, method: str, status: int, seconds: float) -> None:
    """記一個 HTTP 請求（`RequestLogMiddleware` 在回應之後呼叫）。"""
    HTTP_REQUESTS.labels(route=route, method=method_label(method), status=str(status)).inc()
    HTTP_DURATION.labels(route=route).observe(seconds)
    _count_response(int(time.monotonic()), status >= 500)


def _count_response(second: int, error: bool) -> None:
    with _window_lock:
        if _window and _window[-1][0] == second:
            cell = _window[-1]
        else:
            cell = [second, 0, 0]
            _window.append(cell)
        cell[1] += 1
        cell[2] += int(error)
        _trim(second)


def _trim(second: int) -> None:
    while _window and _window[0][0] <= second - ERROR_WINDOW_SECONDS:
        _window.popleft()


def error_rate_5m() -> float | None:
    """最近 5 分鐘 5xx 回應的比例（0–1，小數 4 位）；這段時間沒有任何請求時為 None。"""
    with _window_lock:
        _trim(int(time.monotonic()))
        total = sum(cell[1] for cell in _window)
        errors = sum(cell[2] for cell in _window)
    return round(errors / total, 4) if total else None


def reset_for_tests() -> None:
    with _window_lock:
        _window.clear()


def count_command(action: str, outcome: str) -> None:
    COMMANDS.labels(action=action, outcome=outcome).inc()


def count_login_failure() -> None:
    LOGIN_FAILURES.inc()


def count_log_write_failure() -> None:
    LOG_WRITE_FAILURES.inc()


# --- 資料庫的數值（平台健康頁、/api/ready 與 /api/metrics 共用）--------------------------

# 未完成的工作（`bg_job_due_idx` 的範圍）：`queued` 是排隊中（含等待重試的 failed）的件數；
# `oldest_age` 是可以被領取的工作（條件與 `jobs._CLAIM` 相同：排隊中、等待重試、執行中但租期
# 已過且還有重試次數）中最早到期的等了幾秒
_JOBS = text(
    "SELECT kind, count(*) FILTER (WHERE status IN ('queued', 'failed')) AS queued, "
    "COALESCE(EXTRACT(EPOCH FROM (:now - min(run_after) FILTER ("
    "  WHERE run_after <= :now AND (status IN ('queued', 'failed') "
    "  OR (status = 'running' AND locked_until < :now AND attempts < max_attempts))"
    "))), 0) AS oldest_age "
    "FROM bg_job WHERE status IN ('queued', 'failed', 'running') GROUP BY kind ORDER BY kind"
)
_LAG = text(
    "SELECT n.name, COALESCE(max(s.last_seq - COALESCE(c.last_seq, 0)), 0) AS max_lag "
    "FROM unnest(CAST(:names AS text[])) AS n(name) "
    "CROSS JOIN evt_company_seq s "
    "LEFT JOIN evt_consumer_cursor c ON c.consumer = n.name AND c.company_id = s.company_id "
    "GROUP BY n.name"
)
_FAILURES_SINCE = text(
    "SELECT consumer, count(*) AS failures FROM evt_consumer_failure "
    "WHERE at >= :since GROUP BY consumer"
)
_FAILURES_ALL = text(
    "SELECT consumer, count(*) AS failures FROM evt_consumer_failure GROUP BY consumer"
)
_KNOWN_CONSUMERS = text(
    "SELECT DISTINCT consumer FROM evt_consumer_cursor "
    "UNION SELECT DISTINCT consumer FROM evt_consumer_failure WHERE at >= :since"
)
_STORAGE_OVERDUE = text(
    "SELECT count(*) FROM einvoice "
    "WHERE status = 'issued' AND stored_at IS NULL AND issued_at < :cutoff"
)
_COMPANIES = text("SELECT count(*) FROM workspace WHERE tax_id IS NOT NULL AND archived_at IS NULL")
# 還原演練（Task 18）：最近一筆紀錄與最近一次成功的時間
_DRILL_LAST = text(
    "SELECT status, finished_at, backup_file, checks, count_diff, message FROM ops_drill_log "
    "ORDER BY id DESC LIMIT 1"
)
_DRILL_LAST_OK = text("SELECT max(finished_at) FROM ops_drill_log WHERE status = 'ok'")
# 最近一次演練用的備份檔（判斷每日備份有沒有加密：加密的是 `.dump.enc`）
_DRILL_LAST_BACKUP = text(
    "SELECT backup_file FROM ops_drill_log WHERE backup_file IS NOT NULL ORDER BY id DESC LIMIT 1"
)
ENCRYPTED_SUFFIX = ".dump.enc"
# 最近一次成功的還原演練超過這麼久（或從來沒有）時，`/api/ready` 的 `restore_drill` 為 warn
DRILL_STALE = timedelta(hours=48)


def job_stats(db: Session, now: datetime) -> list[dict[str, Any]]:
    """每個種類排隊中（含等待重試）的背景工作數，與最早一筆可以領取的工作（排隊中、等待重試、
    執行中但租期已過）到期後等了多久（秒；沒有的為 0）。"""
    return [
        {"kind": r.kind, "queued": int(r.queued), "oldest_age_seconds": max(0, int(r.oldest_age))}
        for r in db.execute(_JOBS, {"now": now})
    ]


def consumer_stats(db: Session, now: datetime, window: timedelta) -> list[dict[str, Any]]:
    """每個事件讀取方落後的最大事件數（各公司「最後事件序號 − 游標」的最大值）與 `window`
    內的處理失敗數。讀取方是登記的名稱，加上游標與近期失敗紀錄中出現的名稱。"""
    since = now - window
    names = sorted(
        set(events.consumers()) | set(db.execute(_KNOWN_CONSUMERS, {"since": since}).scalars())
    )
    if not names:
        return []
    lag = {r.name: int(r.max_lag) for r in db.execute(_LAG, {"names": names})}
    failures = {r.consumer: int(r.failures) for r in db.execute(_FAILURES_SINCE, {"since": since})}
    return [
        {"name": n, "max_lag": max(0, lag.get(n, 0)), "failures": failures.get(n, 0)} for n in names
    ]


def drill_stats(db: Session) -> dict[str, Any]:
    """還原演練：`last` 是最近一筆紀錄（沒有時 None），`last_ok_at` 是最近一次成功的完成時間，
    `backup_encrypted` 是最近一次演練用的每日備份有沒有加密（還沒有演練過備份時 None）。"""
    row = db.execute(_DRILL_LAST).mappings().first()
    backup_file = db.execute(_DRILL_LAST_BACKUP).scalar()
    return {
        "last": dict(row) if row is not None else None,
        "last_ok_at": db.execute(_DRILL_LAST_OK).scalar(),
        "backup_encrypted": (
            None if backup_file is None else str(backup_file).endswith(ENCRYPTED_SUFFIX)
        ),
    }


class _Snapshot(Collector):
    """一次讀取的資料庫數值（`render` 每次讀取建立一個）。"""

    def __init__(self, engine: Engine, now: datetime) -> None:
        self.engine = engine
        self.now = now

    def collect(self) -> Any:
        queued = GaugeMetricFamily("erpcrm_jobs_queued", "排隊中的背景工作數", labels=["kind"])
        oldest = GaugeMetricFamily(
            "erpcrm_jobs_oldest_age_seconds", "最早一筆已到期工作等待的秒數", labels=["kind"]
        )
        failures = CounterMetricFamily(
            "erpcrm_consumer_failures", "事件讀取方的處理失敗紀錄數", labels=["consumer"]
        )
        with Session(self.engine) as db:
            for job in job_stats(db, self.now):
                queued.add_metric([job["kind"]], job["queued"])
                oldest.add_metric([job["kind"]], job["oldest_age_seconds"])
            for row in db.execute(_FAILURES_ALL):
                failures.add_metric([row.consumer], int(row.failures))
            overdue = db.execute(_STORAGE_OVERDUE, {"cutoff": self.now - STORAGE_OVERDUE}).scalar()
            companies = db.execute(_COMPANIES).scalar()
            drill_ok = db.execute(_DRILL_LAST_OK).scalar()
        yield queued
        yield oldest
        yield failures
        yield GaugeMetricFamily(
            "erpcrm_einvoice_storage_overdue",
            "開立超過 48 小時仍未存證的發票張數",
            value=int(overdue or 0),
        )
        checkout = getattr(self.engine.pool, "checkedout", None)
        yield GaugeMetricFamily(
            "erpcrm_db_pool_checked_out",
            "連線池借出中的連線數",
            value=int(checkout()) if callable(checkout) else 0,
        )
        yield GaugeMetricFamily("erpcrm_companies", "未封存的正式公司數", value=int(companies or 0))
        yield GaugeMetricFamily(
            "erpcrm_restore_drill_last_success_timestamp_seconds",
            "最近一次成功的還原演練完成時間（Unix 秒；沒有時為 0）",
            value=drill_ok.timestamp() if drill_ok is not None else 0,
        )


def render(engine: Engine, now: datetime) -> bytes:
    """Prometheus 文字格式：程序內的計數，加上這次從資料庫讀到的數值。"""
    snapshot = CollectorRegistry()
    snapshot.register(_Snapshot(engine, now))
    return generate_latest(REGISTRY) + generate_latest(snapshot)


router = APIRouter()


def authorized(settings: Settings, authorization: str | None) -> bool:
    """`Authorization: Bearer <APP__METRICS_TOKEN>`；沒有設定權杖時一律 False。"""
    token = settings.app.metrics_token
    if token is None or not authorization:
        return False
    scheme, _, value = authorization.strip().partition(" ")
    if scheme.casefold() != "bearer":
        return False
    expected = token.get_secret_value().encode("utf-8")
    return hmac.compare_digest(value.strip().encode("utf-8"), expected)


@router.api_route(
    "/api/metrics",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
def metrics_endpoint(request: Request) -> Response:
    # 只有 GET 而且權杖相符才回應；其他方法與權杖不符都回與不存在的網址相同的 404（不是 405）
    if request.method != "GET" or not authorized(
        request.app.state.settings, request.headers.get("authorization")
    ):
        # 與不存在的網址相同的 404，不透露這裡有監控指標
        raise HTTPException(404)
    body = render(request.app.state.engine, clock.utcnow())
    return Response(body, media_type=CONTENT_TYPE, headers={"Cache-Control": "no-store"})
