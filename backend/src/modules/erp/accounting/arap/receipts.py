"""收款單（`RC`／`acc_receipt`，命令前綴 `cash_receipt`，`arap:write`）。

欄位：`party_kind ('customer'|'channel')`、`party_id`、`doc_date`、
`method ('bank'|'cash'|'check')`、`bank_account_id`（匯款必填）、`check_no`、
`check_due_date`（支票必填）、`amount`（實收，> 0）、
`fee`（對方少匯的匯費，≥ 0，只有匯款）、`excess_as ('advance'|'bad_debt_recovery')`（沒給時是
`advance`）、`bank_line_id`（只在建立時寫入，銀行對帳的 Task 使用）、`notes`；明細
`allocations: [{open_item_id, amount}]`（客戶的應收項目）。

確認收款的分錄：借銀行帳戶的科目／`cash`／`notes_receivable`（`amount`）、借 `bank_fee`（`fee`）；
貸要沖的項目所在的科目（`ar`，Σ 勾選，逐筆配對）；`amount + fee − Σ 勾選 > 0` 時貸
`advance_receipts`（同往來對象）或 `bad_debt_recovery`。勾選合計超過 `amount + fee` 時 422
`allocation_exceeds_receipt`。
"""

from typing import Any

from src.modules.erp.accounting.arap import cashdoc, common
from src.modules.erp.accounting.arap.entity import ReceiptAllocRow, ReceiptRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.recon import links
from src.modules.erp.accounting.voucher import open_items
from src.modules.erp.accounting.voucher.service import LineIn
from src.modules.erp.common import docs
from src.platform import audit
from src.platform.context import CommandContext

KIND = "acc_receipt"
PREFIX = "cash_receipt"
ADVANCE = "advance"
RECOVERY = "bad_debt_recovery"
EXCESS_AS = (ADVANCE, RECOVERY)

docs.register_doc_table(KIND, ReceiptRow, code="RC", label="收款單", action_prefix=PREFIX)
audit.register_table(
    KIND, ("doc_date", "status", "party_id", "method", "amount", "fee", "notes", "void_reason")
)


def excess_text(excess: int, excess_as: str = ADVANCE) -> str | None:
    """多收的部分怎麼記（畫面照登）；沒有多收時 None。"""
    if excess <= 0:
        return None
    if excess_as == RECOVERY:
        return f"多收的 {common.yuan(excess)} 元記為呆帳收回（以前認列過呆帳、現在收回來的錢）"
    return f"多收的 {common.yuan(excess)} 元記為預收，下次出貨時可以抵"


def _usable(amount: int, fee: int) -> int:
    return amount + fee


def _exceeds_message(allocated: int, usable: int, _excess: int) -> str:
    return (
        f"勾選的單據合計 {common.yuan(allocated)} 元，超過這次收到的 {common.yuan(usable)} 元"
        "（含對方少匯的匯費）。請少勾幾筆或改小這次要抵的金額"
    )


def _parse_extra(body: dict[str, Any], current: Any) -> dict[str, Any]:
    if "excess_as" not in body:
        return {"excess_as": current.excess_as if current is not None else ADVANCE}
    value = body.get("excess_as")
    if value not in EXCESS_AS:
        raise common.invalid("多收的錢要記為預收或呆帳收回")
    return {"excess_as": value}


def _money_lines(ctx: CommandContext, doc: ReceiptRow, excess: int) -> list[LineIn]:
    company_id = ctx.require_workspace().id
    role = RoleAccounts(ctx.db, company_id)
    memo = f"收款 {doc.doc_no}"
    if doc.method == common.BANK:
        bank = common.bank_account(ctx, str(doc.bank_account_id))
        money = LineIn(account_id=bank.account_id, debit=doc.amount, memo=memo)
    elif doc.method == common.CASH:
        money = LineIn(account_id=role.get("cash"), debit=doc.amount, memo=memo)
    else:
        money = LineIn(
            account_id=role.get("notes_receivable"),
            debit=doc.amount,
            party_kind=doc.party_kind,
            party_id=doc.party_id,
            memo=f"支票 {doc.check_no}",
            due_date=doc.check_due_date,
        )
    lines = [money]
    if doc.fee:
        lines.append(LineIn(account_id=role.get("bank_fee"), debit=doc.fee, memo="對方少匯的匯費"))
    if excess > 0:
        if doc.excess_as == RECOVERY:
            lines.append(LineIn(account_id=role.get(RECOVERY), credit=excess, memo=memo))
        else:
            lines.append(
                LineIn(
                    account_id=role.get("advance_receipts"),
                    credit=excess,
                    party_kind=doc.party_kind,
                    party_id=doc.party_id,
                    memo=f"{memo} 多收",
                )
            )
    return lines


def _excess_label(doc: ReceiptRow, excess: int) -> str | None:
    return excess_text(excess, doc.excess_as)


SPEC = cashdoc.CashSpec(
    kind=KIND,
    model=ReceiptRow,
    alloc_model=ReceiptAllocRow,
    prefix=PREFIX,
    side=open_items.RECEIVABLE,
    item_dc="debit",
    party_kinds=("customer", "channel"),
    allow_no_party=False,
    party_noun="客戶",
    noun="收款",
    verb="收",
    post_label="確認收款",
    extra_keys=frozenset({"excess_as"}),
    parse_extra=_parse_extra,
    usable=_usable,
    exceeds_code="allocation_exceeds_receipt",
    exceeds_message=_exceeds_message,
    money_lines=_money_lines,
    excess_label=_excess_label,
    attachment_owner="receipt",
    bank_movement=lambda amount, _fee: amount,
)
links.register_doc(KIND, ReceiptRow, "/erp/money/receipts", "收款單")


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    return cashdoc.create(ctx, SPEC, body)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    return cashdoc.update(ctx, SPEC, body, doc_id, version)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    return cashdoc.post(ctx, SPEC, body, doc_id, version)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    return cashdoc.void(ctx, SPEC, body, doc_id, version)


def out(ctx: CommandContext, doc: ReceiptRow) -> dict[str, Any]:
    return cashdoc.out(ctx, SPEC, doc)


def summary(ctx: CommandContext, doc: ReceiptRow) -> dict[str, Any]:
    return cashdoc.summary(ctx, SPEC, doc)
