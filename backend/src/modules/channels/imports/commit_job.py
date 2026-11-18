"""確認匯入後的背景寫入（細部設計 §5.6 第 2 步、計畫裁定 5、7）：工作種類 `channels.import_commit`。

`payload = {batch_id}`；工作屬於上傳的公司（`bg_job.company_id`）。

1. `channel_import_progress.status` 改成 `running`；
2. 依 `seq` 取 `BATCH_SIZE`（50）張 `pending` 的訂單，每張以 `JobContext.run_system` 執行
   `channels.ingest_order`（冪等鍵 `import:{batch_id}:{row_no}`，`on_behalf_of_account_id` 是上傳的
   人；`payload` 是 `api.ingest_payload(order, "import", batch_id=…, seq=…)`，只有識別用的鍵）：
   - 成功 → `status='done'`、`outcome`（`created`／`updated`／`unchanged`／`older_skipped`；
     收據重送時是 `replayed`），`done + 1`；
   - 代表者（上傳的人）已不在公司（403 `permission_denied`）→ 同一把 key、同一份 payload、
     `on_behalf_of_account_id=None` 以純系統身分重試一次（與 `accounting.posting.consumer` 相同）；
   - 4xx 的 `Problem` → `status='failed'`、`error`（錯誤碼與遮蔽後的訊息），`failed + 1`，
     繼續下一張；
   - 429（死結）、5xx 與其他例外 → 照常拋出，工作失敗、依退避重試。重跑時已寫入的訂單以同一把
     冪等鍵回放收據，不會重複寫入（命令與作業紀錄分在兩個交易，命令提交後、標記前當掉也一樣，
     outcome 是 `replayed`）。工作的最後一次嘗試（`attempts == max_attempts`）不再往外拋：記成
     這張訂單的 `failed` 並繼續，進度一定會走到 `done`；
   每張之後 `extend_lease`；租期被別人取走時立刻結束。
3. 還有 `pending` → 排入下一批（`dedup_key=f"import_commit:{batch_id}:{done+failed}"`）；
   否則 `status='done'`，並把 `channel_connection.last_import_at` 設為現在（沒有附表時以預設值
   建立，不加 `row_version`：連線設定沒有改變）。

作業紀錄（`channel_import_progress`、`channel_import_order`）由工作直接寫入（計畫裁定 7）；
訂單本身一律經命令管線。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, col, select

from src.core.problem import Problem
from src.modules.channels import api as channels_api
from src.modules.channels import ingest as ingest_module
from src.modules.channels.unified import RowError, parse_order
from src.platform import jobs, redact
from src.platform.context import CommandContext

JOB_KIND = "channels.import_commit"
BATCH_SIZE = 50
ERROR_MAX = 300


def _tz(nullable: bool = False) -> Any:
    return Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=nullable))


class ChannelImportProgressRow(SQLModel, table=True):
    __tablename__ = "channel_import_progress"

    batch_id: uuid.UUID = Field(primary_key=True)
    workspace_id: uuid.UUID
    channel_account_id: uuid.UUID
    total: int
    done: int = 0
    failed: int = 0
    # queued → running → done
    status: str = "queued"
    uploaded_by: uuid.UUID | None = None
    created_at: datetime = _tz()
    updated_at: datetime = _tz()
    finished_at: datetime | None = _tz(nullable=True)


class ChannelImportOrderRow(SQLModel, table=True):
    __tablename__ = "channel_import_order"

    batch_id: uuid.UUID = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    row_no: int
    external_order_id: str
    unified: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    # pending → done | failed
    status: str = "pending"
    outcome: str | None = None
    error: str | None = None
    updated_at: datetime = _tz()


def dedup_key(batch_id: uuid.UUID | str, processed: int | None = None) -> str:
    return (
        f"import_commit:{batch_id}"
        if processed is None
        else f"import_commit:{batch_id}:{processed}"
    )


def idempotency_key(batch_id: uuid.UUID | str, row_no: int) -> str:
    return f"import:{batch_id}:{row_no}"


def _progress(db: Session, batch_id: uuid.UUID, *, lock: bool = False) -> ChannelImportProgressRow:
    row = db.get(
        ChannelImportProgressRow, batch_id, with_for_update=lock or None, populate_existing=True
    )
    if row is None:
        raise RuntimeError("找不到匯入進度")
    return row


def _set_status(engine: Any, batch_id: uuid.UUID, status: str, now: datetime) -> None:
    with Session(engine) as db:
        progress = _progress(db, batch_id, lock=True)
        progress.status = status
        progress.updated_at = now
        if status == "done":
            progress.finished_at = now
        db.add(progress)
        db.commit()


def _record(
    engine: Any,
    batch_id: uuid.UUID,
    seq: int,
    *,
    ok: bool,
    outcome: str | None,
    error: str | None,
    now: datetime,
) -> None:
    """一張訂單的結果與進度計數（同一個交易；已經不是 pending 的不重複計數）。"""
    with Session(engine) as db:
        progress = _progress(db, batch_id, lock=True)
        item = db.get(ChannelImportOrderRow, (batch_id, seq), populate_existing=True)
        if item is None or item.status != "pending":
            db.rollback()
            return
        item.status = "done" if ok else "failed"
        item.outcome = outcome
        item.error = error
        item.updated_at = now
        if ok:
            progress.done += 1
        else:
            progress.failed += 1
        progress.updated_at = now
        db.add(item)
        db.add(progress)
        db.commit()


def _transient(exc: Problem) -> bool:
    """死結或鎖逾時（429 `rate_limit`）與伺服器錯誤：讓工作依退避重試，不記成永久失敗。"""
    return exc.status == 429 or exc.status >= 500


def _error_text(exc: Problem, settings: Any) -> str:
    """錯誤碼加遮蔽後的訊息（不帶 detail，detail 可能有輸入值）。"""
    message = redact.redact(exc.message, redact.settings_secrets(settings))
    return f"{exc.code}: {message}"[:ERROR_MAX]


def _ingest_one(ctx: jobs.JobContext, progress: ChannelImportProgressRow, item: Any) -> None:
    batch_id = progress.batch_id
    now = ctx.now
    try:
        order = parse_order(item.unified, row_no=item.row_no)
    except RowError as exc:
        _record(ctx.engine, batch_id, item.seq, ok=False, outcome=None, error=exc.code, now=now)
        return
    outcomes: list[str] = []

    def handler(cctx: CommandContext, _payload: dict[str, Any]) -> str:
        result = ingest_module.ingest(cctx, order)
        outcomes.append(result.result)
        return str(result.channel_order_id)

    payload = channels_api.ingest_payload(order, "import", batch_id=str(batch_id), seq=item.seq)
    key = idempotency_key(batch_id, item.row_no)

    def run(on_behalf: uuid.UUID | None) -> None:
        ctx.run_system(
            company_id=progress.workspace_id,
            action=ingest_module.INGEST,
            handler=handler,
            payload=payload,
            key=key,
            on_behalf_of_account_id=on_behalf,
        )

    # 最後一次嘗試：任何失敗都記在這張訂單上並繼續，不讓工作變成 dead 而進度停在 running
    last_attempt = ctx.job.attempts >= ctx.job.max_attempts
    try:
        try:
            run(progress.uploaded_by)
        except Problem as exc:
            if progress.uploaded_by is None or exc.status != 403 or exc.code != "permission_denied":
                raise
            # 上傳的人已不在公司：同一把 key、同一份 payload，以純系統身分重試一次
            # （代表者只用於稽核顯示，不是能不能寫入的條件；收據還沒寫，冪等照樣成立）
            run(None)
    except Problem as exc:
        if _transient(exc) and not last_attempt:
            raise
        _record(
            ctx.engine,
            batch_id,
            item.seq,
            ok=False,
            outcome=None,
            error=_error_text(exc, ctx.settings),
            now=now,
        )
        return
    except Exception as exc:
        if not last_attempt:
            raise
        error = f"{type(exc).__name__}: 背景寫入多次失敗"
        _record(ctx.engine, batch_id, item.seq, ok=False, outcome=None, error=error, now=now)
        return
    outcome = outcomes[-1] if outcomes else "replayed"
    _record(ctx.engine, batch_id, item.seq, ok=True, outcome=outcome, error=None, now=now)


def _touch_connection(engine: Any, progress: ChannelImportProgressRow, now: datetime) -> None:
    with Session(engine) as db:
        db.execute(
            text(
                "INSERT INTO channel_connection (workspace_id, channel_account_id, updated_at, "
                "last_import_at) VALUES (:w, :a, :now, :now) "
                "ON CONFLICT (workspace_id, channel_account_id) "
                "DO UPDATE SET last_import_at = EXCLUDED.last_import_at"
            ),
            {"w": progress.workspace_id, "a": progress.channel_account_id, "now": now},
        )
        db.commit()


def run(ctx: jobs.JobContext) -> None:
    batch_id = uuid.UUID(str(ctx.job.payload["batch_id"]))
    with Session(ctx.engine, expire_on_commit=False) as db:
        progress = _progress(db, batch_id)
        if ctx.job.company_id is not None and progress.workspace_id != ctx.job.company_id:
            raise RuntimeError("匯入批次不屬於這筆工作的公司")
        if progress.status == "done":
            return
        pending = list(
            db.exec(
                select(ChannelImportOrderRow)
                .where(
                    ChannelImportOrderRow.batch_id == batch_id,
                    ChannelImportOrderRow.status == "pending",
                )
                .order_by(col(ChannelImportOrderRow.seq))
                .limit(BATCH_SIZE)
            ).all()
        )
    if progress.status == "queued":
        _set_status(ctx.engine, batch_id, "running", ctx.now)
    for item in pending:
        if ctx.lease_lost:
            return
        _ingest_one(ctx, progress, item)
        ctx.extend_lease()
    with Session(ctx.engine) as db:
        progress = _progress(db, batch_id)
        remaining = db.exec(
            select(ChannelImportOrderRow.seq)
            .where(
                ChannelImportOrderRow.batch_id == batch_id,
                ChannelImportOrderRow.status == "pending",
            )
            .limit(1)
        ).first()
        if remaining is not None:
            jobs.insert_job(
                db,
                JOB_KIND,
                {"batch_id": str(batch_id)},
                company_id=progress.workspace_id,
                dedup_key=dedup_key(batch_id, progress.done + progress.failed),
                now=ctx.now,
            )
            db.commit()
            return
    _set_status(ctx.engine, batch_id, "done", ctx.now)
    _touch_connection(ctx.engine, progress, ctx.now)


jobs.register_kind(JOB_KIND, run)
