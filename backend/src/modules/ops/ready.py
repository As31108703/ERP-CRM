"""就緒檢查 `GET /api/ready`（子專案 6 Task 17）：給負載平衡、容器排程與監控探測用。

回應 `{status: "ok"|"warn"|"fail", checks: [{code, status, value}]}`；整體狀態取最嚴重的一項，
`fail` 回 503，其餘 200。不需要登入，所以只有代碼、狀態與數字（授權只有狀態代碼），
不含資料庫名稱、主機、錯誤訊息或任何公司資料。

- `database`：連得上資料庫（`SELECT 1`）；連不上時 `fail`，其他檢查都不做；
- `migrations`：尚未套用的 migration 數，大於 0 為 `fail`；
- `license`（只有自架版）：授權狀態代碼；試用與有效為 `ok`，其餘（快到期、寬限、過期、缺少、
  無效）為 `warn`；
- `billing_operator`（只有雲端版，preflight R-6）：設定了營運公司為 1，沒有為 0（`warn`，訂閱功能
  不會啟用）；
- `worker`：背景工作程序最近一次心跳距今的秒數，超過 5 分鐘或沒有心跳為 `warn`；
- `jobs_oldest_age`：各種類（含 `einvoice.*`、`channels.*`、`billing.tick`）最早一筆可以領取
  （排隊中、等待重試、執行中但租期已過）的背景工作到期後等了幾秒（取最大值），
  超過 15 分鐘為 `warn`；
- `consumer_lag`：事件讀取方落後的事件數（取最大值），超過 1,000 為 `warn`；
- `consumer_failures`：最近 24 小時事件讀取方的處理失敗數，大於 0 為 `warn`（preflight R-45）；
- `backup_encrypted`（Task 18，只有雲端版）：最近一次還原演練用的每日備份有加密為 1、沒有為 0
  （`warn`：正式環境的備份是明文），還沒有演練過時 null；
- `restore_drill`（Task 18）：最近一次成功的還原演練完成至今的秒數（從來沒有成功過為 null）；
  48 小時內沒有成功的演練為 `warn`。

結果在每個程序快取 `CACHE_SECONDS` 秒（公開網址，不讓頻繁的探測打滿資料庫）。

一項檢查的查詢出錯時只有那一項記為 `fail`（值為 null），不影響其他項，也不把錯誤訊息回給客戶端
（日誌只記例外類型）。
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.license import state as license_state
from src.modules.ops import verify
from src.platform import jobs, metrics

Status = Literal["ok", "warn", "fail"]
Value = int | str | None

CACHE_SECONDS = 5.0
JOBS_AGE_WARN = timedelta(minutes=15)
CONSUMER_LAG_WARN = 1_000
FAILURE_WINDOW = timedelta(hours=24)
_LICENSE_OK = frozenset({"trial", "valid"})
_SEVERITY: dict[str, int] = {"ok": 0, "warn": 1, "fail": 2}

_HEARTBEAT = text("SELECT max(beat_at) FROM bg_worker_heartbeat")

router = APIRouter()


@dataclass(frozen=True)
class Check:
    code: str
    status: Status
    value: Value

    def out(self) -> dict[str, Any]:
        return {"code": self.code, "status": self.status, "value": self.value}


@cache
def _migration_versions(migrations_dir: Path) -> frozenset[int]:
    # migration 檔在映像檔裡不會變，每個程序讀一次
    return frozenset(verify.migration_files(migrations_dir))


def pending_migrations(db: Session, migrations_dir: Path = verify.MIGRATIONS_DIR) -> int:
    return len(_migration_versions(migrations_dir) - verify.applied_versions(db))


def _migrations(db: Session, _settings: Settings, _now: datetime) -> list[Check]:
    pending = pending_migrations(db)
    return [Check("migrations", "fail" if pending else "ok", pending)]


def _license(db: Session, settings: Settings, now: datetime) -> list[Check]:
    state = license_state.evaluate(db, settings, now).state
    return [Check("license", "ok" if state in _LICENSE_OK else "warn", state)]


def _worker(db: Session, _settings: Settings, now: datetime) -> list[Check]:
    latest = db.execute(_HEARTBEAT).scalar()
    if latest is None:
        return [Check("worker", "warn", None)]
    age = max(0, int((now - latest).total_seconds()))
    return [Check("worker", "ok" if latest >= now - jobs.WORKER_STALE else "warn", age)]


def _jobs_oldest_age(db: Session, _settings: Settings, now: datetime) -> list[Check]:
    age = max((j["oldest_age_seconds"] for j in metrics.job_stats(db, now)), default=0)
    status: Status = "warn" if age > JOBS_AGE_WARN.total_seconds() else "ok"
    return [Check("jobs_oldest_age", status, age)]


def _consumers(db: Session, _settings: Settings, now: datetime) -> list[Check]:
    stats = metrics.consumer_stats(db, now, FAILURE_WINDOW)
    lag = max((c["max_lag"] for c in stats), default=0)
    failures = sum(c["failures"] for c in stats)
    return [
        Check("consumer_lag", "warn" if lag > CONSUMER_LAG_WARN else "ok", lag),
        Check("consumer_failures", "warn" if failures > 0 else "ok", failures),
    ]


def _restore_drill(db: Session, settings: Settings, now: datetime) -> list[Check]:
    stats = metrics.drill_stats(db)
    out: list[Check] = []
    if settings.app.deployment == "cloud":
        encrypted = stats["backup_encrypted"]
        out.append(
            Check(
                "backup_encrypted",
                "warn" if encrypted is False else "ok",
                None if encrypted is None else int(encrypted),
            )
        )
    last_ok = stats["last_ok_at"]
    if last_ok is None:
        return [*out, Check("restore_drill", "warn", None)]
    age = max(0, int((now - last_ok).total_seconds()))
    status: Status = "ok" if last_ok >= now - metrics.DRILL_STALE else "warn"
    return [*out, Check("restore_drill", status, age)]


DbCheck = Callable[[Session, Settings, datetime], list[Check]]


def _db_checks(settings: Settings) -> list[tuple[tuple[str, ...], DbCheck]]:
    """（這一組的代碼, 檢查）；查詢出錯時這一組的代碼都記為 fail。"""
    out: list[tuple[tuple[str, ...], DbCheck]] = [(("migrations",), _migrations)]
    if settings.app.deployment == "self_hosted":
        out.append((("license",), _license))
    out += [
        (("worker",), _worker),
        (("jobs_oldest_age",), _jobs_oldest_age),
        (("consumer_lag", "consumer_failures"), _consumers),
        (
            ("backup_encrypted", "restore_drill")
            if settings.app.deployment == "cloud"
            else ("restore_drill",),
            _restore_drill,
        ),
    ]
    return out


def _database(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        # 只記例外類型：連線錯誤的訊息含主機、連接埠與資料庫名稱
        logger.warning("就緒檢查：資料庫連不上（{}）", type(exc).__name__)
        return False
    return True


def _run(
    engine: Engine, settings: Settings, now: datetime, codes: tuple[str, ...], check: DbCheck
) -> list[Check]:
    try:
        with Session(engine) as db:
            return check(db, settings, now)
    except Exception as exc:
        logger.warning("就緒檢查 {} 失敗（{}）", codes[0], type(exc).__name__)
        return [Check(code, "fail", None) for code in codes]


def run_checks(engine: Engine, settings: Settings, now: datetime) -> list[Check]:
    """全部檢查（依固定順序）。"""
    if not _database(engine):
        return [Check("database", "fail", None)]
    checks = [Check("database", "ok", None)]
    if settings.app.deployment == "cloud":
        configured = settings.app.billing.operator_company_id is not None
        checks.append(Check("billing_operator", "ok" if configured else "warn", int(configured)))
    for codes, check in _db_checks(settings):
        checks += _run(engine, settings, now, codes, check)
    return checks


def overall(checks: list[Check]) -> Status:
    """最嚴重的一項；沒有任何檢查時為 ok。"""
    return max((c.status for c in checks), key=_SEVERITY.__getitem__, default="ok")


_cache_lock = threading.Lock()


def cached_checks(app: Any) -> list[Check]:
    """`run_checks` 的結果，在這個 app 快取 `CACHE_SECONDS` 秒（換了資料庫引擎時重新檢查）。"""
    engine = app.state.engine
    now = time.monotonic()
    with _cache_lock:
        hit = getattr(app.state, "ready_cache", None)
        if hit is not None and hit[0] is engine and now - hit[1] < CACHE_SECONDS:
            return list(hit[2])
    checks = run_checks(engine, app.state.settings, clock.utcnow())
    with _cache_lock:
        app.state.ready_cache = (engine, now, checks)
    return checks


@router.get("/api/ready")
def ready(request: Request) -> JSONResponse:
    checks = cached_checks(request.app)
    status = overall(checks)
    return JSONResponse(
        {"status": status, "checks": [c.out() for c in checks]},
        status_code=503 if status == "fail" else 200,
        headers={"Cache-Control": "no-store"},
    )
