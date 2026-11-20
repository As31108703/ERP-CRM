"""背景工作（子專案 2 §5.18 第 2 項，藍圖 #2）。

- 種類以 `register_kind(kind, handler, max_attempts=8, simulation=False)` 在模組匯入時登記；
  所有入口都經由 `src.bootstrap.load()` 匯入模組，工作程序因此認得全部種類。
- `enqueue(ctx, kind, payload, run_after=None, dedup_key=None)` 與業務資料同一個交易寫入
  `bg_job`；`dedup_key` 非空時在同一家公司內唯一（平台層工作之間也唯一），重複時回 None；
  不同公司的同一個 `dedup_key` 互不影響。
- 工作程序（`python -m src.worker`）與命令列（`python -m src.cli jobs run-once`）呼叫
  `run_once`：以 `SELECT … FOR UPDATE SKIP LOCKED` 取一筆可執行的工作、標成 `running` 並
  提交之後才執行，可以同時開多個工作程序，同一筆工作只會被一個執行。
- 租期（`LEASE`）：handler 執行期間，`run_once` 的續約執行緒每 `min(LEASE / 3, TICK_MAX)` 把
  `locked_until` 往後延，handler 結束就停止；handler 也可以自己呼叫 `JobContext.extend_lease`。
  續約時發現工作已被別人取走（更新 0 列）時，`JobContext.lease_lost` 變成 True，handler 應盡快
  結束。續約執行緒每一輪也呼叫 `run_once(on_tick=...)`，工作程序以它在長工作期間持續寫心跳。租期過了
  仍是 `running` 的工作視為工作程序已中止：次數還沒用完的可以再被取走，用完的標為 `dead`
  （`last_error = "租期逾時"`），讓當掉工作程序的工作不會無限重試。
- `JobContext.run_system` 遇到公司唯讀（403 read_only）或降級後方案不含命令的模組
  （403 plan_module）時拋 `Deferred`：工作改回 `queued`、1 小時後再試（停用或停權的公司
  6 小時），不計執行次數（子專案 6，計畫裁定 9、Task 10），並記下 `deferred_at`；公司恢復可寫時
  `release_deferred` 把這些工作提前到現在。404 company_missing 而且公司真的不存在或已封存
  （停用期滿刪除）時拋 `Stopped`：工作標為完成，不再重試；代為執行的帳號已不是成員的 404 照一般
  失敗處理。
- 失敗依 `backoff` 重試（1、2、4…分鐘，上限 30 分鐘），第 `max_attempts` 次失敗標為 `dead`；
  `last_error` 先遮蔽密鑰再截斷到 512 字。
- 模擬模式只執行宣告 `simulation=True` 的種類，也只排程這些種類。
- 週期工作以 `schedule(kind, every=… | daily_at=…)` 宣告（`daily_at` 以 Asia/Taipei 解讀）；
  `run_scheduler_tick` 以 advisory lock 保證同一時間只有一個實例排程，並以
  `dedup_key = f"{kind}:{排程時間}"` 讓同一個排程時間只排入一次。
- 工作程序每 30 秒寫心跳；`worker_ok` 看最新的心跳是否在 5 分鐘內。
- 工作要寫入業務資料時，**一律**以 `JobContext.run_system(...)` 進入命令管線（子專案 3 到 6
  也一樣），不要直接呼叫 `pipeline.run_system`：工作屬於某家公司（`job.company_id`）時，
  只能寫入那家公司，寫到別家公司拋 RuntimeError。
"""

import json
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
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
# 執行中的工作超過這段時間沒有續約，視為工作程序已中止（執行期間每 LEASE / 3 續約一次）
LEASE = timedelta(minutes=15)
LEASE_EXPIRED = "租期逾時"
# 續約執行緒的間隔上限：心跳也靠它在長工作期間寫入，要比心跳間隔（30 秒）短
TICK_MAX = timedelta(seconds=30)
# handler 結束後等續約執行緒停止的上限（秒）
KEEPER_JOIN_TIMEOUT = 5.0


# 公司唯讀（`limits`，403 read_only）時延後再試的間隔（計畫裁定 9）
READ_ONLY_DEFER = timedelta(hours=1)
# 停用（`cancelled`）或停權（`suspended`）的公司：不會很快恢復，背景工作與事件讀取方改為每
# 6 小時才再試一次（Task 1 轉交 Task 10：不要無限期地每小時、每 5 秒重試）；期滿刪除時這家公司的
# 工作與游標一併刪除
STOPPED_DEFER = timedelta(hours=6)
STOPPED_REASONS = frozenset({"cancelled", "suspended"})


class Deferred(BaseException):  # noqa: N818  （不是錯誤：工作稍後再試）
    """工作暫時不能執行（例如公司唯讀）：`run_once` 把工作改回 `queued`、`run_after` 延後
    `delay`，不計執行次數、不寫 `last_error`。

    繼承 `BaseException`（preflight R-4）：handler 裡 `except Exception` 的重試或記錄失敗的
    程式不會把它吞掉。"""

    def __init__(self, delay: timedelta) -> None:
        super().__init__(delay)
        self.delay = delay


def is_read_only(exc: BaseException) -> bool:
    """命令因公司唯讀被擋（403 read_only）。"""
    from src.core.problem import Problem

    return isinstance(exc, Problem) and exc.status == 403 and exc.code == "read_only"


def is_plan_blocked(exc: BaseException) -> bool:
    """命令因公司的方案狀態暫時不能執行：唯讀（403 read_only），或降級後方案不含命令的模組
    （403 plan_module）。兩者都在公司付費或升級後恢復，背景工作與事件讀取方因此暫停而不是失敗
    （子專案 6 Task 8：降級後寫入已移除模組的背景工作不能變成 dead，事件也不能被跳過）。"""
    from src.core.problem import Problem

    return (
        isinstance(exc, Problem) and exc.status == 403 and exc.code in ("read_only", "plan_module")
    )


def pause_delay(exc: BaseException) -> timedelta | None:
    """方案狀態暫停（`is_plan_blocked`）時多久再試：停用或停權的公司 6 小時，其他（試用到期、
    欠費、降級）1 小時；不是方案狀態的錯誤時 None。"""
    if not is_plan_blocked(exc):
        return None
    detail = getattr(exc, "detail", None) or {}
    reason = detail.get("reason") if isinstance(detail, dict) else None
    return STOPPED_DEFER if reason in STOPPED_REASONS else READ_ONLY_DEFER


def is_company_missing(exc: BaseException) -> bool:
    """公司不存在或已封存（停用期滿刪除後，404 company_missing）。"""
    from src.core.problem import Problem

    return isinstance(exc, Problem) and exc.status == 404 and exc.code == "company_missing"


class Stopped(BaseException):  # noqa: N818  （不是錯誤：工作不再執行）
    """工作所屬的公司已經不存在或已刪除（停用期滿）：`run_once` 把工作標為完成、不再重試
    （否則會重試到 dead）。只用於公司的工作；平台層工作逐公司處理，照樣拋出原本的 404。"""


class LeaseState:
    """續約執行緒與 `JobContext` 共用：租期是否已被別人取走。"""

    def __init__(self) -> None:
        self.lost = False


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
    lease: LeaseState = field(default_factory=LeaseState)

    @property
    def lease_lost(self) -> bool:
        """續約時發現這筆工作已被別的工作程序取走（租期曾經過期）。"""
        return self.lease.lost

    def extend_lease(self, duration: timedelta | None = None) -> None:
        """把這筆工作的租期延到現在起 `duration`（預設 `LEASE`）之後。"""
        if not _renew(self.engine, self.job, duration or LEASE):
            self.lease.lost = True

    def run_system(
        self,
        *,
        company_id: uuid.UUID,
        action: str,
        handler: Callable[..., str | None],
        payload: dict[str, Any],
        key: str,
        on_behalf_of_account_id: uuid.UUID | None = None,
    ) -> Any:
        """以系統身分執行命令（`pipeline.run_system`），限定在這筆工作所屬的公司：
        `job.company_id` 有值而 `company_id` 不同時拋 RuntimeError。平台層工作
        （`company_id` 為空，例如排程）可以指定任何公司。

        公司唯讀而命令沒有宣告 `allowed_when_read_only`（403 read_only），或方案不含命令的模組
        （403 plan_module）時：公司的工作拋 `Deferred`（改回 `queued`、1 小時後再試，不計執行
        次數）；平台層工作照樣拋出 403，由工作自己的逐公司錯誤處理略過那家公司。"""
        if self.job.company_id is not None and company_id != self.job.company_id:
            raise RuntimeError("背景工作只能寫入它所屬的公司")
        from src.platform import pipeline

        try:
            return pipeline.run_system(
                self.engine,
                self.settings,
                company_id=company_id,
                action=action,
                handler=handler,
                payload=payload,
                key=key,
                on_behalf_of_account_id=on_behalf_of_account_id,
            )
        except Exception as exc:
            # 公司唯讀或降級後方案不含命令的模組：公司的工作延後 1 小時再試，不計失敗次數
            # （計畫裁定 9；降級的工作不會用完次數變成 dead，升級後接續）。平台層工作
            # （`company_id` 為空，例如每日定期傳票、通路輪詢）逐公司處理，照樣拋出原本的 403，
            # 讓它們的逐公司錯誤處理略過這家公司、繼續處理其他公司（延後整個工作會擋住後面的
            # 公司，每個排程時間也會再堆一筆延後的工作）
            if self.job.company_id is not None:
                delay = pause_delay(exc)
                if delay is not None:
                    raise Deferred(delay) from None
                # 公司已刪除（停用期滿）：不會再存在，工作直接結束。同一個 404 也用在代為執行的
                # 帳號已不是成員（`permissions.effective_roles`），那種照一般失敗重試到 dead（m-5）
                if is_company_missing(exc) and _company_gone(self.engine, company_id):
                    raise Stopped() from None
            raise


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
    "ON CONFLICT (company_id, dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING RETURNING id"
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
    """與業務資料同一個交易排入工作，記下目前的公司（模擬模式是工作區）；
    `dedup_key` 在同一家公司內重複時回 None。"""
    company_id = ctx.workspace.id if ctx.workspace is not None else None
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
    "  status IN ('queued', 'failed')"
    "  OR (status = 'running' AND locked_until < :now AND attempts < max_attempts)"
    ") ORDER BY run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED"
)
# 租期過了、次數也用完的工作（執行中工作程序當掉）：標為 dead，不再重試
_EXPIRE_EXHAUSTED = text(
    "UPDATE bg_job SET status = 'dead', last_error = :error, locked_by = NULL, "
    "locked_until = NULL, finished_at = :now "
    "WHERE id IN (SELECT id FROM bg_job WHERE kind = ANY(:kinds) AND status = 'running' "
    "  AND locked_until < :now AND attempts >= max_attempts FOR UPDATE SKIP LOCKED)"
)
_RENEW = text(
    "UPDATE bg_job SET locked_until = :until "
    "WHERE id = :id AND status = 'running' AND locked_by = :worker AND attempts = :attempts"
)


def _runnable(settings: Settings, kind: str | None) -> list[str]:
    simulation = settings.app.mode != "production"
    kinds = [k.kind for k in _KINDS.values() if k.simulation or not simulation]
    if kind is not None:
        kinds = [k for k in kinds if k == kind]
    return kinds


def _claim(engine: Engine, kinds: list[str], worker_id: str, now: datetime) -> JobRow | None:
    with Session(engine, expire_on_commit=False) as db:
        expired = db.execute(
            _EXPIRE_EXHAUSTED, {"kinds": kinds, "now": now, "error": LEASE_EXPIRED}
        )
        if expired.rowcount:
            logger.warning("{} 筆背景工作租期逾時且次數用完，標為 dead", expired.rowcount)
        db.commit()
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


def _renew(engine: Engine, job: JobRow, duration: timedelta) -> bool:
    """續約自己取走的那一次；被別人取走或已結束時不改，回 False。"""
    with engine.begin() as conn:
        result = conn.execute(
            _RENEW,
            {
                "until": clock.utcnow() + duration,
                "id": job.id,
                "worker": job.locked_by,
                "attempts": job.attempts,
            },
        )
    return result.rowcount > 0


class _LeaseKeeper:
    """handler 執行期間每 `min(LEASE / 3, TICK_MAX)` 續約一次並呼叫 `on_tick`；結束時停止。"""

    def __init__(
        self,
        engine: Engine,
        job: JobRow,
        state: LeaseState,
        on_tick: Callable[[datetime], None] | None,
    ) -> None:
        self._engine = engine
        self._job = job
        self._state = state
        self._on_tick = on_tick
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"lease-{job.id}", daemon=True)

    def _run(self) -> None:
        lease = LEASE
        interval = min(lease / 3, TICK_MAX).total_seconds()
        while not self._stop.wait(interval):
            if not self._state.lost:
                try:
                    if not _renew(self._engine, self._job, lease):
                        self._state.lost = True
                        # 不記任何資料內容，只記工作 id
                        logger.warning("背景工作 {} 已被其他工作程序取走，停止續約", self._job.id)
                except Exception as exc:
                    # 續約失敗不影響 handler；下一次再試
                    logger.warning("背景工作 {} 續約失敗：{}", self._job.id, type(exc).__name__)
            if self._on_tick is not None:
                try:
                    self._on_tick(clock.utcnow())
                except Exception as exc:
                    logger.warning("背景工作程序心跳失敗：{}", type(exc).__name__)

    def __enter__(self) -> "_LeaseKeeper":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        # 續約或心跳卡在資料庫時不無限等待（執行緒是 daemon，不會擋住行程結束）
        self._thread.join(timeout=KEEPER_JOIN_TIMEOUT)


def _defer(engine: Engine, job: JobRow, delay: timedelta, now: datetime) -> None:
    """改回 `queued`、`run_after = now + delay`，退回這次取走時加的執行次數（preflight R-4）。"""
    with Session(engine) as db:
        db.execute(
            text(
                "UPDATE bg_job SET status = 'queued', run_after = :run_after, deferred_at = :now, "
                "attempts = attempts - 1, locked_by = NULL, locked_until = NULL "
                "WHERE id = :id AND locked_by = :worker AND attempts = :attempts"
            ),
            {
                "run_after": now + delay,
                "now": now,
                "id": job.id,
                "worker": job.locked_by,
                "attempts": job.attempts,
            },
        )
        db.commit()


_RELEASE_DEFERRED = text(
    "UPDATE bg_job SET run_after = :now, deferred_at = NULL "
    "WHERE company_id = :c AND status = 'queued' AND deferred_at IS NOT NULL AND run_after > :now"
)


def release_deferred(db: Session, company_id: uuid.UUID, now: datetime) -> int:
    """公司恢復可寫（付款恢復訂閱、解除停權）：因方案狀態延後（`Deferred`）的工作改為現在就能
    執行（修正回合 1 m-6）；本來就排在以後的工作不動。與 `db` 目前的交易一起提交。"""
    return int(db.execute(_RELEASE_DEFERRED, {"c": company_id, "now": now}).rowcount or 0)


def _company_gone(engine: Engine, company_id: uuid.UUID) -> bool:
    """公司真的不存在或已封存（停用期滿刪除）；成員被移除等其他 404 不算（m-5）。"""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT archived_at FROM workspace WHERE id = :c"), {"c": company_id}
        ).first()
    return row is None or row.archived_at is not None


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
    engine: Engine,
    settings: Settings,
    *,
    kind: str | None = None,
    worker_id: str = "cli",
    on_tick: Callable[[datetime], None] | None = None,
) -> int:
    """取一筆可執行的工作並執行，回傳執行數（0 或 1）。模擬模式只取 `simulation=True` 的種類。
    `on_tick(now)` 在 handler 執行期間由續約執行緒定期呼叫（工作程序用來寫心跳）。"""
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
        state = LeaseState()
        with _LeaseKeeper(engine, job, state, on_tick):
            spec.handler(
                JobContext(
                    engine=engine, settings=settings, job=job, now=clock.utcnow(), lease=state
                )
            )
    except Deferred as deferred:
        logger.info("背景工作 {}（{}）延後執行", job.id, job.kind)
        _defer(engine, job, deferred.delay, clock.utcnow())
        return 1
    except Stopped:
        logger.info("背景工作 {}（{}）的公司已不存在，不再執行", job.id, job.kind)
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
