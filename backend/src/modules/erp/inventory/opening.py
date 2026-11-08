"""期初開帳單（`OB`／`inv_opening`，子專案 2 §5.3、§5.4）。

- 單據日期一律等於開帳日（payload 的日期被忽略；過帳時以當下的開帳日為準）；
- 明細 `{item_id, warehouse_id?, qty, unit_cost_minor, lot_id? | lot_no, expiry_date}`；倉庫沒填時用
  公司唯一的倉庫（多個倉庫 422 `warehouse_required`）；批號商品必須填批號；
- 過帳寫 `opening` 異動，`inflow_value_minor = round_half_up(qty × unit_cost_minor)`，
  不產生會計事件（期初存貨金額由子專案 3 以 `inventory.api.opening_value` 讀取），
  只寫一筆 `inventory.available_changed`；
- 作廢：草稿直接作廢；已過帳的以開帳日寫入反向異動。

服務函式（HTTP handler 與子專案 6 的搬遷都呼叫它們，系統身分也可以用）：
`create_opening(ctx, body, source_kind=, source_id=)`、`update_opening`、`post_opening`、
`void_opening`。`source_kind` 只接受 `migration_batch`（搬遷批次）。

會改變期初存貨金額的動作（過帳、作廢已過帳的單）先執行其他模組以 `register_value_guard(fn)`
登記的檢查（例如會計：開帳傳票已過帳或已選「沒有期初餘額」時 409）。庫存不知道登記者是誰。
"""

import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from src.core.money import INT_MAX
from src.core.twd import round_half_up
from src.modules.erp import date_guard
from src.modules.erp.common import docs, master
from src.modules.erp.common.settings import opening_date
from src.modules.erp.common.visibility import without_cost
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.ledger_entity import OpeningLineRow, OpeningRow
from src.platform import audit
from src.platform.context import CommandContext

KIND = "inv_opening"
PREFIX = "opening"
SOURCE_KINDS = frozenset({"migration_batch"})
BODY_KEYS = {"doc_date", "notes", "lines"}
LINE_KEYS = {"item_id", "warehouse_id", "qty", "unit_cost_minor", "lot_id", "lot_no", "expiry_date"}

docs.register_doc_table(KIND, OpeningRow, code="OB", label="期初開帳單", action_prefix=PREFIX)

ValueGuard = Callable[[CommandContext, str], None]
_VALUE_GUARDS: list[ValueGuard] = []


def register_value_guard(fn: ValueGuard) -> None:
    """登記「期初存貨金額要改變」前的檢查 `fn(ctx, verb)`（`verb` 是「過帳」或「作廢」）；
    不允許時由 `fn` 拋出 Problem。同一個函式重複登記只算一次。"""
    if fn not in _VALUE_GUARDS:
        _VALUE_GUARDS.append(fn)


def _check_value_change(ctx: CommandContext, verb: str) -> None:
    for fn in _VALUE_GUARDS:
        fn(ctx, verb)


audit.register_table(KIND, ("doc_date", "status", "notes", "void_reason"))


def _lines(ctx: CommandContext, body: dict[str, Any]) -> list[OpeningLineRow]:
    out: list[OpeningLineRow] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        item = dl.stocked_item(ctx, raw.get("item_id"))
        house = dl.line_warehouse(ctx, raw.get("warehouse_id"))
        q = dl.qty(raw.get("qty"), item)
        cost = master.int_value(
            raw.get("unit_cost_minor"),
            "unit_cost_minor",
            min_=0,
            max_=INT_MAX,
            code="price_invalid",
        )
        lot_id, lot_no = lots.inbound_lot(ctx, item, raw)
        if lot_id is not None:
            lot_no = lots.get_lot(ctx, item, lot_id).lot_no
        expiry = dl.optional_date(raw.get("expiry_date"), "有效期限") if item.lot_tracked else None
        out.append(
            OpeningLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                item_id=item.id,
                warehouse_id=house.id,
                qty=q,
                unit_cost_minor=cost,
                lot_no=lot_no,
                expiry_date=expiry,
            )
        )
    return out


def create_opening(
    ctx: CommandContext,
    body: dict[str, Any],
    *,
    source_kind: str | None = None,
    source_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """新的期初開帳單草稿，回傳單據 id。"""
    dl.only_keys(body, BODY_KEYS)
    if source_kind is not None and source_kind not in SOURCE_KINDS:
        raise dl.payload_invalid("來源種類不符")
    if (source_kind is None) != (source_id is None):
        raise dl.payload_invalid("來源種類與來源要一起提供")
    company = ctx.require_workspace()
    doc_date = opening_date(ctx.db, company.id)
    date_guard.check(ctx, doc_date, KIND)
    doc = docs.new_doc(
        ctx,
        OpeningRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=source_kind,
        source_id=source_id,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, OpeningLineRow, doc, _lines(ctx, body))
    return doc.id


def update_opening(
    ctx: CommandContext, body: dict[str, Any], doc_id: object, expect_version: int
) -> uuid.UUID:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, OpeningRow, doc_id, expect_version=expect_version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    doc.doc_date = opening_date(ctx.db, doc.workspace_id)
    date_guard.check(ctx, doc.doc_date, KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "lines" in body:
        docs.replace_lines(ctx, OpeningLineRow, doc, _lines(ctx, body))
    docs.touch(ctx, doc)
    return doc.id


def post_opening(ctx: CommandContext, doc_id: object, expect_version: int) -> uuid.UUID:
    """過帳：檢查 → 異動 → 狀態 → 可售量變動通知，同一個交易。"""
    doc = docs.load(ctx, OpeningRow, doc_id, expect_version=expect_version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    doc.doc_date = opening_date(ctx.db, doc.workspace_id)
    date_guard.check(ctx, doc.doc_date, KIND)
    _check_value_change(ctx, "過帳")
    moves: list[ledger.MoveIn] = []
    for line in dl.lines_of(ctx, OpeningLineRow, doc):
        item = dl.stocked_item(ctx, line.item_id)
        dl.warehouse(ctx, line.warehouse_id)
        lot_id = lots.resolve_lot(ctx, item, line.lot_no, line.expiry_date, doc.doc_date)
        moves.append(
            ledger.MoveIn(
                item_id=line.item_id,
                warehouse_id=line.warehouse_id,
                qty=line.qty,
                move_kind="opening",
                doc_kind=KIND,
                doc_id=doc.id,
                doc_line_id=line.id,
                doc_date=doc.doc_date,
                lot_id=lot_id,
                inflow_value_minor=_line_value(line),
            )
        )
    ledger.post_moves(ctx, moves)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return doc.id


def void_opening(
    ctx: CommandContext, doc_id: object, expect_version: int, *, reason: str
) -> uuid.UUID:
    """作廢：草稿直接改為已作廢（沒有異動）；已過帳的以開帳日寫入反向異動，庫存已被用掉
    而會變成負數時 409。"""
    doc = docs.load(ctx, OpeningRow, doc_id, expect_version=expect_version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    clean = docs.void_reason(reason)
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        _check_value_change(ctx, "作廢")
        ledger.reverse_moves(ctx, KIND, doc.id)
    docs.mark_voided(ctx, doc, clean)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return doc.id


# --- HTTP handler ----------------------------------------------------------------------


def http_create(ctx: CommandContext, body: dict[str, Any]) -> str:
    return str(create_opening(ctx, body))


def http_update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    return str(update_opening(ctx, body, doc_id, version))


def http_post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    return str(post_opening(ctx, doc_id, version))


def http_void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, {"reason"})
    return str(void_opening(ctx, doc_id, version, reason=body.get("reason")))  # type: ignore[arg-type]


# --- 輸出 -------------------------------------------------------------------------------


def out(ctx: CommandContext, doc: OpeningRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, OpeningLineRow, doc)
    names = dl.Names(ctx).load({r.item_id for r in rows}, {r.warehouse_id for r in rows})
    lines = [
        {
            "id": str(r.id),
            "line_no": r.line_no,
            **names.item(r.item_id),
            "warehouse_id": str(r.warehouse_id),
            "warehouse_name": names.warehouse_name(r.warehouse_id),
            "qty": dl.fmt(r.qty),
            "unit_cost_minor": r.unit_cost_minor,
            "cost_minor": _line_value(r),
            "lot_no": r.lot_no,
            "expiry_date": r.expiry_date.isoformat() if r.expiry_date else None,
        }
        for r in rows
    ]
    lines = [without_cost(ctx, line, "unit_cost_minor", "cost_minor") for line in lines]
    data = docs.header_out(
        doc,
        lines=lines,
        flow=[],
        void=dl.void_state(doc),
        next_action=dl.next_post(doc, "過帳"),
    )
    data["total_cost_minor"] = sum(_line_value(r) for r in rows)
    return without_cost(ctx, data, "total_cost_minor")


def _line_value(line: OpeningLineRow) -> int:
    """明細的取得成本（分）：過帳時寫進 `inflow_value_minor` 的同一個值。"""
    return round_half_up(Decimal(line.qty) * line.unit_cost_minor)


def summary(_ctx: CommandContext, doc: OpeningRow) -> dict[str, Any]:
    return dl.summary(doc, None)
