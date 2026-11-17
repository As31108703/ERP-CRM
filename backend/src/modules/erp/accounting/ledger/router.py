"""帳簿、報表、追查與老闆看板的 HTTP 路由（`/api/v1/accounting/…`），只在正式模式掛上。

帳簿與報表要 `accounting:read`；老闆看板要 `arap:read`（看得到哪些數字由權限決定）。
帳簿與四張報表都可以加 `format=xlsx|pdf` 下載同樣條件的檔案（沒有 `format` 是 JSON）。

- 帳簿（日期 `YYYY-MM-DD`）：`GET /books/journal?from=&to=`、
  `/books/general?account_id=&from=&to=`、
  `/books/subsidiary?account_id=[&party_kind=&party_id=]&from=&to=` →
  `{title, period_label, columns: [{key, label, numeric, link?}], rows: [{voucher_id, cells}]}`；
  期初、期末與合計是後端加的列（`voucher_id: null`）；明細分類帳沒有指定往來對象時依往來對象
  分組，每組各有期初、期末列。
- 報表（期間 `YYYYMM`，決算調整期 `yyyy13`）：`GET /reports/trial-balance?from=&to=&basis=`、
  `/reports/income?from=&to=&compare_last_year=&include_adjustments=`、
  `/reports/balance-sheet?as_of=&include_adjustments=`、`/reports/equity?fiscal_year=` →
  `{title, period_label, columns, rows: [{key, label, level, kind, cells, drills?}], balanced?,
  check?}`。這是 HTTP 的輸出形狀；Python 的 `books.trial_balance`、`statements.*` 保留計畫的
  回傳值（月結與歸檔用），這裡轉換。`drills[欄位]` 一律是追查條件的清單。
- 追查：`GET /reports/drill?account_ids=<id>,<id>&from=YYYYMM&to=YYYYMM[&party_kind=&party_id=]`
  → `{columns, rows: [{voucher_id, cells}]}`，有 `summary`（傳票摘要）欄；`amount` 是這組科目在
  那張傳票的淨額，方向與報表上的數字相同（`common.Chart.side_of`）。
- 老闆看板：`GET /dashboard` → 見 `dashboard`；沒有權限看的數字整個不出現。
"""

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.ledger import books, common, dashboard, export, statements
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.periods import period_of
from src.modules.erp.common import master, routes
from src.platform import commands, permissions
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "accounting"
READ = "accounting:read"
ARAP_READ = "arap:read"
PARTY_KINDS = ("customer", "supplier", "channel")

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(READ))
Format = Query(None, alias="format")
From = Query(None, alias="from")


# --- 查詢參數 ---------------------------------------------------------------------------------


def _ready(ctx: CommandContext) -> uuid.UUID:
    master.require_module(ctx, MODULE)
    return ctx.require_workspace().id


def _invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


def _date(value: str | None, default: date) -> date:
    if value is None or value == "":
        return default
    return routes.parse_date(value, "query_invalid", "查詢條件不正確")


def _dates(ctx: CommandContext, start: str | None, end: str | None) -> tuple[date, date]:
    today = _today(ctx)
    d_from = _date(start, today.replace(day=1))
    d_to = _date(end, today)
    if d_from > d_to:
        raise _invalid()
    return d_from, d_to


def _period(value: str | None) -> str:
    if not common.valid_period(value):
        raise _invalid()
    return str(value)


def _period_range(cal: common.Calendar, start: str | None, end: str | None) -> tuple[str, str]:
    p_from, p_to = _period(start), _period(end)
    if cal.key(p_from) > cal.key(p_to):
        raise _invalid()
    return p_from, p_to


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    if value not in ("true", "false"):
        raise _invalid()
    return value == "true"


def _uuid(value: str | None) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise _invalid() from None


def _account(chart: common.Chart, value: str | None) -> uuid.UUID:
    if value is None or value == "":
        raise _invalid()
    account_id = _uuid(value)
    if chart.get(account_id) is None:
        raise arap_common.record_missing("科目")
    return account_id


def _party(
    ctx: CommandContext, company_id: uuid.UUID, kind: str | None, value: str | None
) -> tuple[str | None, uuid.UUID | None]:
    if not kind and not value:
        return None, None
    if kind not in PARTY_KINDS or not value:
        raise _invalid()
    pid = _uuid(value)
    if voucher_service.party_kind_of(ctx.db, company_id, pid) != kind:
        raise arap_common.record_missing("往來對象")
    return kind, pid


def _col(key: str, label: str, numeric: bool = False, link: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"key": key, "label": label, "numeric": numeric}
    if link:
        out["link"] = True
    return out


# --- 帳簿 -------------------------------------------------------------------------------------

_MOVE_COLUMNS = [
    _col("date", "日期"),
    _col("doc_no", "傳票號碼", link=True),
    _col("summary", "摘要"),
    _col("debit", "借方", True),
    _col("credit", "貸方", True),
    _col("balance", "餘額", True),
]


def _date_label(d_from: date, d_to: date) -> str:
    return f"{d_from.isoformat()} 至 {d_to.isoformat()}"


def _ledger_rows(prefix: str, opening: int, rows: list[dict[str, Any]], closing: int) -> list:
    out: list[dict[str, Any]] = [
        {"voucher_id": None, "cells": {"summary": f"{prefix}期初餘額", "balance": opening}}
    ]
    for r in rows:
        out.append(
            {
                "voucher_id": r["voucher_id"],
                "cells": {k: r[k] for k in ("date", "doc_no", "summary", "debit", "credit")}
                | {"balance": r["balance"]},
            }
        )
    out.append(
        {
            "voucher_id": None,
            "cells": {
                "summary": f"{prefix}期末餘額",
                "debit": sum(r["debit"] for r in rows),
                "credit": sum(r["credit"] for r in rows),
                "balance": closing,
            },
        }
    )
    return out


@router.get("/books/journal", dependencies=[Gate])
def journal(
    ctx: CommandContext = Read,
    from_: str | None = From,
    to: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    d_from, d_to = _dates(ctx, from_, to)
    lines = books.journal(ctx.db, company_id, d_from, d_to)
    rows = []
    for r in lines:
        account = f"{r['account']['code']} {r['account']['name']}"
        if r["party_name"]:
            account += f"（{r['party_name']}）"
        cells: dict[str, Any] = {"account": account, "debit": r["debit"], "credit": r["credit"]}
        if r["first"]:
            cells |= {"date": r["date"], "doc_no": r["doc_no"], "summary": r["summary"]}
        elif r["memo"]:
            cells["summary"] = r["memo"]
        rows.append({"voucher_id": r["voucher_id"], "cells": cells})
    rows.append(
        {
            "voucher_id": None,
            "cells": {
                "summary": "合計",
                "debit": sum(r["debit"] for r in lines),
                "credit": sum(r["credit"] for r in lines),
            },
        }
    )
    out = {
        "title": "日記簿",
        "period_label": _date_label(d_from, d_to),
        "columns": [
            _col("date", "日期"),
            _col("doc_no", "傳票號碼", link=True),
            _col("summary", "摘要"),
            _col("account", "科目"),
            _col("debit", "借方", True),
            _col("credit", "貸方", True),
        ],
        "rows": rows,
    }
    return export.respond(ctx, "journal", out, kind)


@router.get("/books/general", dependencies=[Gate])
def general(
    ctx: CommandContext = Read,
    account_id: str | None = None,
    from_: str | None = From,
    to: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    aid = _account(common.Chart(ctx.db, company_id), account_id)
    d_from, d_to = _dates(ctx, from_, to)
    data = books.general_ledger(ctx.db, company_id, aid, d_from, d_to)
    account = data["account"]
    out = {
        "title": f"總分類帳—{account['code']} {account['name']}",
        "period_label": _date_label(d_from, d_to),
        "columns": _MOVE_COLUMNS,
        "rows": _ledger_rows("", data["opening"], data["rows"], data["closing"]),
    }
    return export.respond(ctx, "general-ledger", out, kind)


@router.get("/books/subsidiary", dependencies=[Gate])
def subsidiary(
    ctx: CommandContext = Read,
    account_id: str | None = None,
    party_kind: str | None = None,
    party_id: str | None = None,
    from_: str | None = From,
    to: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    aid = _account(common.Chart(ctx.db, company_id), account_id)
    pk, pid = _party(ctx, company_id, party_kind, party_id)
    d_from, d_to = _dates(ctx, from_, to)
    data = books.subsidiary_ledger(ctx.db, company_id, aid, pk, pid, d_from, d_to)
    groups = data["groups"]
    by_party = len(groups) > 1 or any(g["party_id"] is not None for g in groups)
    rows: list[dict[str, Any]] = []
    for g in groups:
        prefix = f"{g['party_name']}　" if by_party else ""
        rows += _ledger_rows(prefix, g["opening"], g["rows"], g["closing"])
    account = data["account"]
    out = {
        "title": f"明細分類帳—{account['code']} {account['name']}",
        "period_label": _date_label(d_from, d_to),
        "columns": _MOVE_COLUMNS,
        "rows": rows,
    }
    return export.respond(ctx, "subsidiary-ledger", out, kind)


# --- 報表 -------------------------------------------------------------------------------------


def _report_row(
    key: str,
    label: str,
    level: int,
    kind: str,
    cells: dict[str, Any],
    drills: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"key": key, "label": label, "level": level, "kind": kind}
    row["cells"] = cells
    present = {k: v for k, v in (drills or {}).items() if v and k in cells}
    if present:
        row["drills"] = present
    return row


@router.get("/reports/trial-balance", dependencies=[Gate])
def trial_balance(
    ctx: CommandContext = Read,
    from_: str | None = From,
    to: str | None = None,
    basis: str | None = None,
    include_adjustments: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    p_from, p_to = _period_range(common.Calendar(ctx.db, company_id), from_, to)
    how = basis or books.MOVEMENT
    if how not in books.BASIS_LABELS:
        raise _invalid()
    data = books.trial_balance(
        ctx.db,
        company_id,
        p_from,
        p_to,
        basis=how,  # type: ignore[arg-type]
        include_adjustments=_bool(include_adjustments, True),
    )
    movement = how == books.MOVEMENT
    columns = [_col("label", "科目")]
    if movement:
        columns.append(_col("opening", "期初餘額", True))
    columns += [
        _col("debit", "借方" if movement else "借方累計", True),
        _col("credit", "貸方" if movement else "貸方累計", True),
        _col("closing", "期末餘額", True),
    ]
    keys = [c["key"] for c in columns[1:]]
    rows = []
    for r in data["rows"]:
        a = r["account"]
        rows.append(
            _report_row(
                a["id"],
                f"{a['code']} {a['name']}",
                a["level"],
                "line" if a["postable"] else "subtotal",
                {k: r[k] for k in keys},
                r["drill"],
            )
        )
    totals = data["totals"]
    rows.append(
        _report_row(
            "total",
            "合計",
            0,
            "total",
            {k: totals.get(k) for k in keys},
        )
    )
    out = {
        "title": f"試算表（{books.BASIS_LABELS[how]}）",
        "period_label": data["period_label"],
        "columns": columns,
        "rows": rows,
        "balanced": data["balanced"],
    }
    return export.respond(ctx, "trial-balance", out, kind)


def _figure_cells(fig: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {k: fig.get(k) for k in keys}


@router.get("/reports/income", dependencies=[Gate])
def income(
    ctx: CommandContext = Read,
    from_: str | None = From,
    to: str | None = None,
    compare_last_year: str | None = None,
    include_adjustments: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    p_from, p_to = _period_range(common.Calendar(ctx.db, company_id), from_, to)
    compare = _bool(compare_last_year, False)
    data = statements.income_statement(
        ctx.db,
        company_id,
        period_from=p_from,
        period_to=p_to,
        compare_last_year=compare,
        include_adjustments=_bool(include_adjustments, True),
    )
    columns = [_col("label", "項目"), _col("amount", "本期金額", True)]
    if compare:
        columns.append(_col("last_year", f"去年同期（{data['last_year_label']}）", True))
    keys = [c["key"] for c in columns[1:]]
    rows = []
    for s in data["sections"]:
        if s["kind"] != "group":
            rows.append(
                _report_row(s["key"], s["label"], 0, s["kind"], _figure_cells(s, keys), s["drill"])
            )
            continue
        rows.append(_report_row(s["key"], s["label"], 0, "section", dict.fromkeys(keys)))
        for line in s["lines"]:
            rows.append(
                _report_row(
                    line["account"]["id"],
                    line["label"],
                    1,
                    "line",
                    _figure_cells(line, keys),
                    line["drill"],
                )
            )
        t = s["total"]
        rows.append(
            _report_row(
                f"{s['key']}_total", t["label"], 0, "subtotal", _figure_cells(t, keys), t["drill"]
            )
        )
    out = {
        "title": "損益表",
        "period_label": data["period_label"],
        "columns": columns,
        "rows": rows,
    }
    return export.respond(ctx, "income-statement", out, kind)


@router.get("/reports/balance-sheet", dependencies=[Gate])
def balance_sheet(
    ctx: CommandContext = Read,
    as_of: str | None = None,
    include_adjustments: str | None = None,
    fmt: str | None = Format,
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    data = statements.balance_sheet(
        ctx.db,
        company_id,
        _period(as_of),
        include_adjustments=_bool(include_adjustments, True),
    )
    rows = []
    for key, label, total_label, total_kind in (
        ("assets", "資產", "資產合計", "total"),
        ("liabilities", "負債", "負債合計", "subtotal"),
        ("equity", "權益", "權益合計", "subtotal"),
    ):
        part = data[key]
        rows.append(_report_row(key, label, 0, "section", {"amount": None}))
        for line in part["lines"]:
            line_key = line["account"]["id"] if "account" in line else line["key"]
            rows.append(
                _report_row(
                    line_key, line["label"], 1, "line", {"amount": line["amount"]}, line["drill"]
                )
            )
        t = part["total"]
        rows.append(
            _report_row(
                f"{key}_total", total_label, 0, total_kind, {"amount": t["amount"]}, t["drill"]
            )
        )
    le = data["liabilities_equity"]
    rows.append(
        _report_row(
            "liabilities_equity_total",
            "負債及權益合計",
            0,
            "total",
            {"amount": le["amount"]},
            le["drill"],
        )
    )
    out = {
        "title": "資產負債表",
        "period_label": data["period_label"],
        "columns": [_col("label", "項目"), _col("amount", "金額", True)],
        "rows": rows,
        "check": data["check"],
    }
    return export.respond(ctx, "balance-sheet", out, kind)


@router.get("/reports/equity", dependencies=[Gate])
def equity(
    ctx: CommandContext = Read, fiscal_year: str | None = None, fmt: str | None = Format
) -> Any:
    company_id = _ready(ctx)
    kind = export.parse_format(fmt)
    if fiscal_year is None or fiscal_year == "":
        year = common.Calendar(ctx.db, company_id).fiscal_year(period_of(_today(ctx)))
    elif len(fiscal_year) == 4 and fiscal_year.isascii() and fiscal_year.isdigit():
        year = int(fiscal_year)
    else:
        raise _invalid()
    if year < common.MIN_YEAR:
        raise _invalid()
    data = statements.equity_changes(ctx.db, company_id, year)
    keys = ["opening", "change", "closing"]
    rows = []
    for r in data["rows"]:
        key = r["account"]["id"] if "account" in r else r["key"]
        rows.append(_report_row(key, r["label"], 0, "line", {k: r[k] for k in keys}, r["drill"]))
    t = data["total"]
    rows.append(_report_row("total", "權益合計", 0, "total", {k: t[k] for k in keys}, t["drill"]))
    out = {
        "title": "權益變動表",
        "period_label": data["period_label"],
        "columns": [
            _col("label", "項目"),
            _col("opening", "期初餘額", True),
            _col("change", "本期增減", True),
            _col("closing", "期末餘額", True),
        ],
        "rows": rows,
    }
    return export.respond(ctx, "equity-changes", out, kind)


@router.get("/reports/drill", dependencies=[Gate])
def drill(
    ctx: CommandContext = Read,
    account_ids: str | None = None,
    from_: str | None = From,
    to: str | None = None,
    party_kind: str | None = None,
    party_id: str | None = None,
) -> dict[str, Any]:
    company_id = _ready(ctx)
    if not account_ids:
        raise _invalid()
    chart, cal = common.Chart(ctx.db, company_id), common.Calendar(ctx.db, company_id)
    ids = [_account(chart, part) for part in account_ids.split(",")]
    p_from, p_to = _period_range(cal, from_, to)
    pk, pid = _party(ctx, company_id, party_kind, party_id)
    rows = common.drill(
        ctx.db, company_id, ids, p_from, p_to, party_kind=pk, party_id=pid, cal=cal, chart=chart
    )
    keys = ("date", "doc_no", "summary", "debit", "credit", "amount")
    return {
        "columns": [
            _col("summary", "摘要"),
            _col("date", "日期"),
            _col("doc_no", "傳票號碼", link=True),
            _col("debit", "借方", True),
            _col("credit", "貸方", True),
            _col("amount", "金額", True),
        ],
        "rows": [{"voucher_id": r["voucher_id"], "cells": {k: r[k] for k in keys}} for r in rows],
    }


# --- 老闆看板 ---------------------------------------------------------------------------------


@router.get("/dashboard", dependencies=[Gate])
def read_dashboard(ctx: CommandContext = Depends(company_read(ARAP_READ))) -> dict[str, Any]:
    company_id = _ready(ctx)
    keys: list[str] = []
    if permissions.has(ctx.roles, READ):
        keys += [dashboard.REVENUE_MONTH, dashboard.GROSS_MARGIN, dashboard.CASH_AND_BANK]
    keys.append(dashboard.RECEIVABLE)
    if arap_common.sees_suppliers(ctx):
        keys.append(dashboard.PAYABLE)
    return dashboard.overview(ctx.db, company_id, _today(ctx), keys=tuple(keys))
