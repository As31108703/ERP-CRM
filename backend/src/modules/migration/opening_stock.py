"""搬遷的期初庫存（細部設計 §5.3.2 第 5 項、§5.3.6）：依（倉庫, 商品, 批號）匯入開帳日前一天
結束時的在庫數量與單位成本，寫成子專案 2 的庫存期初開帳單（`OB`）並過帳。

上傳參數只接受空的或 `existing_policy = "skip"`（期初資料不提供更新，`kinds.params_for`）；
已完成開帳時上傳 409 `opening_completed`（寫入時同樣檢查）。

預檢（只讀；權威鍵整批查詢，比對只用 `normalize_code`，不以名稱比對）：
- 商品：不在系統 → `item_missing`；只在本公司還沒確認的商品批次裡 → `item_not_committed`；
  已封存 → `item_archived`；組合商品 → `bundle_in_opening`；勞務 → `service_in_opening`。
- 倉庫：空白為總倉（`inventory.api.default_warehouse_id`）；代號不存在或已封存 →
  `warehouse_missing`（列出目前未封存的倉庫）。
- 批號：批號管理的商品沒填 → `lot_required`；非批號商品填了 → warning `lot_not_tracked`
  （寫入時忽略批號與有效期限）；超過長度 → `text_too_long`。
- 數量 ≤ 0 或格式不對 → `qty_invalid`；商品不允許小數卻有小數 → `quantity_fraction`。
- 單位成本：負數或超出範圍 → `money_invalid`；以 `round_half_up(元 × 100)` 換成分後是 0 →
  warning `unit_cost_zero`。
- 批號商品的有效期限早於開帳日 → warning `expiry_past`。
- 同一（倉庫, 商品, 批號）兩列 → `duplicate_in_file`；已有已過帳的期初開帳單明細 →
  `opening_exists`（期初單據要改請作廢重匯）。

寫入（背景工作，系統身分代表確認的人；不呼叫 `permissions.check`）：依倉庫分組（檔案順序），
每個倉庫一張期初開帳單（明細超過 `doc_lines.LINES_MAX` 列時每 `LINES_MAX` 列一張），
`opening.create_opening(ctx, {"lines": …}, source_kind="migration_batch", source_id=批次 id)` 後
`post_opening`，同一個交易；每列的 `created_ref` 是它所在的期初開帳單 id。任何 `Problem`（例如會計
的期初金額檢查：開帳傳票已過帳 409 `opening_posted`）以 `RowCommitError`（那張單的第一列）拋出，
整批回滾；使用者取消略過的合計列也是。

作廢重匯：`void_batch(ctx, body)`（命令 `migration.void_opening_batch {batch_id}`，由 router 掛上）
對批次建立而還沒作廢的每張期初開帳單呼叫 `void_opening(..., reason="搬遷重匯")`；已完成開帳
409 `opening_completed`；會計的期初金額檢查照樣適用（開帳傳票已過帳時 409 `opening_posted`，
`migration.reopen` 不自動沖回開帳傳票；裁定 R-18）。
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlmodel import Session, col

from src.core.money import INT_MAX
from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.common.settings import opening_date
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory import bundles, lots, opening
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.ledger_entity import OpeningRow
from src.modules.migration import fields, kinds, lookup, rules, state
from src.modules.migration.messages import (
    LOT_EXPIRY_ROW,
    LOT_EXPIRY_ROW_HINT,
    LOT_EXPIRY_SYSTEM,
    LOT_EXPIRY_SYSTEM_HINT,
    NO_EXPIRY,
    OPENING_EXISTS_STOCK,
    warehouses_text,
)
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport import service as fileimport_service
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    NormalizedRow,
    RowCommitError,
    RowResult,
    set_created_ref,
)

KDEF = fields.OPENING_STOCK
KIND = KDEF.kind
SOURCE_KIND = "migration_batch"
VOID_REASON = "搬遷重匯"
VOID_ACTION = "migration.void_opening_batch"
# 批次結果（`imp_batch.result`）裡的作廢時間
VOIDED_AT = "voided_at"


def _slash(day: date) -> str:
    return day.strftime("%Y/%m/%d")


def _main_warehouse(ctx: CommandContext) -> uuid.UUID | None:
    try:
        return inventory_api.default_warehouse_id(ctx.db, ctx.require_workspace().id)
    except Problem:
        return None


def _cost_minor(value: Decimal) -> int:
    """單位成本（元）→ 分：`round_half_up(元 × 100)`。"""
    return round_half_up(value * 100)


def upload_params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """上傳參數：同 `kinds.params_for`，另外已完成開帳時 409 `opening_completed`。"""
    out = kinds.params_for(KDEF)(ctx, body)
    if state.opening_completed(ctx.db, ctx.require_workspace().id):
        raise state.opening_completed_problem()
    return out


# --- 預檢 -------------------------------------------------------------------------------


def _item_problem(
    checks: rules.Checks, r: NormalizedRow, ref: lookup.ItemRef | None, pending: set[str]
) -> bool:
    """商品本身的問題（不在系統、還沒確認、封存、沒有庫存的型態）；有問題時回傳 True。"""
    code = r.values["item_code"]
    params = {"field": "item_code", "value": code}
    if ref is None:
        missing = "item_not_committed" if normalize_code(code) in pending else "item_missing"
        checks.error(r.row_no, missing, **params)
    elif ref.archived:
        checks.error(r.row_no, "item_archived", **params)
    elif ref.item_type == "bundle":
        checks.error(r.row_no, "bundle_in_opening", **params)
    elif ref.item_type not in bundles.STOCKED_TYPES:
        checks.error(r.row_no, "service_in_opening", **params)
    else:
        return False
    return True


def _lot_conflicts(
    checks: rules.Checks,
    new_lots: dict[tuple[uuid.UUID, str], list[tuple[int, date | None]]],
    lot_text: dict[int, tuple[str, str]],
) -> None:
    """同一個新批號在檔案裡有不同的有效期限（含空白）：過帳時只有最先建立批號的那一列算數，
    其他列的日期會被丟掉，所以每一列都標 error，指出另一個日期的第一列。"""
    for entries in new_lots.values():
        if len({expiry for _, expiry in entries}) < 2:
            continue
        for row_no, expiry in entries:
            other_row, other = next((n, e) for n, e in entries if e != expiry)
            item_code, lot = lot_text[row_no]
            checks.error(
                row_no,
                "lot_expiry_conflict",
                field="expiry_date",
                item_code=item_code,
                lot_no=lot,
                value=_slash(expiry) if expiry else NO_EXPIRY,
                source=LOT_EXPIRY_ROW.format(other_row=other_row),
                kept=_slash(other) if other else NO_EXPIRY,
                hint=LOT_EXPIRY_ROW_HINT,
            )


def _precheck(
    ctx: CommandContext, _batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    checks = rules.Checks()
    company_id = ctx.require_workspace().id
    day = opening_date(ctx.db, company_id)
    houses = lookup.warehouses_by_code(ctx.db, company_id)
    active = [h for h in houses.values() if not h.archived]
    house_list = warehouses_text([(h.code, h.name) for h in active])
    main = _main_warehouse(ctx)
    by_code = lookup.items_by_code(ctx.db, company_id, (r.values["item_code"] for r in rows))
    missing = any(normalize_code(r.values["item_code"]) not in by_code for r in rows)
    pending = lookup.pending_item_codes(ctx.db, company_id, ctx.now) if missing else set()
    lot_expiry = lookup.lot_expiries(
        ctx.db, company_id, {ref.id for ref in by_code.values() if ref.lot_tracked}
    )
    # 檔案裡新批號的列：（商品 id, 批號鍵）→ [(列號, 有效期限)]
    new_lots: dict[tuple[uuid.UUID, str], list[tuple[int, date | None]]] = {}
    lot_text: dict[int, tuple[str, str]] = {}
    # 列號 →（倉庫 id, 商品 id, 批號鍵）與顯示用的（倉庫代號, 商品編號, 批號）
    keys: dict[int, lookup.OpeningKey] = {}
    shown: dict[int, tuple[str, str, str | None]] = {}
    for r in rows:
        v = r.values
        code = v["item_code"]
        house_code = v.get("warehouse_code")
        if house_code is None:
            house_id = main
            house_label = next((h.code for h in active if h.id == main), "")
            if main is None:
                checks.error(
                    r.row_no,
                    "warehouse_missing",
                    field="warehouse_code",
                    value="（空白）",
                    warehouses=house_list,
                )
        else:
            house = houses.get(normalize_code(house_code))
            house_id = house.id if house is not None and not house.archived else None
            house_label = house.code if house is not None else house_code
            if house_id is None:
                checks.error(
                    r.row_no,
                    "warehouse_missing",
                    field="warehouse_code",
                    value=house_code,
                    warehouses=house_list,
                )
        ref = by_code.get(normalize_code(code))
        if _item_problem(checks, r, ref, pending):
            continue
        assert ref is not None
        lot = v.get("lot_no")
        lot_key: str | None = None
        if ref.lot_tracked:
            rules.too_long(checks, r, KDEF, {"lot_no": lots.LOT_NO_MAX})
            expiry = v.get("expiry_date")
            if not lot:
                checks.error(r.row_no, "lot_required", field="lot_no", item_code=code)
            else:
                lot_key = normalize_code(lot)
                lot_text[r.row_no] = (code, lot)
                if (ref.id, lot_key) in lot_expiry:
                    # 既有批號：過帳時沿用它的有效期限（`resolve_lot`），檔案的不同日期會被丟掉
                    kept = lot_expiry[(ref.id, lot_key)]
                    if expiry is not None and expiry != kept:
                        checks.error(
                            r.row_no,
                            "lot_expiry_conflict",
                            field="expiry_date",
                            item_code=code,
                            lot_no=lot,
                            value=_slash(expiry),
                            source=LOT_EXPIRY_SYSTEM,
                            kept=_slash(kept) if kept else NO_EXPIRY,
                            hint=LOT_EXPIRY_SYSTEM_HINT.format(
                                kept=_slash(kept) if kept else NO_EXPIRY
                            ),
                        )
                    expiry = kept if expiry is None else expiry
                else:
                    new_lots.setdefault((ref.id, lot_key), []).append((r.row_no, expiry))
            if expiry is not None and expiry < day:
                checks.warning(
                    r.row_no,
                    "expiry_past",
                    field="expiry_date",
                    value=_slash(expiry),
                    opening_date=_slash(day),
                )
        elif lot:
            checks.warning(r.row_no, "lot_not_tracked", field="lot_no", value=lot, item_code=code)
        try:
            parse_qty(v["qty"], allow_fraction=ref.allow_fraction)
        except Problem as exc:
            qty_code = "quantity_fraction" if exc.code == "quantity_fraction" else "qty_invalid"
            checks.error(
                r.row_no,
                qty_code,
                **rules.field_params(KDEF, "qty"),
                value=rules.num(v["qty"]),
                item_code=code,
            )
        cost = v["unit_cost"]
        if cost < 0 or cost * 100 > INT_MAX:
            checks.error(
                r.row_no,
                "money_invalid",
                **rules.field_params(KDEF, "unit_cost"),
                value=rules.num(cost),
            )
        elif _cost_minor(cost) == 0:
            checks.warning(r.row_no, "unit_cost_zero", field="unit_cost")
        elif _cost_minor(cost) != cost * 100:
            checks.warning(
                r.row_no,
                "cost_rounded",
                field="unit_cost",
                value=rules.num(cost),
                rounded=rules.num(Decimal(_cost_minor(cost)) / 100),
            )
        if house_id is not None and not (ref.lot_tracked and lot_key is None):
            keys[r.row_no] = (house_id, ref.id, lot_key)
            shown[r.row_no] = (house_label, ref.code, lot if ref.lot_tracked else None)
    _lot_conflicts(checks, new_lots, lot_text)
    keyed = [r for r in rows if r.row_no in keys]
    dup = rules.dups(keyed, lambda r: keys[r.row_no])
    existing = lookup.posted_opening_keys(ctx.db, company_id, {k[1] for k in keys.values()})
    for row_no, key in keys.items():
        code = shown[row_no][1]
        if row_no in dup:
            checks.error(
                row_no,
                "duplicate_in_file",
                **rules.field_params(KDEF, "item_code"),
                value=code,
                other_row=dup[row_no],
            )
        elif key in existing:
            house_code, item_code, lot = shown[row_no]
            target = f"倉庫 {house_code} 的商品 {item_code}"
            if lot:
                target += f" 批號 {lot}"
            checks.error(
                row_no,
                "opening_exists",
                field="item_code",
                target=target,
                hint=OPENING_EXISTS_STOCK,
            )
    return checks.out()


# --- 寫入 -------------------------------------------------------------------------------


def _line(v: dict[str, Any], item: lookup.ItemRef, house_id: uuid.UUID) -> dict[str, Any]:
    line: dict[str, Any] = {
        "item_id": str(item.id),
        "warehouse_id": str(house_id),
        "qty": format_qty(v["qty"]),
        "unit_cost_minor": _cost_minor(v["unit_cost"]),
    }
    if item.lot_tracked:
        line["lot_no"] = v["lot_no"]
        if v.get("expiry_date") is not None:
            line["expiry_date"] = v["expiry_date"].isoformat()
    return line


def _create_and_post(
    ctx: CommandContext, batch: ImpBatchRow, lines: list[dict[str, Any]]
) -> uuid.UUID:
    doc_id = opening.create_opening(
        ctx, {"lines": lines}, source_kind=SOURCE_KIND, source_id=batch.id
    )
    doc = ctx.db.get(OpeningRow, {"workspace_id": ctx.require_workspace().id, "id": doc_id})
    assert doc is not None
    return opening.post_opening(ctx, doc_id, doc.row_version)


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    k = fileimport.get_kind(KIND)
    assert k is not None
    company_id = ctx.require_workspace().id
    if state.opening_completed(ctx.db, company_id):
        raise state.opening_completed_problem()
    typed = [(r.row_no, fileimport.typed_values(k, r.values)) for r in rows]
    for row_no, v in typed:
        if kinds.is_total_row(KIND, v):
            raise RowCommitError(row_no, rules.total_row_problem())
    houses = lookup.warehouses_by_code(ctx.db, company_id)
    main = _main_warehouse(ctx)
    by_code = lookup.items_by_code(ctx.db, company_id, (v["item_code"] for _, v in typed))
    # 倉庫 id →（列號, 明細），依檔案中第一次出現的順序
    groups: dict[uuid.UUID, list[tuple[int, dict[str, Any]]]] = {}
    for row_no, v in typed:
        house_code = v.get("warehouse_code")
        house_id = main if house_code is None else houses[normalize_code(house_code)].id
        if house_id is None:  # 預檢已確認倉庫存在（重跑預檢相同才會寫入）
            raise RuntimeError("期初庫存的倉庫不存在")
        item = by_code[normalize_code(v["item_code"])]
        groups.setdefault(house_id, []).append((row_no, _line(v, item, house_id)))
    doc_count = 0
    for entries in groups.values():
        for start in range(0, len(entries), dl.LINES_MAX):
            chunk = entries[start : start + dl.LINES_MAX]
            first = chunk[0][0]
            lines = [line for _, line in chunk]
            doc_id = rules.row_call(first, lambda lines=lines: _create_and_post(ctx, batch, lines))
            doc_count += 1
            for row_no, _ in chunk:
                set_created_ref(ctx, batch.id, row_no, doc_id)
    rules.finish(ctx, batch, KIND, {"rows": len(typed), "docs": doc_count})
    return CommitResult(str(batch.id), {"created": len(typed), "docs": doc_count, "skipped": 0})


# --- 作廢重匯 ---------------------------------------------------------------------------


def _batch_id(body: dict[str, Any]) -> uuid.UUID:
    if set(body) != {"batch_id"} or not isinstance(body["batch_id"], str):
        raise Problem(422, "payload_invalid", "參數不符")
    try:
        return uuid.UUID(body["batch_id"])
    except ValueError:
        raise fileimport_service.batch_missing() from None


def void_batch(ctx: CommandContext, body: dict[str, Any]) -> str:
    """作廢搬遷批次建立的期初開帳單（見模組說明），回傳批次 id。"""
    company_id = ctx.require_workspace().id
    batch = ctx.db.get(ImpBatchRow, _batch_id(body))
    if batch is None or batch.company_id != company_id or batch.kind != KIND:
        raise fileimport_service.batch_missing()
    if batch.status != fileimport_service.COMMITTED:
        raise Problem(409, "import_not_committed", "這批期初庫存還沒有寫入，不需要作廢")
    if state.ensure(ctx.db, company_id).opening_status == state.COMPLETED:
        raise state.opening_completed_problem()
    found = ctx.db.execute(
        select(OpeningRow)
        .where(
            col(OpeningRow.workspace_id) == company_id,
            col(OpeningRow.source_kind) == SOURCE_KIND,
            col(OpeningRow.source_id) == batch.id,
            col(OpeningRow.status) != docs.VOIDED,
        )
        .order_by(col(OpeningRow.doc_no))
    ).scalars()
    targets = [(doc.id, doc.row_version) for doc in found]
    if not targets:
        raise Problem(409, "opening_voided", "這批期初庫存已經作廢了，可以重新匯入")
    for doc_id, version in targets:
        opening.void_opening(ctx, doc_id, version, reason=VOID_REASON)
    # 批次記下已作廢（批次輸出的 `result`、精靈步驟的狀態與批次清單都看它），一筆批次稽核紀錄
    batch.result = {
        **(batch.result or {}),
        VOIDED_AT: ctx.now.isoformat(),
        "voided_docs": len(targets),
    }
    batch.updated_at = ctx.now
    ctx.db.add(batch)
    audit.note(
        ctx,
        target_kind=fileimport.TARGET_KIND,
        target_id=str(batch.id),
        changes={"kind": {"to": KIND}, "voided_docs": {"to": len(targets)}},
    )
    return str(batch.id)


def voided(batch: ImpBatchRow) -> bool:
    """批次結果記下的作廢（`void_batch`）。精靈的狀態用 `voided_batches`（另看單據本身）。"""
    return bool((batch.result or {}).get(VOIDED_AT))


def voided_batches(
    db: Session, company_id: uuid.UUID, batches: list[ImpBatchRow]
) -> set[uuid.UUID]:
    """已作廢的期初庫存批次：批次結果記下作廢，或批次建立的期初開帳單全部已作廢（使用者在
    期初開帳頁逐張作廢的也算）。"""
    ids = [b.id for b in batches if b.kind == KIND and b.status == fileimport_service.COMMITTED]
    out = {b.id for b in batches if b.id in ids and voided(b)}
    if not ids:
        return out
    rows = db.execute(
        select(OpeningRow.source_id)
        .where(
            col(OpeningRow.workspace_id) == company_id,
            col(OpeningRow.source_kind) == SOURCE_KIND,
            col(OpeningRow.source_id).in_(ids),
        )
        .group_by(col(OpeningRow.source_id))
        .having(func.bool_and(col(OpeningRow.status) == docs.VOIDED))
    ).scalars()
    return out | {r for r in rows if r is not None}


kinds.register(KIND, precheck=_precheck, commit=_commit, params=upload_params)
