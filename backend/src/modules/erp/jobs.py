"""正式版的排程工作（子專案 2 §5.18 第 2 項），每日 Asia/Taipei：

- `erp.consistency_check`（03:00）：庫存餘額與異動的一致性檢查（`inventory.consistency.check`）；
  有不一致時拋錯，工作標為失敗，在 `bg_job.last_error` 看得到筆數與第一筆的鍵（只有 id，不含金額）。
  只讀不寫，不需要系統身分。
- `imports.purge`（03:30）：清除過期的匯入批次（`fileimport.service.purge_expired`）。匯入批次是
  平台的暫存資料（不是業務資料、不經過命令），與排程器清除已完成的工作相同，直接在工作的交易內刪除。
"""

from datetime import time

from sqlmodel import Session

from src.modules.erp.inventory import consistency
from src.platform import jobs
from src.platform.fileimport import service as fileimport_service

CONSISTENCY_KIND = "erp.consistency_check"
PURGE_KIND = "imports.purge"


def run_consistency_check(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        problems = consistency.check(db)
    if problems:
        first = problems[0]
        raise RuntimeError(
            f"庫存餘額與異動不一致：{len(problems)} 筆；第一筆 公司 {first['company_id']} "
            f"商品 {first['item_id']} 倉庫 {first['warehouse_id']} 批號 {first['lot_key'] or '-'}"
        )


def run_purge(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        fileimport_service.purge_expired(db, ctx.now)
        db.commit()


jobs.register_kind(CONSISTENCY_KIND, run_consistency_check)
jobs.schedule(CONSISTENCY_KIND, daily_at=time(3, 0))
jobs.register_kind(PURGE_KIND, run_purge)
jobs.schedule(PURGE_KIND, daily_at=time(3, 30))
