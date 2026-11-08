"""損益表、資產負債表、權益變動表（`accounting:read`）。

一律由 `acc_balance` 依期間範圍彙總（扣掉年結的結帳傳票，見 `_sums`），並依科目樹向上加總
（`common`）；每個數字附追查條件
`drill`（條件清單：一個數字可能由幾組科目與期間組成，各組加總等於該數字）。

- `income_statement(db, company_id, *, period_from, period_to, compare_last_year,
  include_adjustments)` → `{period_from, period_to, period_label, compare, sections, net_income}`：
  多站式。段落 `kind="group"`（營業收入、營業成本、營業費用、營業外收益及費損、所得稅費用）有
  `lines`（每個有金額的科目）與 `total`；`kind="subtotal"`／`"total"` 是營業毛利、營業淨利、
  稅前淨利、本期淨利。科目的金額依它的正常餘額方向；方向與段落相反的科目（例如營業收入中的
  銷貨退回、折讓）名稱前加「減：」，段落合計扣掉它。`compare_last_year` 時每個數字另有
  `last_year`（前一年同月份）。
- `balance_sheet(db, company_id, as_of_period, *, include_adjustments)` →
  `{period_to, period_label, assets, liabilities, equity, liabilities_equity, check}`：截至
  `as_of_period` 的累計餘額。權益中「本期損益」＝本會計年度至今的損益（加上本期損益科目自己的
  餘額）；「累積盈虧」含以前年度還沒年結的損益；所以資產一定等於負債加權益（`check`）。
- `equity_changes(db, company_id, fiscal_year)` → `{fiscal_year, period_label, rows, total}`：
  依權益類科目的期初、本期增減、期末（含該年度的決算調整期）；累積盈虧與本期損益的處理同上。
"""

import uuid
from typing import Any

from sqlmodel import Session

from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.ledger import common

LESS = "減："
RETAINED_LABEL = "累積盈虧"
CURRENT_PL_LABEL = "本期損益"

# 多站式損益表：（鍵、名稱、類別、合計名稱）；類別只有一個的是段落，多個的是小計
_INCOME_STEPS: tuple[tuple[str, str, tuple[str, ...], str | None], ...] = (
    ("revenue", "營業收入", (roles.REVENUE,), "營業收入淨額"),
    ("cost", "營業成本", (roles.COST,), "營業成本合計"),
    ("gross_profit", "營業毛利", (roles.REVENUE, roles.COST), None),
    ("expense", "營業費用", (roles.EXPENSE,), "營業費用合計"),
    ("operating_income", "營業淨利", (roles.REVENUE, roles.COST, roles.EXPENSE), None),
    ("non_operating", "營業外收益及費損", (roles.NON_OPERATING,), "營業外收益及費損淨額"),
    ("pretax_income", "稅前淨利", common.PL_CATEGORIES[:4], None),
    ("income_tax", "所得稅費用", (roles.INCOME_TAX,), "所得稅費用合計"),
    ("net_income", "本期淨利", common.PL_CATEGORIES, None),
)


def _sums(db: Session, company_id: uuid.UUID, periods: list[str]) -> common.Sums:
    """財務報表一律不含年結的結帳傳票（與它們的沖回）：損益是結帳前的金額，以前年度已結轉的
    損益由「累積盈虧＝保留盈餘科目＋以前年度損益」重新組成，金額與含結帳傳票時相同，所以資產
    仍等於負債加權益。追查也不含結帳傳票（`common.drill`）。"""
    return common.sums(db, company_id, periods, without_closing=True)


def _entries(account_ids: list[uuid.UUID], segments: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """追查條件。單獨查一個決算調整期的追查會列出結帳傳票（`common.drill`），與不含結帳傳票的
    報表數字對不上；只有起訖都是 `yyyy13` 時才會這樣（例如 `from=202613`），那時不提供追查。"""
    if any(f == t and common.is_adjustment(f) for f, t in segments):
        return []
    return common.entries(account_ids, segments)


class _Range:
    """一段報表期間：資料與追查用的區段。"""

    def __init__(
        self,
        db: Session,
        company_id: uuid.UUID,
        cal: common.Calendar,
        period_from: str,
        period_to: str,
        include_adjustments: bool,
    ) -> None:
        self.period_from = period_from
        self.period_to = cal.end_period(period_to, include_adjustments)
        excluded = cal.excluded(period_from, period_to, include_adjustments)
        lo, hi = cal.key(period_from), cal.key(self.period_to)
        self.data = _sums(db, company_id, cal.periods(lo, hi, excluded))
        self.segments = cal.segments(period_from, self.period_to, excluded)


def _shift_year(period: str) -> str:
    return f"{int(period[:4]) - 1:04d}{period[4:]}"


def _leaf_lines(
    chart: common.Chart, categories: tuple[str, ...], datasets: list[common.Sums]
) -> list[uuid.UUID]:
    """這些類別中沒有下層、在任一組資料有金額的科目（依科目樹順序）。"""
    out = []
    for aid in chart.order():
        row = chart.by_id[aid]
        if row.category not in categories or chart.children.get(aid):
            continue
        if any(any(data.get(aid, (0, 0))) for data in datasets):
            out.append(aid)
    return out


def _line_label(chart: common.Chart, account_id: uuid.UUID, section_side: str) -> str:
    row = chart.by_id[account_id]
    prefix = LESS if row.normal_side != section_side else ""
    return f"{prefix}{chart.label(account_id)}"


def income_statement(
    db: Session,
    company_id: uuid.UUID,
    *,
    period_from: str,
    period_to: str,
    compare_last_year: bool,
    include_adjustments: bool,
) -> dict[str, Any]:
    cal, chart = common.Calendar(db, company_id), common.Chart(db, company_id)
    current = _Range(db, company_id, cal, period_from, period_to, include_adjustments)
    columns: dict[str, _Range] = {"amount": current}
    if compare_last_year:
        columns["last_year"] = _Range(
            db,
            company_id,
            cal,
            _shift_year(period_from),
            _shift_year(period_to),
            include_adjustments,
        )

    def figure(ids: list[uuid.UUID]) -> dict[str, Any]:
        out: dict[str, Any] = {k: common.amount(chart, r.data, ids) for k, r in columns.items()}
        out["drill"] = {k: _entries(ids, r.segments) for k, r in columns.items()}
        return out

    sections: list[dict[str, Any]] = []
    for key, label, categories, total_label in _INCOME_STEPS:
        roots = chart.roots(*categories)
        if total_label is None:
            kind = "total" if key == "net_income" else "subtotal"
            sections.append({"key": key, "label": label, "kind": kind, **figure(roots)})
            continue
        side = chart.side_of(roots)
        lines = [
            {
                "account": chart.ref(aid),
                "label": _line_label(chart, aid, side),
                **figure([aid]),
            }
            for aid in _leaf_lines(chart, categories, [r.data for r in columns.values()])
        ]
        sections.append(
            {
                "key": key,
                "label": label,
                "kind": "group",
                "lines": lines,
                "total": {"label": total_label, **figure(roots)},
            }
        )
    net = sections[-1]
    out: dict[str, Any] = {
        "period_from": period_from,
        "period_to": current.period_to,
        "period_label": cal.range_label(period_from, current.period_to),
        "compare": compare_last_year,
        "sections": sections,
        "net_income": net["amount"],
    }
    if compare_last_year:
        last = columns["last_year"]
        out["last_year_label"] = cal.range_label(last.period_from, last.period_to)
        out["net_income_last_year"] = net["last_year"]
    return out


# --- 資產負債表 -------------------------------------------------------------------------------


def _role_or_none(db: Session, company_id: uuid.UUID, role: str) -> uuid.UUID | None:
    return coa.role_map(db, company_id).get(role)


def balance_sheet(
    db: Session, company_id: uuid.UUID, as_of_period: str, *, include_adjustments: bool
) -> dict[str, Any]:
    cal, chart = common.Calendar(db, company_id), common.Chart(db, company_id)
    end = cal.end_period(as_of_period, include_adjustments)
    excluded = cal.excluded(as_of_period, as_of_period, include_adjustments)
    year_start = cal.year_start(cal.fiscal_year(as_of_period))
    first = cal.first_period()
    hi, start_key = cal.key(end), cal.key(year_start)
    data = _sums(db, company_id, cal.periods(None, hi, excluded))
    prior = _sums(db, company_id, cal.periods(None, start_key - 1))
    current = _sums(db, company_id, cal.periods(start_key, hi, excluded))
    all_seg = cal.segments(min(first, end, key=cal.key), end, excluded)
    prior_seg = [(first, cal.before(year_start))] if cal.key(first) < start_key else []
    current_seg = cal.segments(year_start, end, excluded)
    pl_roots = chart.roots(*common.PL_CATEGORIES)

    def section(category: str, extra: dict[uuid.UUID, list[tuple[int, list]]]) -> dict[str, Any]:
        roots = chart.roots(category)
        side = chart.side_of(roots)
        lines = []
        ids = _leaf_lines(chart, (category,), [data])
        ids += [aid for aid in extra if aid not in ids and aid in chart.by_id]
        for aid in ids:
            value = common.amount(chart, data, [aid])
            drill = _entries([aid], all_seg)
            for add, add_drill in extra.get(aid, []):
                value += add
                drill += add_drill
            if value == 0 and not any(data.get(aid, (0, 0))):
                continue
            lines.append(
                {
                    "account": chart.ref(aid),
                    "label": _line_label(chart, aid, side),
                    "amount": value,
                    "drill": {"amount": drill},
                }
            )
        total = common.amount(chart, data, roots)
        drill = _entries(roots, all_seg)
        for adds in extra.values():
            for add, _ in adds:
                total += add
        return {"lines": lines, "total": {"amount": total, "drill": {"amount": drill}}}

    prior_pl = common.amount(chart, prior, pl_roots)
    current_pl = common.amount(chart, current, pl_roots)
    extra, synthetic = _pl_lines(
        db,
        company_id,
        (prior_pl, _entries(pl_roots, prior_seg)),
        (current_pl, _entries(pl_roots, current_seg)),
    )
    assets = section(roles.ASSET, {})
    liabilities = section(roles.LIABILITY, {})
    equity = section(roles.EQUITY, extra)
    for key, label, value, drill in synthetic:
        equity["lines"].append(
            {"key": key, "label": label, "amount": value, "drill": {"amount": drill}}
        )
        equity["total"]["amount"] += value
    # 權益合計的追查：權益科目加上全部損益科目（到結束期間，以前年度與本年度一起）
    equity["total"]["drill"]["amount"] += _entries(pl_roots, all_seg)
    le_roots = chart.roots(roles.LIABILITY, roles.EQUITY, *common.PL_CATEGORIES)
    le_total = liabilities["total"]["amount"] + equity["total"]["amount"]
    check = {
        "assets": assets["total"]["amount"],
        "liabilities_equity": le_total,
        "balanced": assets["total"]["amount"] == le_total,
    }
    return {
        "period_to": end,
        "period_label": _as_of_label(cal, as_of_period, end),
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
        "liabilities_equity": {
            "amount": le_total,
            "drill": {"amount": _entries(le_roots, all_seg)},
        },
        "check": check,
    }


def _as_of_label(cal: common.Calendar, as_of: str, end: str) -> str:
    """「2026 年 12 月底」；到年度最後一個月時註明含不含決算調整。"""
    month = cal.year_end_month(cal.fiscal_year(as_of)) if common.is_adjustment(as_of) else as_of
    label = f"{cal.label(month)}底"
    if common.is_adjustment(end):
        return f"{label}（含決算調整）"
    if cal.is_year_end(month):
        return f"{label}（不含決算調整）"
    return label


def _pl_lines(
    db: Session,
    company_id: uuid.UUID,
    prior: tuple[int, list[dict[str, Any]]],
    current: tuple[int, list[dict[str, Any]]],
) -> tuple[dict[uuid.UUID, list[tuple[int, list]]], list[tuple[str, str, int, list]]]:
    """還沒結轉的損益放進權益：以前年度的併入累積盈虧科目、本年度的併入本期損益科目（科目以
    系統角色找）；角色不在任何科目上時另列一行。回傳（併入科目的金額, 另列的行）。"""
    extra: dict[uuid.UUID, list[tuple[int, list]]] = {}
    synthetic: list[tuple[str, str, int, list]] = []
    for role, label, (value, drill) in (
        ("retained_earnings", RETAINED_LABEL, prior),
        ("current_pl", CURRENT_PL_LABEL, current),
    ):
        account_id = _role_or_none(db, company_id, role)
        if account_id is not None:
            extra.setdefault(account_id, []).append((value, drill))
        elif value:
            synthetic.append((role, label, value, drill))
    return extra, synthetic


# --- 權益變動表 -------------------------------------------------------------------------------


def equity_changes(db: Session, company_id: uuid.UUID, fiscal_year: int) -> dict[str, Any]:
    cal, chart = common.Calendar(db, company_id), common.Chart(db, company_id)
    start = cal.year_start(fiscal_year)
    end = f"{fiscal_year:04d}13"
    lo, hi = cal.key(start), cal.key(end)
    first = cal.first_period()
    opening = _sums(db, company_id, cal.periods(None, lo - 1))
    moves = _sums(db, company_id, cal.periods(lo, hi))
    open_seg = [(first, cal.before(start))] if cal.key(first) < lo else []
    move_seg = cal.segments(start, end)
    pl_roots = chart.roots(*common.PL_CATEGORIES)
    equity_roots = chart.roots(roles.EQUITY)

    # 以前年度還沒年結的損益在累積盈虧的期初；本年度的損益是本期損益的本期增減
    prior_pl = common.amount(chart, opening, pl_roots)
    year_pl = common.amount(chart, moves, pl_roots)
    adds: dict[str, dict[str, Any]] = {
        "retained_earnings": {
            "opening": (prior_pl, _entries(pl_roots, open_seg)),
            "change": (0, []),
        },
        "current_pl": {
            "opening": (0, []),
            "change": (year_pl, _entries(pl_roots, move_seg)),
        },
    }
    role_map = coa.role_map(db, company_id)
    by_account = {role_map[r]: v for r, v in adds.items() if r in role_map}

    rows = []
    ids = _leaf_lines(chart, (roles.EQUITY,), [opening, moves])
    ids += [aid for aid in by_account if aid not in ids and aid in chart.by_id]
    for aid in ids:
        extra = by_account.get(aid, {"opening": (0, []), "change": (0, [])})
        o = common.amount(chart, opening, [aid]) + extra["opening"][0]
        c = common.amount(chart, moves, [aid]) + extra["change"][0]
        drill_open = _entries([aid], open_seg) + extra["opening"][1]
        drill_change = _entries([aid], move_seg) + extra["change"][1]
        if not (o or c or any(opening.get(aid, (0, 0))) or any(moves.get(aid, (0, 0)))):
            continue
        rows.append(
            {
                "account": chart.ref(aid),
                "label": chart.label(aid),
                "opening": o,
                "change": c,
                "closing": o + c,
                "drill": {
                    "opening": drill_open,
                    "change": drill_change,
                    "closing": drill_open + drill_change,
                },
            }
        )
    for role, label in (("retained_earnings", RETAINED_LABEL), ("current_pl", CURRENT_PL_LABEL)):
        if role in role_map:
            continue
        o, drill_open = adds[role]["opening"]
        c, drill_change = adds[role]["change"]
        if o or c:
            rows.append(
                {
                    "key": role,
                    "label": label,
                    "opening": o,
                    "change": c,
                    "closing": o + c,
                    "drill": {
                        "opening": drill_open,
                        "change": drill_change,
                        "closing": drill_open + drill_change,
                    },
                }
            )
    total_open = common.amount(chart, opening, equity_roots) + prior_pl
    total_change = common.amount(chart, moves, equity_roots) + year_pl
    drill_open = _entries(equity_roots, open_seg) + _entries(pl_roots, open_seg)
    drill_change = _entries(equity_roots, move_seg) + _entries(pl_roots, move_seg)
    year_from, year_to = cal.year_range(fiscal_year)
    months = cal.range_label(cal.year_start(fiscal_year), cal.year_end_month(fiscal_year))
    return {
        "fiscal_year": fiscal_year,
        "date_from": year_from.isoformat(),
        "date_to": year_to.isoformat(),
        "period_label": f"{fiscal_year} 年度（{months}）",
        "rows": rows,
        "total": {
            "opening": total_open,
            "change": total_change,
            "closing": total_open + total_change,
            "drill": {
                "opening": drill_open,
                "change": drill_change,
                "closing": drill_open + drill_change,
            },
        },
    }
