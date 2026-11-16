"""正式版的排程工作（子專案 2 §5.18 第 2 項），每日 Asia/Taipei：

- `erp.consistency_check`（03:00）：庫存餘額與異動的一致性檢查（`inventory.consistency.check`）；
  有不一致時拋錯，工作標為失敗，在 `bg_job.last_error` 看得到筆數與第一筆的鍵（只有 id，不含金額）。
  只讀不寫，不需要系統身分。
- `imports.purge`（03:30）：清除過期的匯入批次（`fileimport.service.purge_expired`）。匯入批次是
  平台的暫存資料（不是業務資料、不經過命令），與排程器清除已完成的工作相同，直接在工作的交易內刪除。
  同一個每日清理也刪除超過 24 小時的「匯出全部年度封存包」檔案與封存包的暫存檔
  （`accounting.archive.package.purge_exports`，只動檔案儲存區；先讀出已年結年度的 manifest 雜湊，
  雜湊相符的封存包暫存檔是提交後沒改名成功的封存包，不刪）。

會計（子專案 3 Task 21）：
- `accounting.consistency_check`（03:15）：會計不變式（`accounting.consistency.check`：傳票借貸
  平衡、餘額表等於明細、未沖項目與沖帳配對、試算平衡、資產＝負債＋權益、開帳統制科目）；有不一致時
  拋錯，`last_error` 只有筆數（明細含金額，不寫進工作紀錄）。只讀不寫。
- `accounting.recurring`（06:00）：到期的定期傳票產生草稿（`accounting.closing.recurring.run_job`，
  每張以系統命令 `recurring.generate` 寫入）。
"""

from datetime import time

from sqlmodel import Session

from src.modules.erp.accounting import consistency as accounting_consistency
from src.modules.erp.accounting.archive import package as archive_package
from src.modules.erp.accounting.closing import recurring
from src.modules.erp.inventory import consistency
from src.platform import jobs
from src.platform.fileimport import service as fileimport_service

CONSISTENCY_KIND = "erp.consistency_check"
PURGE_KIND = "imports.purge"
ACCOUNTING_CONSISTENCY_KIND = "accounting.consistency_check"
RECURRING_KIND = recurring.JOB_KIND


def run_consistency_check(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        problems = consistency.check(db)
    if problems:
        first = problems[0]
        raise RuntimeError(
            f"庫存餘額與異動不一致：{len(problems)} 筆；第一筆 公司 {first['company_id']} "
            f"商品 {first['item_id']} 倉庫 {first['warehouse_id']} 批號 {first['lot_key'] or '-'}"
        )


def run_accounting_consistency_check(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        problems = accounting_consistency.check(db)
    if problems:
        raise RuntimeError(f"會計帳不一致：{len(problems)} 筆，請以 consistency.check 查看明細")


def run_purge(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        fileimport_service.purge_expired(db, ctx.now)
        db.commit()
        keep = archive_package.closed_manifest_hashes(db)
    archive_package.purge_exports(ctx.settings.app.storage_dir, ctx.now, keep)


jobs.register_kind(CONSISTENCY_KIND, run_consistency_check)
jobs.schedule(CONSISTENCY_KIND, daily_at=time(3, 0))
jobs.register_kind(PURGE_KIND, run_purge)
jobs.schedule(PURGE_KIND, daily_at=time(3, 30))
jobs.register_kind(ACCOUNTING_CONSISTENCY_KIND, run_accounting_consistency_check)
jobs.schedule(ACCOUNTING_CONSISTENCY_KIND, daily_at=time(3, 15))
jobs.register_kind(RECURRING_KIND, recurring.run_job)
jobs.schedule(RECURRING_KIND, daily_at=time(6, 0))
