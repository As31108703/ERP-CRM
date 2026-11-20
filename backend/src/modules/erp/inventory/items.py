"""商品主檔（`inv_item`）的命令與查詢（子專案 2 §5.3、§5.4）。

- 編號唯一性以 `code_key`（`codes.normalize_code`）判斷，條碼以 `codes.normalize_barcode`；
  未填編號依流水號 `P000001` 產生。
- 商品種類建立後不能改（組合商品的組成與庫存都依賴它）。
- 改稅別、售價只影響之後建立的單據（單據明細建立時存下當時的值）。
- `purchase_price_minor`（最近進價）由系統更新，API 不接受寫入，只有 `cost:read` 看得到。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlmodel import Session

from src.core import clock
from src.core.money import INT_MAX
from src.core.problem import Problem, ensure
from src.core.tax import TAX_TYPES
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.common import master
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.common.sequence import next_code
from src.modules.erp.common.visibility import without_cost
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory.codes import normalize_barcode, normalize_code
from src.modules.erp.inventory.entity import BundleLineRow, ItemRow
from src.platform import audit, limits_counted
from src.platform.context import CommandContext

# 商品種類與白話名稱（輸出的 `item_type_label`、`GET /erp/options` 都取自這裡）
ITEM_TYPE_LABELS: dict[str, str] = {
    "goods": "一般商品",
    "material": "原物料",
    "semi": "半成品",
    "finished": "製成品",
    "service": "勞務",
    "bundle": "組合商品",
}
ITEM_TYPES = tuple(ITEM_TYPE_LABELS)
# 只有啟用製造模組的公司才用得到的種類
MANUFACTURING_TYPES = frozenset({"semi", "finished"})
# 補貨方式與白話名稱（`GET /erp/options` 的 `replenish_kinds`、MRP 建議的種類都取自這裡）
REPLENISH_LABELS: dict[str, str] = {"buy": "外購", "make": "自製", "subcontract": "委外加工"}
REPLENISH = tuple(REPLENISH_LABELS)
NO_STOCK_TYPES = frozenset({"service", "bundle"})
CODE_MAX = 40
BARCODE_MAX = 32
NAME_MAX = 200
UNIT_MAX = 20
DEFAULT_REPLENISH = {"goods": "buy", "material": "buy", "semi": "make", "finished": "make"}

TEXT_FIELDS = ("spec", "category")
MONEY_FIELDS = ("sale_price_minor", "wholesale_price_minor")
QTY_FIELDS = ("safety_stock", "reorder_point", "min_order_qty", "order_multiple")
ALLOWED = frozenset(
    {
        "code",
        "barcode",
        "name",
        "item_type",
        "replenish",
        "stock_unit",
        "purchase_unit",
        "purchase_factor",
        "allow_fraction",
        "tax_type",
        "lot_tracked",
        "shelf_life_days",
        "lead_time_days",
        "default_supplier_id",
        "bundle_lines",
        *TEXT_FIELDS,
        *MONEY_FIELDS,
        *QTY_FIELDS,
    }
)
# 稽核紀錄記錄差異的欄位
AUDIT_FIELDS = (
    "code",
    "barcode",
    "name",
    "spec",
    "category",
    "item_type",
    "replenish",
    "stock_unit",
    "purchase_unit",
    "purchase_factor",
    "allow_fraction",
    "tax_type",
    "sale_price_minor",
    "wholesale_price_minor",
    "lot_tracked",
    "shelf_life_days",
    "safety_stock",
    "reorder_point",
    "lead_time_days",
    "min_order_qty",
    "order_multiple",
    "default_supplier_id",
    "archived_at",
)

audit.register_table(ItemRow.__tablename__, AUDIT_FIELDS)
audit.register_target("item", "商品")
limits_counted.register_table(ItemRow, "商品")


def item_missing() -> Problem:
    return Problem(404, "item_missing", "找不到這項商品")


def _archived() -> Problem:
    return Problem(409, "record_archived", "這筆資料已封存")


def _company_key(ctx: CommandContext) -> dict[str, Any]:
    return {"workspace_id": ctx.require_workspace().id}


def get_item(ctx: CommandContext, item_id: object, *, expect_version: int | None = None) -> ItemRow:
    return master.load_row(
        ctx, ItemRow, _company_key(ctx), item_id, item_missing(), expect_version=expect_version
    )


# --- 解析 -------------------------------------------------------------------------------


def _money(value: object, field: str, *, nullable: bool) -> int | None:
    if value is None and nullable:
        return None
    return master.int_value(value, field, min_=0, max_=INT_MAX, code="price_invalid")


def _supplier_ok(ctx: CommandContext, supplier_id: uuid.UUID | None) -> None:
    if supplier_id is None:
        return
    row = ctx.db.get(CrmRecordRow, {"workspace_id": ctx.require_workspace().id, "id": supplier_id})
    if row is None or row.collection != "suppliers":
        raise Problem(422, "supplier_invalid", "找不到預設供應商")
    if row.archived_at is not None:
        raise Problem(422, "supplier_archived", "這個供應商已封存，不能設為預設供應商")


def _parse_fields(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """body 中有出現的欄位（商品編號與條碼另外處理）轉成資料列的值。"""
    master.only_keys(body, ALLOWED)
    out: dict[str, Any] = {}
    if "name" in body:
        out["name"] = master.text_value(body["name"], field="name", max_len=NAME_MAX, required=True)
    for key in TEXT_FIELDS:
        if key in body:
            out[key] = master.text_value(body[key], field=key, max_len=NAME_MAX)
    if "item_type" in body:
        ensure(body["item_type"] in ITEM_TYPES, 422, "item_type_invalid", "商品種類不正確")
        out["item_type"] = body["item_type"]
    if "replenish" in body:
        ensure(
            body["replenish"] is None or body["replenish"] in REPLENISH,
            422,
            "replenish_invalid",
            "補貨方式不正確",
        )
        out["replenish"] = body["replenish"]
    for key in ("stock_unit", "purchase_unit"):
        if key in body:
            out[key] = master.text_value(
                body[key], field=key, max_len=UNIT_MAX, required=key == "stock_unit"
            )
    if "purchase_factor" in body:
        out["purchase_factor"] = master.int_value(
            body["purchase_factor"], "purchase_factor", min_=1, max_=1_000_000
        )
    for key in ("allow_fraction", "lot_tracked"):
        if key in body:
            out[key] = master.bool_value(body[key], key)
    if "tax_type" in body:
        ensure(body["tax_type"] in TAX_TYPES, 422, "tax_type_invalid", "稅別不正確")
        out["tax_type"] = body["tax_type"]
    out |= {
        k: _money(body[k], k, nullable=k != "sale_price_minor") for k in MONEY_FIELDS if k in body
    }
    for key in QTY_FIELDS:
        if key in body:
            out[key] = parse_qty(body[key], allow_fraction=True, allow_zero=True, field=key)
    if "shelf_life_days" in body:
        days = body["shelf_life_days"]
        out["shelf_life_days"] = (
            None if days is None else master.int_value(days, "shelf_life_days", min_=1, max_=36500)
        )
    if "lead_time_days" in body:
        out["lead_time_days"] = master.int_value(
            body["lead_time_days"], "lead_time_days", min_=0, max_=3650
        )
    if "default_supplier_id" in body:
        supplier_id = master.id_value(body["default_supplier_id"], "default_supplier_id")
        _supplier_ok(ctx, supplier_id)
        out["default_supplier_id"] = supplier_id
    return out


def _unique_code(ctx: CommandContext, key: str, *, exclude: uuid.UUID | None) -> None:
    stmt = select(ItemRow.id).where(
        ItemRow.workspace_id == ctx.require_workspace().id, ItemRow.code_key == key
    )
    taken = ctx.db.execute(stmt).scalars().all()
    if any(i != exclude for i in taken):
        raise Problem(409, "code_taken", "這個商品編號已經有人使用")


def _unique_barcode(ctx: CommandContext, barcode: str, *, exclude: uuid.UUID | None) -> None:
    stmt = select(ItemRow.id).where(
        ItemRow.workspace_id == ctx.require_workspace().id, ItemRow.barcode == barcode
    )
    if any(i != exclude for i in ctx.db.execute(stmt).scalars()):
        raise Problem(409, "barcode_taken", "這個條碼已經有人使用")


def _parse_code(
    ctx: CommandContext, value: object, *, exclude: uuid.UUID | None
) -> tuple[str, str]:
    code = master.text_value(value, field="code", max_len=CODE_MAX, required=True)
    assert code is not None
    key = normalize_code(code)
    ensure(key != "", 422, "fields_invalid", "商品編號不正確")
    _unique_code(ctx, key, exclude=exclude)
    return code, key


def _auto_code(ctx: CommandContext) -> tuple[str, str]:
    """流水號編號；跳過已被手動輸入佔用的號碼。"""
    for _ in range(1000):
        code = next_code(ctx, "P")
        key = normalize_code(code)
        stmt = (
            select(func.count())
            .select_from(ItemRow)
            .where(ItemRow.workspace_id == ctx.require_workspace().id, ItemRow.code_key == key)
        )
        if ctx.db.execute(stmt).scalar_one() == 0:
            return code, key
    raise RuntimeError("商品編號流水號用盡")


def _parse_barcode(ctx: CommandContext, value: object, *, exclude: uuid.UUID | None) -> str | None:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    ensure(isinstance(value, str) and len(value) <= 100, 422, "barcode_invalid", "條碼不正確")
    barcode = normalize_barcode(value)  # type: ignore[arg-type]
    ensure(0 < len(barcode) <= BARCODE_MAX, 422, "barcode_invalid", "條碼只能是數字")
    _unique_barcode(ctx, barcode, exclude=exclude)
    return barcode


def _check_row(row: ItemRow) -> None:
    """欄位之間的規則（建立與修改後都檢查）。"""
    if row.item_type in NO_STOCK_TYPES:
        ensure(row.replenish is None, 422, "replenish_invalid", "勞務與組合商品沒有補貨方式")
        ensure(not row.lot_tracked, 422, "item_invalid", "勞務與組合商品不能做批號管理")
    else:
        ensure(row.replenish is not None, 422, "replenish_invalid", "請選擇補貨方式")
    ensure(
        row.shelf_life_days is None or row.lot_tracked,
        422,
        "item_invalid",
        "有效天數只能設定在批號管理的商品",
    )


def _view(row: ItemRow | None, lines: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """稽核紀錄用的欄位值（建立時 `row` 還沒有欄位可比對的前值，由呼叫端傳空字典）。"""
    if row is None:
        return {}
    out = {
        f: format_qty(Decimal(v)) if isinstance(v, Decimal) else v
        for f in AUDIT_FIELDS
        for v in (getattr(row, f),)
    }
    out["bundle_lines"] = lines or []
    return out


def _lines_view(ctx: CommandContext, row: ItemRow) -> list[dict[str, str]]:
    return bundles.snapshot(ctx.db, row.workspace_id, row.id)


# --- 命令 -------------------------------------------------------------------------------


def create_item(
    ctx: CommandContext,
    body: dict[str, Any],
    *_: Any,
    purchase_price_minor: int | None = None,
    bundle_lines_later: bool = False,
) -> str:
    """`item.create`。服務層另外接受（HTTP 不開放）：
    - `purchase_price_minor`：最近進價（分），搬遷時帶入舊系統的進價；
    - `bundle_lines_later=True`：組合商品先建立、沒有組成，組成接著以 `update_item` 的
      `bundle_lines` 設定（搬遷的「組合商品組成」範本）。沒有組成的組合商品不能開單據
      （`sales.lines` 409 `bundle_empty`）。"""
    company = ctx.require_workspace()
    fields = _parse_fields(ctx, body)
    ensure("name" in fields, 422, "fields_invalid", "請填商品名稱")
    item_type = fields.setdefault("item_type", "goods")
    if "code" in body and body["code"] not in (None, ""):
        code, key = _parse_code(ctx, body["code"], exclude=None)
    else:
        code, key = _auto_code(ctx)
    barcode = _parse_barcode(ctx, body.get("barcode"), exclude=None)
    fields.setdefault("stock_unit", "個")
    fields["purchase_unit"] = fields.get("purchase_unit") or fields["stock_unit"]
    fields.setdefault("tax_type", "taxable")
    if "replenish" not in fields:
        fields["replenish"] = DEFAULT_REPLENISH.get(item_type)
    lines_raw = body.get("bundle_lines")
    if item_type == "bundle" and bundle_lines_later and lines_raw is None:
        lines = []
    elif item_type == "bundle":
        lines = bundles.parse_lines(ctx, lines_raw)
    else:
        ensure(lines_raw is None, 422, "bundle_invalid", "只有組合商品可以設定組成")
        lines = []
    if purchase_price_minor is not None:
        fields["purchase_price_minor"] = _money(
            purchase_price_minor, "purchase_price_minor", nullable=False
        )
    row = ItemRow(
        workspace_id=company.id,
        code=code,
        code_key=key,
        barcode=barcode,
        created_at=ctx.now,
        updated_at=ctx.now,
        **fields,
    )
    _check_row(row)
    ctx.db.add(row)
    ctx.db.flush()
    if lines:
        bundles.replace_lines(ctx, row, lines)
    audit.note(ctx, changes=audit.diff({}, _view(row, _lines_view(ctx, row)), frozenset()))
    return str(row.id)


def _check_component_tax(ctx: CommandContext, row: ItemRow) -> None:
    """單品改稅別後，含有它的組合商品的組成仍須同一稅別。"""
    containing = bundles.bundles_containing(ctx.db, row.workspace_id, {row.id})
    for bundle_id in containing:
        stmt = (
            select(func.count(func.distinct(ItemRow.tax_type)))
            .select_from(ItemRow)
            .join(
                BundleLineRow,
                (BundleLineRow.workspace_id == ItemRow.workspace_id)
                & (BundleLineRow.component_item_id == ItemRow.id),
            )
            .where(
                BundleLineRow.workspace_id == row.workspace_id,
                BundleLineRow.bundle_item_id == bundle_id,
            )
        )
        if ctx.db.execute(stmt).scalar_one() > 1:
            raise Problem(
                422,
                "bundle_mixed_tax",
                "這個單品在組合商品的組成中，改稅別會讓組合商品的組成稅別不一致",
            )


def update_item(
    ctx: CommandContext,
    body: dict[str, Any],
    rid: str | None,
    version: int | None,
    *,
    purchase_price_minor: int | None = None,
) -> str:
    """`item.update`；服務層另外接受 `purchase_price_minor`（最近進價，分；搬遷的「用檔案內容
    更新」，HTTP 不開放）。"""
    row = get_item(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    before = _view(row, _lines_view(ctx, row))
    fields = _parse_fields(ctx, body)
    if "item_type" in fields and fields["item_type"] != row.item_type:
        raise Problem(409, "item_type_locked", "商品種類建立後不能更改")
    fields.pop("item_type", None)
    locked = [
        k for k in ("lot_tracked", "allow_fraction") if k in fields and fields[k] != getattr(row, k)
    ]
    if locked and has_moves(ctx.db, row.workspace_id, row.id):
        raise Problem(
            409,
            "item_has_moves",
            "這項商品已經有庫存或異動紀錄，不能再改「批號管理」或「允許小數」。"
            "需要不同的設定時，請新增一項商品",
            detail={"fields": locked},
        )
    if "code" in body:
        row.code, row.code_key = _parse_code(ctx, body["code"], exclude=row.id)
    if "barcode" in body:
        row.barcode = _parse_barcode(ctx, body["barcode"], exclude=row.id)
    for key, value in fields.items():
        setattr(row, key, value)
    if purchase_price_minor is not None:
        row.purchase_price_minor = _money(
            purchase_price_minor, "purchase_price_minor", nullable=False
        )
    if "purchase_unit" in body and row.purchase_unit is None:
        row.purchase_unit = row.stock_unit
    lines = None
    if "bundle_lines" in body:
        ensure(row.item_type == "bundle", 422, "bundle_invalid", "只有組合商品可以設定組成")
        lines = bundles.parse_lines(ctx, body["bundle_lines"])
    _check_row(row)
    if "tax_type" in fields:
        _check_component_tax(ctx, row)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    if lines is not None:
        bundles.replace_lines(ctx, row, lines)
    audit.note(ctx, changes=audit.diff(before, _view(row, _lines_view(ctx, row)), frozenset()))
    return str(row.id)


def has_stock(db: Session, company_id: uuid.UUID, item_id: uuid.UUID) -> bool:
    return (
        db.execute(
            text(
                "SELECT 1 FROM inv_balance WHERE workspace_id = :c AND item_id = :i "
                "AND qty <> 0 LIMIT 1"
            ),
            {"c": company_id, "i": item_id},
        ).first()
        is not None
    )


def has_moves(db: Session, company_id: uuid.UUID, item_id: uuid.UUID) -> bool:
    """商品有任何庫存餘額列或庫存異動（作廢沖回的也算）。"""
    return (
        db.execute(
            text(
                "SELECT 1 FROM inv_balance WHERE workspace_id = :c AND item_id = :i "
                "UNION ALL SELECT 1 FROM inv_move WHERE workspace_id = :c AND item_id = :i "
                "LIMIT 1"
            ),
            {"c": company_id, "i": item_id},
        ).first()
        is not None
    )


def archive_item(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    row = get_item(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    if has_stock(ctx.db, row.workspace_id, row.id):
        raise Problem(409, "item_has_stock", "這項商品還有庫存，不能封存")
    row.archived_at = ctx.now
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def restore_item(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    row = get_item(ctx, rid, expect_version=version)
    ensure(row.archived_at is not None, 409, "record_not_archived", "這筆資料沒有封存")
    # 還原後編號與條碼仍須唯一：封存期間的編號不會被別人佔用（唯一鍵仍保留），不需再檢查
    row.archived_at = None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


# --- 輸出與查詢 -------------------------------------------------------------------------


def item_out(ctx: CommandContext, row: ItemRow, *, with_lines: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(row.id),
        "code": row.code,
        "barcode": row.barcode,
        "name": row.name,
        "spec": row.spec,
        "category": row.category,
        "item_type": row.item_type,
        "item_type_label": ITEM_TYPE_LABELS.get(row.item_type, row.item_type),
        "replenish": row.replenish,
        "stock_unit": row.stock_unit,
        "purchase_unit": row.purchase_unit,
        "purchase_factor": row.purchase_factor,
        "allow_fraction": row.allow_fraction,
        "tax_type": row.tax_type,
        "sale_price_minor": row.sale_price_minor,
        "wholesale_price_minor": row.wholesale_price_minor,
        "purchase_price_minor": row.purchase_price_minor,
        "lot_tracked": row.lot_tracked,
        "shelf_life_days": row.shelf_life_days,
        "safety_stock": format_qty(Decimal(row.safety_stock)),
        "reorder_point": format_qty(Decimal(row.reorder_point)),
        "lead_time_days": row.lead_time_days,
        "min_order_qty": format_qty(Decimal(row.min_order_qty)),
        "order_multiple": format_qty(Decimal(row.order_multiple)),
        "default_supplier_id": (
            str(row.default_supplier_id) if row.default_supplier_id is not None else None
        ),
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }
    if with_lines:
        data["bundle_lines"] = _bundle_lines_out(ctx, row) if row.item_type == "bundle" else []
    return without_cost(ctx, data, "purchase_price_minor")


def _bundle_lines_out(ctx: CommandContext, row: ItemRow) -> list[dict[str, Any]]:
    out = []
    for line in bundles.line_rows(ctx.db, row.workspace_id, row.id):
        comp = ctx.db.get(ItemRow, {"workspace_id": row.workspace_id, "id": line.component_item_id})
        out.append(
            {
                "component_item_id": str(line.component_item_id),
                "code": comp.code if comp else None,
                "name": comp.name if comp else None,
                "qty": format_qty(line.qty),
            }
        )
    return out


def base_query(company_id: uuid.UUID, *, include_archived: bool):  # type: ignore[no-untyped-def]
    """公司的商品查詢（依建立順序）；`GET /items` 與 `api.list_items` 共用。"""
    stmt = select(ItemRow).where(ItemRow.workspace_id == company_id)
    if not include_archived:
        stmt = stmt.where(ItemRow.archived_at.is_(None))
    return stmt


def list_items(
    ctx: CommandContext,
    *,
    q: str | None,
    item_type: str | None,
    lot_tracked: str | None,
    include_archived: bool,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    from src.modules.erp.common.routes import _limit  # 與單據清單相同的 limit 規則

    company = ctx.require_workspace()
    n = _limit(limit)
    stmt = base_query(company.id, include_archived=include_archived)
    if item_type:
        ensure(item_type in ITEM_TYPES, 422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(ItemRow.item_type == item_type)
    if lot_tracked not in (None, ""):
        ensure(lot_tracked in ("true", "false"), 422, "query_invalid", "查詢條件不正確")
        stmt = stmt.where(ItemRow.lot_tracked.is_(lot_tracked == "true"))
    if (text_q := master.query_text(q)) is not None:
        pattern = f"%{master.escape_like(text_q)}%"
        conds = [
            ItemRow.code.ilike(pattern, escape="\\"),
            ItemRow.name.ilike(pattern, escape="\\"),
        ]
        digits = normalize_barcode(text_q)
        if digits:
            conds.append(ItemRow.barcode.like(f"%{master.escape_like(digits)}%", escape="\\"))
        stmt = stmt.where(or_(*conds))
    if (after := master.cursor_value(cursor)) is not None:
        stmt = stmt.where(ItemRow.seq > after)
    rows = list(ctx.db.execute(stmt.order_by(ItemRow.seq).limit(n + 1)).scalars())
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [item_out(ctx, r, with_lines=False) for r in rows],
        "next_cursor": str(rows[-1].seq) if more and rows else None,
    }
