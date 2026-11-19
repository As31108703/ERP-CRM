"""搬遷主檔匯入（細部設計 §5.3.2 第 1–4a 項）：倉庫、商品、組合商品組成、客戶、供應商、會員。

共同規則：
- 上傳參數 `{"existing_policy": "skip" | "update"}`（預設 `skip`，上傳後可以用 `params` 修改）。
- 比對只用權威鍵與通用機械正規化（`lookup`）：倉庫代號、商品編號（`normalize_code`）、條碼
  （`normalize_barcode`）、往來對象編號與統一編號（只留數字）、會員編號與手機（只留數字）。
  **不以名稱比對**：同名的不同編號是兩筆資料。
- 預檢只讀：每種權威鍵一次查完（`lookup`），不逐列查詢。
  - 檔案內同一權威鍵出現兩次 → 兩列都是 error（互相指出列號）。
  - 權威鍵已在系統 → `existing`；`skip` 時只標已存在、不再檢查其他欄位（寫入時略過），
    `update` 時照常檢查（寫入時呼叫 `update_*`）。權威鍵屬於已封存的資料 → error。
- 寫入（背景工作，系統身分代表按確認的人）：逐列呼叫子專案 2 的服務層函式（不是 HTTP、
  不直接寫資料表），每列以 `set_created_ref` 記下寫出（或更新）的資料 id；任何 `Problem` 以
  `RowCommitError(row_no, problem)` 拋出，整批回滾。最後一筆稽核紀錄（目標是匯入批次）、
  開帳狀態改為 `in_progress`，命令結果是批次 id，批次結果 `{created, updated, skipped}`。
- 預檢與寫入都不呼叫 `permissions.check`（框架已檢查確認的人仍有上傳權限）；使用者取消略過的
  合計列在寫入時以 `RowCommitError` 拒絕。

金額欄（價格）以元輸入、最多 2 位小數，寫入時 ×100 轉成分（第 3 位小數是 `money_precision`）。
"""

import uuid
from collections.abc import Callable, Hashable, Iterable
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlmodel import Session

from src.core.money import INT_MAX
from src.core.problem import Problem
from src.core.tax import TAX_TYPE_LABELS
from src.core.text import digits_only
from src.modules.company import tax_id as tax_ids
from src.modules.crm import records as crm_records
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory import bundles, items, warehouses
from src.modules.erp.inventory.codes import normalize_barcode, normalize_code
from src.modules.erp.inventory.entity import BundleLineRow
from src.modules.erp.parties import service as parties
from src.modules.erp.retail import members
from src.modules.migration import fields, kinds, lookup, state
from src.modules.migration.messages import PHONE_TAKEN_ERROR, PHONE_TAKEN_EXISTING
from src.platform import audit, registry
from src.platform.context import CommandContext
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    Level,
    NormalizedRow,
    RowCommitError,
    RowResult,
    set_created_ref,
)

CENT = Decimal("0.01")
SHELF_LIFE_MAX = 36500
PURCHASE_FACTOR_MAX = 1_000_000
TERMS_DAYS_MAX = 180
MANUFACTURING = "manufacturing"
RETAIL = "retail"
PARTY_LABELS = {"customers": "客戶", "suppliers": "供應商"}

# --- 共用 -------------------------------------------------------------------------------

_RANK: dict[str, int] = {"warning": 0, "existing": 1, "error": 2}


class _Checks:
    """每列只留一個結果：等級高的（error > existing > warning）取代等級低的，同等級先到先贏。"""

    def __init__(self) -> None:
        self.results: dict[int, RowResult] = {}

    def add(self, row_no: int, level: Level, code: str, **params: Any) -> None:
        current = self.results.get(row_no)
        if current is None or _RANK[level] > _RANK[current.level]:
            self.results[row_no] = RowResult(row_no, level, code, params)

    def error(self, row_no: int, code: str, **params: Any) -> None:
        self.add(row_no, "error", code, **params)

    def failed(self, row_no: int) -> bool:
        current = self.results.get(row_no)
        return current is not None and current.level == "error"

    def out(self) -> list[RowResult]:
        return [self.results[n] for n in sorted(self.results)]


def _dups(
    rows: Iterable[NormalizedRow], key: Callable[[NormalizedRow], Hashable]
) -> dict[int, int]:
    """檔案內權威鍵重複的列 → 同一個鍵的另一列（第一個不是自己的）列號；空的鍵不算。"""
    groups: dict[Hashable, list[int]] = {}
    for row in rows:
        k = key(row)
        if k:
            groups.setdefault(k, []).append(row.row_no)
    out: dict[int, int] = {}
    for nos in groups.values():
        if len(nos) > 1:
            for n in nos:
                out[n] = next(o for o in nos if o != n)
    return out


def _num(value: Decimal) -> str:
    """數字參數的顯示（不用科學記號）：`45.123`、`-3`。"""
    return format(value.normalize(), "f") if value == value else str(value)


def _policy(batch: ImpBatchRow) -> str:
    return str(batch.params.get("existing_policy", kinds.SKIP))


def _company(ctx: CommandContext) -> uuid.UUID:
    return ctx.require_workspace().id


def _label(kdef: fields.KindDef, key: str) -> str:
    return kdef.field(key).label


def _f(kdef: fields.KindDef, key: str) -> dict[str, str]:
    """問題參數的欄位：`field`（問題清單標紅的格子）與 `field_label`（句子裡的欄位名稱）。"""
    return {"field": key, "field_label": _label(kdef, key)}


def _too_long(
    checks: _Checks, row: NormalizedRow, kdef: fields.KindDef, limits: dict[str, int]
) -> None:
    for key, max_len in limits.items():
        value = row.values.get(key)
        if isinstance(value, str) and len(value) > max_len:
            checks.error(row.row_no, "text_too_long", **_f(kdef, key), max=max_len)


def _check_money(checks: _Checks, row: NormalizedRow, kdef: fields.KindDef, key: str) -> None:
    value = row.values.get(key)
    if value is None:
        return
    params = {"field": key, "field_label": _label(kdef, key), "value": _num(value)}
    if value < 0 or value * 100 > INT_MAX:
        checks.error(row.row_no, "money_invalid", **params)
    elif value != value.quantize(CENT):
        checks.error(row.row_no, "money_precision", **params)


def _minor(value: Decimal | None) -> int | None:
    """元（最多 2 位小數，預檢已檢查）→ 分。"""
    return None if value is None else int(value * 100)


def _whole(value: Decimal | None, low: int, high: int) -> bool:
    return value is not None and value == value.to_integral_value() and low <= value <= high


def _module_label(module: str) -> str:
    spec = registry.get_spec(module, registry.PRODUCTION)
    return spec.label if spec is not None and spec.label else module


def _module_off(ctx: CommandContext, module: str) -> bool:
    return module not in ctx.require_workspace().modules


def _total_row_problem() -> Problem:
    return Problem(
        422, "total_row", "這一列是合計列，不能匯入；請在預檢結果把它略過，或從檔案刪掉這一列"
    )


def _existing_id(row: ImpRowRow) -> str:
    return str(row.params["id"])


def _write_problem(row_no: int, call: Callable[[], str]) -> uuid.UUID:
    """呼叫服務層函式；`Problem` 轉成 `RowCommitError`（整批回滾，批次記下列號）。"""
    try:
        return uuid.UUID(call())
    except Problem as exc:
        raise RowCommitError(row_no, exc) from None


def _finish(
    ctx: CommandContext, batch: ImpBatchRow, kind: str, created: int, updated: int, existing: int
) -> CommitResult:
    audit.note(
        ctx,
        target_kind=fileimport.TARGET_KIND,
        target_id=str(batch.id),
        changes={
            "kind": {"to": kind},
            "rows": {"to": created + updated},
            "existing": {"to": existing},
        },
    )
    state.mark_in_progress(ctx)
    return CommitResult(
        str(batch.id),
        {"created": created, "updated": updated, "skipped": existing - updated},
    )


Writer = Callable[[CommandContext, dict[str, Any]], str]
Updater = Callable[[CommandContext, dict[str, Any], str], str]


def _row_commit(kind: str, create: Writer, update: Updater) -> Callable[..., CommitResult]:
    """逐列寫入的 commit：新資料呼叫 `create(ctx, values)`；已存在的列在 `update` 選項時呼叫
    `update(ctx, values, 既有 id)`（服務層函式自己帶目前的 `row_version`），`skip` 時略過。"""

    def commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
        k = fileimport.get_kind(kind)
        assert k is not None
        policy = _policy(batch)
        created = updated = existing = 0
        for r in rows:
            values = fileimport.typed_values(k, r.values)
            if kinds.is_total_row(kind, values):
                raise RowCommitError(r.row_no, _total_row_problem())
            if r.level == "existing":
                existing += 1
                if policy != kinds.UPDATE:
                    continue
                target = _existing_id(r)
                ref = _write_problem(r.row_no, lambda: update(ctx, values, target))  # noqa: B023
                updated += 1
            else:
                ref = _write_problem(r.row_no, lambda: create(ctx, values))  # noqa: B023
                created += 1
            set_created_ref(ctx, batch.id, r.row_no, ref)
        return _finish(ctx, batch, kind, created, updated, existing)

    return commit


def _present(values: dict[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: values[k] for k in keys if values.get(k) is not None}


# --- 倉庫 -------------------------------------------------------------------------------


def _warehouse_precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    kdef = fields.WAREHOUSE
    checks = _Checks()
    policy = _policy(batch)
    known = lookup.warehouses_by_code(ctx.db, _company(ctx))
    dups = _dups(rows, lambda r: normalize_code(r.values["code"]))
    for r in rows:
        code = r.values["code"]
        _too_long(checks, r, kdef, {"code": warehouses.CODE_MAX, "name": warehouses.NAME_MAX})
        if r.row_no in dups:
            checks.error(
                r.row_no,
                "duplicate_in_file",
                **_f(kdef, "code"),
                value=code,
                other_row=dups[r.row_no],
            )
        ref = known.get(normalize_code(code))
        if ref is None:
            continue
        kind = r.values.get("kind")
        if ref.archived:
            checks.error(r.row_no, "archived_taken", **_f(kdef, "code"), value=code)
        elif policy == kinds.UPDATE and kind is not None and kind != ref.kind:
            checks.error(
                r.row_no,
                "warehouse_kind_locked",
                value=code,
                current_label=warehouses.KIND_LABELS[ref.kind],
                kind_label=warehouses.KIND_LABELS[kind],
            )
        else:
            checks.add(
                r.row_no,
                "existing",
                "code_taken",
                **_f(kdef, "code"),
                value=code,
                id=str(ref.id),
            )
    return checks.out()


def _warehouse_create(ctx: CommandContext, v: dict[str, Any]) -> str:
    return warehouses.create_warehouse(ctx, _present(v, ("code", "name", "kind")))


def _warehouse_update(ctx: CommandContext, v: dict[str, Any], target: str) -> str:
    row = warehouses.get_warehouse(ctx, target)
    return warehouses.update_warehouse(ctx, {"name": v["name"]}, target, row.row_version)


# --- 商品 -------------------------------------------------------------------------------

ITEM_TEXT_LIMITS = {
    "code": items.CODE_MAX,
    "name": items.NAME_MAX,
    "spec": items.NAME_MAX,
    "category": items.NAME_MAX,
    "stock_unit": items.UNIT_MAX,
    "purchase_unit": items.UNIT_MAX,
}
ITEM_MONEY = ("sale_price", "wholesale_price", "purchase_price")
ITEM_QTY = ("safety_stock", "reorder_point")


def _item_checked(ref: lookup.ItemRef | None, policy: str) -> bool:
    """這一列會檢查其他欄位（新商品，或 `update` 時未封存的既有商品）。"""
    return ref is None or (not ref.archived and policy == kinds.UPDATE)


def _item_precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    kdef = fields.ITEM
    checks = _Checks()
    policy = _policy(batch)
    company_id = _company(ctx)
    making = not _module_off(ctx, MANUFACTURING)
    by_code = lookup.items_by_code(ctx.db, company_id, (r.values["code"] for r in rows))
    barcodes = [r.values["barcode"] for r in rows if r.values.get("barcode")]
    by_barcode = lookup.items_by_barcode(ctx.db, company_id, barcodes)
    code_dups = _dups(rows, lambda r: normalize_code(r.values["code"]))
    # 條碼重複只看會檢查欄位的列（`skip` 時已存在的列與封存的不寫入，不算）
    checked = [
        r for r in rows if _item_checked(by_code.get(normalize_code(r.values["code"])), policy)
    ]
    barcode_dups = _dups(checked, lambda r: normalize_barcode(r.values.get("barcode") or ""))
    for r in rows:
        v = r.values
        code = v["code"]
        key = normalize_code(code)
        ref = by_code.get(key)
        if r.row_no in code_dups:
            checks.error(
                r.row_no,
                "duplicate_in_file",
                **_f(kdef, "code"),
                value=code,
                other_row=code_dups[r.row_no],
            )
        if ref is not None and ref.archived:
            checks.error(r.row_no, "archived_taken", **_f(kdef, "code"), value=code)
            continue
        if ref is not None and policy == kinds.SKIP:
            checks.add(
                r.row_no,
                "existing",
                "code_taken",
                **_f(kdef, "code"),
                value=code,
                id=str(ref.id),
            )
            continue
        _too_long(checks, r, kdef, ITEM_TEXT_LIMITS)
        raw_barcode = v.get("barcode")
        if raw_barcode:
            barcode = normalize_barcode(raw_barcode)
            owner = by_barcode.get(barcode)
            if not barcode or len(barcode) > items.BARCODE_MAX or len(raw_barcode) > 100:
                checks.error(r.row_no, "barcode_invalid", field="barcode", value=raw_barcode)
            elif r.row_no in barcode_dups:
                checks.error(
                    r.row_no,
                    "barcode_duplicate_in_file",
                    **_f(kdef, "barcode"),
                    value=barcode,
                    other_row=barcode_dups[r.row_no],
                )
            elif owner is not None and normalize_code(owner.code) != key:
                checks.error(
                    r.row_no,
                    "barcode_taken_in_system",
                    field="barcode",
                    value=barcode,
                    other_code=owner.code,
                )
        item_type = v.get("item_type") or "goods"
        type_label = items.ITEM_TYPE_LABELS[item_type]
        if item_type in items.MANUFACTURING_TYPES and not making:
            checks.error(
                r.row_no, "item_type_manufacturing", field="item_type", item_type_label=type_label
            )
        lot = v.get("lot_tracked") == "true"
        if item_type in items.NO_STOCK_TYPES and lot:
            checks.error(r.row_no, "bundle_lot_invalid", item_type_label=type_label)
        shelf = v.get("shelf_life_days")
        if shelf is not None and not _whole(shelf, 1, SHELF_LIFE_MAX):
            checks.error(r.row_no, "shelf_life_invalid", field="shelf_life_days", value=_num(shelf))
        elif shelf is not None and not lot:
            checks.error(r.row_no, "shelf_life_without_lot")
        factor = v.get("purchase_factor")
        if factor is not None and not _whole(factor, 1, PURCHASE_FACTOR_MAX):
            checks.error(
                r.row_no, "purchase_factor_invalid", field="purchase_factor", value=_num(factor)
            )
        for money_key in ITEM_MONEY:
            _check_money(checks, r, kdef, money_key)
        for qty_key in ITEM_QTY:
            if v.get(qty_key) is None:
                continue
            try:
                parse_qty(v[qty_key], allow_fraction=True, allow_zero=True, field=qty_key)
            except Problem:
                checks.error(
                    r.row_no,
                    "qty_format",
                    **_f(kdef, qty_key),
                    value=_num(v[qty_key]),
                )
        if ref is not None:
            if v.get("item_type") is not None and v["item_type"] != ref.item_type:
                checks.error(
                    r.row_no,
                    "item_type_locked",
                    value=code,
                    current_label=items.ITEM_TYPE_LABELS[ref.item_type],
                    item_type_label=type_label,
                )
            checks.add(
                r.row_no,
                "existing",
                "code_taken",
                **_f(kdef, "code"),
                value=code,
                id=str(ref.id),
            )
            continue
        if v.get("sale_price") is not None and v["sale_price"] == 0:
            checks.add(r.row_no, "warning", "unit_price_zero")
        if item_type == "bundle":
            checks.add(r.row_no, "warning", "bundle_lines_pending", value=code)
    return checks.out()


def _item_body(v: dict[str, Any]) -> dict[str, Any]:
    body = _present(
        v,
        (
            "code",
            "name",
            "spec",
            "category",
            "barcode",
            "item_type",
            "stock_unit",
            "purchase_unit",
            "tax_type",
        ),
    )
    for key in ("allow_fraction", "lot_tracked"):
        if v.get(key) is not None:
            body[key] = v[key] == "true"
    for key in ("purchase_factor", "shelf_life_days"):
        if v.get(key) is not None:
            body[key] = int(v[key])
    for key in ("sale_price", "wholesale_price"):
        if v.get(key) is not None:
            body[f"{key}_minor"] = _minor(v[key])
    for key in ITEM_QTY:
        if v.get(key) is not None:
            body[key] = format_qty(v[key])
    return body


def _item_create(ctx: CommandContext, v: dict[str, Any]) -> str:
    return items.create_item(
        ctx,
        _item_body(v),
        purchase_price_minor=_minor(v.get("purchase_price")),
        bundle_lines_later=True,
    )


def _item_update(ctx: CommandContext, v: dict[str, Any], target: str) -> str:
    body = _item_body(v)
    # 編號是比對到的權威鍵：保留系統裡的寫法
    body.pop("code", None)
    row = items.get_item(ctx, target)
    return items.update_item(
        ctx, body, target, row.row_version, purchase_price_minor=_minor(v.get("purchase_price"))
    )


# --- 組合商品組成 -----------------------------------------------------------------------


def _bundles_with_lines(db: Session, company_id: uuid.UUID, ids: set[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    stmt = (
        select(BundleLineRow.bundle_item_id)
        .where(BundleLineRow.workspace_id == company_id, BundleLineRow.bundle_item_id.in_(ids))
        .distinct()
    )
    return set(db.execute(stmt).scalars())


def _bundle_refs(ctx: CommandContext, rows: Iterable[dict[str, Any]]) -> dict[str, lookup.ItemRef]:
    codes = {v[k] for v in rows for k in ("bundle_code", "component_code")}
    return lookup.items_by_code(ctx.db, _company(ctx), codes)


def _bundle_ok(ref: lookup.ItemRef | None) -> bool:
    return ref is not None and not ref.archived and ref.item_type == "bundle"


def _bundle_precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    kdef = fields.BUNDLE_LINE
    checks = _Checks()
    policy = _policy(batch)
    refs = _bundle_refs(ctx, (r.values for r in rows))
    bundle_ids = {ref.id for ref in refs.values() if _bundle_ok(ref)}
    with_lines = _bundles_with_lines(ctx.db, _company(ctx), bundle_ids)
    dups = _dups(
        rows,
        lambda r: (
            normalize_code(r.values["bundle_code"]),
            normalize_code(r.values["component_code"]),
        ),
    )
    groups: dict[str, list[int]] = {}
    for r in rows:
        v = r.values
        bundle_code, component_code = v["bundle_code"], v["component_code"]
        group = groups.setdefault(normalize_code(bundle_code), [])
        group.append(r.row_no)
        if r.row_no in dups:
            checks.error(
                r.row_no,
                "duplicate_in_file",
                **_f(kdef, "component_code"),
                value=component_code,
                other_row=dups[r.row_no],
            )
        bundle = refs.get(normalize_code(bundle_code))
        component = refs.get(normalize_code(component_code))
        if bundle is None or not _bundle_ok(bundle):
            checks.error(r.row_no, "bundle_missing", value=bundle_code)
            continue
        if bundle.id in with_lines:
            checks.add(r.row_no, "existing", "bundle_lines_exist", value=bundle_code)
            if policy == kinds.SKIP:
                continue
        if len(group) > bundles.LINES_MAX:
            checks.error(
                r.row_no, "bundle_too_many_lines", value=bundle_code, max=bundles.LINES_MAX
            )
        if component is None or component.archived:
            checks.error(r.row_no, "component_missing", value=component_code)
            continue
        if component.item_type not in bundles.STOCKED_TYPES:
            checks.error(
                r.row_no,
                "component_invalid",
                value=component_code,
                item_type_label=items.ITEM_TYPE_LABELS[component.item_type],
            )
        elif component.tax_type != bundle.tax_type:
            checks.error(
                r.row_no,
                "bundle_mixed_tax",
                value=component_code,
                bundle_code=bundle_code,
                component_tax=TAX_TYPE_LABELS[component.tax_type],
                bundle_tax=TAX_TYPE_LABELS[bundle.tax_type],
            )
        try:
            parse_qty(v["qty"], allow_fraction=component.allow_fraction)
        except Problem as exc:
            code = "quantity_fraction" if exc.code == "quantity_fraction" else "qty_invalid"
            checks.error(r.row_no, code, value=_num(v["qty"]), component_code=component_code)
    # 同一個組合商品的組成整份取代：有一列有問題，其他列也不能單獨寫入
    codes = {r.row_no: r.values["bundle_code"] for r in rows}
    for group in groups.values():
        bad = next((n for n in group if checks.failed(n)), None)
        if bad is None:
            continue
        for n in group:
            if not checks.failed(n):
                checks.error(n, "bundle_group_invalid", value=codes[n], other_row=bad)
    return checks.out()


def _left_out(ctx: CommandContext, batch: ImpBatchRow) -> dict[str, int]:
    """這批略過或有錯誤（不會寫入）的列：正規化的組合商品編號 → 第一個這樣的列號。
    框架檢查就有問題的列（例如每組數量空白）不會進預檢，所以在寫入時整批再看一次。"""
    stmt = (
        select(ImpRowRow.row_no, ImpRowRow.values)
        .where(ImpRowRow.batch_id == batch.id)
        .where((ImpRowRow.skipped.is_(True)) | (ImpRowRow.level == "error"))
        .order_by(ImpRowRow.row_no)
    )
    out: dict[str, int] = {}
    for row_no, values in ctx.db.execute(stmt):
        code = (values or {}).get("bundle_code")
        if isinstance(code, str) and normalize_code(code):
            out.setdefault(normalize_code(code), row_no)
    return out


def _group_left_out(bundle_code: str, row_no: int) -> Problem:
    return Problem(
        409,
        "bundle_group_invalid",
        f"組合商品 {bundle_code} 的第 {row_no} 列略過了或有問題。同一個組合商品的組成要一起匯入"
        "（組成會整份取代），請修正那一列，或把這個組合商品的每一列都略過",
        detail={"bundle_code": bundle_code, "other_row": row_no},
    )


def _bundle_commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    kind = fields.BUNDLE_LINE.kind
    k = fileimport.get_kind(kind)
    assert k is not None
    policy = _policy(batch)
    typed = [(r, fileimport.typed_values(k, r.values)) for r in rows]
    for r, values in typed:
        if kinds.is_total_row(kind, values):
            raise RowCommitError(r.row_no, _total_row_problem())
    refs = _bundle_refs(ctx, (v for _r, v in typed))
    groups: dict[uuid.UUID, list[tuple[ImpRowRow, lookup.ItemRef, Decimal]]] = {}
    group_codes: dict[uuid.UUID, str] = {}
    existing = 0
    for r, v in typed:
        bundle = refs.get(normalize_code(v["bundle_code"]))
        component = refs.get(normalize_code(v["component_code"]))
        if bundle is None or component is None:
            raise RowCommitError(
                r.row_no, Problem(409, "bundle_missing", "找不到組合商品或組成的單品")
            )
        if r.level == "existing":
            existing += 1
            if policy != kinds.UPDATE:
                continue
        groups.setdefault(bundle.id, []).append((r, component, v["qty"]))
        group_codes.setdefault(bundle.id, v["bundle_code"])
    left_out = _left_out(ctx, batch)
    created = updated = 0
    for bundle_id, lines in groups.items():
        first = lines[0][0]
        bundle_code = group_codes[bundle_id]
        if normalize_code(bundle_code) in left_out:
            problem = _group_left_out(bundle_code, left_out[normalize_code(bundle_code)])
            raise RowCommitError(first.row_no, problem)
        body = {
            "bundle_lines": [
                {"component_item_id": str(c.id), "qty": format_qty(qty)} for _r, c, qty in lines
            ]
        }

        def write(bundle_id: uuid.UUID = bundle_id, body: dict[str, Any] = body) -> str:
            row = items.get_item(ctx, bundle_id)
            return items.update_item(ctx, body, str(bundle_id), row.row_version)

        _write_problem(first.row_no, write)
        for r, _c, _qty in lines:
            set_created_ref(ctx, batch.id, r.row_no, bundle_id)
            if r.level == "existing":
                updated += 1
            else:
                created += 1
    return _finish(ctx, batch, kind, created, updated, existing)


# --- 客戶、供應商 -----------------------------------------------------------------------


def _party_precheck(collection: str, kdef: fields.KindDef) -> Callable[..., list[RowResult]]:
    party_label = PARTY_LABELS[collection]
    with_banks = collection == "suppliers"
    text_limits = {
        "code": parties.CODE_MAX,
        "name": parties.TEXT_MAX,
        "invoice_title": parties.TEXT_MAX,
        "billing_address": parties.TEXT_MAX,
        "shipping_address": parties.TEXT_MAX,
    }

    def bank_key(v: dict[str, Any]) -> tuple[str, str] | None:
        if not v.get("bank_code") and not v.get("bank_account"):
            return None
        return digits_only(v.get("bank_code") or ""), digits_only(v.get("bank_account") or "")

    def precheck(
        ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
    ) -> list[RowResult]:
        checks = _Checks()
        policy = _policy(batch)
        company_id = _company(ctx)
        found = lookup.parties_by_code(
            ctx.db,
            company_id,
            collection,
            (r.values["code"] for r in rows),
            (r.values["tax_id"] for r in rows if r.values.get("tax_id")),
        )
        contacts = lookup.party_contacts(ctx.db, company_id, collection)
        code_dups = _dups(rows, lambda r: normalize_code(r.values["code"]))
        tax_dups = _dups(rows, lambda r: digits_only(r.values.get("tax_id") or ""))
        banks = {r.row_no: bank_key(r.values) for r in rows} if with_banks else {}
        bank_dups = _dups(rows, lambda r: banks.get(r.row_no)) if with_banks else {}
        owners = lookup.bank_owners(ctx.db, company_id, (b for b in banks.values() if b))
        # 檔案內新對象的 email／手機（「可能重複」也看同一個檔案的其他列）
        in_file: dict[str, list[tuple[int, str]]] = {}
        for r in rows:
            for k in parties.contact_keys(r.values.get("email"), r.values.get("phone")):
                if k:
                    in_file.setdefault(k, []).append((r.row_no, r.values["code"]))
        for r in rows:
            v = r.values
            code = v["code"]
            ref = found.by_code.get(normalize_code(code))
            if r.row_no in code_dups:
                checks.error(
                    r.row_no,
                    "duplicate_in_file",
                    **_f(kdef, "code"),
                    value=code,
                    other_row=code_dups[r.row_no],
                )
            if ref is not None and ref.archived:
                checks.error(r.row_no, "archived_taken", **_f(kdef, "code"), value=code)
                continue
            if ref is not None and policy == kinds.SKIP:
                checks.add(
                    r.row_no,
                    "existing",
                    "code_taken",
                    **_f(kdef, "code"),
                    value=code,
                    id=str(ref.party_id),
                )
                continue
            _too_long(checks, r, kdef, {k: n for k, n in text_limits.items() if k in v})
            raw_tax = v.get("tax_id")
            if raw_tax:
                tax = digits_only(raw_tax)
                owner = found.by_tax_id.get(tax)
                if len(tax) != tax_ids.LENGTH:
                    checks.error(r.row_no, "tax_id_invalid", field="tax_id", value=raw_tax)
                elif not _tax_ok(tax):
                    checks.error(r.row_no, "tax_id_checksum", field="tax_id", value=tax)
                elif r.row_no in tax_dups:
                    checks.error(
                        r.row_no,
                        "tax_id_duplicate_in_file",
                        value=tax,
                        other_row=tax_dups[r.row_no],
                        party_label=party_label,
                    )
                elif owner is not None and (ref is None or owner.party_id != ref.party_id):
                    checks.error(
                        r.row_no,
                        "tax_id_taken",
                        value=tax,
                        other_code=owner.code,
                        party_label=party_label,
                        code_label=_label(kdef, "code"),
                    )
            days = v.get("terms_days")
            if days is not None and not _whole(days, 0, TERMS_DAYS_MAX):
                checks.error(r.row_no, "terms_days_invalid", field="terms_days", value=_num(days))
            elif days and (
                v.get("payment_terms") == "cash" or (v.get("payment_terms") is None and ref is None)
            ):
                checks.error(r.row_no, "payment_terms_invalid")
            bank = banks.get(r.row_no)
            if bank is not None:
                bank_owner = owners.get(bank)
                if len(bank[0]) != 3 or not (
                    parties.ACCOUNT_DIGITS[0] <= len(bank[1]) <= parties.ACCOUNT_DIGITS[1]
                ):
                    checks.error(r.row_no, "bank_account_invalid", field="bank_account")
                elif r.row_no in bank_dups:
                    checks.error(
                        r.row_no, "bank_account_duplicate_in_file", other_row=bank_dups[r.row_no]
                    )
                elif bank_owner is not None and (ref is None or bank_owner[0] != ref.party_id):
                    checks.error(r.row_no, "bank_account_taken", other_code=bank_owner[1])
            if ref is not None:
                checks.add(
                    r.row_no,
                    "existing",
                    "code_taken",
                    **_f(kdef, "code"),
                    value=code,
                    id=str(ref.party_id),
                )
                continue
            others: list[str] = []
            for k, index in zip(
                parties.contact_keys(v.get("email"), v.get("phone")),
                (contacts.by_email, contacts.by_phone),
                strict=True,
            ):
                if not k:
                    continue
                others += index.get(k, [])
                others += [c for n, c in in_file.get(k, []) if n != r.row_no]
            if others:
                checks.add(
                    r.row_no,
                    "warning",
                    "possible_duplicate",
                    party_label=party_label,
                    other_codes="、".join(dict.fromkeys(others)),
                )
        return checks.out()

    return precheck


def _tax_ok(value: str) -> bool:
    try:
        tax_ids.validate(value)
    except Problem:
        return False
    return True


def _party_body(collection: str, v: dict[str, Any], *, with_code: bool) -> dict[str, Any]:
    body = _present(v, ("name", "phone", "email", "notes"))
    profile_keys = ["invoice_title", "billing_address", "payment_terms"]
    if collection == "customers":
        profile_keys.append("shipping_address")
    if with_code:
        profile_keys.append("code")
    profile = _present(v, profile_keys)
    if v.get("tax_id"):
        profile["tax_id"] = digits_only(v["tax_id"])
    if v.get("terms_days") is not None:
        profile["terms_days"] = int(v["terms_days"])
    if collection == "suppliers" and (v.get("bank_code") or v.get("bank_account")):
        profile["bank_accounts"] = [
            {"bank_code": v.get("bank_code") or "", "account_no": v.get("bank_account") or ""}
        ]
    body["profile"] = profile
    return body


def _party_create(collection: str) -> Writer:
    create = parties.create_customer if collection == "customers" else parties.create_supplier

    def write(ctx: CommandContext, v: dict[str, Any]) -> str:
        return create(ctx, _party_body(collection, v, with_code=True))

    return write


def _party_update(collection: str) -> Updater:
    update = parties.update_customer if collection == "customers" else parties.update_supplier

    def write(ctx: CommandContext, v: dict[str, Any], target: str) -> str:
        record = crm_records.find_record(ctx, collection, target)
        body = _party_body(collection, v, with_code=False)
        file_banks = body["profile"].pop("bank_accounts", None)
        if file_banks:
            # 範本只有一組銀行帳號：併入既有的帳號（以銀行代號＋帳號為鍵），不取代整份清單
            kept = parties.banks_of(ctx.db, record.workspace_id, record.id)
            merged = [{"bank_code": b, "account_no": a} for b, a in kept]
            known = set(kept)
            for bank in file_banks:
                key = (digits_only(bank["bank_code"]), digits_only(bank["account_no"]))
                if key not in known:
                    merged.append(bank)
                    known.add(key)
            if len(merged) != len(kept):
                body["profile"]["bank_accounts"] = merged
        return update(ctx, body, target, record.row_version)

    return write


# --- 會員 -------------------------------------------------------------------------------

MEMBER_TEXT_LIMITS = {
    "member_no": members.MEMBER_NO_MAX,
    "name": members.NAME_MAX,
    "phone": members.PHONE_MAX,
    "email": members.EMAIL_MAX,
    "notes": members.NOTES_MAX,
}


def _member_precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    kdef = fields.MEMBER
    checks = _Checks()
    if _module_off(ctx, RETAIL):
        for r in rows:
            checks.error(
                r.row_no, "module_off", module_label=_module_label(RETAIL), kind_label=kdef.label
            )
        return checks.out()
    policy = _policy(batch)
    found = lookup.members_by_key(
        ctx.db,
        _company(ctx),
        (r.values["member_no"] for r in rows if r.values.get("member_no")),
        (r.values["phone"] for r in rows if r.values.get("phone")),
    )
    no_dups = _dups(rows, lambda r: normalize_code(r.values.get("member_no") or ""))
    phone_dups = _dups(rows, lambda r: digits_only(r.values.get("phone") or ""))
    no_label = _label(kdef, "member_no")
    for r in rows:
        v = r.values
        member_no = v.get("member_no")
        phone = v.get("phone")
        phone_key = digits_only(phone) if phone else ""
        if r.row_no in no_dups:
            checks.error(
                r.row_no,
                "duplicate_in_file",
                **_f(kdef, "member_no"),
                value=member_no,
                other_row=no_dups[r.row_no],
            )
        if phone and not phone_key:
            checks.error(r.row_no, "phone_invalid", field="phone")
        elif r.row_no in phone_dups:
            checks.error(
                r.row_no, "phone_duplicate_in_file", field="phone", other_row=phone_dups[r.row_no]
            )
        by_phone = found.by_phone.get(phone_key) if phone_key else None
        matched = found.by_no.get(normalize_code(member_no)) if member_no else by_phone
        if matched is not None and matched.archived:
            label = no_label if member_no else _label(kdef, "phone")
            # 手機是個資：以手機比對到時不顯示號碼
            checks.error(r.row_no, "archived_taken", field_label=label, value=member_no or "")
            continue
        if by_phone is not None and (matched is None or by_phone.id != matched.id):
            checks.error(
                r.row_no,
                "phone_taken",
                other_no=by_phone.member_no,
                hint=PHONE_TAKEN_ERROR.format(other_no=by_phone.member_no),
            )
        if matched is None or policy != kinds.SKIP:
            _too_long(checks, r, kdef, {k: n for k, n in MEMBER_TEXT_LIMITS.items() if k in v})
            email = v.get("email")
            if email and "@" not in email:
                checks.error(r.row_no, "email_invalid", field="email")
        if matched is None:
            continue
        if member_no:
            checks.add(
                r.row_no,
                "existing",
                "code_taken",
                **_f(kdef, "member_no"),
                value=member_no,
                id=str(matched.id),
            )
        else:
            checks.add(
                r.row_no,
                "existing",
                "phone_taken",
                other_no=matched.member_no,
                hint=PHONE_TAKEN_EXISTING,
                id=str(matched.id),
            )
    return checks.out()


def _member_body(v: dict[str, Any], *, with_no: bool) -> dict[str, Any]:
    body = _present(v, ("name", "phone", "email", "notes"))
    if with_no and v.get("member_no"):
        body["member_no"] = v["member_no"]
    for key in ("birthday", "joined_on"):
        if v.get(key) is not None:
            body[key] = v[key].isoformat()
    return body


def _member_create(ctx: CommandContext, v: dict[str, Any]) -> str:
    return members.create_member(ctx, _member_body(v, with_no=True))


def _member_update(ctx: CommandContext, v: dict[str, Any], target: str) -> str:
    row = members.get_member(ctx, target)
    return members.update_member(ctx, _member_body(v, with_no=False), target, row.row_version)


# --- 登記 -------------------------------------------------------------------------------

kinds.register(
    fields.WAREHOUSE.kind,
    precheck=_warehouse_precheck,
    commit=_row_commit(fields.WAREHOUSE.kind, _warehouse_create, _warehouse_update),
)
kinds.register(
    fields.ITEM.kind,
    precheck=_item_precheck,
    commit=_row_commit(fields.ITEM.kind, _item_create, _item_update),
)
kinds.register(fields.BUNDLE_LINE.kind, precheck=_bundle_precheck, commit=_bundle_commit)
for _kdef, _collection in ((fields.CUSTOMER, "customers"), (fields.SUPPLIER, "suppliers")):
    kinds.register(
        _kdef.kind,
        precheck=_party_precheck(_collection, _kdef),
        commit=_row_commit(_kdef.kind, _party_create(_collection), _party_update(_collection)),
    )
kinds.register(
    fields.MEMBER.kind,
    precheck=_member_precheck,
    commit=_row_commit(fields.MEMBER.kind, _member_create, _member_update),
)
