"""帳簿與試算表（`accounting:read`）。

- `journal(db, company_id, date_from, date_to)`：日記簿，期間內已過帳傳票的每一筆明細；
- `general_ledger(db, company_id, account_id, date_from, date_to)`：總分類帳，一個科目（含下層
  科目）的期初、每筆發生與累計餘額、期末；餘額依科目的正常餘額方向（`common.Chart.side_of`）；
- `subsidiary_ledger(db, company_id, account_id, party_kind, party_id, date_from, date_to)`：
  明細分類帳，依往來對象分組，每組各有期初與期末；指定往來對象時只有那一組。銀行帳戶的明細是
  以它的銀行子科目為 `account_id`（沒有往來對象，只有一組）；
- `trial_balance(db, company_id, period_from, period_to, *, basis, include_adjustments=True)`：
  試算表。`movement`（本期發生額）：期初、期間內借貸、期末；`cumulative`（累計餘額）：第一個期間
  到 `period_to` 的借貸合計與餘額。每列是一個科目，上層科目是下層的加總；合計只加每個科目
  自己的金額，不重複計算。不平衡時寫錯誤紀錄且 `balanced = False`。

帳簿以傳票日期（`YYYY-MM-DD`）篩選、明細取自 `acc_voucher_line`；試算表以總帳期間（`YYYYMM`）
篩選、取自 `acc_balance`，期間規則見 `common`。每個數字附追查條件 `drill: {欄位: [條件]}`。
"""

import logging
import uuid
from collections import defaultdict
from datetime import date
from typing import Any, Literal

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.ledger import common
from src.modules.erp.accounting.voucher import display

_log = logging.getLogger(__name__)

MOVEMENT = "movement"
CUMULATIVE = "cumulative"
Basis = Literal["movement", "cumulative"]
# 試算表的計算方式（`GET /erp/options` 的 `trial_balance_bases`，第一個是預設）
BASIS_LABELS: dict[str, str] = {MOVEMENT: "本期發生額", CUMULATIVE: "累計餘額"}
NO_PARTY = "沒有往來對象"

_LINES = """
SELECT v.id AS voucher_id, v.voucher_date, v.doc_no, v.summary, l.account_id,
       l.party_kind, l.party_id, l.memo, l.debit, l.credit
FROM acc_voucher_line l
JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
WHERE l.company_id = :c AND v.status = 'posted'
  AND v.voucher_date >= :s AND v.voucher_date <= :e {where}
ORDER BY v.voucher_date, v.seq, l.seq
"""

_OPENING = """
SELECT l.party_kind, l.party_id, SUM(l.debit) AS d, SUM(l.credit) AS c
FROM acc_voucher_line l
JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
WHERE l.company_id = :c AND v.status = 'posted' AND v.voucher_date < :s
  AND l.account_id = ANY(:a) {party}
GROUP BY l.party_kind, l.party_id
"""


def _party_filter(party_id: uuid.UUID | None) -> str:
    return "AND l.party_kind = :pk AND l.party_id = :pid" if party_id is not None else ""


def journal(
    db: Session, company_id: uuid.UUID, date_from: date, date_to: date
) -> list[dict[str, Any]]:
    """每筆明細一列；同一張傳票的第一列 `first` 為 True。"""
    chart = common.Chart(db, company_id)
    rows = db.execute(
        text(_LINES.format(where="")), {"c": company_id, "s": date_from, "e": date_to}
    ).all()
    keys = {(r.party_kind, r.party_id) for r in rows if r.party_id is not None}
    names = display.party_names(db, company_id, keys)
    out: list[dict[str, Any]] = []
    previous = None
    for r in rows:
        out.append(
            {
                "date": r.voucher_date.isoformat(),
                "voucher_id": str(r.voucher_id),
                "doc_no": r.doc_no,
                "summary": r.summary,
                "memo": r.memo,
                "first": r.voucher_id != previous,
                "account": chart.ref(r.account_id),
                "party_name": names.get((r.party_kind, r.party_id)) if r.party_id else None,
                "debit": int(r.debit),
                "credit": int(r.credit),
            }
        )
        previous = r.voucher_id
    return out


def _movements(
    db: Session,
    company_id: uuid.UUID,
    account_ids: list[uuid.UUID],
    date_from: date,
    date_to: date,
    party_kind: str | None,
    party_id: uuid.UUID | None,
) -> list[Any]:
    where = "AND l.account_id = ANY(:a) " + _party_filter(party_id)
    params: dict[str, Any] = {"c": company_id, "s": date_from, "e": date_to, "a": account_ids}
    if party_id is not None:
        params |= {"pk": party_kind, "pid": party_id}
    return db.execute(text(_LINES.format(where=where)), params).all()


def _openings(
    db: Session,
    company_id: uuid.UUID,
    account_ids: list[uuid.UUID],
    date_from: date,
    party_kind: str | None,
    party_id: uuid.UUID | None,
) -> list[Any]:
    params: dict[str, Any] = {"c": company_id, "s": date_from, "a": account_ids}
    if party_id is not None:
        params |= {"pk": party_kind, "pid": party_id}
    return db.execute(text(_OPENING.format(party=_party_filter(party_id))), params).all()


def _running(side: str, opening: int, lines: list[Any]) -> tuple[list[dict[str, Any]], int]:
    balance = opening
    rows = []
    for r in lines:
        balance += common.signed(side, int(r.debit), int(r.credit))
        rows.append(
            {
                "date": r.voucher_date.isoformat(),
                "voucher_id": str(r.voucher_id),
                "doc_no": r.doc_no,
                "summary": r.memo or r.summary,
                "debit": int(r.debit),
                "credit": int(r.credit),
                "balance": balance,
            }
        )
    return rows, balance


def general_ledger(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, date_from: date, date_to: date
) -> dict[str, Any]:
    chart = common.Chart(db, company_id)
    ids = chart.expand([account_id])
    side = chart.side_of([account_id])
    opening = sum(
        common.signed(side, int(r.d), int(r.c))
        for r in _openings(db, company_id, ids, date_from, None, None)
    )
    lines = _movements(db, company_id, ids, date_from, date_to, None, None)
    rows, closing = _running(side, opening, lines)
    return {"account": chart.ref(account_id), "opening": opening, "rows": rows, "closing": closing}


def subsidiary_ledger(
    db: Session,
    company_id: uuid.UUID,
    account_id: uuid.UUID,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    date_from: date,
    date_to: date,
) -> dict[str, Any]:
    chart = common.Chart(db, company_id)
    ids = chart.expand([account_id])
    side = chart.side_of([account_id])
    Key = tuple[str | None, uuid.UUID | None]
    openings: dict[Key, int] = defaultdict(int)
    for r in _openings(db, company_id, ids, date_from, party_kind, party_id):
        key = (r.party_kind, r.party_id) if r.party_id is not None else (None, None)
        openings[key] += common.signed(side, int(r.d), int(r.c))
    lines_by: dict[Key, list[Any]] = defaultdict(list)
    for r in _movements(db, company_id, ids, date_from, date_to, party_kind, party_id):
        key = (r.party_kind, r.party_id) if r.party_id is not None else (None, None)
        lines_by[key].append(r)
    keys = set(openings) | set(lines_by)
    if party_id is not None:
        keys = {(party_kind, party_id)}
    names = display.party_names(db, company_id, {k for k in keys if k[1] is not None})  # type: ignore[misc]
    groups = []
    for key in keys:
        opening = openings.get(key, 0)
        lines = lines_by.get(key, [])
        if party_id is None and opening == 0 and not lines:
            continue
        rows, closing = _running(side, opening, lines)
        groups.append(
            {
                "party_kind": key[0],
                "party_id": str(key[1]) if key[1] is not None else None,
                "party_name": names.get(key, "") if key[1] is not None else NO_PARTY,
                "opening": opening,
                "rows": rows,
                "closing": closing,
            }
        )
    groups.sort(key=lambda g: (g["party_id"] is None, g["party_name"], g["party_id"] or ""))
    return {"account": chart.ref(account_id), "groups": groups}


# --- 試算表 -----------------------------------------------------------------------------------


def trial_balance(
    db: Session,
    company_id: uuid.UUID,
    period_from: str,
    period_to: str,
    *,
    basis: Basis,
    include_adjustments: bool = True,
) -> dict[str, Any]:
    cal, chart = common.Calendar(db, company_id), common.Chart(db, company_id)
    end = cal.end_period(period_to, include_adjustments)
    excluded = cal.excluded(period_from, period_to, include_adjustments)
    lo, hi = cal.key(period_from), cal.key(end)
    first = cal.first_period()
    if basis == MOVEMENT:
        opening_data = common.sums(db, company_id, cal.periods(None, lo - 1))
        move_data = common.sums(db, company_id, cal.periods(lo, hi, excluded))
        opening_segments = [(first, cal.before(period_from))] if cal.key(first) < lo else []
        move_segments = cal.segments(period_from, end, excluded)
    else:
        opening_data = {}
        move_data = common.sums(db, company_id, cal.periods(None, hi, excluded))
        opening_segments = []
        move_segments = cal.segments(min(first, period_from, key=cal.key), end, excluded)
    closing_segments = opening_segments + move_segments

    rows = []
    for aid in chart.order():
        ids = [aid]
        od, oc = common.total(chart, opening_data, ids)
        md, mc = common.total(chart, move_data, ids)
        if not (od or oc or md or mc):
            continue
        side = chart.side_of(ids)
        opening = common.signed(side, od, oc)
        if basis == MOVEMENT:
            closing = opening + common.signed(side, md, mc)
        else:
            closing = common.signed(side, md, mc)
        drill = {
            "debit": common.entries(ids, move_segments),
            "credit": common.entries(ids, move_segments),
            "closing": common.entries(ids, closing_segments),
        }
        if basis == MOVEMENT:
            drill["opening"] = common.entries(ids, opening_segments)
        rows.append(
            {
                "account": chart.ref(aid),
                "opening": opening if basis == MOVEMENT else None,
                "debit": md,
                "credit": mc,
                "closing": closing,
                "drill": drill,
            }
        )
    # 合計只加每個科目自己的金額（上層科目的列是下層的加總，不重複計算）
    totals = {
        "debit": sum(d for d, _ in move_data.values()),
        "credit": sum(c for _, c in move_data.values()),
    }
    balanced = totals["debit"] == totals["credit"]
    if not balanced:
        _log.error(
            "試算不平衡：公司 %s 期間 %s–%s（%s）借 %s、貸 %s",
            company_id,
            period_from,
            end,
            basis,
            totals["debit"],
            totals["credit"],
        )
    return {
        "basis": basis,
        "period_from": period_from,
        "period_to": end,
        "period_label": cal.range_label(period_from, end),
        "rows": rows,
        "totals": totals,
        "balanced": balanced,
    }
