"""停用期滿的整家公司刪除：平台工作 `billing.purge`（細部設計 §5.5.6，preflight R-21、R-25）。

這是正式模式**唯一**刪除業務資料的路徑：只由每日排程 `billing.tick` 在 `purge_after` 之後排入，
沒有任何路由或命令會呼叫（測試以 import 圖與 `inspect` 檢查）。

`purge_company(engine, company_id, now, *, storage_dir=None) -> dict[表名, 筆數]`：

1. 前置條件：`purge_after` 的台北日期已到（與排程排入的判斷相同），而且狀態是停用
   （`cancelled`）、試用到期唯讀（`read_only`／`trial_expired`），或統一編號已釋出的暫停
   （`suspended`／`tax_id_released`，計畫裁定 17b）；否則拋 RuntimeError。
2. 先在獨立的交易寫平台稽核 `purge.started`。
3. 單一交易：`SET LOCAL erpcrm.purge_company = '<id>'`（只放行這家公司的列，migration 507 的
   `erpcrm_purge_allowed`），鎖住公司列並在鎖內重新檢查前置條件，依外鍵拓撲順序刪除每一張有
   公司欄位的表與掛在它們下面的明細表中這家公司的列（`platform.company_data`，由資料庫結構
   推得）。保留：`workspace` 列本身（名稱與統一編號）、訂閱、帳單、`billing_company_record` 與
   平台稽核（我們自己的帳務與稽核紀錄，依商業會計法保存）。公司列清掉啟用的模組、設
   `archived_at` 與 `tax_id_released_at`（統一編號釋出，可以再建立公司），訂閱轉 `closed`，
   寫 `billing_company_record`（名稱、統一編號、各表筆數）。登入中指向這家公司的工作階段改為
   沒有目前公司。
4. 提交後刪除上傳檔與匯出檔（`{storage_dir}/*/{company_id}` 底下的資料夾），寫平台稽核
   `purge.finished`（各表筆數）。刪不掉的檔案讓工作失敗（重試，最後 `dead`），不當作已刪除。

可以接續（修正回合 1 I-1）：資料庫已提交、檔案還沒刪完（工作程序當掉、刪檔失敗）時，公司已是
`closed`，重跑的工作（`handle`）看到已刪除的公司就只重新刪檔（`finish_files`，可重複執行），
還沒有 `purge.finished` 時補寫（筆數取自 `billing_company_record`）。每日排程對停在 `dead` 的
刪除工作以新的去重鍵重新排入（`tick`，平台稽核 `purge.requeued`）。

日誌與平台稽核只記公司 id、表名與筆數，不記任何資料內容。
"""

import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.modules.billing import subscription
from src.modules.billing.entity import (
    CANCELLED,
    CLOSED,
    READ_ONLY,
    SUSPENDED,
    TAX_ID_RELEASED,
    SubscriptionRow,
)
from src.platform import company_data, jobs, platform_audit
from src.platform.company_data import quote
from src.platform.context import WorkspaceRow

KIND = "billing.purge"
STARTED = "purge.started"
FINISHED = "purge.finished"
SKIPPED = "purge.skipped"
# 刪除後保留的表：訂閱、帳單、刪除紀錄與平台稽核（我們自己的帳務與稽核紀錄）
# 條款的同意紀錄（契約證據）與個資事故的受影響公司（事故紀錄）也是我們自己的紀錄（Task 21）
KEEP = frozenset(
    {
        "billing_subscription",
        "billing_bill",
        "billing_company_record",
        "platform_audit_log",
        "legal_acceptance",
        "incident_company",
    }
)


def eligible(row: SubscriptionRow | None, now: datetime) -> bool:
    """可以刪除：`purge_after` 的台北日期已到，而且是停用、試用到期唯讀或統一編號已釋出的暫停。"""
    if row is None or not subscription.reached(row.purge_after, now):
        return False
    if row.status == CANCELLED:
        return True
    if row.status == READ_ONLY:
        return row.read_only_reason == "trial_expired"
    if row.status == SUSPENDED:
        return row.suspended_reason == TAX_ID_RELEASED
    return False


def _require(row: SubscriptionRow | None, company_id: uuid.UUID, now: datetime) -> None:
    if not eligible(row, now):
        raise RuntimeError(f"公司 {company_id} 還不能刪除（狀態或刪除日期不符）")


_SESSIONS = text("UPDATE auth_session SET active_company_id = NULL WHERE active_company_id = :c")
_RECORD = text(
    "INSERT INTO billing_company_record (company_id, company_name, tax_id, closed_at, "
    "purged_counts) VALUES (:c, :name, :tax_id, :at, CAST(:counts AS jsonb)) "
    "ON CONFLICT (company_id) DO UPDATE SET closed_at = EXCLUDED.closed_at, "
    "purged_counts = EXCLUDED.purged_counts"
)


def _delete_rows(db: Session, company_id: uuid.UUID) -> dict[str, int]:
    schema = company_data.discover(db)
    counts: dict[str, int] = {}
    for table in schema.delete_order(exclude=KEEP):
        result = db.execute(
            text(f"DELETE FROM {quote(table)} WHERE {schema.condition(table)}"),
            {"company": company_id},
        )
        if result.rowcount:
            counts[table] = int(result.rowcount)
    return counts


def remove_files(storage_dir: str | None, company_id: uuid.UUID) -> int:
    """刪除 `{storage_dir}/*/{company_id}` 底下的資料夾（附件、封存包、匯出檔），回傳資料夾數。
    可以重複執行（已刪的不存在）；刪不掉時拋出 OSError（不忽略，工作重試）。"""
    if not storage_dir:
        return 0
    root = Path(storage_dir)
    removed = 0
    for path in sorted(root.glob(f"*/{company_id}")):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
            removed += 1
    return removed


def purge_company(
    engine: Engine, company_id: uuid.UUID, now: datetime, *, storage_dir: str | None = None
) -> dict[str, int]:
    """刪除這家公司的全部業務資料（見模組說明），回傳各表刪除的筆數。"""
    with Session(engine) as db:
        _require(db.get(SubscriptionRow, company_id), company_id, now)
        platform_audit.record(db, action=STARTED, company_id=company_id, detail={}, at=now)
        db.commit()
    with Session(engine) as db:
        try:
            db.execute(text(f"SET LOCAL erpcrm.purge_company = '{uuid.UUID(str(company_id))}'"))
            company = db.get(WorkspaceRow, company_id, with_for_update=True)
            if company is None:
                raise RuntimeError(f"公司 {company_id} 不存在")
            if company.tax_id is None:
                raise RuntimeError(f"公司 {company_id} 沒有統一編號（不是正式模式的公司）")
            row = subscription.lock(db, company_id)
            _require(row, company_id, now)
            assert row is not None
            counts = _delete_rows(db, company_id)
            db.execute(_SESSIONS, {"c": company_id})
            company.modules = []
            company.archived_at = company.archived_at or now
            company.tax_id_released_at = company.tax_id_released_at or now
            db.add(company)
            row.status = CLOSED
            row.row_version += 1
            row.updated_at = now
            db.add(row)
            db.flush()
            db.execute(
                _RECORD,
                {
                    "c": company_id,
                    "name": company.company_name,
                    "tax_id": company.tax_id,
                    "at": now,
                    "counts": _json(counts),
                },
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    finish_files(engine, company_id, storage_dir)
    logger.info("公司 {} 已刪除：{} 張表、{} 筆", company_id, len(counts), sum(counts.values()))
    return counts


_FINISHED = text("SELECT 1 FROM platform_audit_log WHERE action = :a AND company_id = :c LIMIT 1")
_RECORDED = text("SELECT purged_counts FROM billing_company_record WHERE company_id = :c")


def closed(db: Session, company_id: uuid.UUID) -> bool:
    """資料庫的刪除已提交：訂閱 `closed`、公司已封存而且統一編號已釋出。"""
    row = db.get(SubscriptionRow, company_id)
    company = db.get(WorkspaceRow, company_id)
    return (
        row is not None
        and row.status == CLOSED
        and company is not None
        and company.archived_at is not None
        and company.tax_id_released_at is not None
    )


def finish_files(engine: Engine, company_id: uuid.UUID, storage_dir: str | None) -> bool:
    """資料庫刪除提交之後：刪上傳檔與匯出檔（可重複執行，刪不掉時拋出），還沒有 `purge.finished`
    時寫入（筆數取自 `billing_company_record`）。回傳這次是否寫了 `purge.finished`。"""
    folders = remove_files(storage_dir, company_id)
    with Session(engine) as db:
        if db.execute(_FINISHED, {"a": FINISHED, "c": company_id}).first() is not None:
            if folders:
                logger.info("公司 {} 補刪了 {} 個資料夾", company_id, folders)
            return False
        counts = dict(db.execute(_RECORDED, {"c": company_id}).scalar() or {})
        platform_audit.record(
            db,
            action=FINISHED,
            company_id=company_id,
            detail={"counts": counts, "rows": sum(counts.values()), "folders": folders},
            at=clock.utcnow(),
        )
        db.commit()
    return True


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def handle(job: jobs.JobContext) -> None:
    """平台工作 `billing.purge`（`company_id` 為空，R-21）。資料庫已刪除的公司只接續刪檔與補寫
    `purge.finished`（I-1）；恢復訂閱或日期改了的公司不刪，只記平台稽核 `purge.skipped`
    （工作結束為完成，不重試）。"""
    company_id = uuid.UUID(str(job.job.payload["company_id"]))
    storage_dir = job.settings.app.storage_dir
    with Session(job.engine) as db:
        already = closed(db, company_id)
        row = db.get(SubscriptionRow, company_id)
        if not already and not eligible(row, job.now):
            platform_audit.record(
                db,
                action=SKIPPED,
                company_id=company_id,
                detail={"status": row.status if row is not None else None},
                at=job.now,
            )
            db.commit()
            return
    if already:
        finish_files(job.engine, company_id, storage_dir)
        return
    purge_company(job.engine, company_id, job.now, storage_dir=storage_dir)


jobs.register_kind(KIND, handle)
