"""撥款入帳的費用規則（產品規則，子專案 3 §5.10「費用種類 → 科目」）與通路的待撥款細項。

- `FEE_ROLES`：`fee_kind` → 系統角色（寫在程式裡，不給使用者維護；使用者可以把角色移到自己的
  子科目）。`other`（平台新增的扣款項目）記在 `platform_fee`，傳票帶提醒 `platform_fee_other`，
  明細 memo 放平台原始欄位名稱。
- `fee_lines(roles, fees, memo)`：依角色合計；`tax_included` 的費用以 `split_inclusive` 拆出
  未稅與稅額（稅額借 `input_vat`），回傳（傳票明細, 拆出的未稅合計, 稅額合計）；負數（平台補貼）
  成為貸方。
- `fee_pending(db, company_id, channel_ids, vat_period, lock=)`、
  `mark_linked(ctx, rows, input_doc_id)`：
  撥款傳票拆出的手續費進項稅額等平台的發票（`acc_fee_input_pending`）；大平台進項發票匯入時，同統編、
  同期的發票合計與待對應合計相同就連結（`vat.input_import`）。
- `clearing_account(ctx, channel)`：通路帳號在 `platform_clearing` 母科目下的「{通路名稱}待撥款」
  細項，第一次需要時建立（`acc_account.channel_account_id` 唯一，代碼 `child_code`）；
  `find_clearing(db, company_id, channel_id)` 只查不建。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.core.tax import split_inclusive
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.ledger import common as ledger_common
from src.modules.erp.accounting.recon.entity import FeeInputPendingRow
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.service import MEMO_MAX, LineIn
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.context import CommandContext

FEE_ROLES: dict[str, str] = {
    "commission": "platform_fee",
    "payment_fee": "platform_fee",
    "service_fee": "platform_fee",
    "invoice_fee": "platform_fee",
    "shipping_fee": "shipping_expense",
    "shipping_subsidy": "shipping_expense",
    "ad_fee": "ad_expense",
    "penalty": "other_expense",
    "voucher_subsidy": "sales_allowance",
    "other": "platform_fee",
}
# 費用種類的白話（撥款明細、傳票摘要；與 `api.FEE_KINDS` 同一份列舉）
FEE_LABELS: dict[str, str] = {
    "commission": "成交手續費",
    "payment_fee": "金流費",
    "service_fee": "服務費",
    "shipping_fee": "運費",
    "shipping_subsidy": "運費補貼",
    "ad_fee": "廣告費",
    "penalty": "罰款",
    "voucher_subsidy": "折價券補貼",
    "invoice_fee": "發票處理費",
    "other": "其他扣款",
}
OTHER = "other"
OTHER_WARNING = "platform_fee_other"
OTHER_WARNING_LABEL = "請確認"
# 傳票的提醒：有平台新增的扣款項目，先記在平台手續費
messages.register_warning(
    OTHER_WARNING, "有平台新增的扣款項目，先記在平台手續費；請確認是否要改記其他科目"
)
# `detail` 裡平台原始欄位名稱的鍵（子專案 5 依此放入）
RAW_NAME_KEY = "欄位"
CLEARING_SUFFIX = "待撥款"
CLEARING_EXPLANATION = "這裡是錢包裡還沒提領的錢"


def raw_name(detail: dict[str, Any]) -> str | None:
    """平台原始欄位名稱：`detail["欄位"]`；沒有這個鍵時，以「欄位：值」列出 detail（只供顯示）。"""
    value = detail.get(RAW_NAME_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if not detail:
        return None
    return "、".join(f"{k}：{v}" for k, v in detail.items())[:100]


@dataclass
class FeeTotals:
    lines: list[LineIn]
    net: int
    tax: int


def _signed(account_id: uuid.UUID, amount: int, memo: str | None) -> LineIn | None:
    """正數借、負數貸；0 不出列。"""
    if amount == 0:
        return None
    if amount > 0:
        return LineIn(account_id=account_id, debit=amount, memo=memo)
    return LineIn(account_id=account_id, credit=-amount, memo=memo)


def fee_lines(roles: RoleAccounts, fees: list[dict[str, Any]], memo: str) -> FeeTotals:
    """`fees` 每筆 `{fee_kind, amount, tax_included, raw_name?}`；同角色、同含稅與否合計後入帳。"""
    groups: dict[tuple[str, bool], int] = {}
    other_names: list[str] = []
    for fee in fees:
        role = FEE_ROLES[fee["fee_kind"]]
        key = (role, bool(fee.get("tax_included", True)))
        groups[key] = groups.get(key, 0) + int(fee["amount"])
        name = fee.get("raw_name")
        if fee["fee_kind"] == OTHER and name and name not in other_names:
            other_names.append(name)
    out: list[LineIn] = []
    net_total = tax_total = 0
    for (role, included), amount in sorted(groups.items()):
        line_memo = memo
        if role == FEE_ROLES[OTHER] and other_names:
            line_memo = f"{memo}；含平台的「{'、'.join(other_names)}」，請確認"
        line_memo = line_memo[:MEMO_MAX]
        if included and amount:
            net, tax, _ = split_inclusive(abs(amount), "taxable")
            sign = 1 if amount > 0 else -1
            net, tax = net * sign, tax * sign
            net_total += net
            tax_total += tax
            entries = [
                _signed(roles.get(role), net, line_memo),
                _signed(roles.get("input_vat"), tax, line_memo),
            ]
        else:
            entries = [_signed(roles.get(role), amount, line_memo)]
        out += [e for e in entries if e is not None]
    return FeeTotals(out, net_total, tax_total)


def signed_line(
    account_id: uuid.UUID, amount: int, memo: str | None = None, **kw: Any
) -> LineIn | None:
    """正數借、負數貸的一列（0 不出列）；`kw` 是往來對象等欄位。"""
    line = _signed(account_id, amount, memo)
    if line is None:
        return None
    for key, value in kw.items():
        setattr(line, key, value)
    return line


# --- 手續費的進項憑證待對應 -------------------------------------------------------------------


def fee_pending(
    db: Session,
    company_id: uuid.UUID,
    channel_ids: list[uuid.UUID],
    vat_period: str,
    *,
    lock: bool = False,
) -> list[FeeInputPendingRow]:
    """這些通路帳號在這一期的手續費進項稅額（含已連結的；`lock` 時依 id 順序加列鎖）。"""
    stmt = (
        select(FeeInputPendingRow)
        .where(
            FeeInputPendingRow.company_id == company_id,
            FeeInputPendingRow.channel_account_id.in_(channel_ids),  # type: ignore[attr-defined]
            FeeInputPendingRow.vat_period == vat_period,
        )
        .order_by(FeeInputPendingRow.id)
    )
    if lock:
        stmt = stmt.with_for_update()
    return list(db.execute(stmt).scalars())


# 手續費待對應新增後的重新比對（大平台進項發票匯入登記；撥款資料不 import 營業稅）
_PENDING_HOOKS: list[Callable[[CommandContext, str, str], None]] = []


def register_pending_hook(fn: Callable[[CommandContext, str, str], None]) -> None:
    _PENDING_HOOKS[:] = [fn]


def pending_added(ctx: CommandContext, channel: ChannelAccountRow, vat_period: str) -> None:
    """撥款入帳（確認或重做）新增了手續費待對應：在同一個命令交易裡，讓已經匯入的平台發票
    重新比對（`fn(ctx, channel.kind, vat_period)`）。"""
    for fn in _PENDING_HOOKS:
        fn(ctx, channel.kind, vat_period)


def mark_linked(
    ctx: CommandContext, rows: list[FeeInputPendingRow], input_doc_id: uuid.UUID
) -> None:
    """還沒連結的待對應手續費連到平台發票建立的進項憑證。"""
    for row in rows:
        if row.input_doc_id is None:
            row.input_doc_id = input_doc_id
            ctx.db.add(row)
    ctx.db.flush()


# --- 通路的待撥款細項 -------------------------------------------------------------------------


def clearing_name(channel: ChannelAccountRow) -> str:
    return f"{channel.display_name}{CLEARING_SUFFIX}"


def find_clearing(db: Session, company_id: uuid.UUID, channel_id: uuid.UUID) -> AccountRow | None:
    stmt = select(AccountRow).where(
        AccountRow.company_id == company_id, AccountRow.channel_account_id == channel_id
    )
    return db.execute(stmt).scalars().first()


def clearing_account(ctx: CommandContext, channel: ChannelAccountRow) -> AccountRow:
    """通路的待撥款細項（沒有時在 `platform_clearing` 母科目下建立）。"""
    company_id = channel.company_id
    found = find_clearing(ctx.db, company_id, channel.id)
    if found is not None:
        return found
    parent_id = coa.role_account(ctx.db, company_id, "platform_clearing")
    parent = ctx.db.get(AccountRow, {"company_id": company_id, "id": parent_id})
    assert parent is not None
    # 先鎖母科目再查一次、再取代碼：兩個交易同時第一次需要細項時，第二個等第一個建好後
    # 直接用它（不會拿到過時的代碼或撞到 channel_account_id 的唯一索引）
    ctx.db.refresh(parent, with_for_update=True)
    found = find_clearing(ctx.db, company_id, channel.id)
    if found is not None:
        return found
    code = coa.child_code(ctx.db, company_id, parent)
    child, _moved = coa.add_child(
        ctx,
        parent,
        code=code,
        name=clearing_name(channel)[: coa.NAME_MAX],
        explanation=f"{channel.display_name}平台錢包裡還沒提領的錢（通路帳號專用，由系統建立）",
        channel_account_id=channel.id,
    )
    return child


def balance(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, until: str | None = None
) -> int:
    """科目的借方餘額（借減貸）；`until` 是 `YYYYMM`，只算到那個期間（含之前的決算調整期）。

    期間依會計年度順序（`ledger.common.Calendar`），不用字串比大小：會計年度不從 1 月開始時，
    前一年度的 `yyyy13` 排在本年度各月之前。"""
    sql = (
        "SELECT COALESCE(SUM(debit_total - credit_total), 0) FROM acc_balance"
        " WHERE company_id = :c AND account_id = :a"
    )
    params: dict[str, Any] = {"c": company_id, "a": account_id}
    if until is not None:
        cal = ledger_common.Calendar(db, company_id)
        wanted = cal.periods(None, cal.key(until))
        if not wanted:
            return 0
        sql += " AND period = ANY(:p)"
        params["p"] = wanted
    return int(db.execute(text(sql), params).scalar_one())
