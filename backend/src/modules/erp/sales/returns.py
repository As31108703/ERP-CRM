"""銷貨退回單（`SR`／`sal_return`，子專案 2 §5.8、§5.11、§5.12）。

- 一張退回單對應一張已過帳的出貨單：`{shipment_id}` 或 `{source_kind: "sal_shipment", source_id}`
  （兩者都給時必須相同）；沒有給明細時帶入出貨單每一列「已出 − 已退」的數量（全部退完時 409
  `nothing_to_return`）。表頭 `disposition`：`restock`（退回入庫，預設）或 `scrap`（報廢）。
- 明細 `{shipment_line_id, qty, allowance?, item_id?, warehouse_id?, lot_no? | lot_id?}`：必須指定
  原出貨明細（調整列不能退）；`qty ≤ 已出 − 已退`（已過帳的其他退回單），否則 422
  `return_qty_exceeds`。`qty = 0` 是純折讓列，必須填 `allowance`（元，最多兩位小數，422
  `allowance_required`），折讓只能填在數量 0 的列；折讓不能超過原出貨列還沒退的金額（422
  `allowance_exceeds`）。倉庫預設原出貨明細的倉庫；批號商品（含組合商品的組成）依原出貨異動的
  批號、扣掉各批已退回的數量，以出貨的反向順序分配；指定批號時必須是原出貨出過且還夠退的批號
  （否則 422 `lot_not_shipped`）。明細輸出 `shipped_qty`、`returned_qty`（不含這張）。
- 金額：退貨部分依原出貨明細比例、退到全數的那一列取「原列 − 已退貨 − 已折讓」
  （`invoicing.proportional`，已折讓算已退，不重新分攤折扣，一般的列不超過剩下的金額）；
  折讓部分依出貨單含稅與否拆出未稅與稅額。原出貨有調整列（平台折扣）時自動帶上調整列，按比例退回
  （`_adjustment_share`），把原出貨某稅別的商品退到全數的那一張取餘額，累計退款加折讓不會超過
  原出貨總計。原出貨扣抵過訂金時按比例沖回（`_deposit_share`），
  存在 `deposit_applied`，事件與 `adjustment` 請求帶同樣的金額。
- 過帳（`sales_return.post`）：`restock` 寫 `sales_return` 異動（正數量；組合商品依原出貨明細的
  `bundle_snapshot` 展開到單品）；`scrap` 另寫 `adjust_out`（`reason="scrap"`）；純折讓列不寫異動；
  寫 `sales.return_posted`（出貨事件的共同鍵，另帶 `shipment_id`、`disposition`、`goods_net`、
  `allowance_net`，明細 `{item_id, item_type, qty, amount, allowance}`）；原出貨有還沒撤回的 `sale`
  請求時寫 `kind="adjustment"` 的發票請求（`original_request_id` 是原 `sale` 請求、
  `original_invoice_no` 是原發票號碼，還沒開立時為 null）。
- 作廢：草稿只改狀態；已有折讓或作廢結果（子專案 4 回填）時 409 `doc_has_downstream`；
  `adjustment` 請求未完成時先撤回（來不及 409 `invoice_in_progress`）；反向異動與反向事件。
- `invoice_adjusted` 回填結果後，輸出 `adjustment_label`「已開折讓單 …」或「原發票已作廢」。
"""

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select

from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.erp import date_guard, invoice_requests
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing import api as costing
from src.modules.erp.inventory import availability, bundles, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import MoveRow
from src.modules.erp.sales import invoicing, shipments
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.shipment_entity import (
    ReturnLineRow,
    ReturnRow,
    ShipmentDepositRow,
    ShipmentLineRow,
    ShipmentRow,
)
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "sal_return"
PREFIX = "sales_return"
EVENT_TYPE = "sales.return_posted"
DISPOSITIONS = {"restock": "退回入庫", "scrap": "報廢"}
HEADER_KEYS = {"doc_date", "notes", "disposition", "lines"}
CREATE_KEYS = HEADER_KEYS | {"shipment_id", "source_kind", "source_id"}
LINE_KEYS = {"shipment_line_id", "item_id", "qty", "allowance", "warehouse_id", "lot_no", "lot_id"}
ALLOWANCE_MAX = 10**10
ADJUSTMENT_LABELS = {"allowance": "已開折讓單 {no}", "voided": "原發票已作廢"}
_ALLOWANCE_RE = re.compile(r"[0-9]+(\.[0-9]{1,2})?", re.ASCII)

docs.register_doc_table(KIND, ReturnRow, code="SR", label="銷貨退回單", action_prefix=PREFIX)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "shipment_id",
        "disposition",
        "adjustment_result",
        "adjustment_no",
        "adjustment_date",
        "void_reason",
    ),
)
audit.register_table(
    "sal_return_line", ("shipment_line_id", "item_id", "qty", "allowance_minor", "warehouse_id")
)


# --- 原出貨單 -----------------------------------------------------------------------------


def shipment_of(ctx: CommandContext, value: object) -> ShipmentRow:
    shipment = docs.load(ctx, ShipmentRow, value)
    docs.require_status(shipment, docs.POSTED, verb="開銷貨退回單")
    return shipment


def _source(ctx: CommandContext, shipment: ShipmentRow) -> dict[uuid.UUID, ShipmentLineRow]:
    """原出貨單的明細（商品列與調整列）。"""
    return {r.id: r for r in dl.lines_of(ctx, ShipmentLineRow, shipment)}


@dataclass(frozen=True)
class Done:
    goods: invoicing.Source
    allowance: int  # 分
    allowance_net: int = 0  # 元
    allowance_tax: int = 0  # 元

    def consumed(self) -> invoicing.Source:
        """已退貨＋已折讓：退貨金額的比例與餘額都要扣掉已折讓的部分（數量只算退貨）。"""
        g = self.goods
        return invoicing.Source(
            g.qty,
            g.amount + self.allowance,
            g.net_cents + self.allowance_net * 100,
            g.net + self.allowance_net,
            g.tax + self.allowance_tax,
        )


_NONE = Done(invoicing.ZERO, 0)


def returned(
    ctx: CommandContext, line_ids: list[uuid.UUID], exclude: uuid.UUID | None
) -> dict[uuid.UUID, Done]:
    """原出貨明細已退的數量、退貨金額與折讓（已過帳的其他退回單）。"""
    if not line_ids:
        return {}
    company = ctx.require_workspace()
    stmt = (
        select(
            ReturnLineRow.shipment_line_id,
            func.sum(ReturnLineRow.qty),
            func.coalesce(func.sum(ReturnLineRow.amount_minor), 0),
            func.coalesce(func.sum(ReturnLineRow.net_minor), 0),
            func.coalesce(func.sum(ReturnLineRow.net_amount), 0),
            func.coalesce(func.sum(ReturnLineRow.tax_amount), 0),
            func.coalesce(func.sum(ReturnLineRow.allowance_minor), 0),
            func.coalesce(func.sum(ReturnLineRow.allowance_net), 0),
            func.coalesce(func.sum(ReturnLineRow.allowance_tax), 0),
        )
        .join(
            ReturnRow,
            (ReturnRow.workspace_id == ReturnLineRow.workspace_id)
            & (ReturnRow.id == ReturnLineRow.doc_id),
        )
        .where(ReturnLineRow.workspace_id == company.id)
        .where(ReturnLineRow.shipment_line_id.in_(line_ids))  # type: ignore[attr-defined]
        .where(ReturnRow.status == docs.POSTED)
        .group_by(ReturnLineRow.shipment_line_id)
    )
    if exclude is not None:
        stmt = stmt.where(ReturnRow.id != exclude)
    return {
        k: Done(
            invoicing.Source(Decimal(q), int(a), int(c), int(n), int(t)), int(w), int(x), int(y)
        )
        for k, q, a, c, n, t, w, x, y in ctx.db.execute(stmt).all()
    }


# --- 明細 -------------------------------------------------------------------------------


def _allowance(value: object) -> int:
    """折讓金額（元，最多兩位小數）→ 分；空白為 0。"""
    if value is None or value == "":
        return 0
    invalid = Problem(422, "allowance_invalid", "折讓金額請輸入元（最多兩位小數）")
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise invalid
    text = str(value).strip()
    if _ALLOWANCE_RE.fullmatch(text) is None:
        raise invalid
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise invalid from None
    if amount > ALLOWANCE_MAX:
        raise invalid
    return int(amount * 100)


def lot_capacity(
    ctx: CommandContext, shipment: ShipmentRow, line_id: uuid.UUID, item_id: uuid.UUID
) -> list[tuple[uuid.UUID, Decimal]]:
    """原出貨明細（單品）出過的批號與還能退的數量（出貨 − 已退回，已作廢的退回不算），
    依出貨的反向順序（最後出的批號排最前面）。"""
    company = shipment.workspace_id
    shipped = ctx.db.execute(
        select(MoveRow.lot_id, MoveRow.qty)
        .where(MoveRow.workspace_id == company)
        .where(MoveRow.doc_kind == shipments.KIND, MoveRow.doc_id == shipment.id)
        .where(MoveRow.doc_line_id == line_id, MoveRow.item_id == item_id)
        .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
        .where(MoveRow.lot_id.is_not(None))  # type: ignore[union-attr]
        .order_by(MoveRow.id.desc())  # type: ignore[attr-defined]
    ).all()
    back_lines = select(ReturnLineRow.id).where(
        ReturnLineRow.workspace_id == company, ReturnLineRow.shipment_line_id == line_id
    )
    back = dict(
        ctx.db.execute(
            select(MoveRow.lot_id, func.sum(MoveRow.qty))
            .where(MoveRow.workspace_id == company)
            .where(MoveRow.doc_kind == KIND, MoveRow.move_kind == "sales_return")
            .where(MoveRow.item_id == item_id)
            .where(MoveRow.doc_line_id.in_(back_lines))  # type: ignore[union-attr]
            .group_by(MoveRow.lot_id)
        ).all()
    )
    order: list[uuid.UUID] = []
    out_qty: dict[uuid.UUID, Decimal] = {}
    for lot_id, qty in shipped:
        if lot_id not in out_qty:
            order.append(lot_id)
            out_qty[lot_id] = Decimal(0)
        out_qty[lot_id] += -Decimal(qty)
    return [(lot, out_qty[lot] - Decimal(back.get(lot) or 0)) for lot in order]


def _lot_not_shipped(item: ItemRow) -> Problem:
    return Problem(
        422,
        "lot_not_shipped",
        f"『{item.name}』退回的批號必須是原出貨單出過、還沒退完的批號",
        detail={"item_id": str(item.id)},
    )


def lot_picks(
    ctx: CommandContext,
    shipment: ShipmentRow,
    line_id: uuid.UUID,
    item: ItemRow,
    qty: Decimal,
    lot_id: uuid.UUID | None,
) -> list[tuple[uuid.UUID | None, Decimal]]:
    """退回數量分配到原出貨的批號：指定批號時必須是原出貨出過且數量夠；沒指定時依出貨的反向順序
    扣掉已退回的數量逐批分配。非批號商品回 [(None, qty)]。"""
    if not item.lot_tracked:
        return [(None, qty)]
    capacity = lot_capacity(ctx, shipment, line_id, item.id)
    if lot_id is not None:
        left = dict(capacity).get(lot_id)
        if left is None or left < qty:
            raise _lot_not_shipped(item)
        return [(lot_id, qty)]
    out: list[tuple[uuid.UUID | None, Decimal]] = []
    remaining = qty
    for lot, left in capacity:
        take = min(left, remaining)
        if take > 0:
            out.append((lot, take))
            remaining -= take
    if remaining > 0:
        raise _lot_not_shipped(item)
    return out


def _lines(
    ctx: CommandContext,
    raw_lines: list[dict[str, Any]],
    source: dict[uuid.UUID, ShipmentLineRow],
    shipment: ShipmentRow,
) -> list[ReturnLineRow]:
    out: list[ReturnLineRow] = []
    for n, raw in enumerate(raw_lines, start=1):
        dl.only_keys(raw, LINE_KEYS)
        line_id = parse_id(raw.get("shipment_line_id"))
        src = source.get(line_id) if line_id is not None else None
        if src is not None and src.line_kind != "item":
            continue  # 調整列一律由 `_sync_adjustments` 帶入
        if src is None:
            raise dl.payload_invalid("每一列都要指定這張出貨單的商品明細")
        if not sl.blank(raw.get("item_id")) and str(raw.get("item_id")) != str(src.item_id):
            raise dl.payload_invalid("退回的商品必須與出貨明細相同")
        item = dl.any_item(ctx, src.item_id)
        qty = dl.qty(raw.get("qty"), item, allow_zero=True)
        allowance = _allowance(raw.get("allowance"))
        if qty == 0 and allowance == 0:
            raise Problem(
                422,
                "allowance_required",
                f"第 {n} 列的數量是 0（只退差額），請填寫折讓金額",
            )
        if qty > 0 and allowance > 0:
            raise dl.payload_invalid(f"第 {n} 列：折讓金額只能填在數量 0 的列（只退差額）")
        house: uuid.UUID | None = None
        lot_id: uuid.UUID | None = None
        if item.item_type != "service" and qty > 0:
            house = (
                dl.warehouse(ctx, raw.get("warehouse_id")).id
                if not sl.blank(raw.get("warehouse_id"))
                else src.warehouse_id or shipment.warehouse_id
            )
            if item.item_type != "bundle":
                lot_id = lots.outbound_lot(ctx, item, raw)
                if lot_id is not None:
                    lot_picks(ctx, shipment, src.id, item, qty, lot_id)
        out.append(
            ReturnLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                source_line_id=src.id,
                shipment_line_id=src.id,
                item_id=item.id,
                qty=qty,
                allowance_minor=allowance,
                tax_type=src.tax_type,
                warehouse_id=house,
                lot_id=lot_id,
            )
        )
    return out


def _check_qty(
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    done: dict[uuid.UUID, Done],
) -> None:
    wanted: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        if r.line_kind != "item":
            continue
        wanted[r.shipment_line_id] = wanted.get(r.shipment_line_id, Decimal(0)) + Decimal(r.qty)
    for line_id, qty in wanted.items():
        src = source[line_id]
        shipped = Decimal(src.qty)
        back = done.get(line_id, _NONE).goods.qty
        if qty > shipped - back:
            left = shipped - back
            raise Problem(
                422,
                "return_qty_exceeds",
                f"第 {src.line_no} 列最多可退 {format_qty(left)}（已出貨 {format_qty(shipped)}，"
                f"已退回 {format_qty(back)}）",
                detail={
                    "shipment_line_id": str(line_id),
                    "shipped_qty": format_qty(shipped),
                    "returned_qty": format_qty(back),
                    "max_qty": format_qty(left),
                },
            )


# --- 金額 -------------------------------------------------------------------------------


@dataclass
class ReturnAmounts:
    goods: invoicing.Amounts
    allowance_net: list[int]
    allowance_tax: list[int]
    combined: invoicing.Amounts


def _shipment_sources(
    source: dict[uuid.UUID, ShipmentLineRow],
) -> dict[uuid.UUID, invoicing.Source]:
    return {
        k: invoicing.Source(
            Decimal(r.qty),
            int(r.amount_minor or 0),
            int(r.net_minor or 0),
            int(r.net_amount or 0),
            int(r.tax_amount or 0),
        )
        for k, r in source.items()
    }


def _combine(
    goods: invoicing.Amounts, allowance: list[int], a_net: list[int], a_tax: list[int]
) -> ReturnAmounts:
    combined = invoicing.Amounts(
        [c + a for c, a in zip(goods.cents, allowance, strict=True)],
        list(goods.net_cents),
        [n + a for n, a in zip(goods.net, a_net, strict=True)],
        [t + a for t, a in zip(goods.tax, a_tax, strict=True)],
        list(goods.tax_types),
    )
    return ReturnAmounts(goods, a_net, a_tax, combined)


def _adjustment_share(
    source: dict[uuid.UUID, ShipmentLineRow],
    sources: dict[uuid.UUID, invoicing.Source],
    done: dict[uuid.UUID, Done],
    rows: list[ReturnLineRow],
    net_cents: list[int],
    a_net: list[int],
    i: int,
) -> tuple[int, int, int, int]:
    """調整列：原出貨分到的平台折扣 × 這張同稅別商品（退貨未稅＋折讓未稅）÷ 原出貨同稅別商品
    未稅；把原出貨這個稅別的商品退到全數的那一張取「調整列 − 已退」。一般的張數不超過剩下的金額，
    累計恰好等於原出貨的調整列。"""
    row = rows[i]
    src = sources[row.shipment_line_id]
    prior = done.get(row.shipment_line_id, _NONE).goods
    kind = row.tax_type
    same = [r for r in source.values() if r.line_kind == "item" and r.tax_type == kind]
    mine: dict[uuid.UUID, Decimal] = {}
    back = 0
    for j, r in enumerate(rows):
        if r.line_kind == "item" and r.tax_type == kind:
            mine[r.shipment_line_id] = mine.get(r.shipment_line_id, Decimal(0)) + Decimal(r.qty)
            back += net_cents[j] + a_net[j] * 100
    final = all(
        done.get(r.id, _NONE).goods.qty + mine.get(r.id, Decimal(0)) >= Decimal(r.qty) for r in same
    )
    whole = sum(int(r.net_minor or 0) for r in same)
    ratio = Decimal(back) / Decimal(whole) if whole else Decimal(0)
    out = []
    for full, used in (
        (src.amount, prior.amount),
        (src.net_cents, prior.net_cents),
        (src.net, prior.net),
        (src.tax, prior.tax),
    ):
        left = full - used
        out.append(left if final else invoicing.cap(round_half_up(Decimal(full) * ratio), left))
    return out[0], out[1], out[2], out[3]


def _cap_allowance(
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    sources: dict[uuid.UUID, invoicing.Source],
    done: dict[uuid.UUID, Done],
    net: list[int],
    tax: list[int],
    a_net: list[int],
    a_tax: list[int],
) -> None:
    """折讓的未稅元與稅額元不超過原出貨列剩下的金額（原列 − 已退已折讓 − 這張前面的退貨與折讓）：
    折讓拆稅各自四捨五入，全額折讓後再退貨時稅額才不會變成 −1。稅額先以剩下的稅額為上限，
    多出來的移到未稅（反之亦然），折讓的未稅＋稅額維持原本拆出來的合計；兩邊剩下的都不夠時
    422 allowance_exceeds。"""
    left: dict[uuid.UUID, list[int]] = {}
    for i, r in enumerate(rows):
        if r.line_kind != "item":
            continue
        key = r.shipment_line_id
        prior = done.get(key, _NONE).consumed()
        rem = left.setdefault(key, [sources[key].net - prior.net, sources[key].tax - prior.tax])
        rem[0] -= net[i]
        rem[1] -= tax[i]
        if r.allowance_minor:
            want = a_net[i] + a_tax[i]
            a_tax[i] = invoicing.cap(a_tax[i], rem[1])
            a_net[i] = invoicing.cap(want - a_tax[i], rem[0])
            a_tax[i] = invoicing.cap(want - a_net[i], rem[1])
            if a_net[i] + a_tax[i] != want:
                most = max(rem[0], 0) + max(rem[1], 0)
                raise Problem(
                    422,
                    "allowance_exceeds",
                    f"第 {source[key].line_no} 列最多還能折讓 {most} 元",
                    detail={"shipment_line_id": str(key)},
                )
            rem[0] -= a_net[i]
            rem[1] -= a_tax[i]


def compute_amounts(
    shipment: ShipmentRow,
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    done: dict[uuid.UUID, Done],
) -> ReturnAmounts:
    """商品列依原出貨明細比例（已折讓算已退），折讓依含稅與否拆稅，調整列見 `_adjustment_share`。"""
    n = len(rows)
    sources = _shipment_sources(source)
    items = [i for i, r in enumerate(rows) if r.line_kind == "item"]
    part = invoicing.proportional(
        [(rows[i].shipment_line_id, Decimal(rows[i].qty), rows[i].tax_type) for i in items],
        sources,
        {k: d.consumed() for k, d in done.items()},
        shipment.price_includes_tax,
    )
    cents, net_cents, net, tax = [0] * n, [0] * n, [0] * n, [0] * n
    for j, i in enumerate(items):
        cents[i], net_cents[i], net[i], tax[i] = (
            part.cents[j],
            part.net_cents[j],
            part.net[j],
            part.tax[j],
        )
    allowance = [r.allowance_minor for r in rows]
    a_net, a_tax = invoicing.allowance_amounts(
        allowance, [r.tax_type for r in rows], shipment.price_includes_tax
    )
    _cap_allowance(source, rows, sources, done, net, tax, a_net, a_tax)
    for i, r in enumerate(rows):
        if r.line_kind != "item":
            cents[i], net_cents[i], net[i], tax[i] = _adjustment_share(
                source, sources, done, rows, net_cents, a_net, i
            )
    goods = invoicing.Amounts(cents, net_cents, net, tax, [r.tax_type for r in rows])
    return _combine(goods, allowance, a_net, a_tax)


def _check_allowance(
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    done: dict[uuid.UUID, Done],
    amounts: ReturnAmounts,
) -> None:
    """折讓不能超過原出貨列還沒退的金額（原列小計 − 已退貨 − 已折讓 − 這張的退貨）。"""
    used: dict[uuid.UUID, int] = {}
    for i, r in enumerate(rows):
        if r.line_kind != "item":
            continue
        key = r.shipment_line_id
        prior = done.get(key, _NONE)
        base = used.setdefault(
            key, int(source[key].amount_minor or 0) - prior.goods.amount - prior.allowance
        )
        left = base - amounts.goods.cents[i]
        if r.allowance_minor > left:
            most = format_qty(Decimal(max(left, 0)) / 100)
            raise Problem(
                422,
                "allowance_exceeds",
                f"第 {source[key].line_no} 列最多還能折讓 {most} 元",
                detail={"shipment_line_id": str(key)},
            )
        used[key] = left - r.allowance_minor


def doc_amounts(
    ctx: CommandContext,
    doc: ReturnRow,
    shipment: ShipmentRow,
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
) -> ReturnAmounts:
    """過帳過的退回單用過帳時存下的金額；草稿即時計算。"""
    if rows and all(r.net_amount is not None for r in rows):
        goods = invoicing.Amounts(
            [int(r.amount_minor or 0) for r in rows],
            [int(r.net_minor or 0) for r in rows],
            [int(r.net_amount or 0) for r in rows],
            [int(r.tax_amount or 0) for r in rows],
            [r.tax_type for r in rows],
        )
        return _combine(
            goods,
            [r.allowance_minor for r in rows],
            [int(r.allowance_net or 0) for r in rows],
            [int(r.allowance_tax or 0) for r in rows],
        )
    done = returned(ctx, list(source), doc.id)
    return compute_amounts(shipment, source, rows, done)


# --- 建立與修改 -------------------------------------------------------------------------


def _disposition(value: object) -> str:
    if value is None or value == "":
        return "restock"
    if value not in DISPOSITIONS:
        raise Problem(422, "disposition_invalid", "退回的商品請選擇「放回庫存」或「報廢」")
    return str(value)


def _prefill(ctx: CommandContext, source: dict[uuid.UUID, ShipmentLineRow]) -> list[dict]:
    done = returned(ctx, list(source), None)
    out = []
    for src in source.values():
        if src.line_kind != "item":
            continue
        left = Decimal(src.qty) - done.get(src.id, _NONE).goods.qty
        if left > 0:
            out.append({"shipment_line_id": str(src.id), "qty": format_qty(left)})
    if not out:
        raise Problem(409, "nothing_to_return", "這張出貨單已經全部退回，沒有可以退的數量")
    return out


def _adjustment_row(src: ShipmentLineRow) -> ReturnLineRow:
    return ReturnLineRow(
        workspace_id=src.workspace_id,
        doc_id=uuid.uuid4(),
        line_no=0,
        source_line_id=src.id,
        shipment_line_id=src.id,
        line_kind="adjustment",
        item_id=None,
        qty=Decimal(src.qty),
        tax_type=src.tax_type,
    )


def _sync_adjustments(
    ctx: CommandContext,
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    exclude: uuid.UUID | None,
) -> list[ReturnLineRow]:
    """商品列之後接上原出貨每一個還沒退完金額的調整列（平台折扣），使用者拿不掉；這張沒有同稅別
    商品的調整列不加（金額會是 0）。"""
    items = [r for r in rows if r.line_kind == "item"]
    adjustments = [r for r in source.values() if r.line_kind != "item"]
    if not adjustments:
        return items
    done = returned(ctx, [r.id for r in adjustments], exclude)
    kept = {r.shipment_line_id: r for r in rows if r.line_kind != "item"}
    kinds = {r.tax_type for r in items}
    shipped_items = [r for r in source.values() if r.line_kind == "item"]
    returned_items = returned(ctx, [r.id for r in shipped_items], exclude)
    out = list(items)
    for src in adjustments:
        # 這張沒有同稅別的商品（退貨或折讓）時，分到的金額一定是 0，不加
        # （除非同稅別的商品都已退完、只剩尾差）
        settled = all(
            returned_items.get(r.id, _NONE).goods.qty >= Decimal(r.qty)
            for r in shipped_items
            if r.tax_type == src.tax_type
        )
        left = int(src.amount_minor or 0) - done.get(src.id, _NONE).goods.amount
        if left != 0 and (src.tax_type in kinds or settled):
            out.append(kept.get(src.id) or _adjustment_row(src))
    return out


def _validated(
    ctx: CommandContext,
    shipment: ShipmentRow,
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    exclude: uuid.UUID | None,
) -> ReturnAmounts:
    done = returned(ctx, list(source), exclude)
    _check_qty(source, rows, done)
    amounts = compute_amounts(shipment, source, rows, done)
    _check_allowance(source, rows, done, amounts)
    return amounts


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    kind = body.get("source_kind")
    if not sl.blank(kind) and kind != shipments.KIND:
        raise dl.payload_invalid("銷貨退回單只能由出貨單轉入")
    shipment_id = body.get("shipment_id")
    source_id = body.get("source_id") if not sl.blank(kind) else None
    if sl.blank(shipment_id):
        shipment_id = source_id
    elif not sl.blank(source_id) and str(source_id) != str(shipment_id):
        raise dl.payload_invalid("來源單據與出貨單不一致")
    if sl.blank(shipment_id):
        raise dl.payload_invalid("請指定原出貨單")
    shipment = shipment_of(ctx, shipment_id)
    source = _source(ctx, shipment)
    raw = dl.raw_lines(body, required=False) or _prefill(ctx, source)
    rows = _sync_adjustments(ctx, source, _lines(ctx, raw, source, shipment), None)
    _validated(ctx, shipment, source, rows, None)
    doc = docs.new_doc(
        ctx,
        ReturnRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        shipment_id=shipment.id,
        disposition=_disposition(body.get("disposition")),
        source_kind=shipments.KIND,
        source_id=shipment.id,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, ReturnLineRow, doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "disposition" in body:
        doc.disposition = _disposition(body.get("disposition"))
    if "lines" in body:
        shipment = docs.load(ctx, ShipmentRow, doc.shipment_id)
        source = _source(ctx, shipment)
        rows = _lines(ctx, dl.raw_lines(body), source, shipment)
        rows = _sync_adjustments(ctx, source, rows, doc.id)
        _validated(ctx, shipment, source, rows, doc.id)
        docs.replace_lines(ctx, ReturnLineRow, doc, rows)
    docs.touch(ctx, doc)
    return str(doc.id)


# --- 過帳 -------------------------------------------------------------------------------


def _moves(
    ctx: CommandContext,
    doc: ReturnRow,
    shipment: ShipmentRow,
    source: dict[uuid.UUID, ShipmentLineRow],
    rows: list[ReturnLineRow],
    items: dict[uuid.UUID, ItemRow],
) -> list[ledger.MoveIn]:
    out: list[ledger.MoveIn] = []
    for row in rows:
        if row.item_id is None:
            continue
        item = items[row.item_id]
        if Decimal(row.qty) == 0 or item.item_type == "service":
            continue
        src = source[row.shipment_line_id]
        house = row.warehouse_id or src.warehouse_id or shipment.warehouse_id
        if item.item_type == "bundle":
            snapshot = src.bundle_snapshot or bundles.snapshot(ctx.db, item.workspace_id, item.id)
            parts = bundles.expand(snapshot, Decimal(row.qty))
            bundle_id: uuid.UUID | None = item.id
        else:
            parts = [(item.id, Decimal(row.qty))]
            bundle_id = None
        for part_id, part_qty in parts:
            part = items.setdefault(part_id, dl.any_item(ctx, part_id))
            chosen = row.lot_id if bundle_id is None else None
            for lot_id, qty in lot_picks(ctx, shipment, src.id, part, part_qty, chosen):
                base = {
                    "item_id": part.id,
                    "warehouse_id": house,
                    "doc_kind": KIND,
                    "doc_id": doc.id,
                    "doc_line_id": row.id,
                    "doc_date": doc.doc_date,
                    "lot_id": lot_id,
                    "bundle_item_id": bundle_id,
                }
                out.append(ledger.MoveIn(qty=qty, move_kind="sales_return", **base))  # type: ignore[arg-type]
                if doc.disposition == "scrap":
                    out.append(
                        ledger.MoveIn(qty=-qty, move_kind="adjust_out", reason="scrap", **base)  # type: ignore[arg-type]
                    )
    return out


def _live_sale_request(ctx: CommandContext, shipment: ShipmentRow) -> bool:
    """原出貨有還沒撤回的 `sale` 請求（不論發票是否已開立）：退回要寫 `adjustment` 請求，
    原發票號碼還沒有時為 null，由子專案 4 在原發票開立後處理。"""
    if shipment.sale_request_id is None:
        return False
    request = invoice_requests.get(ctx.db, ctx.require_workspace().id, shipment.sale_request_id)
    return request.status != "withdrawn"


def _shipment_total(ctx: CommandContext, shipment: ShipmentRow) -> int:
    rows = dl.lines_of(ctx, ShipmentLineRow, shipment)
    return sum(int(r.net_amount or 0) + int(r.tax_amount or 0) for r in rows)


def _deposit_share(
    ctx: CommandContext, doc: ReturnRow, shipment: ShipmentRow, total: int
) -> list[dict[str, int]]:
    """原出貨扣抵過訂金時，退回按比例沖回的扣抵 `[{request_id, net, tax}]`（元，正數）：
    每筆扣抵的含稅額 × 這張退回含稅總計 ÷ 原出貨含稅總計（四捨五入），稅額依該筆扣抵的稅額比例；
    累計退回到原出貨總計的那一張取「扣抵 − 已沖回」。發票請求以 `total − Σ扣抵` 為折讓金額。"""
    applied = list(
        ctx.db.execute(
            select(ShipmentDepositRow).where(
                ShipmentDepositRow.workspace_id == shipment.workspace_id,
                ShipmentDepositRow.shipment_id == shipment.id,
                ShipmentDepositRow.reversed.is_(False),  # type: ignore[attr-defined]
            )
        ).scalars()
    )
    if not applied or total <= 0:
        return []
    ship_total = _shipment_total(ctx, shipment)
    prior_docs = list(
        ctx.db.execute(
            select(ReturnRow).where(
                ReturnRow.workspace_id == shipment.workspace_id,
                ReturnRow.shipment_id == shipment.id,
                ReturnRow.status == docs.POSTED,
                ReturnRow.id != doc.id,
            )
        ).scalars()
    )
    prior_total = 0
    prior: dict[int, tuple[int, int]] = {}
    for r in prior_docs:
        for line in dl.lines_of(ctx, ReturnLineRow, r):
            prior_total += sum(
                int(v or 0)
                for v in (line.net_amount, line.tax_amount, line.allowance_net, line.allowance_tax)
            )
        for d in r.deposit_applied or []:
            n, t = prior.get(d["request_id"], (0, 0))
            prior[d["request_id"]] = (n + d["net"], t + d["tax"])
    final = ship_total <= 0 or prior_total + total >= ship_total
    out: list[dict[str, int]] = []
    for a in applied:
        done_net, done_tax = prior.get(a.request_id, (0, 0))
        left_total, left_tax = a.net + a.tax - done_net - done_tax, a.tax - done_tax
        if final:
            share, tax = left_total, left_tax
        else:
            whole = a.net + a.tax
            share = min(round_half_up(Decimal(whole) * total / ship_total), left_total)
            tax = min(round_half_up(Decimal(a.tax) * share / whole) if whole else 0, left_tax)
        if share <= 0:
            continue
        out.append({"request_id": a.request_id, "net": share - tax, "tax": tax})
    return out


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    shipment = shipment_of(ctx, doc.shipment_id)
    source = _source(ctx, shipment)
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    synced = _sync_adjustments(ctx, source, rows, doc.id)
    if [r.id for r in synced] != [r.id for r in rows]:
        # 草稿之後其他退回單過帳，調整列要補上或拿掉（逐列增刪，不重寫商品列）
        keep, existing = {r.id for r in synced}, {r.id for r in rows}
        for r in rows:
            if r.id not in keep:
                ctx.db.delete(r)
        last = max((r.line_no for r in rows), default=0)
        for r in synced:
            if r.id not in existing:
                last += 1
                r.workspace_id, r.doc_id, r.line_no = doc.workspace_id, doc.id, last
                ctx.db.add(r)
        ctx.db.flush()
        rows = dl.lines_of(ctx, ReturnLineRow, doc)
    if not any(r.line_kind == "item" for r in rows):
        raise dl.payload_invalid("退回單沒有明細")
    amounts = _validated(ctx, shipment, source, rows, doc.id)
    items: dict[uuid.UUID, ItemRow] = {}
    for i, row in enumerate(rows):
        if row.item_id is not None:
            items.setdefault(row.item_id, dl.any_item(ctx, row.item_id))
        row.amount_minor, row.net_minor = amounts.goods.cents[i], amounts.goods.net_cents[i]
        row.net_amount, row.tax_amount = amounts.goods.net[i], amounts.goods.tax[i]
        row.allowance_net, row.allowance_tax = amounts.allowance_net[i], amounts.allowance_tax[i]
        ctx.db.add(row)
    ctx.db.flush()
    # 逐列寫入：同一張的後面幾列分配批號時，已扣掉前面幾列退回的數量
    for row in rows:
        ledger.post_moves(ctx, _moves(ctx, doc, shipment, source, [row], items))
    order = shipments.order_of(ctx, shipment)
    who = invoicing.party(ctx, shipment.customer_id, order)
    includes = shipment.price_includes_tax
    combined = amounts.combined
    deposit_share = _deposit_share(ctx, doc, shipment, combined.total)
    doc.deposit_applied = deposit_share
    payload = invoicing.common_payload(
        doc.doc_date, shipment.payment_terms, includes, shipment.invoice_by, who, combined
    )
    goods_amount = [amounts.goods.amount(i, includes) for i in range(len(rows))]
    allowance_amount = [
        amounts.allowance_net[i] + (amounts.allowance_tax[i] if includes else 0)
        for i in range(len(rows))
    ]
    payload |= {
        "deposit_applied": {
            "net": sum(d["net"] for d in deposit_share),
            "tax": sum(d["tax"] for d in deposit_share),
        },
        "shipment_id": str(shipment.id),
        "disposition": doc.disposition,
        "goods_net": sum(amounts.goods.net),
        "allowance_net": sum(amounts.allowance_net),
        "lines": [
            {
                "item_id": str(r.item_id) if r.item_id else None,
                "item_type": items[r.item_id].item_type if r.item_id else None,
                "qty": format_qty(Decimal(r.qty)),
                "amount": goods_amount[i],
                "allowance": allowance_amount[i],
            }
            for i, r in enumerate(rows)
        ],
        "reversal": False,
    }
    events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)
    if _live_sale_request(ctx, shipment):
        request = invoice_requests.create(
            ctx,
            kind="adjustment",
            source_kind="sales_return",
            source_id=doc.id,
            source_doc_no=doc.doc_no,
            original_request_id=shipment.sale_request_id,
            content=invoicing.request_content(
                ctx,
                who,
                includes,
                [
                    {
                        "item_id": str(r.item_id) if r.item_id else None,
                        "description": source[r.shipment_line_id].description
                        or (items[r.item_id].name if r.item_id else None),
                        "qty": format_qty(Decimal(r.qty)),
                        "unit_price_minor": source[r.shipment_line_id].unit_price_minor,
                        "tax_type": r.tax_type,
                        "amount": goods_amount[i] + allowance_amount[i],
                    }
                    for i, r in enumerate(rows)
                ],
                combined,
                deposit_applied=deposit_share,
                original_invoice_no=shipment.invoice_no,
            ),
        )
        doc.adjustment_request_id = request.id
    docs.mark_posted(ctx, doc)
    ctx.db.flush()
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 作廢 -------------------------------------------------------------------------------


def adjustment_label(doc: ReturnRow) -> str | None:
    if doc.adjustment_result is None:
        return None
    return ADJUSTMENT_LABELS[doc.adjustment_result].format(no=doc.adjustment_no or "")


def _blockers(ctx: CommandContext, doc: ReturnRow) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED or doc.adjustment_result is None:
        return []
    return [
        docs.VoidBlocker(
            f"這張退回單{adjustment_label(doc)}，不能作廢。",
        )
    ]


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.DRAFT:
        docs.mark_voided(ctx, doc, reason)
        return str(doc.id)
    docs.ensure_voidable(_blockers(ctx, doc))
    date_guard.check(ctx, doc.doc_date, KIND)
    if doc.adjustment_request_id is not None:
        company = ctx.require_workspace()
        request = invoice_requests.get(ctx.db, company.id, doc.adjustment_request_id)
        if invoice_requests.withdraw(ctx, request) == "too_late":
            raise Problem(
                409,
                "invoice_in_progress",
                "這張退回單的折讓或作廢正在處理中，暫時不能作廢",
            )
    ledger.reverse_moves(ctx, KIND, doc.id)
    shipments.emit_reversal(ctx, doc, EVENT_TYPE)
    docs.mark_voided(ctx, doc, reason)
    ctx.db.flush()
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def _allowance_out(cents: int) -> str:
    return format_qty(Decimal(cents) / 100)


def out(ctx: CommandContext, doc: ReturnRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    shipment = docs.load(ctx, ShipmentRow, doc.shipment_id)
    source = _source(ctx, shipment)
    done = returned(ctx, list(source), doc.id)
    amounts = doc_amounts(ctx, doc, shipment, source, rows)
    names = dl.Names(ctx).load(
        {r.item_id for r in rows if r.item_id is not None},
        {r.warehouse_id for r in rows if r.warehouse_id is not None},
        {r.lot_id for r in rows if r.lot_id is not None},
    )
    out_lines = []
    for i, r in enumerate(rows):
        src = source[r.shipment_line_id]
        out_lines.append(
            {
                "id": str(r.id),
                "line_no": r.line_no,
                "shipment_line_id": str(r.shipment_line_id),
                "line_kind": r.line_kind,
                **(
                    names.item(r.item_id)
                    if r.item_id is not None
                    else {"item_id": None, "item_code": None, "item_name": None, "unit": None}
                ),
                "description": src.description,
                "qty": format_qty(Decimal(r.qty)),
                "allowance": _allowance_out(r.allowance_minor) if r.allowance_minor else None,
                "allowance_minor": r.allowance_minor,
                "shipped_qty": format_qty(Decimal(src.qty)),
                "returned_qty": format_qty(done.get(src.id, _NONE).goods.qty),
                "unit_price_minor": src.unit_price_minor,
                "tax_type": r.tax_type,
                "amount_minor": amounts.combined.cents[i],
                "net_minor": amounts.goods.net_cents[i],
                "warehouse_id": str(r.warehouse_id) if r.warehouse_id else None,
                "warehouse_name": names.warehouse_name(r.warehouse_id) if r.warehouse_id else None,
                "lot_no": names.lot_no(r.lot_id),
                "source_line_id": str(r.source_line_id) if r.source_line_id else None,
            }
        )
    flow = [f for f in shipments.flow(ctx, shipment) if f["kind"] != KIND or f["id"] == str(doc.id)]
    if not any(f["id"] == str(doc.id) for f in flow):
        flow.append(
            {
                "kind": KIND,
                "id": str(doc.id),
                "doc_no": doc.doc_no,
                "label": "銷貨退回單",
                "state": "done" if doc.status == docs.POSTED else "pending",
                "progress": None,
            }
        )
    data = docs.header_out(
        doc,
        lines=out_lines,
        flow=flow,
        void=docs.void_out(
            _blockers(ctx, doc), allowed_status=doc.status in (docs.DRAFT, docs.POSTED)
        ),
        next_action=dl.next_post(doc, "過帳"),
    )
    order = shipments.order_of(ctx, shipment)
    customer = (
        sl.customer_names(ctx, {shipment.customer_id}).get(shipment.customer_id)
        if shipment.customer_id
        else None
    )
    combined = amounts.combined
    data |= {
        "shipment_id": str(shipment.id),
        "shipment_no": shipment.doc_no,
        "order_id": str(order.id) if order else None,
        "order_no": order.doc_no if order else None,
        "customer_id": str(shipment.customer_id) if shipment.customer_id else None,
        "customer_name": customer,
        "disposition": doc.disposition,
        "disposition_label": DISPOSITIONS[doc.disposition],
        "price_includes_tax": shipment.price_includes_tax,
        "invoice_no": shipment.invoice_no,
        "adjustment_result": doc.adjustment_result,
        "adjustment_no": doc.adjustment_no,
        "adjustment_date": doc.adjustment_date.isoformat() if doc.adjustment_date else None,
        "adjustment_label": adjustment_label(doc),
        "goods_net": str(sum(amounts.goods.net)),
        "allowance_net": str(sum(amounts.allowance_net)),
        "net": str(combined.total_net),
        "tax": str(combined.total_tax),
        "total": str(combined.total),
    }
    if can_see_cost(ctx):
        # 退回入庫的商品成本（報廢的另一筆出庫不算）；毛利是這張退回沖掉的毛利
        costs, total_cost = costing.doc_costs(
            ctx.db, doc.workspace_id, KIND, doc, [r.id for r in rows], ("sales_return",), sign=1
        )
        for line, cost in zip(out_lines, costs, strict=True):
            line["cost_minor"] = cost
        net_cents = sum(amounts.goods.net_cents)
        data["total_cost_minor"] = total_cost
        data["gross_margin_minor"] = net_cents - total_cost if total_cost is not None else None
    return data


def summary(ctx: CommandContext, doc: ReturnRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    shipment = docs.load(ctx, ShipmentRow, doc.shipment_id)
    amounts = doc_amounts(ctx, doc, shipment, _source(ctx, shipment), rows)
    name = (
        sl.customer_names(ctx, {shipment.customer_id}).get(shipment.customer_id)
        if shipment.customer_id
        else None
    )
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "party_name": name,
        "total": str(amounts.combined.total),
        "row_version": doc.row_version,
    }
