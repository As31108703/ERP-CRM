"""報價單與訂單共用的解析、金額與輸出（子專案 2 §5.2、§5.8）。

- 客戶：crm `customers` 紀錄，公司範圍內查詢（找不到或屬於別家公司 404 `record_missing`，
  已封存 409 `record_archived`）；交易資料（`party_trade_profile`）提供含稅與否、付款方式與
  預設倉庫的預設值；
- 明細 `{item_id, qty, unit_price_minor?, description?, tax_type?, discount_pct?, discount_minor?,
  remove_rule?,
  warehouse_id?, lot_no?, lot_id?}`：商品在公司範圍內查詢（404 `item_missing`），封存的商品
  409 `item_archived`；組合商品存下組成快照；沒填單價時帶入商品售價、沒填稅別時帶入商品稅別；
  空字串一律視為沒填。報價與訂單不指定批號（出貨時才挑批號），`lot_no`／`lot_id` 只接受不保存；
- 價格規則：建立或整份取代明細時以 `pricing.apply` 套用（`remove_rule: true` 的列不套用）；
- 金額一律經 `common.pricing.compute_totals`（單據層級四捨五入，依稅別分組）。明細輸出的
  `amount_minor` 是扣掉明細折扣（`discount_minor`）與整張折扣分攤後的小計（依單據含稅與否），
  `net_minor` 是該列的未稅金額（`net_cents_by_line`）；出貨、退回帶入金額時以它們為準。
"""

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.core.tax import TAX_TYPES
from src.modules.crm.entity import CrmRecordRow
from src.modules.crm.records import find_record
from src.modules.erp.common import master
from src.modules.erp.common.pricing import (
    DocTotals,
    LineAmountIn,
    compute_totals,
    net_cents_by_line,
)
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.parties.entity import ProfileRow
from src.modules.erp.sales import pricing
from src.modules.erp.sales.entity import SalesLine
from src.platform.context import CommandContext
from src.platform.records import parse_id

LINE_KEYS = {
    "item_id",
    "qty",
    "unit_price_minor",
    "description",
    "tax_type",
    "discount_pct",
    "discount_minor",
    "remove_rule",
    "warehouse_id",
    "lot_no",
    "lot_id",
}
DESCRIPTION_MAX = 200
PRICE_MAX = 10**12
DISCOUNT_MAX = 10**10
PAYMENT_TERMS = ("cash", "monthly")
_PCT_PLACES = Decimal("0.0001")


def blank(value: object) -> bool:
    return value is None or value == ""


# --- 客戶與商機 --------------------------------------------------------------------------


def customer(ctx: CommandContext, value: object, *, required: bool) -> CrmRecordRow | None:
    if blank(value):
        if required:
            raise Problem(422, "customer_required", "請選擇客戶")
        return None
    row = find_record(ctx, "customers", value)
    if row.archived_at is not None:
        raise Problem(409, "record_archived", "這位客戶已封存，不能開新的單據")
    return row


def profile_of(ctx: CommandContext, customer_id: uuid.UUID | None) -> ProfileRow | None:
    if customer_id is None:
        return None
    return ctx.db.get(
        ProfileRow, {"company_id": ctx.require_workspace().id, "party_id": customer_id}
    )


def customer_names(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, str | None]:
    if not ids:
        return {}
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        select(CrmRecordRow.id, CrmRecordRow.name).where(
            CrmRecordRow.workspace_id == company.id, CrmRecordRow.id.in_(ids)
        )
    ).all()
    return {rid: name for rid, name in rows}


def deal(ctx: CommandContext, value: object) -> CrmRecordRow | None:
    return None if blank(value) else find_record(ctx, "deals", value)


# --- 表頭欄位 ---------------------------------------------------------------------------


def price_includes_tax(body: dict[str, Any], profile: ProfileRow | None) -> bool:
    """有填用填的；沒填依客戶交易資料（沒有交易資料時含稅）。"""
    if "price_includes_tax" in body and body["price_includes_tax"] is not None:
        return master.bool_value(body["price_includes_tax"], "price_includes_tax")
    return profile.price_includes_tax if profile is not None else True


def payment_terms(value: object, profile: ProfileRow | None) -> str:
    if blank(value):
        return profile.payment_terms if profile is not None else "cash"
    if value not in PAYMENT_TERMS:
        raise Problem(422, "payment_terms_invalid", "付款方式不正確")
    return str(value)


def order_discount(value: object) -> int:
    if blank(value):
        return 0
    return master.int_value(
        value, "order_discount", min_=0, max_=DISCOUNT_MAX, code="discount_invalid"
    )


# --- 明細 -------------------------------------------------------------------------------


def _discount_pct(value: object) -> Decimal | None:
    if blank(value):
        return None
    invalid = Problem(422, "discount_invalid", "折扣百分比要填 0 到 100 的數字")
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise invalid
    try:
        pct = Decimal(str(value).strip())
    except InvalidOperation:
        raise invalid from None
    if not pct.is_finite() or not 0 <= pct <= 100 or pct != pct.quantize(_PCT_PLACES):
        raise invalid
    return pct.quantize(_PCT_PLACES)


def _discount_minor(value: object) -> int:
    if blank(value):
        return 0
    return master.int_value(
        value, "discount_minor", min_=0, max_=PRICE_MAX, code="discount_invalid"
    )


def _unit_price(value: object, item: ItemRow) -> int:
    if blank(value):
        return item.sale_price_minor
    return master.int_value(value, "unit_price_minor", min_=0, max_=PRICE_MAX)


def _tax_type(value: object, item: ItemRow) -> str:
    if blank(value):
        return item.tax_type
    if value not in TAX_TYPES:
        raise Problem(422, "tax_type_invalid", "稅別要選應稅、零稅率或免稅")
    return str(value)


def sale_item(ctx: CommandContext, value: object) -> ItemRow:
    """可以賣的商品：公司範圍內，未封存（組合商品與勞務都可以）。"""
    item = dl.any_item(ctx, value)
    if item.archived_at is not None:
        raise Problem(409, "item_archived", f"『{item.name}』已封存，不能放進新的單據")
    return item


def item_line[T: SalesLine](
    ctx: CommandContext,
    model: type[T],
    item: ItemRow,
    qty: Decimal,
    *,
    unit_price_minor: int,
    tax_type: str | None = None,
    discount_pct: Decimal | None = None,
    discount_minor: int = 0,
    description: str | None = None,
    warehouse_id: uuid.UUID | None = None,
    rule_removed: bool = False,
) -> T:
    snapshot = (
        bundles.snapshot(ctx.db, item.workspace_id, item.id) if item.item_type == "bundle" else None
    )
    if snapshot == []:
        # 搬遷先建立、還沒匯入組成的組合商品（`items.create_item(bundle_lines_later=True)`）
        raise Problem(
            409,
            "bundle_empty",
            f"組合商品『{item.name}』還沒有設定組成，請先到商品頁設定組成的單品",
        )
    return model(
        workspace_id=item.workspace_id,
        doc_id=uuid.uuid4(),
        line_no=0,
        line_kind="item",
        item_id=item.id,
        description=description,
        qty=qty,
        unit_price_minor=unit_price_minor,
        discount_pct=discount_pct,
        discount_minor=discount_minor,
        tax_type=tax_type or item.tax_type,
        bundle_snapshot=snapshot,
        warehouse_id=warehouse_id,
        rule_removed=rule_removed,
    )


def parse_lines[T: SalesLine](ctx: CommandContext, body: dict[str, Any], model: type[T]) -> list[T]:
    """HTTP 明細 → 資料列（尚未套用價格規則，見 `apply_rules`）。"""
    out: list[T] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        item = sale_item(ctx, raw.get("item_id"))
        house: WarehouseRow | None = None
        if not blank(raw.get("warehouse_id")):
            house = dl.warehouse(ctx, raw.get("warehouse_id"))
        if not blank(raw.get("lot_id")) and parse_id(raw.get("lot_id")) is None:
            raise dl.payload_invalid("批號格式不正確")
        removed = raw.get("remove_rule")
        if removed is not None and not isinstance(removed, bool):
            raise dl.payload_invalid("remove_rule 要是 true 或 false")
        out.append(
            item_line(
                ctx,
                model,
                item,
                dl.qty(raw.get("qty"), item),
                unit_price_minor=_unit_price(raw.get("unit_price_minor"), item),
                tax_type=_tax_type(raw.get("tax_type"), item),
                discount_pct=_discount_pct(raw.get("discount_pct")),
                discount_minor=_discount_minor(raw.get("discount_minor")),
                description=master.text_value(
                    raw.get("description"), field="description", max_len=DESCRIPTION_MAX
                ),
                warehouse_id=house.id if house is not None else None,
                rule_removed=bool(removed),
            )
        )
    return out


def apply_rules(
    ctx: CommandContext, doc: Any, rows: list[SalesLine], *, price_includes_tax: bool
) -> None:
    """建立或整份取代明細時套用價格規則；`rule_removed` 的列與調整列不套用。"""
    targets = [r for r in rows if r.line_kind == "item" and not r.rule_removed]
    results = pricing.apply(
        ctx,
        doc.doc_date,
        [
            pricing.PricingLine(r.item_id, r.qty, r.unit_price_minor, price_includes_tax)  # type: ignore[arg-type]
            for r in targets
        ],
    )
    for row, result in zip(targets, results, strict=True):
        if result is None:
            continue
        if result.unit_price_minor is not None:
            row.unit_price_minor = result.unit_price_minor
        if result.discount_pct is not None:
            row.discount_pct = result.discount_pct
        row.applied_rule_id = result.rule_id
        row.applied_rule_label = result.rule_label


def copy_lines[T: SalesLine](rows: list[SalesLine], model: type[T]) -> list[T]:
    """轉單或另存新版：照原樣複製明細（含價格規則），`source_line_id` 指回原明細。"""
    keys = (
        "line_kind",
        "item_id",
        "description",
        "qty",
        "unit_price_minor",
        "discount_pct",
        "discount_minor",
        "tax_type",
        "bundle_snapshot",
        "warehouse_id",
        "applied_rule_id",
        "applied_rule_label",
        "rule_removed",
    )
    return [
        model(
            workspace_id=r.workspace_id,
            doc_id=uuid.uuid4(),
            line_no=0,
            source_line_id=r.id,
            **{k: getattr(r, k) for k in keys},
        )
        for r in rows
    ]


# --- 金額 -------------------------------------------------------------------------------


def amount_inputs(rows: list[SalesLine]) -> list[LineAmountIn]:
    return [
        LineAmountIn(
            unit_price_minor=r.unit_price_minor,
            qty=r.qty,
            tax_type=r.tax_type,  # type: ignore[arg-type]
            discount_pct=r.discount_pct,
            discount_minor=r.discount_minor,
            adjustment=r.line_kind == "adjustment",
        )
        for r in rows
    ]


def totals(doc: Any, rows: list[SalesLine]) -> DocTotals:
    return compute_totals(
        amount_inputs(rows),
        price_includes_tax=doc.price_includes_tax,
        order_discount=doc.order_discount,
    )


def common_tax_type(rows: list[SalesLine]) -> str:
    """明細共同的稅別；混合時（或沒有明細）用 taxable。"""
    kinds = {r.tax_type for r in rows}
    return next(iter(kinds)) if len(kinds) == 1 else "taxable"


def money_out(t: DocTotals) -> dict[str, str]:
    return {"net": str(t.net), "tax": str(t.tax), "total": str(t.total)}


# --- 輸出 -------------------------------------------------------------------------------


def _pct(value: Decimal | None) -> str | None:
    return format_qty(value) if value is not None else None


def lines_out(ctx: CommandContext, rows: list[SalesLine], t: DocTotals) -> list[dict[str, Any]]:
    names = dl.Names(ctx).load(
        {r.item_id for r in rows if r.item_id is not None},
        {r.warehouse_id for r in rows if r.warehouse_id is not None},
    )
    out: list[dict[str, Any]] = []
    nets = net_cents_by_line(t, amount_inputs(rows))
    for r, cents, net in zip(rows, t.line_cents, nets, strict=True):
        item = (
            names.item(r.item_id)
            if r.item_id is not None
            else {"item_id": None, "item_code": None, "item_name": None, "unit": None}
        )
        line: dict[str, Any] = {
            "id": str(r.id),
            "line_no": r.line_no,
            "line_kind": r.line_kind,
            **item,
            "description": r.description,
            "qty": dl.fmt(r.qty),
            "unit_price_minor": r.unit_price_minor,
            "discount_pct": _pct(r.discount_pct),
            "discount_minor": r.discount_minor,
            "tax_type": r.tax_type,
            "amount_minor": cents,
            "net_minor": net,
            "bundle_snapshot": r.bundle_snapshot,
            "warehouse_id": str(r.warehouse_id) if r.warehouse_id else None,
            "warehouse_name": names.warehouse_name(r.warehouse_id) if r.warehouse_id else None,
            "lot_no": None,
            "applied_rule_id": str(r.applied_rule_id) if r.applied_rule_id else None,
            "applied_rule_label": r.applied_rule_label,
            "remove_rule": r.rule_removed,
            "source_line_id": str(r.source_line_id) if r.source_line_id else None,
        }
        shipped = getattr(r, "shipped_qty", None)
        if shipped is not None:
            line["shipped_qty"] = dl.fmt(shipped)
        out.append(line)
    return out


def summary(doc: Any, party_name: str | None, t: DocTotals, status: str) -> dict[str, Any]:
    return {
        "id": str(doc.id),
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": status,
        "party_name": party_name,
        "total": str(t.total),
        "row_version": doc.row_version,
    }
