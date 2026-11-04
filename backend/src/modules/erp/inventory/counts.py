"""盤點單（`CT`／`inv_count`，子專案 2 §5.4「盤點」）。

- `count.create {warehouse_id, category?, doc_date?, notes?}`：快照該倉（與分類）每項有庫存商品、
  每個批號的帳面數量（非批號商品一列，沒有餘額時快照 0；批號商品每個有餘額的批號一列）；
- 盤點不能新增帳上沒有的批號（快照只列有餘額的批號）；帳外的批號請用調整單入庫；
- `count.update {lines: [{id, counted_qty}]}` 只改實盤數量（`id` 是明細 id），
  `null` 表示未盤（不產生差異）；
  也可以用盤點檔匯入（`count_import`）；
- 過帳：差異 = 實盤 − 快照，寫 `count_gain`／`count_loss` 與一筆 `inventory.adjustment_posted`
  （`reason: "count"`，`lines[].reason` 為 `count_gain|count_loss`）。快照之後的其他異動不影響差異；
- 單據輸出另有 `moves_since_snapshot`（快照之後到過帳前，這個倉庫有異動的單據張數）與提醒文字。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common import docs, master
from src.modules.erp.inventory import adjustments, availability, bundles, ledger
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import CountLineRow, CountRow, MoveRow
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "inv_count"
PREFIX = "count"
CATEGORY_MAX = 100
WARNING = "建立盤點單後到過帳前，這個倉庫最好不要進出貨；若有，差異會算錯。"
CREATE_KEYS = {"doc_date", "notes", "warehouse_id", "category"}
UPDATE_KEYS = {"lines"}

docs.register_doc_table(KIND, CountRow, code="CT", label="盤點單", action_prefix=PREFIX)
audit.register_table(
    KIND, ("doc_date", "status", "notes", "warehouse_id", "category", "void_reason")
)
audit.register_table(CountLineRow.__tablename__, ("counted_qty",))


def _snapshot_lines(
    ctx: CommandContext, warehouse_id: uuid.UUID, category: str | None
) -> list[CountLineRow]:
    company = ctx.require_workspace()
    stmt = select(ItemRow).where(
        ItemRow.workspace_id == company.id, ItemRow.item_type.in_(bundles.STOCKED_TYPES)
    )
    if category is not None:
        stmt = stmt.where(ItemRow.category == category)
    items = list(ctx.db.execute(stmt.order_by(ItemRow.seq)).scalars())
    held = ledger.balances(ctx.db, company.id, warehouse_id, [i.id for i in items])
    out: list[CountLineRow] = []
    for item in items:
        mine = {key: q for (item_id, key), q in held.items() if item_id == item.id}
        if item.archived_at is not None and not any(mine.values()):
            continue
        if item.lot_tracked:
            entries = [(uuid.UUID(k), q) for k, q in sorted(mine.items()) if k and q != 0]
        else:
            entries = [(None, mine.get("", Decimal(0)))]
        for lot_id, q in entries:
            out.append(
                CountLineRow(
                    workspace_id=company.id,
                    doc_id=uuid.uuid4(),
                    line_no=0,
                    item_id=item.id,
                    lot_id=lot_id,
                    snapshot_qty=q,
                    counted_qty=None,
                )
            )
    return out


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    house = dl.warehouse(ctx, body.get("warehouse_id"))
    category = master.text_value(body.get("category"), field="category", max_len=CATEGORY_MAX)
    company = ctx.require_workspace()
    last_move = ctx.db.execute(
        select(func.coalesce(func.max(MoveRow.id), 0)).where(MoveRow.workspace_id == company.id)
    ).scalar_one()
    doc = docs.new_doc(
        ctx,
        CountRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        warehouse_id=house.id,
        category=category,
        snapshot_move_id=int(last_move),
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, CountLineRow, doc, _snapshot_lines(ctx, house.id, category))
    return str(doc.id)


def line_missing() -> Problem:
    return Problem(404, "line_missing", "找不到這一列盤點明細")


def set_counted(
    ctx: CommandContext, doc: CountRow, counted: dict[uuid.UUID, Decimal | None]
) -> None:
    """把實盤數量寫進草稿的明細（`counted` 是明細 id → 數量）。呼叫端負責 `docs.touch`。"""
    docs.require_status(doc, docs.DRAFT, verb="修改")
    for line in dl.lines_of(ctx, CountLineRow, doc):
        if line.id in counted:
            line.counted_qty = counted[line.id]
            ctx.db.add(line)
    ctx.db.flush()


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, UPDATE_KEYS)
    doc = docs.load(ctx, CountRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "lines" in body:
        by_id = {line.id: line for line in dl.lines_of(ctx, CountLineRow, doc)}
        counted: dict[uuid.UUID, Decimal | None] = {}
        for raw in dl.raw_lines(body):
            dl.only_keys(raw, {"id", "counted_qty"})
            line = by_id.get(parse_id(raw.get("id")))  # type: ignore[arg-type]
            if line is None:
                raise line_missing()
            value = raw.get("counted_qty")
            if value is None:
                counted[line.id] = None
                continue
            item = dl.any_item(ctx, line.item_id)
            counted[line.id] = dl.qty(value, item, allow_zero=True)
        before = {line.id: line.counted_qty for line in by_id.values()}
        set_counted(ctx, doc, counted)
        note_counted(ctx, by_id, before, counted)
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, CountRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    dl.warehouse(ctx, doc.warehouse_id)
    moves: list[ledger.MoveIn] = []
    event_lines: list[adjustments.EventLine] = []
    for line in dl.lines_of(ctx, CountLineRow, doc):
        if line.counted_qty is None:
            continue
        diff = Decimal(line.counted_qty) - Decimal(line.snapshot_qty)
        if diff == 0:
            continue
        kind = "count_gain" if diff > 0 else "count_loss"
        moves.append(
            ledger.MoveIn(
                item_id=line.item_id,
                warehouse_id=doc.warehouse_id,
                qty=diff,
                move_kind=kind,
                doc_kind=KIND,
                doc_id=doc.id,
                doc_line_id=line.id,
                doc_date=doc.doc_date,
                lot_id=line.lot_id,
            )
        )
        event_lines.append((line.item_id, doc.warehouse_id, diff, kind))
    try:
        ledger.post_moves(ctx, moves)
    except Problem as exc:
        if exc.code != "stock_insufficient" or not isinstance(exc.detail, dict):
            raise
        raise _count_loss_blocked(exc.detail) from None
    if event_lines:
        adjustments.emit_posted(
            ctx, doc, warehouse_id=doc.warehouse_id, reason="count", lines=event_lines
        )
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, CountRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id)
        adjustments.emit_reversal(ctx, doc)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def _count_loss_blocked(detail: dict[str, Any]) -> Problem:
    """盤虧會讓帳上變成負數（快照之後這個倉庫有出貨或調撥）：給盤點適用的說明。"""
    unit = detail.get("unit", "")
    return Problem(
        409,
        "stock_insufficient",
        f"{detail.get('warehouse_name', '')}的『{detail.get('item_name', '')}』帳上現在只剩 "
        f"{detail.get('on_hand')} {unit}，盤虧要扣 {detail.get('requested')} {unit}，"
        "會變成負數。建立盤點單之後這個倉庫有進出貨，請作廢這張盤點單後重新建立再盤點。",
        detail=detail,
    )


def note_counted(
    ctx: CommandContext,
    by_id: dict[uuid.UUID, CountLineRow],
    before: dict[uuid.UUID, Decimal | None],
    counted: dict[uuid.UUID, Decimal | None],
) -> None:
    """稽核紀錄記下實盤數量的變動：`{counted_qty: {from: {列號: 數量}, to: {列號: 數量}}}`
    （目標不變：`count.update` 是盤點單，盤點檔匯入是匯入批次）。"""
    old: dict[str, str | None] = {}
    new: dict[str, str | None] = {}
    for line_id, value in counted.items():
        if before.get(line_id) == value:
            continue
        n = str(by_id[line_id].line_no)
        old[n], new[n] = dl.fmt(before.get(line_id)), dl.fmt(value)
    if old:
        audit.note(ctx, changes={"counted_qty": {"from": old, "to": new}})


def moves_since_snapshot(ctx: CommandContext, doc: CountRow) -> int:
    """快照之後（過帳的單據到過帳為止）這個倉庫有異動的其他單據張數。"""
    sql = (
        "SELECT count(*) FROM (SELECT DISTINCT doc_kind, doc_id FROM inv_move "
        "WHERE workspace_id = :c AND warehouse_id = :w AND id > :since "
        "AND NOT (doc_kind = :kind AND doc_id = :doc)"
    )
    params: dict[str, Any] = {
        "c": doc.workspace_id,
        "w": doc.warehouse_id,
        "since": doc.snapshot_move_id,
        "kind": KIND,
        "doc": doc.id,
    }
    if doc.posted_at is not None:
        sql += " AND created_at <= :until"
        params["until"] = doc.posted_at
    return int(ctx.db.execute(text(sql + ") d"), params).scalar_one())


def out(ctx: CommandContext, doc: CountRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, CountLineRow, doc)
    names = dl.Names(ctx).load(
        {r.item_id for r in rows}, {doc.warehouse_id}, {r.lot_id for r in rows if r.lot_id}
    )

    def diff(r: CountLineRow) -> str | None:
        if r.counted_qty is None:
            return None
        return dl.fmt(Decimal(r.counted_qty) - Decimal(r.snapshot_qty))

    data = docs.header_out(
        doc,
        lines=[
            {
                "id": str(r.id),
                "line_no": r.line_no,
                **names.item(r.item_id),
                "lot_id": str(r.lot_id) if r.lot_id else None,
                "lot_no": names.lot_no(r.lot_id),
                "warehouse_id": str(doc.warehouse_id),
                "snapshot_qty": dl.fmt(r.snapshot_qty),
                "counted_qty": dl.fmt(r.counted_qty),
                "diff_qty": diff(r),
            }
            for r in rows
        ],
        flow=[],
        void=dl.void_state(doc),
        next_action=dl.next_post(doc, "確認盤點"),
    )
    data["warehouse_id"] = str(doc.warehouse_id)
    data["warehouse_name"] = names.warehouse_name(doc.warehouse_id)
    data["category"] = doc.category
    data["moves_since_snapshot"] = moves_since_snapshot(ctx, doc)
    data["warning"] = WARNING
    return data


def summary(ctx: CommandContext, doc: CountRow) -> dict[str, Any]:
    names = dl.Names(ctx).load(set(), {doc.warehouse_id})
    return dl.summary(doc, names.warehouse_name(doc.warehouse_id))
