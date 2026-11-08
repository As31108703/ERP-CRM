"""庫存報表（子專案 2 §5.7）：存貨明細帳、庫存現況（含週轉率）、呆滯品。XLSX 以 openpyxl 產生。

- `ledger(...)`：依商品（`item_id`）或商品種類（`item_type`，即原物料、製成品明細帳），可再限定
  倉庫與日期；每列是一張單據的一種異動（批號合計），`balance_qty` 是該商品的結存數量（依日期、
  異動順序）。`amount_minor`（存貨金額增減，分）只在有 `cost:read` 時出現，且只有已結算月份有值。
  摘要是單據登記的名稱，作廢的反向異動加「（作廢沖回）」。期初數量依商品分開：`openings` 是
  每項商品的期初（不為 0 的），`opening_qty` 只在依單一商品查詢時有值，依種類查詢時為 null。
- `stock_status(...)`：每項有庫存商品的在庫數量；有 `cost:read` 時另帶最近結算月份的期末金額、
  平均成本與週轉率（銷貨成本 ÷ 平均存貨金額，平均存貨 = (期初 + 期末) ÷ 2）。
- `slow_moving(...)`：在庫數量大於 0、超過 `days` 天沒有銷售出庫（出貨、門市銷售、領料）的商品。
"""

import io
import re
import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import quote

from fastapi import Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from sqlalchemy import text

from src.core import xlsx_text
from src.core.problem import Problem
from src.core.twd import decimal_context
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.settings import opening_date
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing import api, compute
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.bundles import STOCKED_TYPES
from src.platform.context import CommandContext

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
LEDGER_MAX = 20000
REVERSAL = "（作廢沖回）"
# 呆滯品看的「出庫」：賣出或領用（盤虧、報廢、調撥不算有在動）
SALE_OUT = ("shipment", "store_sale", "issue")
_ZERO = Decimal(0)


def _too_many() -> Problem:
    return Problem(422, "range_too_large", "資料太多，請縮小日期範圍或改選單一商品")


def doc_numbers(
    ctx: CommandContext, company_id: uuid.UUID, refs: set[tuple[str, uuid.UUID]]
) -> dict[tuple[str, uuid.UUID], str]:
    """(單據種類, id) → 單號，依單據登記的資料表查詢。"""
    by_kind: dict[str, list[uuid.UUID]] = {}
    for kind, doc_id in refs:
        by_kind.setdefault(kind, []).append(doc_id)
    out: dict[tuple[str, uuid.UUID], str] = {}
    for kind, ids in by_kind.items():
        try:
            table = docs.doc_table(kind)
        except KeyError:
            continue
        rows = ctx.db.execute(
            text(f"SELECT id, doc_no FROM {table.kind} WHERE workspace_id = :c AND id = ANY(:ids)"),
            {"c": company_id, "ids": ids},
        ).all()
        out.update({(kind, r[0]): r[1] for r in rows})
    return out


def _label(kind: str) -> str:
    try:
        return docs.doc_table(kind).label
    except KeyError:
        return kind


def ledger(
    ctx: CommandContext,
    *,
    item_id: uuid.UUID | None,
    warehouse_id: uuid.UUID | None,
    item_type: str | None,
    start: date | None,
    end: date | None,
) -> dict[str, Any]:
    company = ctx.require_workspace()
    since = start or opening_date(ctx.db, company.id)
    where = "m.workspace_id = :c"
    params: dict[str, Any] = {"c": company.id, "s": since}
    if item_id is not None:
        where += " AND m.item_id = :i"
        params["i"] = item_id
    if warehouse_id is not None:
        where += " AND m.warehouse_id = :w"
        params["w"] = warehouse_id
    if item_type is not None:
        where += " AND i.item_type = :t"
        params["t"] = item_type
    join = "JOIN inv_item i ON i.workspace_id = m.workspace_id AND i.id = m.item_id"
    opening = {
        r[0]: Decimal(r[1])
        for r in ctx.db.execute(
            text(
                f"SELECT m.item_id, sum(m.qty) FROM inv_move m {join} "
                f"WHERE {where} AND m.doc_date < :s GROUP BY m.item_id"
            ),
            params,
        ).all()
    }
    period = " AND m.doc_date >= :s"
    if end is not None:
        period += " AND m.doc_date <= :e"
        params["e"] = end
    rows = ctx.db.execute(
        text(
            "SELECT m.item_id, i.code, i.name, m.doc_date, m.doc_kind, m.doc_id, m.move_kind, "
            "m.reverses_move_id IS NOT NULL AS reversal, sum(m.qty), "
            "sum(CASE WHEN m.move_kind = ANY(:valued) THEN m.inflow_value_minor "
            "WHEN m.move_kind = ANY(:costed) THEN sign(m.qty) * m.cost_minor END), min(m.id) "
            f"FROM inv_move m {join} WHERE {where}{period} "
            "GROUP BY m.item_id, i.seq, i.code, i.name, m.doc_date, m.doc_kind, m.doc_id, "
            "m.move_kind, reversal ORDER BY i.seq, m.doc_date, min(m.id) LIMIT :n"
        ),
        {
            **params,
            "valued": list(compute.VALUED),
            "costed": list(compute.COST_WRITTEN),
            "n": LEDGER_MAX + 1,
        },
    ).all()
    if len(rows) > LEDGER_MAX:
        raise _too_many()
    see_cost = can_see_cost(ctx)
    closed = set(api.closed_months(ctx.db, company.id)) if see_cost else set()
    numbers = doc_numbers(ctx, company.id, {(r[4], r[5]) for r in rows})
    balance = dict(opening)
    out: list[dict[str, Any]] = []
    for item, code, name, day, kind, doc_id, _move, reversal, qty, value, _first in rows:
        q = Decimal(qty)
        balance[item] = balance.get(item, _ZERO) + q
        row: dict[str, Any] = {
            "date": day.isoformat(),
            "item_id": str(item),
            "item_code": code,
            "item_name": name,
            "doc_kind": kind,
            "doc_id": str(doc_id),
            "doc_no": numbers.get((kind, doc_id)),
            "summary": _label(kind) + (REVERSAL if reversal else ""),
            "in_qty": format_qty(q) if q > 0 else None,
            "out_qty": format_qty(-q) if q < 0 else None,
            "balance_qty": format_qty(balance[item]),
        }
        if see_cost:
            month_closed = compute.month_of(day) in closed
            row["amount_minor"] = int(value) if month_closed and value is not None else None
        out.append(row)
    item_out = None
    if item_id is not None:
        found = ctx.db.execute(
            text("SELECT code, name FROM inv_item WHERE workspace_id = :c AND id = :i"),
            {"c": company.id, "i": item_id},
        ).first()
        if found is None:
            raise dl.item_missing()
        item_out = {"code": found[0], "name": found[1]}
    # 期初數量是「每項商品」的：只查一項商品時給 `opening_qty`；依商品種類查詢（多項商品）時
    # 不能把不同商品的數量加在一起，`opening_qty` 為 null，改看 `openings` 每項商品的期初
    names = {r[0]: (r[1], r[2]) for r in rows}
    missing = [i for i in opening if i not in names]
    if missing:
        names.update(
            {
                r[0]: (r[1], r[2])
                for r in ctx.db.execute(
                    text(
                        "SELECT id, code, name FROM inv_item "
                        "WHERE workspace_id = :c AND id = ANY(:items)"
                    ),
                    {"c": company.id, "items": missing},
                ).all()
            }
        )
    openings = [
        {
            "item_id": str(i),
            "item_code": names[i][0],
            "item_name": names[i][1],
            "opening_qty": format_qty(q),
        }
        for i, q in sorted(opening.items(), key=lambda kv: (names[kv[0]][0], str(kv[0])))
        if q != 0
    ]
    return {
        "rows": out,
        "opening_qty": (format_qty(opening.get(item_id, _ZERO)) if item_id is not None else None),
        "openings": openings,
        "item": item_out,
        "from": since.isoformat(),
        "to": end.isoformat() if end is not None else None,
    }


def stock_status(ctx: CommandContext) -> dict[str, Any]:
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        text(
            "SELECT i.id, i.code, i.name, i.item_type, i.stock_unit, COALESCE(sum(b.qty), 0) "
            "FROM inv_item i LEFT JOIN inv_balance b "
            "ON b.workspace_id = i.workspace_id AND b.item_id = i.id "
            "WHERE i.workspace_id = :c AND i.item_type = ANY(:types) "
            "GROUP BY i.id, i.seq, i.code, i.name, i.item_type, i.stock_unit, i.archived_at "
            "HAVING i.archived_at IS NULL OR COALESCE(sum(b.qty), 0) <> 0 ORDER BY i.seq"
        ),
        {"c": company.id, "types": sorted(STOCKED_TYPES)},
    ).all()
    see_cost = can_see_cost(ctx)
    month = api.last_closed(ctx.db, company.id) if see_cost else None
    costs: dict[uuid.UUID, Any] = {}
    if month is not None:
        costs = {
            r[0]: r
            for r in ctx.db.execute(
                text(
                    "SELECT item_id, open_value, end_value, avg_unit_cost, sources "
                    "FROM cst_item_cost WHERE workspace_id = :c AND yyyymm = :m"
                ),
                {"c": company.id, "m": month},
            ).all()
        }
    items = []
    for item_id, code, name, item_type, unit, qty in rows:
        row: dict[str, Any] = {
            "item_id": str(item_id),
            "code": code,
            "name": name,
            "item_type": item_type,
            "unit": unit,
            "on_hand": format_qty(Decimal(qty)),
        }
        if see_cost:
            cost = costs.get(item_id)
            row["end_value_minor"] = int(cost[2]) if cost is not None else None
            row["avg_unit_cost"] = compute.fmt_avg(Decimal(cost[3])) if cost is not None else None
            row["turnover"] = _turnover(cost) if cost is not None else None
        items.append(row)
    data: dict[str, Any] = {"items": items}
    if see_cost:
        data["yyyymm"] = month
    return data


def _turnover(cost: Any) -> str | None:
    """銷貨成本 ÷ 平均存貨金額（小數 2 位）；平均存貨為 0 時 None。"""
    _id, open_value, end_value, _avg, sources = cost
    signed = sum(
        int(sources.get(kind, {}).get("value", 0))
        for kind in ("shipment", "store_sale", "store_return", "sales_return")
    )
    with decimal_context():
        average = Decimal(int(open_value) + int(end_value)) / 2
        if average <= 0:
            return None
        ratio = Decimal(-signed) / average
        return str(ratio.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def slow_moving(ctx: CommandContext, days: int) -> dict[str, Any]:
    company = ctx.require_workspace()
    today = dl.today(ctx)
    since = today - timedelta(days=days)
    rows = ctx.db.execute(
        text(
            "SELECT i.id, i.code, i.name, i.stock_unit, s.qty, o.last_out FROM inv_item i "
            "JOIN (SELECT item_id, sum(qty) AS qty FROM inv_balance WHERE workspace_id = :c "
            "GROUP BY item_id) s ON s.item_id = i.id "
            "LEFT JOIN (SELECT item_id, max(doc_date) AS last_out FROM inv_move "
            "WHERE workspace_id = :c AND qty < 0 AND reverses_move_id IS NULL "
            "AND move_kind = ANY(:kinds) GROUP BY item_id) o ON o.item_id = i.id "
            "WHERE i.workspace_id = :c AND s.qty > 0 "
            "AND (o.last_out IS NULL OR o.last_out < :since) ORDER BY i.seq"
        ),
        {"c": company.id, "kinds": list(SALE_OUT), "since": since},
    ).all()
    return {
        "days": days,
        "items": [
            {
                "item_id": str(r[0]),
                "code": r[1],
                "name": r[2],
                "unit": r[3],
                "on_hand": format_qty(Decimal(r[4])),
                "last_out_date": r[5].isoformat() if r[5] is not None else None,
                "idle_days": (today - r[5]).days if r[5] is not None else None,
            }
            for r in rows
        ],
    }


# --- XLSX -------------------------------------------------------------------------------

_FORMAT_RE = re.compile(r"json|xlsx", re.ASCII)


def report_format(value: str | None) -> str:
    """報表的 `format`：沒填是 `json`；不是 `json`、`xlsx` 時 422 query_invalid。"""
    if value is None or value == "":
        return "json"
    if _FORMAT_RE.fullmatch(value) is None:
        raise Problem(422, "query_invalid", "查詢條件不正確")
    return value


def download(content: bytes, ascii_name: str, name: str) -> Response:
    """XLSX 下載回應（`name` 可以是中文檔名）。"""
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    return Response(
        content, media_type=XLSX_MEDIA_TYPE, headers={"Content-Disposition": disposition}
    )


def xlsx(headers: list[str], rows: list[list[Any]]) -> bytes:
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(headers)
    for row in rows:
        # 商品名稱、摘要等文字以 = + - @ 開頭時存成純文字，不會被 Excel 當成公式（T12 review I3）
        sheet.append(
            [
                xlsx_text.guard(WriteOnlyCell(sheet, value=v)) if xlsx_text.risky(v) else v
                for v in row
            ]
        )
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def xlsx_number(value: str | None) -> Any:
    if value is None:
        return None
    d = Decimal(value)
    return int(d) if d == d.to_integral_value() else float(d)


def ledger_xlsx(data: dict[str, Any], *, with_cost: bool) -> bytes:
    headers = ["日期", "商品編號", "商品名稱", "單號", "摘要", "入庫", "出庫", "結存"]
    if with_cost:
        headers.append("金額（元）")
    rows = []
    for r in data["rows"]:
        line = [
            r["date"],
            r["item_code"],
            r["item_name"],
            r["doc_no"],
            r["summary"],
            xlsx_number(r["in_qty"]),
            xlsx_number(r["out_qty"]),
            xlsx_number(r["balance_qty"]),
        ]
        if with_cost:
            amount = r.get("amount_minor")
            line.append(float(Decimal(amount) / 100) if amount is not None else None)
        rows.append(line)
    return xlsx(headers, rows)


def stock_status_xlsx(data: dict[str, Any], *, with_cost: bool) -> bytes:
    headers = ["商品編號", "商品名稱", "種類", "單位", "在庫數量"]
    if with_cost:
        headers += ["期末金額（元）", "平均成本（元）", "週轉率"]
    rows = []
    for r in data["items"]:
        line = [r["code"], r["name"], r["item_type"], r["unit"], xlsx_number(r["on_hand"])]
        if with_cost:
            end = r["end_value_minor"]
            avg = r["avg_unit_cost"]
            line += [
                float(Decimal(end) / 100) if end is not None else None,
                float(Decimal(avg) / 100) if avg is not None else None,
                xlsx_number(r["turnover"]),
            ]
        rows.append(line)
    return xlsx(headers, rows)
