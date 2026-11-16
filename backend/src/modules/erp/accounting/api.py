"""會計給其他模組呼叫的介面（藍圖 #25、#68 等）。其他模組只 import 這個檔案，不碰會計的內部。

- `period_locked(db, company_id, yyyymm) -> bool`：總帳期間是否已鎖定（藍圖 #25）。
- `period_locked_for_command(db, company_id, yyyymm) -> bool`：命令內的檢查，期間列加共享鎖
  （`periods.locked_row`），與月結的 `FOR UPDATE` 互斥；成本結算重新開啟時用它（Task 13 I2）。
  沒有啟用會計的公司一律 False，不建立期間列。
- `reopen_contact(db, company_id, yyyymm) -> str | None`：誰能重新開啟這個已鎖定的月份
  （「記帳士」或「老闆」）；沒有鎖定時 None。
- `locked_message(db, company_id, yyyymm) -> str`：鎖定月份給子專案 2 單據的白話訊息（藍圖 #42），
  例如「11 月已經結帳（記帳士 王小明，12/05）。要補 11 月的單據，請聯絡記帳士重新開啟 11 月」。
- `chart(db, company_id) -> list[dict]`：科目表（含封存的科目），每列 `id, code, name,
  parent_id, level, category, category_label, normal_side, postable, system_roles,
  system_role（只有一個角色時為它，否則 None）, cost_class, requires_party, explanation,
  template_code, channel_account_id, archived, row_version`。
- `conversion_costs(db, company_id, yyyymm) -> {"labor_minor", "overhead_minor"} | None`（藍圖
  #27）：總帳記錄的本月直接人工與製造費用（分），不含月底成本傳票；兩者都是 0 時 None。成本
  結算第 2 步「輸入工費」的預設值（`module.py` 以 `costing.hooks.set_conversion_costs` 登記）。
- `unallocated_conversion(db, company_id, yyyymm) -> {"labor", "overhead"}`（元）：本月直接人工
  與製造費用發生額減月底成本傳票沖轉的金額，給月結第 7 步。
- `create_account(ctx, code, name, parent_code) -> uuid.UUID`：搬遷精靈用，只新增子科目，
  代碼由呼叫端給，公司內唯一否則 409 `code_taken`；母科目第一次有子科目時的規則與
  `account.create` 相同。
- `party_balance(db, company_id, party_kind, party_id) -> {receivable, payable, advance, prepaid,
  overdue}`（藍圖 #28，元）：`receivable` 是 `ar` 的未沖淨額，`overdue` 是其中已過到期日（今天，
  台北時間）的部分；`payable` 是 `ap` 與 `other_payable`；`advance` 是預收、`prepaid` 是預付。
- `pending_summary(db, company_id) -> PendingSummary`（藍圖 #15）：一家公司的會計待辦摘要
  （待確認傳票、詢問、入帳失敗、銀行未對、結帳進度、營業稅期、逾期未處理、`extra`），見
  `workspace.pending_summary`；`extra` 的計數以 `register_pending_extra(key, label, fn)` 登記。
"""

import uuid
from collections.abc import Callable
from typing import Any

from sqlmodel import Session

from src.core import clock
from src.modules.erp.accounting.arap import reports as _arap_reports
from src.modules.erp.accounting.coa import service as _coa
from src.modules.erp.accounting.posting import conversion as _conversion
from src.modules.erp.accounting.voucher import messages as _messages
from src.modules.erp.accounting.voucher import periods as _periods
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.accounting.workspace import pending_summary as _pending
from src.modules.erp.accounting.workspace.pending_summary import PendingSummary
from src.platform.context import CommandContext, WorkspaceRow

MODULE = "accounting"


def period_locked(db: Session, company_id: uuid.UUID, yyyymm: str) -> bool:
    """總帳期間是否已鎖定（`yyyymm`）。"""
    return _periods.is_locked(db, company_id, yyyymm)


def period_locked_for_command(db: Session, company_id: uuid.UUID, yyyymm: str) -> bool:
    """沒有啟用會計的公司直接 False，不建立期間列（T13 R1-m2）。"""
    cid = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    company = db.get(WorkspaceRow, cid)
    if company is None or MODULE not in company.modules:
        return False
    return _periods.locked_row(db, cid, yyyymm) is not None


def reopen_contact(db: Session, company_id: uuid.UUID, yyyymm: str) -> str | None:
    cid = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    row = db.get(AccPeriodRow, {"company_id": cid, "period": yyyymm})
    if row is None or row.status != _periods.LOCKED:
        return None
    return _messages.reopen_contact(row)


def locked_message(db: Session, company_id: uuid.UUID, yyyymm: str) -> str:
    """鎖定月份的白話訊息（給子專案 2 的單據）。期間未鎖定時是程式錯誤。"""
    cid = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    row = db.get(AccPeriodRow, {"company_id": cid, "period": yyyymm})
    if row is None or row.status != _periods.LOCKED:
        raise ValueError(f"期間 {yyyymm} 沒有鎖定")
    return _messages.doc_locked(row)


def chart(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    return _coa.chart(db, company_id)


def create_account(ctx: CommandContext, code: str, name: str, parent_code: str) -> uuid.UUID:
    return _coa.create_coded_child(ctx, code, name, parent_code)


def conversion_costs(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[str, int] | None:
    return _conversion.conversion_costs(db, company_id, yyyymm)


def unallocated_conversion(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[str, int]:
    return _conversion.unallocated(db, company_id, yyyymm)


def party_balance(
    db: Session, company_id: uuid.UUID, party_kind: str, party_id: uuid.UUID
) -> dict[str, int]:
    cid = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    pid = party_id if isinstance(party_id, uuid.UUID) else uuid.UUID(str(party_id))
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    return _arap_reports.party_balance(db, cid, party_kind, pid, today)


def pending_summary(db: Session, company_id: uuid.UUID) -> PendingSummary:
    return _pending.summary(db, company_id)


def register_pending_extra(key: str, label: str, fn: Callable[[Session, uuid.UUID], int]) -> None:
    """其他模組（例如子專案 4 的「發票異常」）在待辦摘要的 `extra` 加一項計數。"""
    _pending.register(key, label, fn)
