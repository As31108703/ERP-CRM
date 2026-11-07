"""價格規則（`rtl_price_rule`，子專案 2 §5.12）。

- `kind = special_price`（特價）：指定商品的固定單價 `price_minor`（分）＋`price_includes_tax`；
- `kind = qty_discount`（數量折扣）：商品或分類（`item_id` 與 `category` 二選一）買滿 `min_qty`
  減 `discount_pct`%（百分比的「減幾 %」，10 代表打 9 折，0 < pct < 100）；
- `starts_on`、`ends_on`（含當天）為空表示不限；種類建立後不能改；停用（`archive`）後沒有還原。

`apply_rules` 以 `sales.pricing.register` 登記，報價、訂單建立或整份取代明細時套用：
規則在期間內、商品（或商品分類，正規化後完全相符）相符；特價優先於數量折扣；同一種多條時取
套用後單價最低者（同價取先建立的）。特價與單據的含稅與否不同時，依商品稅別以 5% 換算到單據的
基礎（四捨五入到分）。門市銷售匯入以收銀機的金額為準，不套用。
"""

import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import or_, select

from src.core import clock
from src.core.problem import Problem, ensure
from src.core.tax import DEFAULT_TAX_RATE
from src.modules.erp.common import master, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.retail.entity import PriceRuleRow
from src.modules.erp.sales import pricing
from src.platform import audit
from src.platform.context import CommandContext

TARGET = "price_rule"
KINDS = ("special_price", "qty_discount")
LABEL_MAX = 100
CATEGORY_MAX = 100
PRICE_MAX = 10**12
QTY_MAX = Decimal(10) ** 12
FIELDS = frozenset(
    {
        "kind",
        "label",
        "item_id",
        "category",
        "price_minor",
        "price_includes_tax",
        "min_qty",
        "discount_pct",
        "starts_on",
        "ends_on",
    }
)
_HUNDRED = Decimal(100)

audit.register_table(
    PriceRuleRow.__tablename__,
    (
        "kind",
        "label",
        "item_id",
        "category",
        "price_minor",
        "price_includes_tax",
        "min_qty",
        "discount_pct",
        "starts_on",
        "ends_on",
        "archived_at",
    ),
)
audit.register_target(TARGET, "價格規則")


def rule_missing() -> Problem:
    return Problem(404, "price_rule_missing", "找不到這條價格規則")


def _invalid(message: str, field: str | None = None) -> Problem:
    return Problem(422, "fields_invalid", message, detail={"field": field} if field else None)


def get_rule(
    ctx: CommandContext, rule_id: object, *, expect_version: int | None = None
) -> PriceRuleRow:
    return master.load_row(
        ctx,
        PriceRuleRow,
        {"workspace_id": ctx.require_workspace().id},
        rule_id,
        rule_missing(),
        expect_version=expect_version,
    )


# --- 欄位 -------------------------------------------------------------------------------


def _decimal(value: object, field: str, places: int) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise _invalid("數字格式不正確", field)
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise _invalid("數字格式不正確", field) from None
    if not number.is_finite() or number.as_tuple().exponent < -places:  # type: ignore[operator]
        raise _invalid(f"最多 {places} 位小數", field)
    return number


def _price(value: object) -> int | None:
    if value is None or value == "":
        return None
    return master.int_value(value, "price_minor", min_=0, max_=PRICE_MAX)


def _apply(ctx: CommandContext, row: PriceRuleRow, body: dict[str, Any]) -> None:
    if "label" in body:
        label = master.text_value(body["label"], field="label", max_len=LABEL_MAX, required=True)
        row.label = label  # type: ignore[assignment]
    if "item_id" in body:
        value = body["item_id"]
        row.item_id = dl.any_item(ctx, value).id if value not in (None, "") else None
    if "category" in body:
        row.category = master.text_value(body["category"], field="category", max_len=CATEGORY_MAX)
    # 數量折扣改套用範圍（商品 ↔ 分類）時只送新的那一個：另一個清掉
    if row.category is not None and "category" in body and "item_id" not in body:
        row.item_id = None
    if row.item_id is not None and "item_id" in body and "category" not in body:
        row.category = None
    if "price_minor" in body:
        row.price_minor = _price(body["price_minor"])
    if "price_includes_tax" in body:
        value = body["price_includes_tax"]
        row.price_includes_tax = (
            master.bool_value(value, "price_includes_tax") if value is not None else None
        )
    if "min_qty" in body:
        row.min_qty = _decimal(body["min_qty"], "min_qty", 4)
    if "discount_pct" in body:
        row.discount_pct = _decimal(body["discount_pct"], "discount_pct", 2)
    for key in ("starts_on", "ends_on"):
        if key in body:
            value = body[key]
            parsed = (
                routes.parse_date(value, "fields_invalid", "日期格式不正確")
                if value not in (None, "")
                else None
            )
            setattr(row, key, parsed)


def _check(row: PriceRuleRow) -> None:
    """欄位之間的規則（建立與修改後都檢查）。"""
    if row.kind == "special_price":
        ensure(row.item_id is not None, 422, "fields_invalid", "特價要指定商品")
        ensure(row.category is None, 422, "fields_invalid", "特價只能指定商品，不能用分類")
        ensure(row.price_minor is not None, 422, "fields_invalid", "請填特價")
        if row.price_includes_tax is None:
            row.price_includes_tax = True
        ensure(
            row.min_qty is None and row.discount_pct is None,
            422,
            "fields_invalid",
            "特價不能填數量折扣的欄位",
        )
    else:
        ensure(
            (row.item_id is None) != (row.category is None),
            422,
            "fields_invalid",
            "數量折扣要指定商品或商品分類（二選一）",
        )
        ensure(
            row.min_qty is not None and 0 < row.min_qty <= QTY_MAX,
            422,
            "fields_invalid",
            "「買滿幾件」要大於 0",
        )
        ensure(
            row.discount_pct is not None and 0 < row.discount_pct < _HUNDRED,
            422,
            "fields_invalid",
            "折扣要是 0 到 100 之間的百分比，例如 10 代表減 10%（打 9 折）",
        )
        ensure(
            row.price_minor is None and row.price_includes_tax is None,
            422,
            "fields_invalid",
            "數量折扣不能填特價的欄位",
        )
    if row.starts_on is not None and row.ends_on is not None:
        ensure(row.starts_on <= row.ends_on, 422, "fields_invalid", "結束日不能早於開始日")


# --- 命令 -------------------------------------------------------------------------------


def create_rule(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    master.only_keys(body, FIELDS)
    kind = body.get("kind")
    ensure(kind in KINDS, 422, "fields_invalid", "請選擇規則種類：特價或數量折扣")
    ensure("label" in body, 422, "fields_invalid", "請替這條規則取個名字")
    row = PriceRuleRow(
        workspace_id=ctx.require_workspace().id,
        kind=str(kind),
        label="",
        **master.now_fields(ctx),
    )
    _apply(ctx, row, body)
    _check(row)
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update_rule(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, FIELDS)
    row = get_rule(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這條規則已停用")
    ensure(body.get("kind", row.kind) == row.kind, 422, "fields_invalid", "規則種類建立後不能修改")
    _apply(ctx, row, body)
    _check(row)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def archive_rule(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    row = get_rule(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這條規則已停用")
    row.archived_at = ctx.now
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


# --- 輸出 -------------------------------------------------------------------------------


def _num(value: Decimal | None) -> str | None:
    return format_qty(value) if value is not None else None


def rule_out(row: PriceRuleRow, item_name: str | None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "label": row.label,
        "item_id": str(row.item_id) if row.item_id else None,
        "item_name": item_name,
        "category": row.category,
        "price_minor": row.price_minor,
        "price_includes_tax": row.price_includes_tax,
        "min_qty": _num(row.min_qty),
        "discount_pct": _num(row.discount_pct),
        "starts_on": row.starts_on.isoformat() if row.starts_on else None,
        "ends_on": row.ends_on.isoformat() if row.ends_on else None,
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }


def list_rules(ctx: CommandContext, *, include_archived: bool) -> dict[str, Any]:
    company = ctx.require_workspace()
    stmt = select(PriceRuleRow).where(PriceRuleRow.workspace_id == company.id)
    if not include_archived:
        stmt = stmt.where(PriceRuleRow.archived_at.is_(None))
    rows = list(ctx.db.execute(stmt.order_by(PriceRuleRow.seq)).scalars())
    names = dl.Names(ctx).load({r.item_id for r in rows if r.item_id is not None})
    return {
        "items": [
            rule_out(r, names.item(r.item_id)["item_name"] if r.item_id else None) for r in rows
        ]
    }


# --- 套用（sales.pricing） ----------------------------------------------------------------


def _round_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _on_basis(rule: PriceRuleRow, tax_type: str, includes_tax: bool) -> int:
    """特價換算到單據的含稅與否（應稅商品以 5% 換算，四捨五入到分）。"""
    price = int(rule.price_minor or 0)
    if rule.price_includes_tax == includes_tax or tax_type != "taxable":
        return price
    factor = 1 + DEFAULT_TAX_RATE
    return _round_cents(Decimal(price) * factor if includes_tax else Decimal(price) / factor)


def _active_rules(ctx: CommandContext, doc_date: date) -> list[PriceRuleRow]:
    company = ctx.require_workspace()
    stmt = (
        select(PriceRuleRow)
        .where(PriceRuleRow.workspace_id == company.id, PriceRuleRow.archived_at.is_(None))
        .where(or_(PriceRuleRow.starts_on.is_(None), PriceRuleRow.starts_on <= doc_date))
        .where(or_(PriceRuleRow.ends_on.is_(None), PriceRuleRow.ends_on >= doc_date))
        .order_by(PriceRuleRow.seq)
    )
    return list(ctx.db.execute(stmt).scalars())


def apply_rules(
    ctx: CommandContext, doc_date: date, lines: list[pricing.PricingLine]
) -> list[pricing.PricingResult | None]:
    rules = _active_rules(ctx, doc_date)
    if not rules or not lines:
        return [None] * len(lines)
    company = ctx.require_workspace()
    item_ids = {line.item_id for line in lines}
    items: dict[uuid.UUID, ItemRow] = {
        r.id: r
        for r in ctx.db.execute(
            select(ItemRow).where(ItemRow.workspace_id == company.id, ItemRow.id.in_(item_ids))
        ).scalars()
    }
    out: list[pricing.PricingResult | None] = []
    for line in lines:
        item = items.get(line.item_id)
        tax_type = item.tax_type if item is not None else "taxable"
        category = normalize_code(item.category) if item is not None and item.category else None
        best: tuple[int, PriceRuleRow] | None = None
        for rule in rules:
            if rule.kind != "special_price" or rule.item_id != line.item_id:
                continue
            price = _on_basis(rule, tax_type, line.price_includes_tax)
            if best is None or price < best[0]:
                best = (price, rule)
        if best is not None:
            price, rule = best
            out.append(pricing.PricingResult(price, None, rule.id, rule.label))
            continue
        best_pct: tuple[Decimal, PriceRuleRow] | None = None
        for rule in rules:
            if rule.kind != "qty_discount" or rule.min_qty is None or rule.discount_pct is None:
                continue
            matches = rule.item_id == line.item_id or (
                rule.category is not None
                and category is not None
                and normalize_code(rule.category) == category
            )
            if not matches or line.qty < rule.min_qty:
                continue
            if best_pct is None or rule.discount_pct > best_pct[0]:
                best_pct = (rule.discount_pct, rule)
        if best_pct is not None:
            pct, rule = best_pct
            out.append(pricing.PricingResult(None, pct, rule.id, rule.label))
        else:
            out.append(None)
    return out


pricing.register(apply_rules)
