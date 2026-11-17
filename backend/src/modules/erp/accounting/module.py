"""會計模組匯入時的登記。

- 建立公司的掛鉤 `"erp.accounting"`：公司啟用 `accounting` 時，在建立公司的同一個交易寫入
  會計設定，接著依設定的 `coa_template` 建立範本科目與系統角色（`coa.bootstrap`）。
  公司模組不 import 會計，由這裡登記。
- 單據日期檢查 `gl_locked`（`date_guard.GL_LOCKED`）：總帳期間已鎖定時 409 `period_locked`，
  訊息是 `api.locked_message`（子專案 2 的單據與會計自己的單據共用）；公司沒有啟用 accounting
  時不檢查。
- 已過帳傳票鎖住開帳日：`docs.register_posted_check(settings.has_posted_vouchers)`。
- 庫存期初開帳單的檢查（`inventory.opening.register_value_guard`，登記
  `opening.service.guard_inventory_opening`）：開帳傳票已過帳或已選「沒有期初餘額」時，期初開帳單不能過帳或作廢。
- 成本結算的掛鉤 `costing.hooks.set_period_locked(api.period_locked_for_command)`：鎖定的月份不能
  重新開啟成本（共享鎖，與月結互斥）；`set_locked_contact(api.reopen_contact)`：訊息說要找誰重開；
  `costing.hooks.set_conversion_costs(api.conversion_costs)`：結算第 2 步「輸入工費」的預設值是
  總帳記錄的本月直接人工與製造費用（不含月底成本傳票）。
- 傳票核心匯入時登記科目表的掛鉤（`voucher.balance` → `coa.service.register_ledger`）；這裡確認
  已登記，否則拒絕啟動（沒有登記時「已有傳票不能分細項、有餘額不能封存」會一律放行）。
- 自動入帳的事件讀取方 `accounting.posting`（`posting.consumer.handle`，`with_settings=True`）：
  子專案 2 的業務事件 → 自動傳票（週期工作 `events.consume:accounting.posting`）。
- 模組 `accounting` 的 ModuleSpec 在 `erp.modules` 登錄（與其他正式版模組相同）。
"""

from datetime import date, datetime

from sqlmodel import Session

from src.core.problem import Problem
from src.modules.company import hooks
from src.modules.erp import date_guard
from src.modules.erp.accounting import api, settings
from src.modules.erp.accounting.coa import bootstrap
from src.modules.erp.accounting.coa import service as coa_service
from src.modules.erp.accounting.opening import service as opening_service
from src.modules.erp.accounting.posting import consumer as posting_consumer
from src.modules.erp.accounting.voucher import balance as _balance  # noqa: F401  (登記掛鉤)
from src.modules.erp.accounting.voucher import periods
from src.modules.erp.common import docs
from src.modules.erp.costing import hooks as costing_hooks
from src.modules.erp.inventory import opening as inventory_opening
from src.platform import events
from src.platform.context import CommandContext, WorkspaceRow

MODULE = "accounting"
HOOK_NAME = "erp.accounting"


def _on_company_created(db: Session, company: WorkspaceRow, now: datetime) -> None:
    if MODULE not in company.modules:
        return
    settings.create_for_company(db, company, now)
    db.flush()
    bootstrap.create_chart(db, company.id, settings.get(db, company.id).coa_template, now)


hooks.register(HOOK_NAME, _on_company_created)


def _gl_locked(ctx: CommandContext, doc_date: date, _doc_kind: str) -> Problem | None:
    company = ctx.require_workspace()
    if MODULE not in company.modules:
        return None
    period = periods.period_of(doc_date)
    if periods.locked_row(ctx.db, company.id, period) is None:
        return None
    return Problem(
        409,
        "period_locked",
        api.locked_message(ctx.db, company.id, period),
        detail={"period": period},
    )


date_guard.register(date_guard.GL_LOCKED, _gl_locked)
# 已有過帳傳票時開帳日不能再改（開帳日設定只看子專案 2 的單據表，會計以掛鉤加入）
docs.register_posted_check(settings.has_posted_vouchers)
# 成本重新開啟是寫入命令：以共享鎖讀期間列，與同時進行的月結（FOR UPDATE）互斥
costing_hooks.set_period_locked(api.period_locked_for_command)
costing_hooks.set_locked_contact(api.reopen_contact)
costing_hooks.set_conversion_costs(api.conversion_costs)
# 開帳傳票已過帳或選了「沒有期初餘額」時，庫存期初開帳單不能過帳或作廢（庫存不 import 會計）
inventory_opening.register_value_guard(opening_service.guard_inventory_opening)
events.register_consumer(posting_consumer.NAME, posting_consumer.handle, with_settings=True)

if not coa_service.ledger_registered():
    raise RuntimeError("傳票核心沒有登記科目表的掛鉤（coa.service.register_ledger）")
