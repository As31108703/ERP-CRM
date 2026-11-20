"""通路資料的保存期限（細部設計 §5.17，子專案 5 Task 17）。全部是平台層的排程工作（台北時間）：

- `channels.purge_pii`（每日 03:30）：`status` 是 `completed`、`cancelled`、`delivered`，
  `updated_at` 早於 180 天、還沒遮蔽（`pii_masked_at` 為空）的平台訂單，依 `(updated_at, id)`
  由舊到新、從上一次停下的位置繼續（keyset，`channel_pii_cursor`；不分公司，遮蔽失敗的訂單不會
  一直佔住前段名額），一張一個系統命令 `channel_order.mask_pii`（稽核記
  「訂單內容已變更」與遮蔽時間）。這是保存期限的義務，公司關閉通路模組或已封存時也照樣遮蔽
  （`module_exempt`：略過模組閘、可以在已封存的公司執行，公司列鎖、history 與稽核照舊）：
  把 `unified` 與它所有修訂的買方、收件人改成 `privacy.mask_person`（姓名留第一個字加
  「○○」、電話只留末三碼、Email 與地址清空、超商門市保留），買家備註與發票載具號碼清空，
  寫 `pii_masked_at`。從未結案的訂單（例如一直停在待付款）在訂單日期 365 天後也照樣遮蔽
  （子專案 6 Task 20，preflight R-47）。訂單日期是 `ordered_at`：下單時間 `unified.placed_at`
  與建立時間較早的那個（匯入舊報表的訂單照下單時間算；資料庫端是同一條規則
  `erpcrm_channel_ordered_at`）。結案的候選掃完後，同一次排程剩下的名額依 `(訂單日期, id)`
  掃訂單日期超過 365 天、還沒遮蔽的訂單（不論狀態；`channel_order_pii_open_idx`），也從上一次
  停下的位置（`channel_pii_open_cursor`）之後繼續、到尾端再從頭，遮蔽失敗的訂單不會每天佔住名額。
  不能還原；只動平台訂單自己的內容，銷售訂單、出貨單、發票與傳票
  （帳務與法定紀錄）一律不動。`raw_digest` 不變：平台之後再送同樣的內容只是 `unchanged`，
  不會把個資寫回來；內容真的改變而重新採用時，`ingest` 會清除 `pii_masked_at`，等結案
  180 天後再遮蔽一次。
- `channels.purge_blobs`（每日 03:40，裁定 R-5）：原始上傳檔由檔案匯入框架在確認時清除（批次的
  `file_sha256` 保留，「同一份檔案」的提示照常）；這裡只刪除確認匯入的暫存 `channel_import_order`
  （含收件人個資的作業紀錄，不是正式資料）：所屬批次已寫完（`channel_import_progress.status =
  'done'`）而且完成超過 7 天。
- `channels.import_sweep`（每 10 分鐘，T7 M-3）：確認匯入的背景工作因為租期逾時且次數用完而變成
  `dead` 時，進度會停在 `running`。進度還沒完成、而這個批次已經沒有任何還會執行的工作
  （`queued`／`running`／`failed`）的，把剩下的訂單記成失敗（`import_aborted`），進度改成 `done`
  （有失敗的完成）。只動作業紀錄；已經寫入的訂單不受影響。

這些作業紀錄由工作直接以短交易寫入（計畫裁定 7）；平台訂單的遮蔽一律經命令管線。
"""

import uuid
from datetime import datetime, time, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import func, text, tuple_
from sqlmodel import Session, select

from src.core import clock
from src.core.problem import Problem
from src.modules.channels.entity import ChannelOrderRevisionRow, ChannelOrderRow
from src.modules.channels.imports import commit_job
from src.modules.channels.ingest import AUDIT_TARGET, MODULE, PERSONAL, WRITE, load_order
from src.modules.channels.privacy import mask_person, masked_for_storage
from src.platform import audit, commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.purge import delete_in_batches
from src.platform.records import parse_loose_instant

PII_KIND = "channels.purge_pii"
BLOBS_KIND = "channels.purge_blobs"
SWEEP_KIND = "channels.import_sweep"
MASK = "channel_order.mask_pii"
PII_AFTER = timedelta(days=180)
# 從未結案的訂單：建立這麼久之後照樣遮蔽（preflight R-47）
OPEN_PII_AFTER = timedelta(days=365)
CLOSED = ("completed", "cancelled", "delivered")
# 一次排程最多遮蔽幾張（其餘下一天繼續）
PII_MAX = 5000
STAGING_AFTER = timedelta(days=7)
SWEEP_EVERY = timedelta(minutes=10)
# 進度最後更新後至少過了這麼久才清理（與工作的租期相同，避免與剛排入的工作競爭）
SWEEP_AFTER = jobs.LEASE
ABORTED = "import_aborted: 背景寫入中斷，這張訂單沒有寫入，請重新上傳這份報表"

commands.register_production(
    MODULE,
    Command(
        MASK,
        WRITE,
        "system",
        allow_system=True,
        allowed_when_read_only=True,
        module_exempt=True,
        label="遮蔽平台訂單個資",
    ),
)

__all__ = ["mask_person", "masked_for_storage", "purge_blobs", "purge_pii", "sweep_imports"]


# --- 個資遮蔽 -------------------------------------------------------------------------------


def ordered_at(unified: dict[str, Any] | None, created_at: datetime) -> datetime:
    """訂單日期：下單時間（`unified.placed_at`）與建立時間較早的那個；下單時間解析不了時是建立
    時間。與資料庫的 `erpcrm_channel_ordered_at` 相同。"""
    placed = parse_loose_instant((unified or {}).get("placed_at"))
    return created_at if placed is None else min(created_at, placed)


def _expired(row: ChannelOrderRow, cutoff: datetime, open_cutoff: datetime) -> bool:
    if row.pii_masked_at is not None:
        return False
    if row.status in CLOSED and row.updated_at < cutoff:
        return True
    return ordered_at(row.unified, row.created_at) < open_cutoff


def mask_handler(channel_order_id: uuid.UUID, cutoff: datetime) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        row = load_order(ctx, channel_order_id, lock=True)
        if not _expired(row, cutoff, ctx.now - OPEN_PII_AFTER):
            # 排程讀到之後狀態又改變（例如退貨）或已經遮蔽過：不動
            return str(row.id)
        row.unified = masked_for_storage(row.unified)
        row.pii_masked_at = ctx.now
        # 內容變了：畫面上開著的舊版本不能再拿來操作；updated_at 不動（結案時間的依據）
        row.row_version += 1
        ctx.db.add(row)
        revisions = ctx.db.exec(
            select(ChannelOrderRevisionRow).where(
                ChannelOrderRevisionRow.workspace_id == row.workspace_id,
                ChannelOrderRevisionRow.channel_order_id == row.id,
            )
        ).all()
        for revision in revisions:
            masked = masked_for_storage(revision.unified)
            if masked != revision.unified:
                revision.unified = masked
                ctx.db.add(revision)
        ctx.db.flush()
        # 訂單內容是個資欄位：只記「已變更」，不留前後的值
        changes = {
            **{name: {"changed": True} for name in PERSONAL},
            "pii_masked_at": {"from": None, "to": clock.iso(ctx.now)},
        }
        audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(row.id), changes=changes)
        return str(row.id)

    return handler


# 兩段各自停下的位置：結案 180 天的候選 `(updated_at, id)`、訂單日期 365 天的候選 `(訂單日期, id)`
_CLOSED_CURSOR = ("channel_pii_cursor", "after_updated_at")
_OPEN_CURSOR = ("channel_pii_open_cursor", "after_at")
# 一次讀幾張候選（keyset 分頁）
PII_PAGE = 500

Position = tuple[datetime, uuid.UUID]


def _load_cursor(job: jobs.JobContext, cursor: tuple[str, str] = _CLOSED_CURSOR) -> Position | None:
    table, column = cursor
    with Session(job.engine) as db:
        row = db.execute(text(f"SELECT {column} AS at, after_id FROM {table}")).first()
        db.rollback()
    return None if row is None else (row.at, row.after_id)


def _save_cursor(
    job: jobs.JobContext, position: Position | None, cursor: tuple[str, str] = _CLOSED_CURSOR
) -> None:
    """記下停下的位置（短交易；不在任何命令的交易裡）。None 表示下一次從頭開始。"""
    table, column = cursor
    with Session(job.engine) as db:
        if position is None:
            db.execute(text(f"DELETE FROM {table}"))
        else:
            db.execute(
                text(
                    f"INSERT INTO {table} (singleton, {column}, after_id) VALUES (TRUE, :at, :id) "
                    f"ON CONFLICT (singleton) DO UPDATE SET {column} = EXCLUDED.{column}, "
                    "after_id = EXCLUDED.after_id"
                ),
                {"at": position[0], "id": position[1]},
            )
        db.commit()


def _candidates(
    job: jobs.JobContext,
    cutoff: datetime,
    *,
    after: Position | None,
    until: Position | None,
    limit: int,
) -> list[Any]:
    """依 `(updated_at, id)` 由舊到新、在 `after` 之後（不含）到 `until`（含）之間的候選。
    不分公司，也包含已封存的公司（保存期限的義務，裁定 I-2）。"""
    key = tuple_(ChannelOrderRow.updated_at, ChannelOrderRow.id)
    stmt = select(
        ChannelOrderRow.workspace_id, ChannelOrderRow.id, ChannelOrderRow.updated_at
    ).where(
        ChannelOrderRow.pii_masked_at.is_(None),  # type: ignore[union-attr]
        ChannelOrderRow.status.in_(CLOSED),  # type: ignore[attr-defined]
        ChannelOrderRow.updated_at < cutoff,  # type: ignore[operator]
    )
    if after is not None:
        stmt = stmt.where(key > tuple_(*after))
    if until is not None:
        stmt = stmt.where(key <= tuple_(*until))
    stmt = stmt.order_by(ChannelOrderRow.updated_at, ChannelOrderRow.id).limit(limit)  # type: ignore[arg-type]
    with Session(job.engine) as db:
        rows = list(db.execute(stmt).all())
        db.rollback()
    return rows


def purge_pii(job: jobs.JobContext) -> int:
    """遮蔽結案超過 180 天、或訂單日期超過 365 天的平台訂單，回傳遮蔽的張數。

    兩段候選各自以 keyset 分頁，從上一次停下的位置之後繼續，到尾端再從頭補到起點為止；兩段合計
    每次最多試 `PII_MAX` 張（結案的先）。遮蔽失敗的訂單（任何例外）只記公司 id 與錯誤種類，下一輪
    再試，不會一直佔住前段的名額，讓其他公司排不到。"""
    now = clock.utcnow()
    cutoff = now - PII_AFTER
    open_cutoff = now - OPEN_PII_AFTER

    def closed(after: Position | None, until: Position | None, limit: int) -> list[Any]:
        return _candidates(job, cutoff, after=after, until=until, limit=limit)

    def still_open(after: Position | None, until: Position | None, limit: int) -> list[Any]:
        return _open_candidates(job, open_cutoff, after=after, until=until, limit=limit)

    done, attempted = _sweep(job, _CLOSED_CURSOR, closed, cutoff, PII_MAX)
    more, _ = _sweep(job, _OPEN_CURSOR, still_open, cutoff, PII_MAX - attempted)
    return done + more


def _sweep(
    job: jobs.JobContext,
    cursor: tuple[str, str],
    fetch: Any,
    cutoff: datetime,
    budget: int,
) -> tuple[int, int]:
    """從 `cursor` 記下的位置之後掃到尾端，再從頭掃到起點（含）；沒有起點時只掃一遍。
    回傳（遮蔽的張數, 試過的張數）。"""
    start = _load_cursor(job, cursor)
    position = start
    until: Position | None = None
    wrapped = start is None
    done = attempted = 0
    if budget <= 0:
        return 0, 0
    while attempted < budget and not job.lease_lost:
        page = fetch(position, until, min(PII_PAGE, budget - attempted))
        if not page:
            if wrapped:
                position = None
                break
            wrapped, position, until = True, None, start
            continue
        for company_id, order_id, at in page:
            if job.lease_lost:
                break
            attempted += 1
            position = (at, order_id)
            if _mask_one(job, company_id, order_id, cutoff):
                done += 1
                if done % 100 == 0:
                    job.extend_lease()
        _save_cursor(job, position, cursor)
    _save_cursor(job, position, cursor)
    return done, attempted


def _mask_one(
    job: jobs.JobContext, company_id: uuid.UUID, order_id: uuid.UUID, cutoff: datetime
) -> bool:
    try:
        job.run_system(
            company_id=company_id,
            action=MASK,
            handler=mask_handler(order_id, cutoff),
            payload={"channel_order_id": str(order_id)},
            key=f"mask_pii:{order_id}",
        )
    except Problem as exc:
        # 只記公司 id 與錯誤碼；這一張下一輪再試，不影響其他訂單
        logger.info("channels purge_pii: company {} skipped ({})", company_id, exc.code)
        return False
    except Exception as exc:
        # 資料庫拒絕（例如修訂紀錄的遮蔽檢查）或程式錯誤：只記公司 id 與例外種類，
        # 不記訊息（可能帶著訂單內容）；不讓一張壞資料擋住所有公司的遮蔽
        logger.warning("channels purge_pii: company {} failed ({})", company_id, type(exc).__name__)
        return False
    return True


def _open_candidates(
    job: jobs.JobContext,
    open_cutoff: datetime,
    *,
    after: Position | None,
    until: Position | None,
    limit: int,
) -> list[Any]:
    """訂單日期超過 365 天、還沒遮蔽的訂單（不論狀態），依 `(訂單日期, id)` 由舊到新、在 `after`
    之後（不含）到 `until`（含）之間。運算式與 `channel_order_pii_open_idx` 相同。"""
    at = func.erpcrm_channel_ordered_at(ChannelOrderRow.unified, ChannelOrderRow.created_at)
    key = tuple_(at, ChannelOrderRow.id)
    stmt = select(ChannelOrderRow.workspace_id, ChannelOrderRow.id, at).where(
        ChannelOrderRow.pii_masked_at.is_(None),  # type: ignore[union-attr]
        at < open_cutoff,
    )
    if after is not None:
        stmt = stmt.where(key > tuple_(*after))
    if until is not None:
        stmt = stmt.where(key <= tuple_(*until))
    stmt = stmt.order_by(at, ChannelOrderRow.id).limit(limit)  # type: ignore[arg-type]
    with Session(job.engine) as db:
        rows = list(db.execute(stmt).all())
        db.rollback()
    return rows


# --- 確認匯入的暫存 ---------------------------------------------------------------------------

_STAGING_DONE = (
    "batch_id IN (SELECT batch_id FROM channel_import_progress "
    "WHERE status = 'done' AND finished_at < :cutoff)"
)


def purge_blobs(job: jobs.JobContext) -> int:
    """刪除寫完超過 7 天的確認匯入暫存列（分批提交），回傳刪除的列數。"""
    with Session(job.engine) as db:
        return delete_in_batches(
            db,
            "channel_import_order",
            _STAGING_DONE,
            {"cutoff": clock.utcnow() - STAGING_AFTER},
        )


# --- 確認匯入的進度清理 -------------------------------------------------------------------------

_LIVE_JOB = (
    "EXISTS (SELECT 1 FROM bg_job j WHERE j.kind = :kind "
    "AND j.payload ->> 'batch_id' = p.batch_id::text "
    "AND j.status IN ('queued', 'running', 'failed'))"
)
_STALLED = text(
    "SELECT p.batch_id FROM channel_import_progress p "
    f"WHERE p.status <> 'done' AND p.updated_at < :before AND NOT {_LIVE_JOB} "
    "ORDER BY p.updated_at LIMIT 100"
)
_LOCK_STALLED = text(
    "SELECT p.batch_id FROM channel_import_progress p "
    f"WHERE p.batch_id = :batch AND p.status <> 'done' AND NOT {_LIVE_JOB} FOR UPDATE"
)
_FAIL_PENDING = text(
    "UPDATE channel_import_order SET status = 'failed', error = :error, updated_at = :now "
    "WHERE batch_id = :batch AND status = 'pending'"
)
_FINISH = text(
    "UPDATE channel_import_progress SET failed = failed + :n, status = 'done', "
    "updated_at = :now, finished_at = :now WHERE batch_id = :batch"
)


def sweep_imports(job: jobs.JobContext) -> int:
    """把已經沒有工作在跑的確認匯入進度結束掉，回傳處理的批次數。"""
    now = clock.utcnow()
    params = {"kind": commit_job.JOB_KIND}
    with Session(job.engine) as db:
        batches = list(db.execute(_STALLED, {**params, "before": now - SWEEP_AFTER}).scalars())
    swept = 0
    for batch_id in batches:
        with Session(job.engine) as db:
            # 鎖住進度後再確認一次：沒有工作會再動這個批次
            if db.execute(_LOCK_STALLED, {**params, "batch": batch_id}).first() is None:
                db.rollback()
                continue
            failed = db.execute(
                _FAIL_PENDING, {"batch": batch_id, "error": ABORTED, "now": now}
            ).rowcount
            db.execute(_FINISH, {"batch": batch_id, "n": failed, "now": now})
            db.commit()
        # 只記批次 id 與筆數
        logger.warning("channels import {} stalled; {} orders marked failed", batch_id, failed)
        swept += 1
    return swept


def _run_pii(job: jobs.JobContext) -> None:
    purge_pii(job)


def _run_blobs(job: jobs.JobContext) -> None:
    purge_blobs(job)


def _run_sweep(job: jobs.JobContext) -> None:
    sweep_imports(job)


jobs.register_kind(PII_KIND, _run_pii, max_attempts=3)
jobs.schedule(PII_KIND, daily_at=time(3, 30))
jobs.register_kind(BLOBS_KIND, _run_blobs, max_attempts=3)
jobs.schedule(BLOBS_KIND, daily_at=time(3, 40))
jobs.register_kind(SWEEP_KIND, _run_sweep, max_attempts=3)
jobs.schedule(SWEEP_KIND, every=SWEEP_EVERY)
