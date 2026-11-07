"""生產日報表（子專案 2 §5.9）：依日期列出每張工單當天的領料、退料、完工數量與工時。

`report(ctx, start, end)` → `{from, to, days: [{date, rows: [{work_order_id, doc_no, item_id,
item_name, issued: [{item_id, name, qty, unit}], sent: [...], returned: [...], fg_qty,
labor_hours}]}]}`：
- 只計已過帳（未作廢）的領料單、退料單與完工入庫單，依單據日期；完工入庫的倒扣料算在「領料」
  （委外工單的倒扣料是從協力廠倉扣的耗用）。
- 領料、退料取自單據的庫存異動（`issue`、`material_return`，同一天同一項材料合計）；
  委外工單的發料（`subcontract_out`）另列在 `sent`，XLSX 欄名「發料到協力廠」。
- 只列有資料的日子，日期由舊到新；同一天依工單單號排序，材料依商品編號、名稱排序。
- 區間最多 92 天（含首尾），否則 422 `payload_invalid`。
`xlsx(data)`：每天一個區塊（日期列、欄名、各工單），最後一列是欄位說明。
本報表欄位依一般實務設計，法定格式未查到明確規定。
"""

import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, select

from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.costing import reports
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import MoveRow
from src.modules.erp.manufacturing import fg_receipts, issues, material_returns
from src.modules.erp.manufacturing.wo_entity import (
    FgReceiptRow,
    IssueRow,
    MaterialReturnRow,
    WorkOrderRow,
)
from src.platform.context import CommandContext

DAYS_MAX = 92
FOOTNOTE = "本報表欄位依一般實務設計，法定格式未查到明確規定。"
ISSUED = "issue"
RETURNED = "material_return"
SENT = "subcontract_out"
SENT_LABEL = "發料到協力廠"
# 會寫領料、退料異動的單據：(資料表, 單據種類)
_MATERIAL_DOCS: tuple[tuple[type[Any], str], ...] = (
    (IssueRow, issues.KIND),
    (MaterialReturnRow, material_returns.KIND),
    (FgReceiptRow, fg_receipts.KIND),
)

Key = tuple[date, uuid.UUID]


def check_range(start: date, end: date) -> None:
    if end < start:
        raise Problem(422, "payload_invalid", "結束日期不能早於開始日期，請重新選擇區間。")
    if (end - start).days + 1 > DAYS_MAX:
        raise Problem(422, "payload_invalid", f"日期區間最多 {DAYS_MAX} 天，請縮短區間。")


def _material_moves(
    ctx: CommandContext, company_id: uuid.UUID, start: date, end: date
) -> list[tuple[date, uuid.UUID, uuid.UUID, str, Decimal]]:
    """(日期, 工單, 材料, 異動種類, 數量合計)：已過帳單據的領料（含倒扣）與退料異動。"""
    out: list[tuple[date, uuid.UUID, uuid.UUID, str, Decimal]] = []
    for model, kind in _MATERIAL_DOCS:
        stmt = (
            select(
                MoveRow.doc_date,
                model.work_order_id,
                MoveRow.item_id,
                MoveRow.move_kind,
                func.sum(MoveRow.qty),
            )
            .join(
                model, and_(model.workspace_id == MoveRow.workspace_id, model.id == MoveRow.doc_id)
            )
            .where(MoveRow.workspace_id == company_id, MoveRow.doc_kind == kind)
            .where(MoveRow.move_kind.in_((ISSUED, RETURNED, SENT)))  # type: ignore[attr-defined]
            .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
            .where(MoveRow.doc_date >= start, MoveRow.doc_date <= end)
            .where(model.status == docs.POSTED)
            .group_by(MoveRow.doc_date, model.work_order_id, MoveRow.item_id, MoveRow.move_kind)
        )
        out.extend((d, wo, item, mk, Decimal(q)) for d, wo, item, mk, q in ctx.db.execute(stmt))
    return out


def _receipts(
    ctx: CommandContext, company_id: uuid.UUID, start: date, end: date
) -> list[tuple[date, uuid.UUID, Decimal, Decimal | None]]:
    """(日期, 工單, 完工數量合計, 工時合計或 None)。"""
    stmt = (
        select(
            FgReceiptRow.doc_date,
            FgReceiptRow.work_order_id,
            func.sum(FgReceiptRow.qty),
            func.sum(FgReceiptRow.labor_hours),
        )
        .where(FgReceiptRow.workspace_id == company_id, FgReceiptRow.status == docs.POSTED)
        .where(FgReceiptRow.doc_date >= start, FgReceiptRow.doc_date <= end)
        .group_by(FgReceiptRow.doc_date, FgReceiptRow.work_order_id)
    )
    return [
        (d, wo, Decimal(q), Decimal(h) if h is not None else None)
        for d, wo, q, h in ctx.db.execute(stmt)
    ]


def _by_id[T](
    ctx: CommandContext, model: type[T], company_id: uuid.UUID, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, T]:
    wanted = set(ids)
    if not wanted:
        return {}
    m: Any = model
    stmt = select(m).where(m.workspace_id == company_id, m.id.in_(wanted))
    return {r.id: r for r in ctx.db.execute(stmt).scalars()}


def report(ctx: CommandContext, start: date, end: date) -> dict[str, Any]:
    check_range(start, end)
    company_id = ctx.require_workspace().id
    moves = _material_moves(ctx, company_id, start, end)
    receipts = _receipts(ctx, company_id, start, end)
    keys: set[Key] = {(d, wo) for d, wo, *_ in moves} | {(d, wo) for d, wo, *_ in receipts}
    orders = _by_id(ctx, WorkOrderRow, company_id, {wo for _, wo in keys})
    items = _by_id(
        ctx,
        ItemRow,
        company_id,
        {i for *_, i, _, _ in moves} | {o.item_id for o in orders.values()},
    )
    materials: dict[tuple[Key, str], dict[uuid.UUID, Decimal]] = {}
    for d, wo, item_id, move_kind, qty in moves:
        bucket = materials.setdefault(((d, wo), move_kind), {})
        # 領料、發料異動是負數，退料是正數；報表一律列正數
        bucket[item_id] = bucket.get(item_id, Decimal(0)) + abs(qty)
    fg = {(d, wo): (q, h) for d, wo, q, h in receipts}

    def listed(key: Key, move_kind: str) -> list[dict[str, Any]]:
        rows = materials.get((key, move_kind), {})
        ordered = sorted(rows, key=lambda i: (items[i].code or "", items[i].name, str(i)))
        return [
            {
                "item_id": str(i),
                "name": items[i].name,
                "qty": dl.fmt(rows[i]),
                "unit": items[i].stock_unit,
            }
            for i in ordered
            if rows[i] != 0
        ]

    days: list[dict[str, Any]] = []
    for day in sorted({d for d, _ in keys}):
        rows = []
        day_keys = sorted((k for k in keys if k[0] == day), key=lambda k: orders[k[1]].doc_no)
        for key in day_keys:
            wo = orders[key[1]]
            qty, hours = fg.get(key, (Decimal(0), None))
            rows.append(
                {
                    "work_order_id": str(wo.id),
                    "doc_no": wo.doc_no,
                    "item_id": str(wo.item_id),
                    "item_name": items[wo.item_id].name,
                    "issued": listed(key, ISSUED),
                    "sent": listed(key, SENT),
                    "returned": listed(key, RETURNED),
                    "fg_qty": dl.fmt(qty),
                    "labor_hours": dl.fmt(hours) if hours is not None else None,
                }
            )
        days.append({"date": day.isoformat(), "rows": rows})
    return {"from": start.isoformat(), "to": end.isoformat(), "days": days}


def _materials_text(rows: list[dict[str, Any]]) -> str:
    return "、".join(f"{r['name']} {r['qty']} {r['unit']}" for r in rows)


def xlsx(data: dict[str, Any]) -> bytes:
    """每天一個區塊：日期列、欄名、各工單一列，區塊之間空一列；最後一列是欄位說明。"""
    title = [f"生產日報表 {data['from']} 至 {data['to']}"]
    headers = ["工單", "主件", "領料（含倒扣）", SENT_LABEL, "退料", "完工數量", "工時（小時）"]
    rows: list[list[Any]] = []
    for day in data["days"]:
        rows.append([f"日期 {day['date']}"])
        rows.append(headers)
        for r in day["rows"]:
            rows.append(
                [
                    r["doc_no"],
                    r["item_name"],
                    _materials_text(r["issued"]),
                    _materials_text(r["sent"]),
                    _materials_text(r["returned"]),
                    reports.xlsx_number(r["fg_qty"]),
                    reports.xlsx_number(r["labor_hours"]),
                ]
            )
        rows.append([])
    if not data["days"]:
        rows.append(["這段期間沒有已過帳的領料、退料或完工入庫。"])
        rows.append([])
    rows.append([FOOTNOTE])
    return reports.xlsx(title, rows)
