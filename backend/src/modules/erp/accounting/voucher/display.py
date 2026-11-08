"""傳票的白話呈現（細部設計 §5.3、§5.15）。

- `display_type(lines, cash_bank_account_ids)`：收入／支出／轉帳，由分錄自動判斷：一邊全是現金
  或銀行、另一邊沒有現金或銀行時是收入（借方是現金）或支出（貸方是現金），其他是轉帳；
- `money_flow(db, company_id, voucher)`：「錢的流向」——`effect` 是金額最大的借方列的句子，
  其他列依順序放在 `because`。句型取自科目身上的系統角色（`RoleDef.debit_phrase` /
  `credit_phrase`）；科目沒有角色時往上找母科目的角色（例如銀行帳戶的細項用 `bank`），都沒有時
  依類別（`roles.CATEGORY_PHRASES`）。
"""

import uuid
from collections.abc import Iterable
from typing import Any, Literal, Protocol

from sqlalchemy import select, text
from sqlmodel import Session

from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import VoucherLineRow, VoucherRow

DisplayType = Literal["收入", "支出", "轉帳"]
CASH_ROLES = ("cash", "bank")


class _Line(Protocol):
    account_id: uuid.UUID
    debit: int
    credit: int


def display_type(lines: Iterable[_Line], cash_bank_account_ids: set[uuid.UUID]) -> DisplayType:
    debit = [line.account_id in cash_bank_account_ids for line in lines if line.debit > 0]
    credit = [line.account_id in cash_bank_account_ids for line in lines if line.credit > 0]
    if debit and credit:
        if all(debit) and not any(credit):
            return "收入"
        if all(credit) and not any(debit):
            return "支出"
    return "轉帳"


def cash_bank_ids(db: Session, company_id: uuid.UUID) -> set[uuid.UUID]:
    """現金與銀行的科目：`cash`、`bank` 角色所在的科目及其所有細項。"""
    mapping = coa.role_map(db, company_id)
    roots = [mapping[r] for r in CASH_ROLES if r in mapping]
    if not roots:
        return set()
    rows = db.execute(
        text(
            "WITH RECURSIVE t AS ("
            " SELECT id FROM acc_account WHERE company_id = :c AND id = ANY(:roots)"
            " UNION SELECT a.id FROM acc_account a JOIN t ON a.parent_id = t.id"
            " WHERE a.company_id = :c)"
            " SELECT id FROM t"
        ),
        {"c": company_id, "roots": roots},
    ).scalars()
    return set(rows)


def party_names(db: Session, company_id: uuid.UUID, keys: set[tuple[str, uuid.UUID]]) -> dict:
    """(種類, id) → 名稱：客戶與供應商是 crm 紀錄，通路是通路帳號的顯示名稱。"""
    out: dict[tuple[str, uuid.UUID], str] = {}
    crm = [pid for kind, pid in keys if kind in ("customer", "supplier")]
    if crm:
        for rid, name in db.execute(
            text("SELECT id, name FROM crm_record WHERE workspace_id = :c AND id = ANY(:ids)"),
            {"c": company_id, "ids": crm},
        ).all():
            for kind in ("customer", "supplier"):
                if (kind, rid) in keys:
                    out[(kind, rid)] = name or ""
    channels = [pid for kind, pid in keys if kind == "channel"]
    if channels:
        for rid, name in db.execute(
            text(
                "SELECT id, display_name FROM sal_channel_account"
                " WHERE company_id = :c AND id = ANY(:ids)"
            ),
            {"c": company_id, "ids": channels},
        ).all():
            out[("channel", rid)] = name
    return out


def _phrases(
    accounts: dict[uuid.UUID, AccountRow], held: dict[uuid.UUID, list[str]], account_id: uuid.UUID
) -> tuple[str, str]:
    current: uuid.UUID | None = account_id
    while current is not None:
        here = held.get(current)
        if here:
            definition = roles.ROLES[here[0]]
            return definition.debit_phrase, definition.credit_phrase
        parent = accounts.get(current)
        current = parent.parent_id if parent is not None else None
    return roles.CATEGORY_PHRASES[accounts[account_id].category]


def money_flow(db: Session, company_id: uuid.UUID, voucher: VoucherRow) -> dict[str, Any]:
    lines = list(
        db.execute(
            select(VoucherLineRow)
            .where(VoucherLineRow.company_id == company_id, VoucherLineRow.voucher_id == voucher.id)
            .order_by(VoucherLineRow.seq)
        ).scalars()
    )
    if not lines:
        return {"effect": "", "because": []}
    accounts = {a.id: a for a in coa.all_accounts(db, company_id)}
    held = coa.roles_by_account(db, company_id)
    parties = party_names(
        db,
        company_id,
        {(line.party_kind, line.party_id) for line in lines if line.party_id and line.party_kind},
    )

    def sentence(line: VoucherLineRow) -> str:
        debit_phrase, credit_phrase = _phrases(accounts, held, line.account_id)
        phrase = debit_phrase if line.debit > 0 else credit_phrase
        party = (
            parties.get((line.party_kind, line.party_id), "")
            if line.party_id and line.party_kind
            else ""
        )
        return phrase.format(
            party=party or "往來對象",
            amount=messages.yuan(line.debit or line.credit),
            account=accounts[line.account_id].name,
        )

    debits = [line for line in lines if line.debit > 0]
    main = max(debits, key=lambda line: (line.debit, -line.seq)) if debits else lines[0]
    return {
        "effect": sentence(main),
        "because": [sentence(line) for line in lines if line is not main],
    }
