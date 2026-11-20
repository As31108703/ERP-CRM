"""事件紀錄與讀取游標（子專案 2 §5.11、§5.18 第 1 項，藍圖 #1、#20）。

`evt_business_event` 是全系統唯一的事件紀錄，只能新增（trigger 拒絕 UPDATE、DELETE 與
TRUNCATE）。寫入只有一個入口 `emit`，必須在正式模式的命令交易內呼叫：

- 在公司列鎖內以 `evt_company_seq` 取下一個 `seq`：同一家公司沒有空號，且依提交順序遞增，
  讀取方以 `(company_id, seq)` 為游標不會因為並行交易而漏讀；
- `payload` 沒有 `schema` 時補 `1`；
- `actor_kind` 取 `ctx.actor_kind`；`actor_account_id` 在帳號身分是操作的帳號，系統身分是
  代表的帳號（`ctx.on_behalf_of_account_id`，排程觸發時為空），給「系統（代表 王小明）」顯示；
- 同一個交易執行 `pg_notify('evt_new', company_id)`，提交時才送出，交易回滾就不會通知。

慣例：作廢寫一筆**同型別**、金額取負、`payload.reversal = true`、`reverses_event_id` 指回原事件的
事件，不修改原事件。

讀取方要寫入業務資料時一律用 `events.run_system`（公司固定是事件所屬的公司）。

讀取方（consumer）以 `register_consumer(name, handler, ...)` 登記，同時宣告每 5 秒的週期工作
`events.consume:{name}`。`consume` 逐公司、逐事件在自己的交易內呼叫 handler 並推進游標
`evt_consumer_cursor`（公司之間輪流，每輪每家一個事件，額度 `batch` 由所有公司共用）；
handler 失敗時只回滾該事件的變更，寫一筆 `evt_consumer_failure`
（錯誤先遮蔽密鑰再截斷到 512 字）並照樣推進游標，不卡住後面的事件。handler 拋 `Paused`
（`events.run_system` 遇到公司唯讀或方案不含命令的模組）時該公司停在這個事件、不推進游標、
不記失敗；停用或停權的公司另暫停 6 小時（游標的 `paused_until`）。已封存（停用期滿刪除）的
公司不處理。游標列以
`FOR UPDATE SKIP LOCKED` 鎖住，多個工作程序同時處理同一個讀取方也不會重複處理。
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, Column, Date, DateTime, Engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, select

from src.config.settings import Settings
from src.platform import jobs, redact
from src.platform.context import CommandContext

TAIPEI = ZoneInfo("Asia/Taipei")
NOTIFY_CHANNEL = "evt_new"
CONSUME_PREFIX = "events.consume:"
CONSUME_EVERY = timedelta(seconds=5)


@dataclass(frozen=True)
class DocRef:
    kind: str
    id: uuid.UUID
    doc_no: str | None


class BusinessEventRow(SQLModel, table=True):
    __tablename__ = "evt_business_event"

    id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    seq: int = Field(sa_column=Column(BigInteger, nullable=False))
    event_type: str
    occurred_on: date = Field(sa_column=Column(Date, nullable=False))
    doc_kind: str | None = None
    doc_id: uuid.UUID | None = None
    doc_no: str | None = None
    reverses_event_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    actor_kind: str
    actor_account_id: uuid.UUID | None = None
    payload: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


# --- 寫入 ------------------------------------------------------------------------------

_NEXT_SEQ = text(
    "INSERT INTO evt_company_seq (company_id, last_seq) VALUES (:c, 1) "
    "ON CONFLICT (company_id) DO UPDATE SET last_seq = evt_company_seq.last_seq + 1 "
    "RETURNING last_seq"
)
_INSERT = text(
    "INSERT INTO evt_business_event (company_id, seq, event_type, occurred_on, doc_kind, doc_id, "
    "doc_no, reverses_event_id, actor_kind, actor_account_id, payload, created_at) "
    "VALUES (:company_id, :seq, :event_type, :occurred_on, :doc_kind, :doc_id, :doc_no, "
    ":reverses_event_id, :actor_kind, :actor_account_id, CAST(:payload AS jsonb), :created_at) "
    "RETURNING id"
)


def _actor_account(ctx: CommandContext) -> uuid.UUID | None:
    if ctx.actor_kind == "account":
        return ctx.account.id if ctx.account is not None else None
    return ctx.on_behalf_of_account_id


def emit(
    ctx: CommandContext,
    event_type: str,
    doc: DocRef | None,
    payload: dict[str, Any],
    *,
    reverses_event_id: int | None = None,
    occurred_on: date | None = None,
) -> int:
    """寫入一筆事件，回傳事件 id。

    `occurred_on` 是單據日期；沒有給時取命令時間的台北日期。單據的事件請傳單據的 `doc_date`。"""
    workspace = ctx.workspace
    if ctx.mode != "production" or workspace is None or workspace.tax_id is None:
        raise RuntimeError("事件只能在正式模式的命令交易內寫入")
    db = ctx.db
    # 公司列鎖：命令管線已經持有，這裡再鎖一次（同一個交易內不會等待），直接呼叫元件時也成立
    db.execute(text("SELECT 1 FROM workspace WHERE id = :c FOR UPDATE"), {"c": workspace.id})
    seq = db.execute(_NEXT_SEQ, {"c": workspace.id}).scalar_one()
    body = dict(payload)
    body.setdefault("schema", 1)
    event_id = db.execute(
        _INSERT,
        {
            "company_id": workspace.id,
            "seq": seq,
            "event_type": event_type,
            "occurred_on": occurred_on or ctx.now.astimezone(TAIPEI).date(),
            "doc_kind": doc.kind if doc else None,
            "doc_id": doc.id if doc else None,
            "doc_no": doc.doc_no if doc else None,
            "reverses_event_id": reverses_event_id,
            "actor_kind": ctx.actor_kind,
            "actor_account_id": _actor_account(ctx),
            "payload": json.dumps(body, ensure_ascii=False, default=str),
            "created_at": ctx.now,
        },
    ).scalar_one()
    db.execute(text("SELECT pg_notify(:ch, :c)"), {"ch": NOTIFY_CHANNEL, "c": str(workspace.id)})
    return event_id


# --- 讀取 ------------------------------------------------------------------------------


def read_after(
    db: Session,
    company_id: uuid.UUID,
    after_seq: int,
    limit: int = 100,
    event_types: frozenset[str] | None = None,
) -> list[BusinessEventRow]:
    """公司內 `seq > after_seq` 的事件，依 seq 由小到大。"""
    stmt = select(BusinessEventRow).where(
        BusinessEventRow.company_id == company_id,
        BusinessEventRow.seq > after_seq,  # type: ignore[operator]
    )
    if event_types is not None:
        stmt = stmt.where(BusinessEventRow.event_type.in_(sorted(event_types)))  # type: ignore[attr-defined]
    stmt = stmt.order_by(BusinessEventRow.seq).limit(limit)  # type: ignore[arg-type]
    return list(db.exec(stmt).all())


def last_seq(db: Session, company_id: uuid.UUID) -> int:
    """公司目前最後一個事件的 `seq`（還沒有事件時 0）。"""
    value = db.execute(
        text("SELECT last_seq FROM evt_company_seq WHERE company_id = :c"), {"c": company_id}
    ).scalar()
    return int(value or 0)


# --- 讀取方 ----------------------------------------------------------------------------


class Paused(BaseException):  # noqa: N818  （不是錯誤：讀取方暫停）
    """讀取方對這家公司暫停（例如公司唯讀）：`consume` 回滾這個事件的變更、不推進游標、不寫
    `evt_consumer_failure`，換下一家公司；恢復之後從同一個事件接續。

    `delay` 有值時（停用或停權的公司，不會很快恢復）這個讀取方對這家公司暫停到 `now + delay`
    （游標的 `paused_until`），不每 5 秒重試；沒有值時下一輪就再試（例如試用到期付款後立即恢復）。

    繼承 `BaseException`（preflight R-4）：handler 裡 `except Exception` 記錄失敗的程式（例如
    入帳的 `record_failure`）不會把它吞掉。"""

    def __init__(self, delay: timedelta | None = None) -> None:
        super().__init__(delay)
        self.delay = delay


@dataclass(frozen=True)
class Consumer:
    name: str
    handler: Callable[..., None]
    event_types: frozenset[str] | None
    with_settings: bool


_CONSUMERS: dict[str, Consumer] = {}


def register_consumer(
    name: str,
    handler: Callable[..., None],
    *,
    event_types: frozenset[str] | None = None,
    with_settings: bool = False,
) -> None:
    """登記讀取方，並宣告每 5 秒的週期工作 `events.consume:{name}`。

    handler 簽章：`(db, event)`；`with_settings=True` 時為 `(db, event, settings)`。
    `event_types` 給定時只處理這些型別，其他事件略過（游標照樣往前）。同名重複登記時取代。

    冪等規則：同一個事件可能被處理不只一次（例如 handler 已經以系統身分提交，`consume` 的交易
    卻在推進游標前失敗）。handler 寫入的冪等鍵一律由 `event.id` 推得，例如系統身分的收據 key
    `f"{讀取方}:{event.id}"`（系統身分的 key 允許 `.` 與 `:`）、已處理紀錄以 `event.id`
    唯一，重送時不會重複寫入。
    要寫入業務資料時用 `events.run_system(...)`（公司固定是事件所屬的公司）。"""
    _CONSUMERS[name] = Consumer(name, handler, event_types, with_settings)
    kind = f"{CONSUME_PREFIX}{name}"

    def job(ctx: jobs.JobContext) -> None:
        consume(ctx.engine, name, settings=ctx.settings)

    jobs.register_kind(kind, job)
    jobs.schedule(kind, every=CONSUME_EVERY)


def run_system(
    engine: Engine,
    settings: Settings | None,
    event: BusinessEventRow,
    *,
    action: str,
    handler: Callable[..., str | None],
    payload: dict[str, Any],
    key: str,
    on_behalf_of_account_id: uuid.UUID | None = None,
) -> Any:
    """讀取方以系統身分執行命令（`pipeline.run_system`），公司固定是 `event.company_id`。
    子專案 3 到 6 的讀取方一律用這個函式，不直接呼叫 `pipeline.run_system`。
    `settings` 用 handler 收到的設定（`register_consumer(..., with_settings=True)`）。
    公司唯讀而命令沒有宣告 `allowed_when_read_only`（403 read_only），或方案不含命令的模組
    （403 plan_module）時拋 `Paused`。"""
    if settings is None:
        raise RuntimeError("以系統身分寫入需要設定：請以 with_settings=True 登記讀取方")
    from src.platform import pipeline

    try:
        return pipeline.run_system(
            engine,
            settings,
            company_id=event.company_id,
            action=action,
            handler=handler,
            payload=payload,
            key=key,
            on_behalf_of_account_id=on_behalf_of_account_id,
        )
    except Exception as exc:
        # 公司唯讀，或降級後方案不含命令的模組（例如自動入帳 `posting.post_event`）：停在這個
        # 事件，恢復可寫或升級之後接續，不跳過事件（計畫裁定 9、子專案 6 Task 8）
        delay = jobs.pause_delay(exc)
        if delay is not None:
            # 停用或停權的公司：暫停較久（Task 10）；其他情況下一輪再試
            raise Paused(delay if delay == jobs.STOPPED_DEFER else None) from None
        raise


_RESUME = text(
    "UPDATE evt_consumer_cursor SET paused_until = NULL "
    "WHERE company_id = :c AND paused_until IS NOT NULL"
)


def resume_company(db: Session, company_id: uuid.UUID, now: datetime) -> None:
    """公司恢復可寫（付款恢復訂閱、解除停權）：清掉讀取方的暫停、延後的工作提前到現在
    （`jobs.release_deferred`），下一輪就接續處理。"""
    db.execute(_RESUME, {"c": company_id})
    jobs.release_deferred(db, company_id, now)


def unregister_consumer(name: str) -> None:
    _CONSUMERS.pop(name, None)
    jobs.unregister_kind(f"{CONSUME_PREFIX}{name}")


def consumers() -> list[str]:
    return sorted(_CONSUMERS)


# 已封存（停用期滿刪除）的公司與暫停中的游標不處理
_PENDING_COMPANIES = text(
    "SELECT s.company_id FROM evt_company_seq s "
    "JOIN workspace w ON w.id = s.company_id AND w.archived_at IS NULL "
    "LEFT JOIN evt_consumer_cursor c ON c.consumer = :n AND c.company_id = s.company_id "
    "WHERE s.last_seq > COALESCE(c.last_seq, 0) "
    "AND (c.paused_until IS NULL OR c.paused_until <= now()) "
    "ORDER BY c.updated_at NULLS FIRST, s.company_id"
)
_PAUSE = text(
    "UPDATE evt_consumer_cursor SET paused_until = now() + :delay "
    "WHERE consumer = :n AND company_id = :c"
)
_ENSURE_CURSOR = text(
    "INSERT INTO evt_consumer_cursor (consumer, company_id, last_seq) VALUES (:n, :c, 0) "
    "ON CONFLICT (consumer, company_id) DO NOTHING"
)
_LOCK_CURSOR = text(
    "SELECT last_seq FROM evt_consumer_cursor WHERE consumer = :n AND company_id = :c "
    "FOR UPDATE SKIP LOCKED"
)
_COMPANY_LAST = text("SELECT last_seq FROM evt_company_seq WHERE company_id = :c")
_ADVANCE = text(
    "UPDATE evt_consumer_cursor SET last_seq = :s, updated_at = now() "
    "WHERE consumer = :n AND company_id = :c"
)
_FAILURE = text(
    "INSERT INTO evt_consumer_failure (consumer, company_id, event_id, error, at) "
    "VALUES (:n, :c, :e, :error, now())"
)


def _step(
    engine: Engine, consumer: Consumer, company_id: uuid.UUID, settings: Settings | None
) -> bool:
    """處理這家公司游標之後的下一個事件（自己的交易）。回傳是否處理了一個事件；
    游標被其他工作程序鎖住或已經沒有事件時回 False。"""
    with Session(engine, expire_on_commit=False) as db:
        try:
            db.execute(_ENSURE_CURSOR, {"n": consumer.name, "c": company_id})
            db.commit()
            last = db.execute(_LOCK_CURSOR, {"n": consumer.name, "c": company_id}).scalar()
            if last is None:
                db.rollback()
                return False
            # 先讀公司的已提交序號：小於等於它的事件都已提交（取號的列鎖持有到提交）
            company_last = db.execute(_COMPANY_LAST, {"c": company_id}).scalar_one()
            found = read_after(db, company_id, last, 1, consumer.event_types)
            event = found[0] if found and found[0].seq <= company_last else None
            if event is None:
                # 中間只有不認得的型別：游標直接推到已提交的最後一筆，不會一直重讀
                if company_last > last:
                    db.execute(_ADVANCE, {"s": company_last, "n": consumer.name, "c": company_id})
                db.commit()
                return False
            savepoint = db.begin_nested()
            try:
                if consumer.with_settings:
                    consumer.handler(db, event, settings)
                else:
                    consumer.handler(db, event)
                db.flush()
                savepoint.commit()
            except Exception as exc:
                savepoint.rollback()
                db.execute(
                    _FAILURE,
                    {
                        "n": consumer.name,
                        "c": company_id,
                        "e": event.id,
                        "error": redact.error_text(exc, settings),
                    },
                )
            db.execute(_ADVANCE, {"s": event.seq, "n": consumer.name, "c": company_id})
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise


def consume(
    engine: Engine, name: str, *, batch: int = 100, settings: Settings | None = None
) -> int:
    """處理讀取方 `name` 尚未處理的事件（最多 `batch` 筆），回傳處理的筆數。"""
    consumer = _CONSUMERS.get(name)
    if consumer is None:
        raise KeyError(f"讀取方 {name} 尚未登記")
    with engine.connect() as conn:
        companies = list(conn.execute(_PENDING_COMPANIES, {"n": name}).scalars())
    done = 0
    # 公司之間輪流：每一輪每家公司處理一個事件，直到這次的額度用完或都沒有事件。一家公司積了
    # 很多事件（例如剛啟用會計、游標退回 0 補傳票）也不會用掉整個額度讓其他公司等（SP6 (c) I-2）；
    # 公司依游標最後推進的時間排序（最久沒處理的先），額度不夠所有公司時下一次輪到後面的公司
    active = companies
    while active and done < batch:
        still: list[uuid.UUID] = []
        for company_id in active:
            if done >= batch:
                break
            try:
                if _step(engine, consumer, company_id, settings):
                    done += 1
                    still.append(company_id)
            except Paused as paused:
                # 這家公司暫停（`_step` 已回滾、游標不動、不記失敗），這次不再處理它
                if paused.delay is not None:
                    with engine.begin() as conn:
                        conn.execute(_PAUSE, {"delay": paused.delay, "n": name, "c": company_id})
        active = still
    return done
