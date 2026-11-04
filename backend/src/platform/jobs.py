"""背景工作（子專案 2 §5.18 第 2 項，藍圖 #2）。

- 種類以 `register_kind(kind, handler, max_attempts=8, simulation=False)` 在模組匯入時登記；
  所有入口都經由 `src.bootstrap.load()` 匯入模組，工作程序因此認得全部種類。
- `enqueue(ctx, kind, payload, run_after=None, dedup_key=None)` 與業務資料同一個交易寫入
  `bg_job`；`dedup_key` 非空時唯一，重複時回 None。
- 工作程序（`python -m src.worker`）與命令列（`python -m src.cli jobs run-once`）呼叫
  `run_once`：以 `SELECT … FOR UPDATE SKIP LOCKED` 取一筆可執行的工作、標成 `running` 並
  提交之後才執行，可以同時開多個工作程序，同一筆工作只會被一個執行。執行時間超過租期
  （`LEASE`）仍是 `running` 的工作視為工作程序已中止，可以再被取走。
- 失敗依 `backoff` 重試（1、2、4…分鐘，上限 30 分鐘），第 `max_attempts` 次失敗標為 `dead`；
  `last_error` 先遮蔽密鑰再截斷到 512 字。
- 模擬模式只執行宣告 `simulation=True` 的種類，也只排程這些種類。
- 週期工作以 `schedule(kind, every=… | daily_at=…)` 宣告（`daily_at` 以 Asia/Taipei 解讀）；
  `run_scheduler_tick` 以 advisory lock 保證同一時間只有一個實例排程，並以
  `dedup_key = f"{kind}:{排程時間}"` 讓同一個排程時間只排入一次。
- 工作程序每 30 秒寫心跳；`worker_ok` 看最新的心跳是否在 5 分鐘內。
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import BigInteger, Column, DateTime, Engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

from src.config.settings import Settings
from src.core import clock
from src.platform import redact
from src.platform.context import CommandContext

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_MAX_ATTEMPTS = 8
BACKOFF_CAP = timedelta(minutes=30)
# 執行中的工作超過這段時間仍沒有結束，視為工作程序已中止，可以再被取走
LEASE = timedelta(minutes=15)
SCHEDULER_LOCK_ID = 4204
WORKER_STALE = timedelta(minutes=5)
# 已完成的工作保留一天（週期工作每 5 秒一筆，不清會一直累積）；失敗與 dead 的不清
DONE_RETENTION = timedelta(days=1)
STATUSES = ("queued", "running", "done", "failed", "dead")


class JobRow(SQLModel, table=True):
    __tablename__ = "bg_job"

    id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    kind: str
    company_id: uuid.UUID | None = None
    payload: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    dedup_key: str | None = None
    run_after: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    attempts: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    status: str = "queued"
    locked_by: str | None = None
    locked_until: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_error: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    finished_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


@dataclass
class JobContext:
    engine: Engine
    settings: Settings
    job: JobRow
    now: datetime


JobHandler = Callable[[JobContext], None]


@dataclass(frozen=True)
class JobKind:
    kind: str
    handler: JobHandler
    max_attempts: int
    simulation: bool


@dataclass(frozen=True)
class Schedule:
    kind: str
    every: timedelta | None
    daily_at: time | None


# 種類 → 宣告；同名重複登記時取代原本的設定
_KINDS: dict[str, JobKind] = {}
_SCHEDULES: dict[str, Schedule] = {}


def register_kind(
    kind: str,
    handler: JobHandler,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    simulation: bool = False,
) -> None:
    if max_attempts < 1:
        raise ValueError("max_attempts 至少是 1")
    _KINDS[kind] = JobKind(kind, handler, max_attempts, simulation)


def unregister_kind(kind: str) -> None:
    """移除種類與它的排程（測試與讀取方取消登記用）。"""
    _KINDS.pop(kind, None)
    _SCHEDULES.pop(kind, None)


def registered_kinds() -> list[str]:
    return sorted(_KINDS)


def scheduled_kinds() -> list[str]:
    return sorted(_SCHEDULES)


def schedule(kind: str, *, every: timedelta | None = None, daily_at: time | None = None) -> None:
    """宣告週期工作（`every` 與 `daily_at` 擇一；`daily_at` 是台北時間）。同名重複宣告時取代。"""
    if (every is None) == (daily_at is None):
        raise ValueError("every 與 daily_at 必須擇一")
    if every is not None and every <= timedelta(0):
        raise ValueError("every 必須大於 0")
    _SCHEDULES[kind] = Schedule(kind, every, daily_at)


def backoff(attempt: int) -> timedelta:
    """第 `attempt` 次失敗後的等待時間：1、2、4…分鐘，上限 30 分鐘。"""
    if attempt <= 1:
        return timedelta(minutes=1)
    # 指數過大時直接取上限，不算出超大的整數
    if attempt > 6:
        return BACKOFF_CAP
    return min(timedelta(minutes=2 ** (attempt - 1)), BACKOFF_CAP)


# --- 排入 ------------------------------------------------------------------------------

_INSERT = text(
    "INSERT INTO bg_job (kind, company_id, payload, dedup_key, run_after, max_attempts, "
    "status, created_at) "
    "VALUES (:kind, :company_id, CAST(:payload AS jsonb), :dedup_key, :run_after, "
    ":max_attempts, 'queued', :now) "
    "ON CONFLICT (dedup_key) DO NOTHING RETURNING id"
)


def insert_job(
    db: Session,
    kind: str,
    payload: dict[str, Any],
    *,
    company_id: uuid.UUID | None,
    run_after: datetime | None = None,
    dedup_key: str | None = None,
    now: datetime | None = None,
) -> int | None:
    """在 `db` 目前的交易寫入一筆工作；`dedup_key` 重複時回 None。種類必須已登記。"""
    spec = _KINDS.get(kind)
    if spec is None:
        raise ValueError(f"工作種類 {kind} 尚未登記")
    now = now or clock.utcnow()
    return db.execute(
        _INSERT,
        {
            "kind": kind,
            "company_id": company_id,
            "payload": json.dumps(payload, ensure_ascii=False),
            "dedup_key": dedup_key,
            "run_after": run_after or now,
            "max_attempts": spec.max_attempts,
            "now": now,
        },
    ).scalar_one_or_none()


def enqueue(
    ctx: CommandContext,
    kind: str,
    payload: dict[str, Any],
    *,
    run_after: datetime | None = None,
    dedup_key: str | None = None,
) -> int | None:
    """與業務資料同一個交易排入工作（正式模式記下目前的公司）；`dedup_key` 重複時回 None。"""
    company_id = ctx.workspace.id if ctx.mode == "production" and ctx.workspace else None
    return insert_job(
        ctx.db,
        kind,
        payload,
        company_id=company_id,
        run_after=run_after,
        dedup_key=dedup_key,
        now=ctx.now,
    )


# --- 執行 ------------------------------------------------------------------------------

_CLAIM = text(
    "SELECT id FROM bg_job "
    "WHERE kind = ANY(:kinds) AND run_after <= :now AND ("
    "  status IN ('queued', 'failed') OR (status = 'running' AND locked_until < :now)"
    ") ORDER BY run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED"
)


def _runnable(settings: Settings, kind: str | None) -> list[str]:
    simulation = settings.app.mode != "production"
    kinds = [k.kind for k in _KINDS.values() if k.simulation or not simulation]
    if kind is not None:
        kinds = [k for k in kinds if k == kind]
    return kinds


def _claim(engine: Engine, kinds: list[str], worker_id: str, now: datetime) -> JobRow | None:
    with Session(engine, expire_on_commit=False) as db:
        job_id = db.execute(_CLAIM, {"kinds": kinds, "now": now}).scalar_one_or_none()
        if job_id is None:
            db.rollback()
            return None
        job = db.get(JobRow, job_id)
        assert job is not None
        job.status = "running"
        job.attempts += 1
        job.locked_by = worker_id
        job.locked_until = now + LEASE
        db.commit()
        return job


def _finish(engine: Engine, job: JobRow, error: str | None, now: datetime) -> None:
    with Session(engine) as db:
        if error is None:
            params = {"status": "done", "run_after": job.run_after, "error": None}
        elif job.attempts >= job.max_attempts:
            params = {"status": "dead", "run_after": job.run_after, "error": error}
        else:
            params = {"status": "failed", "run_after": now + backoff(job.attempts), "error": error}
        # 只改自己取走的那一次（租期過了被別人取走時不覆寫）
        db.execute(
            text(
                "UPDATE bg_job SET status = :status, run_after = :run_after, "
                "last_error = COALESCE(:error, last_error), locked_by = NULL, "
                "locked_until = NULL, finished_at = :now "
                "WHERE id = :id AND locked_by = :worker AND attempts = :attempts"
            ),
            params | {"id": job.id, "worker": job.locked_by, "attempts": job.attempts, "now": now},
        )
        db.commit()


def run_once(
    engine: Engine, settings: Settings, *, kind: str | None = None, worker_id: str = "cli"
) -> int:
    """取一筆可執行的工作並執行，回傳執行數（0 或 1）。模擬模式只取 `simulation=True` 的種類。"""
    kinds = _runnable(settings, kind)
    if not kinds:
        return 0
    job = _claim(engine, kinds, worker_id, clock.utcnow())
    if job is None:
        return 0
    spec = _KINDS.get(job.kind)
    error: str | None = None
    try:
        if spec is None:  # 取工作之後種類被移除（只在測試發生）
            raise RuntimeError(f"工作種類 {job.kind} 尚未登記")
        spec.handler(JobContext(engine=engine, settings=settings, job=job, now=clock.utcnow()))
    except Exception as exc:
        error = redact.error_text(exc, settings)
        # 只記工作 id 與種類；錯誤內容已寫進 last_error（遮蔽過）
        logger.warning("背景工作 {}（{}）第 {} 次執行失敗", job.id, job.kind, job.attempts)
    _finish(engine, job, error, clock.utcnow())
    return 1


# --- 排程 ------------------------------------------------------------------------------


def _due_at(spec: Schedule, now: datetime) -> datetime:
    """`now` 以前（含）最近一次的排程時間（UTC）。"""
    if spec.every is not None:
        step = int(spec.every.total_seconds())
        epoch = int(now.timestamp())
        return datetime.fromtimestamp(epoch - epoch % step, tz=UTC)
    assert spec.daily_at is not None
    local = now.astimezone(TAIPEI)
    at = datetime.combine(local.date(), spec.daily_at, tzinfo=TAIPEI)
    if at > local:
        at -= timedelta(days=1)
    return at.astimezone(UTC)


def run_scheduler_tick(engine: Engine, now: datetime, *, simulation: bool = False) -> int:
    """排入到期的週期工作，回傳排入的筆數；advisory lock 被其他實例持有時回 0。

    `simulation=True`（模擬模式的工作程序）只排程 `simulation=True` 的種類。
    同時清除超過一天的已完成工作。"""
    with engine.connect() as conn:
        locked = conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": SCHEDULER_LOCK_ID})
        if not locked.scalar_one():
            conn.rollback()
            return 0
        conn.commit()
        try:
            count = 0
            with Session(bind=conn) as db:
                for spec in sorted(_SCHEDULES.values(), key=lambda s: s.kind):
                    kind = _KINDS.get(spec.kind)
                    if kind is None or (simulation and not kind.simulation):
                        continue
                    due = _due_at(spec, now)
                    inserted = insert_job(
                        db,
                        spec.kind,
                        {"scheduled_at": clock.iso(due)},
                        company_id=None,
                        run_after=due,
                        dedup_key=f"{spec.kind}:{clock.iso(due)}",
                        now=now,
                    )
                    count += inserted is not None
                db.execute(
                    text("DELETE FROM bg_job WHERE status = 'done' AND finished_at < :cutoff"),
                    {"cutoff": now - DONE_RETENTION},
                )
                db.commit()
            return count
        finally:
            conn.rollback()
            conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": SCHEDULER_LOCK_ID})
            conn.commit()


# --- 心跳 ------------------------------------------------------------------------------


def heartbeat(engine: Engine, worker_id: str, now: datetime) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bg_worker_heartbeat (worker_id, beat_at) VALUES (:w, :now) "
                "ON CONFLICT (worker_id) DO UPDATE SET beat_at = EXCLUDED.beat_at"
            ),
            {"w": worker_id, "now": now},
        )


def worker_ok(db: Session, now: datetime) -> bool:
    """最新的心跳在 5 分鐘內。"""
    latest = db.execute(text("SELECT max(beat_at) FROM bg_worker_heartbeat")).scalar()
    return latest is not None and latest >= now - WORKER_STALE
