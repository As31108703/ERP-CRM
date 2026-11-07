"""盤點檔匯入（子專案 2 §5.4「盤點」）：上傳「商品編號或條碼, 數量」的檔案，
寫入盤點單草稿的實盤數量。

- 參數 `{count_id, key_type: "code" | "barcode"}`：盤點單必須是這家公司的草稿；
- 商品以 `inventory.api.match_items` 的權威鍵比對（編號 NFKC、casefold；條碼只留數字），
  找不到、不在這張盤點單、或批號商品在這張單上有多個批號（請在單上逐批輸入）的列為 error；
- 同一商品多列時數量相加；確認時把合計寫入該列的 `counted_qty`（取代原值），回傳盤點單 id。
"""

import uuid
from decimal import Decimal
from typing import Any

from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.common.qty import parse_qty
from src.modules.erp.inventory import counts
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.api import match_items
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import CountLineRow, CountRow
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowResult,
    register_kind,
    typed_values,
)

KIND = "inventory_count"
KEY_TYPES = ("code", "barcode")


def _params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if set(body) != {"count_id", "key_type"} or body.get("key_type") not in KEY_TYPES:
        raise Problem(422, "payload_invalid", "請指定盤點單與比對方式（商品編號或條碼）")
    doc = docs.load(ctx, CountRow, body["count_id"])
    docs.require_status(doc, docs.DRAFT, verb="匯入盤點檔")
    return {"count_id": str(doc.id), "key_type": body["key_type"]}


def _resolve(
    ctx: CommandContext, batch: ImpBatchRow, keys: set[str]
) -> tuple[CountRow, dict[str, Any], dict[uuid.UUID, list[CountLineRow]]]:
    doc = docs.load(ctx, CountRow, batch.params["count_id"])
    by_code = batch.params["key_type"] == "code"
    found = match_items(ctx, keys if by_code else set(), set() if by_code else keys)
    lines: dict[uuid.UUID, list[CountLineRow]] = {}
    for line in dl.lines_of(ctx, CountLineRow, doc):
        lines.setdefault(line.item_id, []).append(line)
    return doc, found, lines


def _check(
    ctx: CommandContext, key: str, qty: Decimal, found: dict[str, Any], lines: dict
) -> tuple[str | None, CountLineRow | None]:
    ref = found.get(key)
    if ref is None:
        return "item_not_found", None
    rows = lines.get(ref.item_id, [])
    if not rows:
        return "item_not_in_count", None
    if len(rows) > 1:
        return "lot_ambiguous", None
    item = ctx.db.get(ItemRow, {"workspace_id": rows[0].workspace_id, "id": ref.item_id})
    assert item is not None
    try:
        parse_qty(qty, allow_fraction=item.allow_fraction, allow_zero=True)
    except Problem as exc:
        return ("qty_fraction" if exc.code == "quantity_fraction" else "qty_invalid"), None
    return None, rows[0]


def _precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    _doc, found, lines = _resolve(ctx, batch, {str(r.values["item_key"]) for r in rows})
    out: list[RowResult] = []
    for row in rows:
        key = str(row.values["item_key"])
        code, _ = _check(ctx, key, row.values["qty"], found, lines)
        if code is not None:
            field = "qty" if code.startswith("qty_") else "item_key"
            value = str(row.values[field])
            out.append(RowResult(row.row_no, "error", code, {"field": field, "value": value}))
    return out


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> str:
    values = [typed_values(COUNT_KIND, r.values) for r in rows]
    doc, found, lines = _resolve(ctx, batch, {str(v["item_key"]) for v in values})
    docs.require_status(doc, docs.DRAFT, verb="匯入盤點檔")
    totals: dict[uuid.UUID, Decimal] = {}
    for v in values:
        code, line = _check(ctx, str(v["item_key"]), v["qty"], found, lines)
        if code is not None or line is None:
            raise RuntimeError("確認時的資料與預檢不同")
        totals[line.id] = totals.get(line.id, Decimal(0)) + Decimal(v["qty"])
    by_id = {line.id: line for rows in lines.values() for line in rows}
    before = {line_id: by_id[line_id].counted_qty for line_id in totals}
    counts.set_counted(ctx, doc, totals)
    counts.note_counted(ctx, by_id, before, totals)
    docs.touch(ctx, doc)
    return str(doc.id)


COUNT_KIND = ImportKind(
    kind=KIND,
    module="inventory",
    permission="inventory:write",
    read_permission="inventory:read",
    label="盤點檔",
    fields=(
        FieldDef("item_key", "商品編號或條碼", True, "text"),
        FieldDef("qty", "數量", True, "number"),
    ),
    max_rows=20000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    template_columns=("商品編號或條碼", "數量"),
    messages={
        "item_not_found": "找不到「{value}」這項商品（比對商品編號或條碼，要完全相同）",
        "item_not_in_count": "「{value}」不在這張盤點單上（倉庫或分類不同）",
        "lot_ambiguous": "「{value}」在這張盤點單上有多個批號，請在盤點單上逐批輸入",
        "qty_invalid": "數量「{value}」不正確：要是 0 以上的數字，最多 4 位小數",
        "qty_fraction": "這項商品的數量不能有小數，看到的是「{value}」",
    },
)

register_kind(COUNT_KIND)
