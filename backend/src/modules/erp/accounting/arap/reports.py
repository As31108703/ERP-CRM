"""應收應付的報表（`arap:read`；供應商那一邊另外需要 `purchasing:read`，由 router 檢查）。

科目由系統角色決定：應收是 `ar`；應付是 `ap` 與 `other_payable`（費用還沒付給供應商的部分）；
預收是 `advance_receipts`；預付是 `prepaid_purchase`。回應只有往來對象、單號、日期與金額，
沒有科目或傳票欄位（業務也看得到應收的報表）。

- `aging(db, company_id, side, as_of)` → `{columns, rows, totals}`：依往來對象，未沖金額以
  `as_of` 當天為準（之後的沖帳不算、之後才取消的沖帳仍算），依到期日（沒有時用單據日期）分到
  未到期、逾期 1–30、31–60、61–90、90 天以上；
- `forecast(db, company_id, today, days)` → `{total, items}`：`days` 天內到期（含已逾期）
  還沒付的應付；
- `statement(db, company_id, side, party_kind, party_id, start, end)` →
  `{opening, rows: [{date, doc_no, kind, amount, balance}], closing}`：期間內這個往來對象在應收
  （應付）科目的每一筆異動；`kind` 是來源單據登記的名稱（例如「出貨單」「收款單」），沒有單據的
  手動傳票是「其他」；
- `party_balance(db, company_id, party_kind, party_id, today)` →
  `{receivable, payable, advance, prepaid, overdue}`（元；`overdue` 是 `receivable` 中
  已過到期日的部分）。
"""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.arap import checks
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.voucher import display, messages
from src.modules.erp.common import docs

AR = "ar"
AP = "ap"
SIDE_ROLES: dict[str, tuple[str, ...]] = {AR: ("ar",), AP: ("ap", "other_payable")}
# 正數方向：應收是借方、應付是貸方
SIDE_SIGN_DC: dict[str, str] = {AR: "debit", AP: "credit"}
VIEW_LABELS: dict[str, str] = {AR: "客戶欠我們", AP: "我們欠供應商"}


@dataclass(frozen=True)
class Bucket:
    key: str
    label: str
    low: int  # 逾期天數下限（含）
    high: int | None  # 上限（含）；None 表示沒有上限


BUCKETS = (
    Bucket("current", "還沒到期", -(10**6), 0),
    Bucket("d1_30", "逾期 1–30 天", 1, 30),
    Bucket("d31_60", "逾期 31–60 天", 31, 60),
    Bucket("d61_90", "逾期 61–90 天", 61, 90),
    Bucket("d90_plus", "逾期超過 90 天", 91, None),
)


def columns() -> list[dict[str, Any]]:
    return [{"key": b.key, "label": b.label, "overdue": b.low > 0} for b in BUCKETS]


def bucket_of(days_overdue: int) -> str:
    for b in BUCKETS:
        if days_overdue >= b.low and (b.high is None or days_overdue <= b.high):
            return b.key
    raise AssertionError(days_overdue)


def accounts_of(db: Session, company_id: uuid.UUID, roles: tuple[str, ...]) -> list[uuid.UUID]:
    mapping = coa.role_map(db, company_id)
    return [mapping[r] for r in roles if r in mapping]


_OPEN_AS_OF = """
SELECT i.id, i.party_kind, i.party_id, i.dc, i.doc_kind, i.doc_id, i.doc_no,
       COALESCE(i.due_date, i.doc_date) AS due, i.due_date,
       i.amount - COALESCE((
           SELECT SUM(m.amount) FROM acc_item_match m
           WHERE m.company_id = i.company_id
             AND (m.debit_item_id = i.id OR m.credit_item_id = i.id)
             AND m.matched_on <= :d
             AND (m.voided_at IS NULL OR (m.voided_at AT TIME ZONE 'Asia/Taipei')::date > :d)
       ), 0) AS open_amount
FROM acc_open_item i
WHERE i.company_id = :c AND i.account_id = ANY(:accounts) AND i.doc_date <= :d {party}
"""


def _open_as_of(
    db: Session, company_id: uuid.UUID, accounts: list[uuid.UUID], as_of: date, party: str = ""
) -> list[Any]:
    if not accounts:
        return []
    rows = db.execute(
        text(_OPEN_AS_OF.format(party=party)), {"c": company_id, "accounts": accounts, "d": as_of}
    ).all()
    return [r for r in rows if r.open_amount > 0]


def _names(db: Session, company_id: uuid.UUID, keys: set[tuple[str, uuid.UUID]]) -> dict:
    return display.party_names(db, company_id, keys)


def aging(db: Session, company_id: uuid.UUID, side: str, as_of: date) -> dict[str, Any]:
    accounts = accounts_of(db, company_id, SIDE_ROLES[side])
    rows = _open_as_of(db, company_id, accounts, as_of, "AND i.party_id IS NOT NULL")
    plus = SIDE_SIGN_DC[side]
    by_party: dict[tuple[str, uuid.UUID], dict[str, int]] = {}
    for r in rows:
        signed = int(r.open_amount) if r.dc == plus else -int(r.open_amount)
        cells = by_party.setdefault((r.party_kind, r.party_id), {b.key: 0 for b in BUCKETS})
        cells[bucket_of((as_of - r.due).days)] += signed
    names = _names(db, company_id, set(by_party))
    out_rows = []
    for (kind, pid), cells in by_party.items():
        total = sum(cells.values())
        if total == 0 and not any(cells.values()):
            continue
        out_rows.append(
            {
                "party_kind": kind,
                "party_id": str(pid),
                "name": names.get((kind, pid), ""),
                **cells,
                "total": total,
            }
        )
    out_rows.sort(key=lambda row: (-row["total"], row["name"]))
    totals = {b.key: sum(row[b.key] for row in out_rows) for b in BUCKETS}
    totals["total"] = sum(row["total"] for row in out_rows)
    return {"as_of": as_of.isoformat(), "columns": columns(), "rows": out_rows, "totals": totals}


def forecast(db: Session, company_id: uuid.UUID, today: date, days: int) -> dict[str, Any]:
    accounts = accounts_of(db, company_id, SIDE_ROLES[AP])
    until = today + timedelta(days=days)
    rows = [
        r
        for r in _open_as_of(db, company_id, accounts, today)
        if r.dc == "credit" and r.due <= until
    ]
    keys = {(r.party_kind, r.party_id) for r in rows if r.party_id is not None}
    names = _names(db, company_id, keys)
    rows.sort(key=lambda r: (r.due, r.doc_no or ""))
    items = [
        {
            "open_item_id": str(r.id),
            "party_kind": r.party_kind,
            "party_id": str(r.party_id) if r.party_id else None,
            "name": names.get((r.party_kind, r.party_id), "") if r.party_id else "其他",
            "doc_kind": r.doc_kind,
            "doc_id": str(r.doc_id) if r.doc_id else None,
            "doc_no": r.doc_no,
            "due_date": r.due.isoformat(),
            "open_amount": int(r.open_amount),
            "overdue": r.due < today,
        }
        for r in rows
    ]
    return {"days": days, "total": sum(i["open_amount"] for i in items), "items": items}


# --- 對帳單 -----------------------------------------------------------------------------------

_MOVES = """
SELECT v.voucher_date, v.seq, l.seq AS line_seq, v.kind, v.doc_no AS voucher_no,
       v.source_doc_kind, v.source_doc_no, l.debit, l.credit
FROM acc_voucher_line l
JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
WHERE l.company_id = :c AND v.status = 'posted' AND l.account_id = ANY(:accounts)
  AND l.party_kind = :pk AND l.party_id = :pid {range}
ORDER BY v.voucher_date, v.seq, l.seq
"""


def kind_label(source_doc_kind: str | None, voucher_kind: str) -> str:
    """異動的白話種類：來源單據登記的名稱；期初、支票退票另有名稱；沒有單據時「其他」。
    沖回傳票在名稱後加「（沖回）」。"""
    if voucher_kind == messages.OPENING:
        return "期初餘額"
    if source_doc_kind == checks.KIND:
        label = "支票退票"
    elif source_doc_kind is None:
        label = "其他"
    else:
        try:
            label = docs.doc_table(source_doc_kind).label
        except KeyError:
            label = "其他"
    return f"{label}（沖回）" if voucher_kind == messages.REVERSAL else label


def statement(
    db: Session,
    company_id: uuid.UUID,
    side: str,
    party_kind: str,
    party_id: uuid.UUID,
    start: date,
    end: date,
) -> dict[str, Any]:
    accounts = accounts_of(db, company_id, SIDE_ROLES[side])
    params = {"c": company_id, "accounts": accounts, "pk": party_kind, "pid": party_id}
    plus_debit = SIDE_SIGN_DC[side] == "debit"

    def signed(row: Any) -> int:
        return int(row.debit - row.credit) if plus_debit else int(row.credit - row.debit)

    if not accounts:
        return {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "opening": 0,
            "rows": [],
            "closing": 0,
        }
    before = db.execute(
        text(_MOVES.format(range="AND v.voucher_date < :s")), {**params, "s": start}
    ).all()
    opening = sum(signed(r) for r in before)
    moves = db.execute(
        text(_MOVES.format(range="AND v.voucher_date >= :s AND v.voucher_date <= :e")),
        {**params, "s": start, "e": end},
    ).all()
    balance = opening
    rows = []
    for r in moves:
        amount = signed(r)
        balance += amount
        rows.append(
            {
                "date": r.voucher_date.isoformat(),
                "doc_no": r.source_doc_no or r.voucher_no,
                "kind": kind_label(r.source_doc_kind, r.kind),
                "amount": amount,
                "balance": balance,
            }
        )
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "opening": opening,
        "rows": rows,
        "closing": balance,
    }


# --- 往來餘額 ---------------------------------------------------------------------------------

_PARTY_OPEN = """
SELECT i.account_id, i.dc, COALESCE(i.due_date, i.doc_date) AS due,
       i.amount - i.settled_amount AS open_amount
FROM acc_open_item i
WHERE i.company_id = :c AND i.party_kind = :pk AND i.party_id = :pid AND i.status = 'open'
"""


def party_balance(
    db: Session, company_id: uuid.UUID, party_kind: str, party_id: uuid.UUID, today: date
) -> dict[str, int]:
    mapping = coa.role_map(db, company_id)

    def ids(*roles: str) -> set[uuid.UUID]:
        return {mapping[r] for r in roles if r in mapping}

    ar, ap = ids("ar"), ids("ap", "other_payable")
    advance, prepaid = ids("advance_receipts"), ids("prepaid_purchase")
    out = {"receivable": 0, "payable": 0, "advance": 0, "prepaid": 0, "overdue": 0}
    rows = db.execute(text(_PARTY_OPEN), {"c": company_id, "pk": party_kind, "pid": party_id})
    for r in rows:
        debit = int(r.open_amount) if r.dc == "debit" else -int(r.open_amount)
        if r.account_id in ar:
            out["receivable"] += debit
            if r.dc == "debit" and r.due < today:
                out["overdue"] += int(r.open_amount)
        if r.account_id in ap:
            out["payable"] -= debit
        if r.account_id in advance:
            out["advance"] -= debit
        if r.account_id in prepaid:
            out["prepaid"] += debit
    # 逾期的部分不會超過應收淨額（客戶身上有沒抵用的貸項時，先抵掉）
    out["overdue"] = max(0, min(out["overdue"], out["receivable"]))
    return out
