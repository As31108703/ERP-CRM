"""付款單（`PM`／`acc_payment`，命令前綴 `cash_payment`，`arap:write`），與收款單對稱。

- 往來對象 `supplier`，或兩者都空（「其他」：只能沖沒有往來對象的項目，也就是費用還沒付的
  `other_payable`）；
- `fee` 是我方負擔的匯費（只有匯款）：借 `bank_fee`、貸銀行（銀行付出 `amount + fee`）；
- 分錄：借要沖的項目所在的科目（`ap`／`other_payable`，Σ 勾選，逐筆配對）、多付的部分借
  `prepaid_purchase`（同供應商；付給「其他」時不能多付，422）；貸銀行帳戶的科目／`cash`／
  `notes_payable`（支票，同供應商）。勾選合計超過 `amount` 時 422 `allocation_exceeds_payment`。

付款單屬於供應商那一邊：清單與明細（router 檢查）以及所有寫入命令另外需要 `purchasing:read`。
"""

from typing import Any

from src.modules.erp.accounting.arap import cashdoc, common
from src.modules.erp.accounting.arap.entity import PaymentAllocRow, PaymentRow
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.recon import links
from src.modules.erp.accounting.voucher import open_items
from src.modules.erp.accounting.voucher.service import LineIn
from src.modules.erp.common import docs
from src.platform import audit
from src.platform.context import CommandContext

KIND = "acc_payment"
PREFIX = "cash_payment"

docs.register_doc_table(KIND, PaymentRow, code="PM", label="付款單", action_prefix=PREFIX)
audit.register_table(
    KIND, ("doc_date", "status", "party_id", "method", "amount", "fee", "notes", "void_reason")
)


def excess_text(excess: int) -> str | None:
    if excess <= 0:
        return None
    return f"多付的 {common.yuan(excess)} 元記為預付，下次進貨時可以抵"


def _usable(amount: int, _fee: int) -> int:
    return amount


def _exceeds_message(allocated: int, usable: int, _excess: int) -> str:
    return (
        f"勾選的單據合計 {common.yuan(allocated)} 元，超過這次付出的 {common.yuan(usable)} 元"
        "（匯費不算在內）。請少勾幾筆或改小這次要抵的金額"
    )


def _parse_extra(_body: dict[str, Any], _current: Any) -> dict[str, Any]:
    return {}


def _money_lines(ctx: CommandContext, doc: PaymentRow, excess: int) -> list[LineIn]:
    company_id = ctx.require_workspace().id
    role = RoleAccounts(ctx.db, company_id)
    memo = f"付款 {doc.doc_no}"
    lines: list[LineIn] = []
    if excess > 0:
        if doc.party_id is None:
            raise common.invalid(
                f"付給「其他」時，付款金額要等於勾選的合計（現在多了 {common.yuan(excess)} 元）"
            )
        lines.append(
            LineIn(
                account_id=role.get("prepaid_purchase"),
                debit=excess,
                party_kind=doc.party_kind,
                party_id=doc.party_id,
                memo=f"{memo} 多付",
            )
        )
    if doc.fee:
        lines.append(LineIn(account_id=role.get("bank_fee"), debit=doc.fee, memo="匯費"))
    if doc.method == common.BANK:
        bank = common.bank_account(ctx, str(doc.bank_account_id))
        lines.append(LineIn(account_id=bank.account_id, credit=doc.amount + doc.fee, memo=memo))
    elif doc.method == common.CASH:
        lines.append(LineIn(account_id=role.get("cash"), credit=doc.amount, memo=memo))
    else:
        lines.append(
            LineIn(
                account_id=role.get("notes_payable"),
                credit=doc.amount,
                party_kind=doc.party_kind,
                party_id=doc.party_id,
                memo=f"支票 {doc.check_no}",
                due_date=doc.check_due_date,
            )
        )
    return lines


def _excess_label(doc: PaymentRow, excess: int) -> str | None:
    return excess_text(excess) if doc.party_id is not None else None


SPEC = cashdoc.CashSpec(
    kind=KIND,
    model=PaymentRow,
    alloc_model=PaymentAllocRow,
    prefix=PREFIX,
    side=open_items.PAYABLE,
    item_dc="credit",
    party_kinds=("supplier",),
    allow_no_party=True,
    party_noun="供應商",
    noun="付款",
    verb="付",
    post_label="確認付款",
    extra_keys=frozenset(),
    parse_extra=_parse_extra,
    usable=_usable,
    exceeds_code="allocation_exceeds_payment",
    exceeds_message=_exceeds_message,
    money_lines=_money_lines,
    excess_label=_excess_label,
    attachment_owner="payment",
    bank_movement=lambda amount, fee: -(amount + fee),
)
links.register_doc(KIND, PaymentRow, "/erp/money/payments", "付款單")


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    common.require_suppliers(ctx)
    return cashdoc.create(ctx, SPEC, body)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.require_suppliers(ctx)
    return cashdoc.update(ctx, SPEC, body, doc_id, version)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.require_suppliers(ctx)
    return cashdoc.post(ctx, SPEC, body, doc_id, version)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    common.require_suppliers(ctx)
    return cashdoc.void(ctx, SPEC, body, doc_id, version)


def out(ctx: CommandContext, doc: PaymentRow) -> dict[str, Any]:
    return cashdoc.out(ctx, SPEC, doc)


def summary(ctx: CommandContext, doc: PaymentRow) -> dict[str, Any]:
    return cashdoc.summary(ctx, SPEC, doc)
