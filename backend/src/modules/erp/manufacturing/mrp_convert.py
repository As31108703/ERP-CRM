"""物料需求規劃的執行、讀取與轉單（子專案 2 §5.9）。

- `run(ctx, body)`（`mrp.run`）：以今天計算（`mrp.compute`），寫一筆 `mfg_mrp_run` 與各建議列，
  `as_of_event_seq` 是公司目前最後一個事件的 seq，`as_of_fingerprint` 是計算依據的指紋
  （`fingerprint`）；回傳 run id。
- `latest(ctx)`：最新一次計算與各列（見 `mrp_router`）；`stale` = 目前的指紋與計算時不同。
- 指紋 = 事件 seq、採購單／訂單／工單／BOM 各自的筆數與 `row_version` 合計，以及商品影響計算
  的欄位（安全存量、前置天數、補貨方式等；不含預設供應商）的雜湊。確認採購單、下達工單、改商品
  主檔都不寫事件，但單據每次異動都讓 `row_version` 加 1，筆數則抓得到刪除的草稿。
- `convert(ctx, body, run_id)`（`mrp.convert`，`{line_ids}`）：整筆在同一個交易，任何一項不通過
  就什麼都不建立：
  - 不是最新一次計算，或計算後資料已有變動（指紋不同）409 `mrp_run_stale`；找不到（含別家
    公司的）run 或列 404 `record_missing`；
  - 任一列已轉單 409 `mrp_line_converted`；
  - 供應商取商品**目前**的預設供應商（列上存的只是計算當時的值，供顯示），外購或委外的列沒有
    時 422 `supplier_required`，`detail.items = [{item_id, code, name}]`；
  - 外購依供應商以 `purchasing.api.create_draft_orders` 建採購單草稿（預計到貨日 = 需要日）；
    自製與委外每列以 `work_orders.create_draft` 建一張工單草稿（預計開工 = 建議下單日、預計完工
    = 需要日，委外帶供應商），沒有使用中 BOM 時 409 `bom_missing`；
  - 來源一律是 `source_kind = "mfg_mrp_run"`、`source_id = run id`；回寫各列的 `converted_*`；
    回傳第一張建立的單據 id；最後以轉單後的資料更新 run 的指紋，這次轉出的單據不會讓 run
    過時，同一次計算的其他列仍可接著轉單。
"""

import uuid
from typing import Any

from sqlalchemy import select, text

from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory import items as item_defs
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.manufacturing import boms, mrp, work_orders
from src.modules.erp.manufacturing.entity import MrpLineRow, MrpRunRow
from src.modules.erp.manufacturing.wo_entity import WorkOrderRow
from src.modules.erp.purchasing import api as purchasing
from src.modules.erp.purchasing import lines as pur_lines
from src.modules.erp.purchasing import orders as po
from src.modules.erp.purchasing.entity import OrderRow
from src.platform import events
from src.platform.context import CommandContext
from src.platform.records import parse_id

SOURCE_KIND = "mfg_mrp_run"
CONVERT_KEYS = {"line_ids"}
LINE_IDS_MAX = 500
# 指紋涵蓋的單據與 BOM：都有 workspace_id 與每次異動加 1 的 row_version
FINGERPRINT_TABLES = ("pur_order", "sal_order", "mfg_work_order", "mfg_bom", "inv_warehouse")
# 商品只看影響計算的欄位：預設供應商在轉單時才讀目前的值，補設定供應商不會讓計算過時
ITEM_PLAN_FIELDS = (
    "item_type",
    "replenish",
    "allow_fraction",
    "stock_unit",
    "safety_stock",
    "lead_time_days",
    "min_order_qty",
    "order_multiple",
    "archived_at",
)
_ITEM_ROW = "concat_ws(',', id, " + ", ".join(ITEM_PLAN_FIELDS) + ")"
_FINGERPRINT = text(
    "SELECT concat_ws('|', "
    "(SELECT COALESCE(max(last_seq), 0) FROM evt_company_seq WHERE company_id = :c), "
    + ", ".join(
        f"(SELECT count(*) || ':' || COALESCE(sum(row_version), 0) FROM {t} "
        "WHERE workspace_id = :c)"
        for t in FINGERPRINT_TABLES
    )
    + f", (SELECT count(*) || ':' || COALESCE(md5(string_agg({_ITEM_ROW}, ';' ORDER BY id)), '') "
    "FROM inv_item WHERE workspace_id = :c))"
)


def fingerprint(ctx: CommandContext) -> str:
    """計算依據的指紋（見模組說明）；資料有任何異動時就不同。"""
    return ctx.db.execute(_FINGERPRINT, {"c": ctx.require_workspace().id}).scalar_one()


def _run_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這次物料需求計算，可能屬於其他公司")


def _line_missing() -> Problem:
    return Problem(404, "record_missing", "找不到勾選的建議，請重新整理後再試")


# --- 執行 -------------------------------------------------------------------------------


def run(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    dl.only_keys(body, set())
    company_id = ctx.require_workspace().id
    today = dl.today(ctx)
    planned = mrp.compute(ctx.db, company_id, today)
    row = MrpRunRow(
        workspace_id=company_id,
        id=uuid.uuid4(),
        run_at=ctx.now,
        run_by=docs.account_id(ctx),
        as_of_event_seq=events.last_seq(ctx.db, company_id),
        as_of_fingerprint=fingerprint(ctx),
        today=today,
    )
    ctx.db.add(row)
    ctx.db.flush()
    for no, p in enumerate(planned, start=1):
        ctx.db.add(
            MrpLineRow(
                workspace_id=company_id,
                run_id=row.id,
                line_no=no,
                kind=p.kind,
                item_id=p.item_id,
                supplier_id=p.supplier_id,
                qty=p.qty,
                due_date=p.due_date,
                release_date=p.release_date,
                late=p.late,
                reason=p.reason,
                drafts=list(p.drafts),
            )
        )
    ctx.db.flush()
    return str(row.id)


# --- 讀取 -------------------------------------------------------------------------------


def _latest_run(ctx: CommandContext) -> MrpRunRow | None:
    company_id = ctx.require_workspace().id
    return (
        ctx.db.execute(
            select(MrpRunRow)
            .where(MrpRunRow.workspace_id == company_id)
            .order_by(MrpRunRow.seq.desc())  # type: ignore[union-attr]
            .limit(1)
        )
        .scalars()
        .first()
    )


def _lines(ctx: CommandContext, run: MrpRunRow) -> list[MrpLineRow]:
    return list(
        ctx.db.execute(
            select(MrpLineRow)
            .where(MrpLineRow.workspace_id == run.workspace_id, MrpLineRow.run_id == run.id)
            .order_by(MrpLineRow.line_no)  # type: ignore[arg-type]
        ).scalars()
    )


def _account_name(ctx: CommandContext, account_id: uuid.UUID | None) -> str | None:
    if account_id is None:
        return None
    return ctx.db.execute(
        text("SELECT display_name FROM account WHERE id = :a"), {"a": account_id}
    ).scalar()


def latest(ctx: CommandContext) -> dict[str, Any]:
    run = _latest_run(ctx)
    if run is None:
        return {"run": None}
    rows = _lines(ctx, run)
    item_rows = boms.items_by_id(ctx.db, run.workspace_id, {r.item_id for r in rows})
    names = pur_lines.party_names(ctx, {r.supplier_id for r in rows if r.supplier_id})
    lines = []
    for r in rows:
        item = item_rows.get(r.item_id)
        lines.append(
            {
                "id": str(r.id),
                "kind": r.kind,
                "kind_label": item_defs.REPLENISH_LABELS.get(r.kind, r.kind),
                "item_id": str(r.item_id),
                "code": item.code if item else None,
                "name": item.name if item else None,
                "unit": item.stock_unit if item else None,
                "qty": format_qty(r.qty),
                "due_date": r.due_date.isoformat(),
                "release_date": r.release_date.isoformat(),
                "late": r.late,
                "supplier_id": str(r.supplier_id) if r.supplier_id else None,
                "supplier_name": names.get(r.supplier_id) if r.supplier_id else None,
                "reason": r.reason,
                "drafts": [{"kind": d["kind"], "doc_no": d["doc_no"]} for d in r.drafts],
                "converted": (
                    {
                        "kind": r.converted_kind,
                        "id": str(r.converted_id),
                        "doc_no": r.converted_doc_no,
                    }
                    if r.converted_id is not None
                    else None
                ),
            }
        )
    return {
        "run": {
            "id": str(run.id),
            "run_at": run.run_at.isoformat(),
            "run_by_name": _account_name(ctx, run.run_by),
            "stale": fingerprint(ctx) != run.as_of_fingerprint,
            "lines": lines,
        }
    }


# --- 轉單 -------------------------------------------------------------------------------


def _line_ids(body: dict[str, Any]) -> list[uuid.UUID]:
    raw = body.get("line_ids")
    if not isinstance(raw, list) or not raw or len(raw) > LINE_IDS_MAX:
        raise dl.payload_invalid("請勾選要轉單的建議")
    out: list[uuid.UUID] = []
    for value in raw:
        parsed = parse_id(value) if isinstance(value, str) else None
        if parsed is None:
            raise _line_missing()
        if parsed not in out:
            out.append(parsed)
    return out


def _stale(*, changed: bool = False) -> Problem:
    message = (
        "庫存、訂單、工單或商品資料在計算後有變動，請重新計算後再轉單"
        if changed
        else "這不是最新一次的計算結果，請重新整理後，以最新的建議轉單"
    )
    return Problem(409, "mrp_run_stale", message)


def _converted(rows: list[MrpLineRow]) -> Problem:
    return Problem(
        409,
        "mrp_line_converted",
        "勾選的建議中有已經轉過單的，請重新整理後再試",
        detail={"line_ids": [str(r.id) for r in rows]},
    )


def _supplier_required(items: list[ItemRow]) -> Problem:
    names = "、".join(i.name for i in items)
    return Problem(
        422,
        "supplier_required",
        f"請先替這些商品設定預設供應商：{names}",
        detail={"items": [{"item_id": str(i.id), "code": i.code, "name": i.name} for i in items]},
    )


def convert(
    ctx: CommandContext, body: dict[str, Any], rid: str | None = None, _v: int | None = None
) -> str:
    dl.only_keys(body, CONVERT_KEYS)
    company_id = ctx.require_workspace().id
    run_id = parse_id(rid)
    run = ctx.db.get(MrpRunRow, {"workspace_id": company_id, "id": run_id}) if run_id else None
    if run is None:
        raise _run_missing()
    wanted = _line_ids(body)
    latest_run = _latest_run(ctx)
    if latest_run is None or latest_run.id != run.id:
        raise _stale()
    if fingerprint(ctx) != run.as_of_fingerprint:
        raise _stale(changed=True)
    by_id = {r.id: r for r in _lines(ctx, run)}
    if any(i not in by_id for i in wanted):
        raise _line_missing()
    rows = [by_id[i] for i in wanted]
    rows.sort(key=lambda r: r.line_no)
    done = [r for r in rows if r.converted_id is not None]
    if done:
        raise _converted(done)
    item_rows = boms.items_by_id(ctx.db, company_id, {r.item_id for r in rows})
    for r in rows:
        if r.kind != mrp.MAKE:
            # 商品目前的預設供應商（計算後才補設定的也算），回寫到列上供顯示
            r.supplier_id = item_rows[r.item_id].default_supplier_id
    missing = [item_rows[r.item_id] for r in rows if r.kind != mrp.MAKE and r.supplier_id is None]
    if missing:
        raise _supplier_required(missing)

    first: uuid.UUID | None = None
    buys = [r for r in rows if r.kind == mrp.BUY]
    if buys:
        created = purchasing.create_draft_orders(
            ctx,
            [
                purchasing.DraftPoLine(
                    item_id=r.item_id,
                    supplier_id=r.supplier_id,  # type: ignore[arg-type]
                    qty=r.qty,
                    expected_date=r.due_date,
                )
                for r in buys
            ],
            source_kind=SOURCE_KIND,
            source_id=run.id,
        )
        orders = {o.supplier_id: o for o in (docs.load(ctx, OrderRow, i) for i in created)}
        for r in buys:
            order = orders[r.supplier_id]  # type: ignore[index]
            _mark(r, po.KIND, order.id, order.doc_no)
        first = created[0]
    for r in rows:
        if r.kind == mrp.BUY:
            continue
        wo_id = work_orders.create_draft(
            ctx,
            item_id=r.item_id,
            planned_qty=r.qty,
            planned_start=r.release_date,
            planned_end=r.due_date,
            subcontract=r.kind == mrp.SUBCONTRACT,
            supplier_id=r.supplier_id if r.kind == mrp.SUBCONTRACT else None,
            source_kind=SOURCE_KIND,
            source_id=run.id,
        )
        wo = docs.load(ctx, WorkOrderRow, wo_id)
        _mark(r, work_orders.KIND, wo.id, wo.doc_no)
        first = first or wo.id
    ctx.db.flush()
    # 這次轉出的單據不算計算後的變動：更新指紋，同一次計算的其他列仍可接著轉單
    run.as_of_fingerprint = fingerprint(ctx)
    ctx.db.add(run)
    ctx.db.flush()
    assert first is not None
    return str(first)


def _mark(row: MrpLineRow, kind: str, doc_id: uuid.UUID, doc_no: str) -> None:
    row.converted_kind = kind
    row.converted_id = doc_id
    row.converted_doc_no = doc_no
