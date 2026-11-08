"""科目餘額（`acc_balance`，細部設計 §5.7）：每個科目、期間、往來對象一列，過帳在同一個交易以
`INSERT … ON CONFLICT DO UPDATE` 累加借貸合計。

匯入時以 `coa.service.register_ledger` 登記科目表要用的掛鉤（科目是否已有過帳明細、各科目目前
餘額），全部由這張表算出：餘額表的每一列都來自已過帳的明細（金額 > 0），所以「有餘額表的列」
就等於「有過帳明細」。
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.voucher.entity import VoucherLineRow

_UPSERT = text(
    """
    INSERT INTO acc_balance
        (company_id, account_id, period, party_kind, party_id, debit_total, credit_total)
    VALUES (:c, :a, :p, :pk, :pid, :d, :cr)
    ON CONFLICT (
        company_id, account_id, period, (COALESCE(party_kind, '')),
        (COALESCE(party_id, '00000000-0000-0000-0000-000000000000'::uuid))
    )
    DO UPDATE SET debit_total = acc_balance.debit_total + EXCLUDED.debit_total,
                  credit_total = acc_balance.credit_total + EXCLUDED.credit_total
    """
)

Key = tuple[uuid.UUID, str, str, str]


def apply(db: Session, company_id: uuid.UUID, period: str, lines: Iterable[VoucherLineRow]) -> None:
    """把已過帳的明細加進餘額表。依鍵排序後寫入，並行過帳不會互相死結。"""
    totals: dict[Key, list[int]] = defaultdict(lambda: [0, 0])
    for line in lines:
        key = (line.account_id, period, line.party_kind or "", str(line.party_id or ""))
        totals[key][0] += line.debit
        totals[key][1] += line.credit
    for (account_id, p, party_kind, party_id), (debit, credit) in sorted(
        totals.items(), key=lambda kv: (str(kv[0][0]), kv[0][1], kv[0][2], kv[0][3])
    ):
        db.execute(
            _UPSERT,
            {
                "c": company_id,
                "a": account_id,
                "p": p,
                "pk": party_kind or None,
                "pid": uuid.UUID(party_id) if party_id else None,
                "d": debit,
                "cr": credit,
            },
        )


# --- 科目表的掛鉤 -----------------------------------------------------------------------------


def has_entries(db: Session, company_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    return db.execute(
        text("SELECT EXISTS (SELECT 1 FROM acc_balance WHERE company_id = :c AND account_id = :a)"),
        {"c": company_id, "a": account_id},
    ).scalar_one()


def accounts_with_entries(db: Session, company_id: uuid.UUID) -> set[uuid.UUID]:
    """已有過帳明細的科目（科目表清單一次查完，不逐科目查）。"""
    rows = db.execute(
        text("SELECT DISTINCT account_id FROM acc_balance WHERE company_id = :c"),
        {"c": company_id},
    ).scalars()
    return set(rows)


def balances(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """各科目目前餘額（所有期間合計），依科目的正常餘額方向：借方科目為借減貸，貸方科目為貸減借。"""
    rows = db.execute(
        text(
            "SELECT b.account_id, a.normal_side,"
            " SUM(b.debit_total) AS d, SUM(b.credit_total) AS c"
            " FROM acc_balance b JOIN acc_account a"
            " ON a.company_id = b.company_id AND a.id = b.account_id"
            " WHERE b.company_id = :c GROUP BY b.account_id, a.normal_side"
        ),
        {"c": company_id},
    ).all()
    return {
        r.account_id: int(r.d - r.c) if r.normal_side == "debit" else int(r.c - r.d) for r in rows
    }


coa.register_ledger(
    has_entries=has_entries, balances=balances, accounts_with_entries=accounts_with_entries
)
