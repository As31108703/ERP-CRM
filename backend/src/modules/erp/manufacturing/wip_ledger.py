"""在製品明細帳（子專案 2 §5.7）：已結算月份每張工單的期初、本月投入（料、工、費、委外）、轉出、
生產損失與期末，資料來自成本結算寫入的 `cst_wo_cost`（沒結算的月份不會出現）。

`ledger(ctx, start, end, work_order_id)` → `{from, to, rows: [{yyyymm, work_order_id, doc_no,
item_id, item_name, open, in, out, loss_minor, end, fg_qty, hours}], footnote}`（`footnote` 是欄位
說明 `FOOTNOTE`，XLSX 最後一列同一句）：`open`、`in`、`out`、`end`
是 `{material, labor, overhead, subcontract}`（分）；依月份、工單單號排序。
`xlsx(data)`：每列一張工單一個月份，金額以元表示，最後一列是欄位說明。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from src.core.problem import Problem
from src.modules.erp.common.qty import format_qty
from src.modules.erp.costing import reports, wo_cost
from src.modules.erp.costing.entity import WoCostRow
from src.modules.erp.manufacturing.wo_entity import WorkOrderRow
from src.platform.context import CommandContext

ROWS_MAX = 20000
SECTIONS = ("open", "in", "out", "end")
SECTION_LABELS = {"open": "期初", "in": "本月投入", "out": "轉出", "end": "期末"}
PART_LABELS = {"material": "料", "labor": "工", "overhead": "費", "subcontract": "委外"}
FOOTNOTE = (
    "金額單位為元；料、工、費、委外分別是直接材料、直接人工、製造費用、委外加工費。"
    "只列已結算的月份。"
)


def check_range(start: str, end: str) -> None:
    if end < start:
        raise Problem(422, "query_invalid", "結束月份不能早於開始月份，請重新選擇區間。")


def ledger(
    ctx: CommandContext, start: str, end: str, work_order_id: uuid.UUID | None
) -> dict[str, Any]:
    check_range(start, end)
    company_id = ctx.require_workspace().id
    params: dict[str, Any] = {"c": company_id, "s": start, "e": end, "n": ROWS_MAX + 1}
    where = "c.workspace_id = :c AND c.yyyymm >= :s AND c.yyyymm <= :e"
    if work_order_id is not None:
        where += " AND c.work_order_id = :w"
        params["w"] = work_order_id
    columns = ", ".join(f"c.{s}_{p}" for s in SECTIONS for p in wo_cost.PARTS)
    rows = ctx.db.execute(
        text(
            f"SELECT c.yyyymm, c.work_order_id, w.doc_no, w.item_id, i.name, {columns}, "
            f"c.loss_minor, c.fg_qty, c.hours FROM {WoCostRow.__tablename__} c "
            f"JOIN {WorkOrderRow.__tablename__} w ON w.workspace_id = c.workspace_id "
            "AND w.id = c.work_order_id "
            "JOIN inv_item i ON i.workspace_id = w.workspace_id AND i.id = w.item_id "
            f"WHERE {where} ORDER BY c.yyyymm, w.doc_no LIMIT :n"
        ),
        params,
    ).all()
    if len(rows) > ROWS_MAX:
        raise Problem(422, "range_too_large", "資料太多，請縮小月份範圍或改選單一工單")
    out = []
    width = len(wo_cost.PARTS)
    for r in rows:
        yyyymm, wo_id, doc_no, item_id, name, *rest = r
        amounts = [int(v) for v in rest[: len(SECTIONS) * width]]
        loss, fg_qty, hours = rest[len(SECTIONS) * width :]
        row: dict[str, Any] = {
            "yyyymm": yyyymm,
            "work_order_id": str(wo_id),
            "doc_no": doc_no,
            "item_id": str(item_id),
            "item_name": name,
        }
        for n, section in enumerate(SECTIONS):
            part = amounts[n * width : (n + 1) * width]
            row[section] = dict(zip(wo_cost.PARTS, part, strict=True))
        row["loss_minor"] = int(loss)
        row["fg_qty"] = format_qty(Decimal(fg_qty))
        row["hours"] = format_qty(Decimal(hours))
        out.append(row)
    return {"from": start, "to": end, "rows": out, "footnote": FOOTNOTE}


def _yuan(minor: int) -> Any:
    return reports.xlsx_number(str(Decimal(minor) / 100))


def xlsx(data: dict[str, Any]) -> bytes:
    title = [f"在製品明細帳 {data['from']} 至 {data['to']}"]
    headers = ["月份", "工單", "主件"]
    for section in SECTIONS:
        if section == "end":
            headers.append("生產損失")
        headers += [f"{SECTION_LABELS[section]}{PART_LABELS[p]}" for p in wo_cost.PARTS]
    rows: list[list[Any]] = [headers]
    for r in data["rows"]:
        line: list[Any] = [r["yyyymm"], r["doc_no"], r["item_name"]]
        for section in SECTIONS:
            if section == "end":
                line.append(_yuan(r["loss_minor"]))
            line += [_yuan(r[section][p]) for p in wo_cost.PARTS]
        rows.append(line)
    if not data["rows"]:
        rows.append(["這段期間沒有已結算的工單成本。"])
    rows.append([])
    rows.append([FOOTNOTE])
    return reports.xlsx(title, rows)
