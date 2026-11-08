"""帳簿與報表共用：期間順序、科目樹、餘額彙總與追查（細部設計 §5.7、§5.9）。

**期間順序**（`Calendar`）：總帳期間是日曆月 `yyyymm` 與決算調整期 `yyyy13`。會計年度不從 1 月
開始時（例如 7 月制），`2026` 年度的決算調整期 `202613` 排在該年度最後一個月 `202606` 之後、
`202607` 之前，所以期間不能用字串比大小。`key(period)` 是可以比大小的序號：日曆月是
`(年 × 12 + 月 − 1) × 2`，決算調整期是它的年度最後一個月的序號加 1。會計年度一律由 Task 1 的
`settings.fiscal_year_of`／`year_range` 推得。

- 報表的期間到某個會計年度的最後一個月、且含決算調整時，結束期間是該年度的 `yyyy13`
  （`end_period`）；
- 不含決算調整（`include_adjustments=False`）時，排除查詢月份所屬各會計年度的 `yyyy13`
  （`excluded`）；之前年度的決算調整已經是歷史帳，照常計入期初；
- 追查條件（`entry`）的 `period_from`／`period_to` 是閉區間，跨過被排除的決算調整期時拆成
  幾段（`segments`）；「從第一個期間起」用公司實際的第一個期間（`first_period`）。

**金額方向**（`side_of`）：一組科目（含全部下層科目）的正常餘額方向都相同時用那個方向；
否則全部同一類別時，資產、營業成本、營業費用、所得稅借減貸，其他類別（負債、權益、營業收入、
營業外收益及費損的淨額）貸減借；跨類別（例如毛利、本期損益）貸減借（賺錢是正數）。
報表的每個數字與追查清單的每一列都用同一個規則，所以追查各組的金額加總等於報表上的數字。
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.periods import PERIOD_RE, period_of
from src.modules.erp.common.settings import opening_date

DEBIT = "debit"
CREDIT = "credit"
# 一組科目跨正常餘額方向時，以借減貸為正的類別（其他類別貸減借）
DEBIT_CATEGORIES = frozenset({roles.ASSET, roles.COST, roles.EXPENSE, roles.INCOME_TAX})
# 損益類（年結之前，餘額屬於權益中的本期損益或累積盈虧）
PL_CATEGORIES = (
    roles.REVENUE,
    roles.COST,
    roles.EXPENSE,
    roles.NON_OPERATING,
    roles.INCOME_TAX,
)


def _month_period(index: int) -> str:
    return f"{index // 12:04d}{index % 12 + 1:02d}"


def _month_index(year: int, month: int) -> int:
    return year * 12 + month - 1


def is_adjustment(period: str) -> bool:
    return period.endswith("13")


# 期間年份的下限（`000012` 這類格式正確但不合理的期間一律不收）
MIN_YEAR = 1900


def valid_period(period: str | None) -> bool:
    return (
        period is not None
        and PERIOD_RE.fullmatch(period) is not None
        and int(period[:4]) >= MIN_YEAR
    )


# 年結的結帳傳票（`kind = "closing"`）與它們的沖回（沿用原傳票的 `source_kind`）
_CLOSING = f"(v.kind = '{messages.CLOSING}' OR v.source_kind = '{messages.CLOSING}')"


class Calendar:
    """一家公司的期間順序（見模組說明）。"""

    def __init__(self, db: Session, company_id: uuid.UUID) -> None:
        self.db = db
        self.company_id = company_id
        self.opening = opening_date(db, company_id)
        rows = db.execute(
            text("SELECT DISTINCT period FROM acc_balance WHERE company_id = :c"),
            {"c": company_id},
        ).scalars()
        self.data_periods: list[str] = list(rows)
        self._keys: dict[str, int] = {}

    # --- 會計年度 ----------------------------------------------------------------------------

    def fiscal_year(self, period: str) -> int:
        if is_adjustment(period):
            return int(period[:4])
        return acc_settings.fiscal_year_of(self.db, self.company_id, _first_day(period))

    def year_range(self, fiscal_year: int) -> tuple[date, date]:
        return acc_settings.year_range(self.db, self.company_id, fiscal_year)

    def year_start(self, fiscal_year: int) -> str:
        return period_of(self.year_range(fiscal_year)[0])

    def year_end_month(self, fiscal_year: int) -> str:
        return period_of(self.year_range(fiscal_year)[1])

    def is_year_end(self, period: str) -> bool:
        return not is_adjustment(period) and self.year_end_month(self.fiscal_year(period)) == period

    # --- 順序 --------------------------------------------------------------------------------

    def key(self, period: str) -> int:
        k = self._keys.get(period)
        if k is None:
            if is_adjustment(period):
                end = self.year_range(int(period[:4]))[1]
                k = _month_index(end.year, end.month) * 2 + 1
            else:
                k = _month_index(int(period[:4]), int(period[4:])) * 2
            self._keys[period] = k
        return k

    def period_at(self, key: int) -> str:
        """序號對應的期間（奇數是那個月所屬年度的決算調整期）。"""
        month = _month_period(key // 2)
        if key % 2 == 0:
            return month
        return f"{self.fiscal_year(month):04d}13"

    def before(self, period: str) -> str:
        """緊接在 `period` 之前的期間（上一個月是年度最後一個月時是決算調整期）。"""
        k = self.key(period) - 1
        if k % 2 == 1 and not self.is_year_end(_month_period(k // 2)):
            k -= 1
        return self.period_at(k)

    def end_period(self, period: str, include_adjustments: bool) -> str:
        """報表的結束期間：到年度最後一個月且含決算調整時，是該年度的 `yyyy13`。"""
        if include_adjustments and self.is_year_end(period):
            return f"{self.fiscal_year(period):04d}13"
        return period

    def excluded(self, period_from: str, period_to: str, include_adjustments: bool) -> set[str]:
        """不含決算調整時，查詢月份所屬各會計年度的 `yyyy13`。"""
        if include_adjustments:
            return set()
        first, last = self.fiscal_year(period_from), self.fiscal_year(period_to)
        return {f"{fy:04d}13" for fy in range(first, last + 1)}

    def isolate_adjustments(self, segments: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """把每個區段中的決算調整期 `yyyy13` 拆成單獨一段（追查只有在單獨查決算調整期時才含
        結帳傳票，見 `drill`）。"""
        out: list[tuple[str, str]] = []
        for start, end in segments:
            lo, hi = self.key(start), self.key(end)
            first, last = self.fiscal_year(start), self.fiscal_year(end)
            cuts = sorted(
                k
                for k in (self.key(f"{fy:04d}13") for fy in range(first, last + 1))
                if lo <= k <= hi
            )
            k = lo
            for cut in cuts:
                if k <= cut - 1:
                    out.append((self.period_at(k), self.period_at(cut - 1)))
                out.append((self.period_at(cut), self.period_at(cut)))
                k = cut + 1
            if k <= hi:
                out.append((self.period_at(k), self.period_at(hi)))
        return out

    def first_period(self) -> str:
        """公司實際的第一個期間：開帳月與有過帳資料的最早期間中較早者。"""
        candidates = [*self.data_periods, period_of(self.opening)]
        return min(candidates, key=self.key)

    def periods(self, lo: int | None, hi: int, excluded: Iterable[str] = ()) -> list[str]:
        """有過帳資料、序號在 `[lo, hi]`（`lo` 為 None 時不限）的期間，排除 `excluded`。"""
        skip = set(excluded)
        return [
            p
            for p in self.data_periods
            if (lo is None or self.key(p) >= lo) and self.key(p) <= hi and p not in skip
        ]

    def segments(
        self, period_from: str, period_to: str, excluded: Iterable[str] = ()
    ) -> list[tuple[str, str]]:
        """`[period_from, period_to]` 去掉被排除的決算調整期後的連續區段。"""
        lo, hi = self.key(period_from), self.key(period_to)
        if lo > hi:
            return []
        cuts = sorted(k for k in (self.key(p) for p in excluded) if lo <= k <= hi)
        out: list[tuple[str, str]] = []
        start = lo
        for cut in cuts:
            if start <= cut - 1:
                out.append((self.period_at(start), self.period_at(cut - 1)))
            start = cut + 1
        if start <= hi:
            out.append((self.period_at(start), self.period_at(hi)))
        return out

    # --- 顯示 --------------------------------------------------------------------------------

    def label(self, period: str) -> str:
        if is_adjustment(period):
            return messages.month_label(period)
        return f"{int(period[:4])} 年 {int(period[4:])} 月"

    def range_label(self, period_from: str, period_to: str) -> str:
        if period_from == period_to:
            return self.label(period_from)
        return f"{self.label(period_from)} 至 {self.label(period_to)}"


def _first_day(period: str) -> date:
    return date(int(period[:4]), int(period[4:6]), 1)


# --- 科目樹 -----------------------------------------------------------------------------------


class Chart:
    """公司的科目（含封存的）與上下層關係。"""

    def __init__(self, db: Session, company_id: uuid.UUID) -> None:
        rows = db.execute(select(AccountRow).where(AccountRow.company_id == company_id)).scalars()
        self.by_id: dict[uuid.UUID, AccountRow] = {r.id: r for r in rows}
        self.children: dict[uuid.UUID | None, list[uuid.UUID]] = defaultdict(list)
        for row in sorted(self.by_id.values(), key=lambda r: r.code):
            parent = row.parent_id if row.parent_id in self.by_id else None
            self.children[parent].append(row.id)
        self._depth: dict[uuid.UUID, int] = {}
        self._order: list[uuid.UUID] = []
        stack = [(rid, 0) for rid in reversed(self.children[None])]
        while stack:
            rid, depth = stack.pop()
            self._depth[rid] = depth
            self._order.append(rid)
            stack.extend((c, depth + 1) for c in reversed(self.children.get(rid, [])))

    def get(self, account_id: uuid.UUID) -> AccountRow | None:
        return self.by_id.get(account_id)

    def order(self) -> list[uuid.UUID]:
        """由上而下、同層依代碼排序的全部科目。"""
        return self._order

    def depth(self, account_id: uuid.UUID) -> int:
        return self._depth.get(account_id, 0)

    def descendants(self, account_id: uuid.UUID) -> list[uuid.UUID]:
        """科目本身與全部下層科目。"""
        out: list[uuid.UUID] = []
        stack = [account_id]
        while stack:
            rid = stack.pop()
            out.append(rid)
            stack.extend(self.children.get(rid, []))
        return out

    def expand(self, account_ids: Iterable[uuid.UUID]) -> list[uuid.UUID]:
        seen: dict[uuid.UUID, None] = {}
        for aid in account_ids:
            for d in self.descendants(aid):
                seen[d] = None
        return list(seen)

    def roots(self, *categories: str) -> list[uuid.UUID]:
        """這些類別最上層的科目（追查一整個類別時用它們，追查時會展開全部下層）。"""
        return [rid for rid in self.children[None] if self.by_id[rid].category in categories]

    def label(self, account_id: uuid.UUID) -> str:
        row = self.by_id[account_id]
        return f"{row.code} {row.name}"

    def ref(self, account_id: uuid.UUID) -> dict[str, Any]:
        row = self.by_id[account_id]
        return {
            "id": str(row.id),
            "code": row.code,
            "name": row.name,
            "category": row.category,
            "normal_side": row.normal_side,
            "level": self.depth(account_id),
            "postable": row.postable,
        }

    def side_of(self, account_ids: Iterable[uuid.UUID]) -> str:
        """一組科目（含下層）的金額方向（見模組說明）。"""
        rows = [self.by_id[a] for a in self.expand(account_ids) if a in self.by_id]
        sides = {r.normal_side for r in rows}
        if len(sides) == 1:
            return sides.pop()
        categories = {r.category for r in rows}
        if len(categories) == 1 and categories.pop() in DEBIT_CATEGORIES:
            return DEBIT
        return CREDIT


def signed(side: str, debit: int, credit: int) -> int:
    return debit - credit if side == DEBIT else credit - debit


# --- 餘額彙總 ---------------------------------------------------------------------------------

Sums = dict[uuid.UUID, tuple[int, int]]


def sums(
    db: Session,
    company_id: uuid.UUID,
    periods: Sequence[str],
    *,
    party_kind: str | None = None,
    party_id: uuid.UUID | None = None,
    without_closing: bool = False,
) -> Sums:
    """各科目在這些期間的借方、貸方合計（`acc_balance`）。`without_closing` 時扣掉年結的結帳
    傳票（與它們的沖回）：財務報表的損益數字是結帳前的金額（`statements`）。"""
    if not periods:
        return {}
    party = ""
    params: dict[str, Any] = {"c": company_id, "p": list(periods)}
    if party_id is not None:
        party = "AND party_kind = :pk AND party_id = :pid"
        params |= {"pk": party_kind, "pid": party_id}
    rows = db.execute(
        text(
            "SELECT account_id, SUM(debit_total) AS d, SUM(credit_total) AS c FROM acc_balance"
            f" WHERE company_id = :c AND period = ANY(:p) {party} GROUP BY account_id"
        ),
        params,
    ).all()
    out = {r.account_id: (int(r.d), int(r.c)) for r in rows}
    if without_closing:
        closing = db.execute(
            text(
                "SELECT l.account_id, SUM(l.debit) AS d, SUM(l.credit) AS c"
                " FROM acc_voucher_line l JOIN acc_voucher v"
                " ON v.company_id = l.company_id AND v.id = l.voucher_id"
                " WHERE l.company_id = :c AND v.status = 'posted' AND v.period = ANY(:p)"
                f" AND {_CLOSING} {party.replace('party_', 'l.party_')} GROUP BY l.account_id"
            ),
            params,
        ).all()
        for r in closing:
            d, c = out.get(r.account_id, (0, 0))
            out[r.account_id] = (d - int(r.d), c - int(r.c))
    return out


_BEFORE_DATE = """
SELECT l.party_kind, l.party_id, SUM(l.debit) AS d, SUM(l.credit) AS c
FROM acc_voucher_line l
JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
WHERE l.company_id = :c AND v.status = 'posted' AND v.period = :m AND v.voucher_date < :s
  AND l.account_id = ANY(:a) {party}
GROUP BY l.party_kind, l.party_id
"""

_BALANCE_BEFORE = """
SELECT party_kind, party_id, SUM(debit_total) AS d, SUM(credit_total) AS c
FROM acc_balance
WHERE company_id = :c AND period = ANY(:p) AND account_id = ANY(:a) {party}
GROUP BY party_kind, party_id
"""

PartySums = dict[tuple[str | None, uuid.UUID | None], tuple[int, int]]


def before_date(
    db: Session,
    cal: Calendar,
    account_ids: list[uuid.UUID],
    d: date,
    *,
    party_kind: str | None = None,
    party_id: uuid.UUID | None = None,
) -> PartySums:
    """傳票日期在 `d` 之前的借貸合計，依往來對象分組。`d` 所在月份之前的整個期間取自
    `acc_balance`（決算調整期的傳票日期是年度最後一天，序號在它的年度最後一個月之後，也落在
    這一段）；`d` 所在月份只讀這個月 `d` 之前的明細，不必掃全部歷史。"""
    month = period_of(d)
    params: dict[str, Any] = {"c": cal.company_id, "a": account_ids}
    party = ""
    if party_id is not None:
        party = "AND party_kind = :pk AND party_id = :pid"
        params |= {"pk": party_kind, "pid": party_id}
    out: PartySums = {}

    def add(rows: Iterable[Any]) -> None:
        for r in rows:
            key = (r.party_kind, r.party_id) if r.party_id is not None else (None, None)
            dd, cc = out.get(key, (0, 0))
            out[key] = (dd + int(r.d), cc + int(r.c))

    whole = cal.periods(None, cal.key(month) - 1)
    if whole and account_ids:
        add(db.execute(text(_BALANCE_BEFORE.format(party=party)), {**params, "p": whole}))
    if account_ids:
        line_party = party.replace("party_", "l.party_")
        add(db.execute(text(_BEFORE_DATE.format(party=line_party)), {**params, "m": month, "s": d}))
    return out


def total(chart: Chart, data: Sums, account_ids: Iterable[uuid.UUID]) -> tuple[int, int]:
    """一組科目（含下層）的借方、貸方合計。"""
    d = c = 0
    for aid in chart.expand(account_ids):
        dd, cc = data.get(aid, (0, 0))
        d += dd
        c += cc
    return d, c


def amount(chart: Chart, data: Sums, account_ids: Sequence[uuid.UUID]) -> int:
    """一組科目（含下層）依 `side_of` 方向的淨額。"""
    return signed(chart.side_of(account_ids), *total(chart, data, account_ids))


# --- 追查 -------------------------------------------------------------------------------------


def entry(
    account_ids: Iterable[uuid.UUID],
    period_from: str,
    period_to: str,
    *,
    party_kind: str | None = None,
    party_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "account_ids": [str(a) for a in account_ids],
        "period_from": period_from,
        "period_to": period_to,
    }
    if party_id is not None:
        out["party_kind"] = party_kind
        out["party_id"] = str(party_id)
    return out


def entries(
    account_ids: Sequence[uuid.UUID], segments: Iterable[tuple[str, str]]
) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    return [entry(account_ids, f, t) for f, t in segments]


_DRILL = """
SELECT v.id, v.voucher_date, v.doc_no, v.summary,
       SUM(l.debit) AS d, SUM(l.credit) AS c
FROM acc_voucher_line l
JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
WHERE l.company_id = :c AND v.status = 'posted' AND v.period = ANY(:p)
  AND l.account_id = ANY(:a) {party}
  {closing}
GROUP BY v.id, v.voucher_date, v.doc_no, v.summary, v.seq
ORDER BY v.voucher_date, v.seq
"""


def drill(
    db: Session,
    company_id: uuid.UUID,
    account_ids: Sequence[uuid.UUID],
    period_from: str,
    period_to: str,
    *,
    party_kind: str | None = None,
    party_id: uuid.UUID | None = None,
    cal: Calendar | None = None,
    chart: Chart | None = None,
) -> list[dict[str, Any]]:
    """組成一個數字的傳票（每張傳票一列）：`debit`、`credit` 是這組科目在該傳票的合計，`amount`
    是依 `side_of` 方向的淨額。

    年結的結帳傳票（與它們的沖回）只有在單獨查一個決算調整期（`period_from == period_to ==
    yyyy13`）時才列出：財務報表的數字不含結帳傳票，它們的追查區段不會單獨是決算調整期；試算表含
    結帳傳票，它的追查把每個決算調整期拆成單獨一段（`Calendar.isolate_adjustments`）。"""
    cal = cal or Calendar(db, company_id)
    chart = chart or Chart(db, company_id)
    periods = cal.periods(cal.key(period_from), cal.key(period_to))
    ids = chart.expand(account_ids)
    if not periods or not ids:
        return []
    side = chart.side_of(account_ids)
    party = ""
    params: dict[str, Any] = {"c": company_id, "p": periods, "a": ids}
    if party_id is not None:
        party = "AND l.party_kind = :pk AND l.party_id = :pid"
        params |= {"pk": party_kind, "pid": party_id}
    with_closing = period_from == period_to and is_adjustment(period_from)
    closing = "" if with_closing else f"AND NOT {_CLOSING}"
    rows = db.execute(text(_DRILL.format(party=party, closing=closing)), params).all()
    return [
        {
            "voucher_id": str(r.id),
            "date": r.voucher_date.isoformat(),
            "doc_no": r.doc_no,
            "summary": r.summary,
            "debit": int(r.d),
            "credit": int(r.c),
            "amount": signed(side, int(r.d), int(r.c)),
        }
        for r in rows
    ]
