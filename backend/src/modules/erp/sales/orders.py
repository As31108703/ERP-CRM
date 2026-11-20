"""訂單（`SO`／`sal_order`，子專案 2 §5.8、§5.13）。

- 表頭 `customer_id`（草稿與通路訂單可空，確認時手動訂單必須有客戶）、`warehouse_id`（沒填依
  客戶交易資料的預設倉，再來是公司最早建立的倉庫，也就是建立公司時的「總倉」）、
  `delivery_date`、`price_includes_tax`（沒填依客戶交易資料）、`payment_terms`、
  `order_discount`（元）；通路欄位 `channel_account_id`、`channel_order_no`（只由
  `sales.api.create_channel_order` 寫入）、`buyer`（`{name, phone, email, address}` 快照）、
  `invoice_by`（手動訂單為 `merchant`）、買方發票資訊（`buyer_tax_id`、`invoice_title`、
  `carrier_type`、`carrier_id`、`npoban`、`want_paper`）與付款資訊（`payment_status`、
  `paid_at`、`payment_note`）；
- 載具類型只接受 `3J0002`、`CQ0001`、`vendor` 或空白（422 `carrier_type_invalid`），載具號碼以
  `secretbox` 加密存在 `carrier_id_enc`，輸出只給遮罩 `carrier_id_masked`；`buyer` 與載具在稽核
  只記「已變更」；
- 狀態 `draft → confirmed → partially_shipped → shipped → closed`，另有 `voided`：
  - `confirm`：可售量不足時照樣確認，`shortages: [{item_id, warehouse_id, shortfall}]`（依商品與
    出貨倉各自計算）存在訂單上（輸出另加 `item_name`、`warehouse_name`）；勞務與找不到的商品
    不檢查；寫 `inventory.available_changed`；
  - `close`：已確認、部分出貨、已出貨的訂單結案，剩下的數量不再計入已承諾量；
  - `void`：草稿只改狀態；已有出貨 409 `doc_has_downstream`（替代做法「結案」）；有已開立的訂金
    發票 409 `doc_has_downstream`；未開立的訂金請求逐一撤回，任何一筆來不及 409
    `invoice_in_progress`；成功寫 `sales.order_voided` 與 `inventory.available_changed`；
  - `set_deposit`（`deposits`）、`create_customer`（買方建立為 crm 客戶）。

`sales.order_voided` 的 payload：`{schema: 1, order_id, channel_account_id, channel_order_no,
reason}`。
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.company import tax_id as tax_ids
from src.modules.crm import records as crm_records
from src.modules.erp import date_guard, invoice_requests
from src.modules.erp.common import docs, master, pricing
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, bundles
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.parties import service as parties
from src.modules.erp.parties.entity import ProfileRow
from src.modules.erp.sales import committed as _committed  # noqa: F401  # 登記已承諾量
from src.modules.erp.sales import deposits, quotes
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import SalesOrderLineRow, SalesOrderRow
from src.modules.privacy import mask
from src.platform import audit, events, secretbox
from src.platform.context import CommandContext
from src.platform.records import parse_loose_instant

KIND = "sal_order"
# 訂單不寫庫存也不寫會計，只檢查開帳日：已結算成本或已鎖定總帳的月份仍可建立、確認、作廢訂單
# （確認後的訂單仍會鎖住開帳日，見 `register_doc_table`）
DATE_CHECKS = frozenset({date_guard.OPENING_DATE})
PREFIX = "sales_order"
PLATFORM_DISCOUNT_LABEL = "平台折扣（平台負擔）"
CONFIRMED = "confirmed"
PARTIAL = "partially_shipped"
SHIPPED = "shipped"
CLOSED = "closed"
OPEN = (CONFIRMED, PARTIAL)
VOIDABLE = (docs.DRAFT, CONFIRMED, PARTIAL, SHIPPED)
# 可以結案的狀態（`close`）
CLOSABLE = (CONFIRMED, PARTIAL, SHIPPED)
VOIDED_EVENT = "sales.order_voided"
STATUS_LABELS = {
    CONFIRMED: "已確認",
    PARTIAL: "部分出貨",
    SHIPPED: "已出貨",
    CLOSED: "已結案",
}
# 載具類型與名稱（MIG 的共通性載具與加值中心會員載具；`/erp/options` 的 `einvoice_carrier_types`
# 與發票明細的載具名稱共用這一份）
CARRIER_TYPE_LABELS: dict[str, str] = {
    "3J0002": "手機條碼",
    "CQ0001": "自然人憑證條碼",
    "vendor": "加值中心會員載具",
}
CARRIER_TYPES = tuple(CARRIER_TYPE_LABELS)
# 載具號碼的格式（前端即時檢查用；MIG：手機條碼 `/` 加 7 碼、自然人憑證 2 碼英文大寫加 14 碼數字；
# 會員載具沒有號碼）與要不要向加值中心驗證（`POST /einvoice/verify` 的 kind）
CARRIER_TYPE_HINTS: dict[str, dict[str, str | None]] = {
    "3J0002": {"pattern": "^/[0-9A-Z.+-]{7}$", "verify": "mobile_barcode"},
    "CQ0001": {"pattern": "^[A-Z]{2}[0-9]{14}$", "verify": None},
    "vendor": {"pattern": None, "verify": None},
}
INVOICE_BY = ("merchant", "platform", "platform_periodic")
PAYMENT_STATUSES = ("paid", "cod", "unpaid")
BUYER_KEYS = ("name", "phone", "email", "address")
TEXT_MAX = 200
CARRIER_ID_MAX = 64
NPOBAN_MAX = 10
EXTRA_KEYS = {
    "delivery_date",
    "buyer",
    "buyer_tax_id",
    "invoice_title",
    "carrier_type",
    "carrier_id",
    "npoban",
    "want_paper",
    "payment_status",
    "paid_at",
    "payment_note",
}
BODY_KEYS = {
    "doc_date",
    "notes",
    "customer_id",
    "warehouse_id",
    "price_includes_tax",
    "payment_terms",
    "order_discount",
    "lines",
    "source_kind",
    "source_id",
    *EXTRA_KEYS,
}
PERSONAL = frozenset({"buyer", "carrier_id_enc"})

docs.register_doc_table(
    KIND, SalesOrderRow, code="SO", label="訂單", action_prefix=PREFIX, status_labels=STATUS_LABELS
)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "customer_id",
        "warehouse_id",
        "delivery_date",
        "price_includes_tax",
        "payment_terms",
        "order_discount",
        "buyer",
        "buyer_tax_id",
        "invoice_title",
        "carrier_type",
        "carrier_id_enc",
        "npoban",
        "want_paper",
        "payment_status",
        "paid_at",
        "payment_note",
        "void_reason",
    ),
    personal=PERSONAL,
)


# --- 表頭欄位 ---------------------------------------------------------------------------


def _text(value: object, field: str, max_len: int = TEXT_MAX) -> str | None:
    return master.text_value(value, field=field, max_len=max_len)


def parse_buyer(value: object) -> dict[str, str | None] | None:
    if sl.blank(value) or value == {}:
        return None
    if not isinstance(value, dict) or not set(value) <= set(BUYER_KEYS):
        raise dl.payload_invalid("買方資料只能有姓名、電話、email 與地址")
    out = {k: _text(value.get(k), f"buyer.{k}") for k in BUYER_KEYS}
    return out if any(out.values()) else None


def parse_carrier_type(value: object) -> str | None:
    if sl.blank(value):
        return None
    if value not in CARRIER_TYPES:
        raise Problem(
            422,
            "carrier_type_invalid",
            "載具類型只能是手機條碼（3J0002）、自然人憑證（CQ0001）或會員載具（vendor）",
        )
    return str(value)


# 金鑰輪換（`rotate-secret`）：訂單的載具號碼
secretbox.register_column(
    secretbox.EncryptedColumn(
        table="sal_order", column="carrier_id_enc", purpose=secretbox.CARRIER_ID
    )
)


def encrypt_carrier(ctx: CommandContext, value: object) -> str | None:
    plain = _text(value, "carrier_id", CARRIER_ID_MAX)
    if plain is None:
        return None
    return secretbox.encrypt_text(ctx.settings, secretbox.CARRIER_ID, plain)


def mask_carrier(ctx: CommandContext, enc: str | None) -> str | None:
    """載具號碼的遮罩（與發票請求的輸出共用）。"""
    return invoice_requests.mask_carrier(ctx, enc)


def parse_payment_status(value: object) -> str:
    if sl.blank(value):
        return "unpaid"
    if value not in PAYMENT_STATUSES:
        raise dl.payload_invalid("付款狀態只能是已付款、貨到付款或未付款")
    return str(value)


def parse_paid_at(value: object) -> datetime | None:
    if sl.blank(value):
        return None
    if isinstance(value, datetime):
        return value
    parsed = parse_loose_instant(value)
    if parsed is None:
        raise Problem(422, "date_invalid", "付款時間的格式不正確")
    return parsed


def parse_tax_id(value: object) -> str | None:
    text = _text(value, "buyer_tax_id", 20)
    if text is not None:
        tax_ids.validate(text)
    return text


def check_carrier_pair(has_carrier_id: bool, carrier_type: str | None) -> None:
    """有載具號碼時必須有載具類型，否則 422 `carrier_type_invalid`。"""
    if has_carrier_id and carrier_type is None:
        raise Problem(422, "carrier_type_invalid", "有載具號碼時請選擇載具類型")


def validate_invoice_fields(
    *,
    buyer_tax_id: object,
    carrier_type: object,
    carrier_id: object,
    npoban: object,
) -> None:
    """買方發票資訊的檢查（統編、載具類型與號碼、愛心碼），規則與 `apply_extra` 相同；不合法時
    拋出與 `apply_extra` 相同的 Problem。不寫入任何東西（子專案 5 建立通路訂單前預先檢查用）。"""
    parse_tax_id(buyer_tax_id)
    kind = parse_carrier_type(carrier_type)
    check_carrier_pair(_text(carrier_id, "carrier_id", CARRIER_ID_MAX) is not None, kind)
    _text(npoban, "npoban", NPOBAN_MAX)


def apply_extra(ctx: CommandContext, doc: SalesOrderRow, body: dict[str, Any]) -> None:
    """交貨日、買方、發票與付款欄位（body 有出現的才改）。"""
    if "delivery_date" in body:
        doc.delivery_date = dl.optional_date(body.get("delivery_date"), "交貨日期")
    if "buyer" in body:
        doc.buyer = parse_buyer(body.get("buyer"))
    if "buyer_tax_id" in body:
        doc.buyer_tax_id = parse_tax_id(body.get("buyer_tax_id"))
    if "invoice_title" in body:
        doc.invoice_title = _text(body.get("invoice_title"), "invoice_title")
    if "carrier_type" in body:
        doc.carrier_type = parse_carrier_type(body.get("carrier_type"))
    if "carrier_id" in body:
        doc.carrier_id_enc = encrypt_carrier(ctx, body.get("carrier_id"))
    check_carrier_pair(doc.carrier_id_enc is not None, doc.carrier_type)
    if "npoban" in body:
        doc.npoban = _text(body.get("npoban"), "npoban", NPOBAN_MAX)
    if "want_paper" in body:
        doc.want_paper = (
            False
            if body.get("want_paper") is None
            else master.bool_value(body["want_paper"], "want_paper")
        )
    if "payment_status" in body:
        doc.payment_status = parse_payment_status(body.get("payment_status"))
    if "paid_at" in body:
        doc.paid_at = parse_paid_at(body.get("paid_at"))
    if "payment_note" in body:
        doc.payment_note = _text(body.get("payment_note"), "payment_note")


def default_warehouse(
    ctx: CommandContext, profile: ProfileRow | None, fallback: uuid.UUID | None = None
) -> WarehouseRow:
    """出貨倉的預設：客戶交易資料的預設倉 → `fallback`（例如通路帳號的預設倉）→ 公司最早建立、
    未封存的倉庫（建立公司時的總倉）。"""
    company = ctx.require_workspace()
    for candidate in (profile.default_warehouse_id if profile else None, fallback):
        if candidate is None:
            continue
        row = ctx.db.get(WarehouseRow, {"workspace_id": company.id, "id": candidate})
        if row is not None and row.archived_at is None:
            return row
    first = ctx.db.execute(
        select(WarehouseRow)
        .where(WarehouseRow.workspace_id == company.id, WarehouseRow.archived_at.is_(None))
        .order_by(WarehouseRow.seq)
        .limit(1)
    ).scalar_one_or_none()
    if first is None:
        raise dl.warehouse_required()
    return first


# --- 建立與修改 -------------------------------------------------------------------------


def _save_lines(
    ctx: CommandContext, doc: SalesOrderRow, rows: list[SalesOrderLineRow], *, rules: bool
) -> None:
    if rules:
        sl.apply_rules(ctx, doc, rows, price_includes_tax=doc.price_includes_tax)  # type: ignore[arg-type]
    sl.totals(doc, rows)  # type: ignore[arg-type]  # 折扣不合法時 422
    docs.replace_lines(ctx, SalesOrderLineRow, doc, rows)


def platform_lines(
    ctx: CommandContext,
    rows: list[SalesOrderLineRow],
    cents: int,
    *,
    price_includes_tax: bool = True,
) -> list[SalesOrderLineRow]:
    """平台負擔的折扣：每個稅別一列負數調整列，依各稅別（扣明細折扣後）的未稅金額比例以
    `allocate` 分攤（尾差放在權重最大的稅別），合計恰好等於 `cents`；只有一種稅別時就是一列。
    只看商品列：沒有商品的稅別分不到折扣。通路訂單建立與草稿修改明細時共用這一條規則。"""
    company = ctx.require_workspace()
    items = [r for r in rows if r.line_kind == "item"]
    groups: dict[str, int] = {}
    for line in sl.amount_inputs(items):  # type: ignore[arg-type]
        amount = pricing.line_cents(line) - line.discount_minor
        weight = pricing.net_weight(amount, line.tax_type, price_includes_tax)
        groups[line.tax_type] = groups.get(line.tax_type, 0) + weight
    kinds = sorted(groups)
    shares = pricing.allocate(cents, [groups[k] for k in kinds])
    return [
        SalesOrderLineRow(
            workspace_id=company.id,
            doc_id=uuid.uuid4(),
            line_no=0,
            line_kind="adjustment",
            item_id=None,
            description=PLATFORM_DISCOUNT_LABEL,
            qty=Decimal(1),
            unit_price_minor=-share,
            tax_type=kind,
        )
        for kind, share in zip(kinds, shares, strict=True)
        if share
    ]


def _check_groups(doc: SalesOrderRow, rows: list[SalesOrderLineRow]) -> None:
    """有平台折扣調整列時，任何稅別扣完都不能是負數（否則會開出負數的發票請求）。"""
    if not any(r.line_kind != "item" for r in rows):
        return
    for amounts in sl.totals(doc, rows).groups.values():  # type: ignore[arg-type]
        if amounts[2] < 0:
            raise Problem(
                422,
                "discount_invalid",
                "平台折扣超過商品金額：調整明細後有稅別扣成負數，請保留足夠的商品金額",
            )


def new_order(
    ctx: CommandContext,
    *,
    doc_date: Any,
    rows: list[SalesOrderLineRow],
    rules: bool,
    **fields: Any,
) -> SalesOrderRow:
    """建立訂單草稿與明細（單據日期已通過檢查）；`rules` 是否套用價格規則。"""
    doc = docs.new_doc(ctx, SalesOrderRow, doc_date=doc_date, **fields)
    ctx.db.add(doc)
    ctx.db.flush()
    _save_lines(ctx, doc, rows, rules=rules)
    return doc


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`sales_order.create`；`{source_kind: "sal_quote", source_id}` 時由已接受的報價轉出
    （帶入客戶、條件、明細與價格）。HTTP 與 `sales.api.create_order` 共用。"""
    dl.only_keys(body, BODY_KEYS)
    source = None
    if not sl.blank(body.get("source_kind")) or not sl.blank(body.get("source_id")):
        if body.get("source_kind") != quotes.KIND:
            raise dl.payload_invalid("訂單只能由報價單轉出")
        if "lines" in body or "customer_id" in body:
            raise dl.payload_invalid("由報價單轉出時，客戶與明細一律帶入報價單的內容")
        source = quotes.source_for_order(ctx, body.get("source_id"))
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND, only=DATE_CHECKS)
    if source is not None:
        customer_id: uuid.UUID | None = source.customer_id
        rows = sl.copy_lines(quotes.quote_lines(ctx, source), SalesOrderLineRow)  # type: ignore[arg-type]
    else:
        customer = sl.customer(ctx, body.get("customer_id"), required=False)
        customer_id = customer.id if customer is not None else None
        rows = sl.parse_lines(ctx, body, SalesOrderLineRow)
    profile = sl.profile_of(ctx, customer_id)
    house = (
        dl.warehouse(ctx, body.get("warehouse_id"))
        if not sl.blank(body.get("warehouse_id"))
        else default_warehouse(ctx, profile)
    )
    doc = new_order(
        ctx,
        doc_date=doc_date,
        rows=rows,
        rules=source is None,
        notes=dl.notes(body) if "notes" in body or source is None else source.notes,
        customer_id=customer_id,
        warehouse_id=house.id,
        price_includes_tax=(
            source.price_includes_tax if source else sl.price_includes_tax(body, profile)
        ),
        payment_terms=(
            source.payment_terms if source else sl.payment_terms(body.get("payment_terms"), profile)
        ),
        order_discount=(
            source.order_discount if source else sl.order_discount(body.get("order_discount"))
        ),
        source_kind=quotes.KIND if source else None,
        source_id=source.id if source else None,
        invoice_by="merchant",
    )
    apply_extra(ctx, doc, body)
    if source is not None:
        quotes.mark_ordered(ctx, source, doc.id)
    ctx.db.flush()
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS - {"source_kind", "source_id"})
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    # 業務、倉管看到的是遮罩值（子專案 6 Task 20）：原樣存回時不改
    body = mask.keep_unmasked(body, KIND, doc)
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND, only=DATE_CHECKS)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "customer_id" in body:
        customer = sl.customer(ctx, body.get("customer_id"), required=False)
        doc.customer_id = customer.id if customer is not None else None
    profile = sl.profile_of(ctx, doc.customer_id)
    if "warehouse_id" in body:
        doc.warehouse_id = (
            dl.warehouse(ctx, body.get("warehouse_id")).id
            if not sl.blank(body.get("warehouse_id"))
            else default_warehouse(ctx, profile).id
        )
    if "payment_terms" in body:
        doc.payment_terms = sl.payment_terms(body.get("payment_terms"), profile)
    if body.get("price_includes_tax") is not None:
        doc.price_includes_tax = sl.price_includes_tax(body, profile)
    if "order_discount" in body:
        doc.order_discount = sl.order_discount(body.get("order_discount"))
    apply_extra(ctx, doc, body)
    if "lines" in body:
        rows = sl.parse_lines(ctx, body, SalesOrderLineRow)
        sl.apply_rules(ctx, doc, rows, price_includes_tax=doc.price_includes_tax)  # type: ignore[arg-type]
        # 調整列（通路訂單的平台折扣）不由畫面編輯：取代商品明細時，平台折扣總額不變，依建立
        # 訂單時的同一條規則重新分攤到新的商品列（沒有商品的稅別分不到，改由其他稅別依比例負擔）
        kept = [r for r in order_lines(ctx, doc) if r.line_kind != "item"]
        if kept:
            cents = -sum(pricing.line_cents(a) for a in sl.amount_inputs(kept))  # type: ignore[arg-type]
            rows.extend(platform_lines(ctx, rows, cents, price_includes_tax=doc.price_includes_tax))
        _check_groups(doc, rows)
        _save_lines(ctx, doc, rows, rules=False)
    else:
        current = order_lines(ctx, doc)
        sl.totals(doc, current)  # type: ignore[arg-type]
        _check_groups(doc, current)
    docs.touch(ctx, doc)
    return str(doc.id)


# --- 確認、結案、作廢 -------------------------------------------------------------------


def order_lines(ctx: CommandContext, doc: SalesOrderRow) -> list[SalesOrderLineRow]:
    return dl.lines_of(ctx, SalesOrderLineRow, doc)


def _stock_ids(ctx: CommandContext, rows: list[SalesOrderLineRow]) -> set[uuid.UUID]:
    """明細影響可售量的商品：單品本身、組合商品與它的組成；勞務不算。"""
    ids = {r.item_id for r in rows if r.item_id is not None}
    if not ids:
        return set()
    company = ctx.require_workspace()
    types = dict(
        ctx.db.execute(
            select(ItemRow.id, ItemRow.item_type).where(
                ItemRow.workspace_id == company.id, ItemRow.id.in_(ids)
            )
        ).all()
    )
    out: set[uuid.UUID] = set()
    for r in rows:
        kind = types.get(r.item_id)
        if r.item_id is None or kind is None or kind == "service":
            continue
        out.add(r.item_id)
        if r.bundle_snapshot:
            out |= {item for item, _ in bundles.expand(r.bundle_snapshot, r.qty)}
    return out


def _availability_changed(ctx: CommandContext, doc: SalesOrderRow) -> None:
    availability.mark_changed(ctx, _stock_ids(ctx, order_lines(ctx, doc)))
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)


def shortages(
    ctx: CommandContext, doc: SalesOrderRow, rows: list[SalesOrderLineRow]
) -> list[dict[str, str]]:
    """確認後（已計入本訂單）可售量為負的 (商品, 出貨倉)：每個倉庫各自計算，差額取「負的可售量」
    與本訂單在該倉數量的較小者；同一商品在多個倉庫不足時列多筆。勞務與找不到的商品不在可售量
    結果中，不檢查。"""
    need: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    for r in rows:
        if r.line_kind != "item" or r.item_id is None:
            continue
        key = (r.item_id, r.warehouse_id or doc.warehouse_id)
        need[key] = need.get(key, Decimal(0)) + r.qty - r.shipped_qty
    company = ctx.require_workspace()
    out: list[dict[str, str]] = []
    for house in sorted({h for _, h in need}):
        items = [i for i, h in need if h == house]
        got = availability.available(ctx.db, company.id, items, [house])
        for item in items:
            if item not in got or got[item] >= 0:
                continue
            short = min(-got[item], need[(item, house)])
            out.append(
                {"item_id": str(item), "warehouse_id": str(house), "shortfall": format_qty(short)}
            )
    return out


def confirm_doc(ctx: CommandContext, doc: SalesOrderRow) -> list[dict[str, str]]:
    """草稿 → 已確認：計入已承諾量，存下缺貨清單並寫 `inventory.available_changed`。"""
    docs.require_status(doc, docs.DRAFT, verb="確認")
    date_guard.check(ctx, doc.doc_date, KIND, only=DATE_CHECKS)
    if doc.customer_id is None and doc.channel_account_id is None:
        raise Problem(422, "customer_required", "請先選擇客戶再確認訂單")
    rows = order_lines(ctx, doc)
    if not rows:
        raise dl.payload_invalid("訂單沒有明細")
    docs.mark_posted(ctx, doc, CONFIRMED)
    ctx.db.flush()
    doc.shortages = shortages(ctx, doc, rows)
    ctx.db.flush()
    _availability_changed(ctx, doc)
    return doc.shortages


def confirm(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    confirm_doc(ctx, doc)
    return str(doc.id)


def close(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """結案：把還沒出的數量關掉（不再計入已承諾量）。

    不執行 `date_guard.check`：結案不寫庫存異動、會計事件或發票請求，也不改單據日期，只改訂單
    狀態；已結算或已鎖定月份的訂單仍要能把剩下的數量關掉（這正是「不能作廢時改用結案」的做法），
    擋下反而讓舊訂單永遠占著可售量。"""
    dl.only_keys(body, set())
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    docs.require_status(doc, *CLOSABLE, verb="結案")
    was_open = doc.status in OPEN
    doc.status = CLOSED
    docs.touch(ctx, doc)
    ctx.db.flush()
    if was_open:
        _availability_changed(ctx, doc)
    return str(doc.id)


def has_shipped(ctx: CommandContext, doc: SalesOrderRow) -> bool:
    if doc.status in (PARTIAL, SHIPPED):
        return True
    return any(r.shipped_qty > 0 for r in order_lines(ctx, doc))


def _blockers(ctx: CommandContext, doc: SalesOrderRow) -> list[docs.VoidBlocker]:
    out: list[docs.VoidBlocker] = []
    if has_shipped(ctx, doc):
        out.append(
            docs.VoidBlocker(
                "這張訂單已經出貨，不能作廢。剩下還沒出的數量可以「結案」",
                alternative_kind=None,
                alternative_label="結案",
                alternative_verb="close",
            )
        )
    if deposits.has_issued(ctx, doc):
        out.append(docs.VoidBlocker("訂金發票已開立，請先作廢訂金發票"))
    return out


def void_doc(ctx: CommandContext, doc: SalesOrderRow, reason: str, *, channel: bool) -> None:
    """作廢訂單；`channel`（通路取消）時已出貨回 409 `already_shipped`。"""
    reason = docs.void_reason(reason)
    docs.require_status(doc, *VOIDABLE, verb="作廢")
    if channel and has_shipped(ctx, doc):
        raise Problem(409, "already_shipped", "這張訂單已經出貨，不能取消。請改開銷貨退回單")
    docs.ensure_voidable(_blockers(ctx, doc))
    was_draft = doc.status == docs.DRAFT
    was_open = doc.status in OPEN
    if not was_draft:
        date_guard.check(ctx, doc.doc_date, KIND, only=DATE_CHECKS)
        deposits.withdraw_all(ctx, doc)
    docs.mark_voided(ctx, doc, reason)
    ctx.db.flush()
    if not was_draft:
        events.emit(
            ctx,
            VOIDED_EVENT,
            dl.doc_ref(doc),
            {
                "schema": 1,
                "order_id": str(doc.id),
                "channel_account_id": (
                    str(doc.channel_account_id) if doc.channel_account_id else None
                ),
                "channel_order_no": doc.channel_order_no,
                "reason": reason,
            },
            occurred_on=doc.doc_date,
        )
    if was_open:
        _availability_changed(ctx, doc)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    void_doc(ctx, doc, reason, channel=False)
    return str(doc.id)


def set_deposit(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, {"total"})
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    if doc.status not in OPEN:
        raise Problem(
            422,
            "deposit_invalid",
            "訂單確認後、出貨完成前才能登記訂金",
            detail={"status": doc.status},
        )
    rows = order_lines(ctx, doc)
    deposits.register(ctx, doc, body.get("total"), rows, sl.totals(doc, rows).total)  # type: ignore[arg-type]
    docs.touch(ctx, doc)
    return str(doc.id)


def create_customer(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """訂單買方建立為 crm 客戶（買方有統一編號、要建成公司客戶時），並帶入交易資料。"""
    dl.only_keys(body, {"name"})
    doc = docs.load(ctx, SalesOrderRow, doc_id, expect_version=version)
    docs.require_status(doc, *VOIDABLE, CLOSED, verb="建立客戶")
    if doc.customer_id is not None:
        raise Problem(409, "doc_status", "這張訂單已經有客戶", detail={"status": doc.status})
    buyer = doc.buyer or {}
    name = master.text_value(body.get("name"), field="name", max_len=TEXT_MAX) or (
        doc.invoice_title or buyer.get("name")
    )
    if not name:
        raise Problem(422, "customer_name_required", "請填寫客戶名稱")
    record = {"name": name, **{k: buyer[k] for k in ("phone", "email") if buyer.get(k)}}
    customer_id = uuid.UUID(crm_records.generic_create(ctx, "customers", record))
    profile = sl.profile_of(ctx, customer_id)
    if profile is not None:
        fields = parties.parse_profile(
            ctx,
            "customers",
            {
                "tax_id": doc.buyer_tax_id,
                "invoice_title": doc.invoice_title,
                "billing_address": buyer.get("address"),
                "shipping_address": buyer.get("address"),
            },
            customer_id,
        )
        for key, value in fields.items():
            setattr(profile, key, value)
        ctx.db.add(profile)
    doc.customer_id = customer_id
    docs.touch(ctx, doc)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def _flow(ctx: CommandContext, doc: SalesOrderRow, rows: list[SalesOrderLineRow]) -> list[dict]:
    out: list[dict[str, Any]] = []
    if doc.source_kind == quotes.KIND and doc.source_id is not None:
        quote = ctx.db.get(quotes.QuoteRow, {"workspace_id": doc.workspace_id, "id": doc.source_id})
        out.append(
            {
                "kind": quotes.KIND,
                "id": str(doc.source_id),
                "doc_no": quote.doc_no if quote else None,
                "label": "報價",
                "state": "done",
                "progress": None,
            }
        )
    out.append(
        {
            "kind": KIND,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": "訂單",
            "state": "pending" if doc.status == docs.DRAFT else "done",
            "progress": None,
        }
    )
    items = [r for r in rows if r.line_kind == "item"]
    ordered = sum((r.qty for r in items), Decimal(0))
    shipped = sum((r.shipped_qty for r in items), Decimal(0))
    state = "done" if doc.status == SHIPPED else "partial" if shipped > 0 else "pending"
    out.append(
        {
            "kind": "sal_shipment",
            "id": None,
            "doc_no": None,
            "label": "出貨",
            "state": state,
            "progress": f"{format_qty(shipped)}/{format_qty(ordered)}" if shipped else None,
        }
    )
    return out


def _shortages_out(ctx: CommandContext, doc: SalesOrderRow) -> list[dict[str, Any]]:
    if not doc.shortages:
        return []
    names = dl.Names(ctx).load(
        {uuid.UUID(s["item_id"]) for s in doc.shortages},
        {uuid.UUID(s["warehouse_id"]) for s in doc.shortages if s.get("warehouse_id")},
    )
    out: list[dict[str, Any]] = []
    for s in doc.shortages:
        house = s.get("warehouse_id")
        out.append(
            {
                "item_id": s["item_id"],
                "item_name": names.item(uuid.UUID(s["item_id"]))["item_name"],
                "warehouse_id": house,
                "warehouse_name": names.warehouse_name(uuid.UUID(house)) if house else None,
                "shortfall": s["shortfall"],
            }
        )
    return out


def party_name(ctx: CommandContext, doc: SalesOrderRow) -> str | None:
    if doc.customer_id is not None:
        return sl.customer_names(ctx, {doc.customer_id}).get(doc.customer_id)
    return (doc.buyer or {}).get("name")


def out(ctx: CommandContext, doc: SalesOrderRow) -> dict[str, Any]:
    rows = order_lines(ctx, doc)
    t = sl.totals(doc, rows)  # type: ignore[arg-type]
    data = docs.header_out(
        doc,
        lines=sl.lines_out(ctx, rows, t),  # type: ignore[arg-type]
        flow=_flow(ctx, doc, rows),
        void=docs.void_out(_blockers(ctx, doc), allowed_status=doc.status in VOIDABLE),
        next_action={"verb": "confirm", "label": "確認訂單"} if doc.status == docs.DRAFT else None,
    )
    if doc.status not in (docs.DRAFT, docs.POSTED, docs.VOIDED):
        data["status_label"] = docs.status_label(doc)
    names = dl.Names(ctx).load(set(), {doc.warehouse_id})
    data |= {
        "customer_id": str(doc.customer_id) if doc.customer_id else None,
        "customer_name": party_name(ctx, doc) if doc.customer_id else None,
        "warehouse_id": str(doc.warehouse_id),
        "warehouse_name": names.warehouse_name(doc.warehouse_id),
        "delivery_date": doc.delivery_date.isoformat() if doc.delivery_date else None,
        "price_includes_tax": doc.price_includes_tax,
        "payment_terms": doc.payment_terms,
        "order_discount": doc.order_discount,
        "channel_account_id": str(doc.channel_account_id) if doc.channel_account_id else None,
        "channel_order_no": doc.channel_order_no,
        "buyer": doc.buyer,
        "invoice_by": doc.invoice_by,
        "buyer_tax_id": doc.buyer_tax_id,
        "invoice_title": doc.invoice_title,
        "carrier_type": doc.carrier_type,
        "carrier_id_masked": mask_carrier(ctx, doc.carrier_id_enc),
        "npoban": doc.npoban,
        "want_paper": doc.want_paper,
        "payment_status": doc.payment_status,
        "paid_at": docs._iso(doc.paid_at),
        "payment_note": doc.payment_note,
        "shortages": _shortages_out(ctx, doc),
        "deposits": deposits.deposits_out(ctx, doc),
        "secondary_actions": (
            [{"verb": "close", "label": "結案"}] if doc.status in CLOSABLE else []
        ),
        **sl.money_out(t),
    }
    return personal_view(ctx, doc, data)


def personal_view(ctx: CommandContext, doc: SalesOrderRow, data: dict[str, Any]) -> dict[str, Any]:
    """個資的顯示（子專案 6 Task 20）：停止利用而依法保留的訂單，沒有老闆、會計、記帳士角色時
    買方個資與載具為 null 並帶 `pii_restricted`；業務、倉管看到遮罩的電話與地址。"""
    if mask.is_restricted(ctx, KIND, doc.id):
        if "buyer" in data:
            data["buyer"] = mask.blank_personal(data["buyer"])
        if "carrier_id_masked" in data:
            data["carrier_id_masked"] = None
        if doc.customer_id is None:
            for key in ("customer_name", "party_name"):
                if key in data:
                    data[key] = None
        data[mask.RESTRICTED_KEY] = True
        return data
    return mask.mask_personal(ctx, KIND, data)


EXPORT_HEADER = ["單號", "日期", "狀態", "客戶或買方", "買方電話", "買方 Email", "買方地址", "總額"]


def export_rows(ctx: CommandContext, limit: int) -> tuple[list[str], list[list[Any]]]:
    """訂單清單匯出的列（新的在前），與畫面相同的遮罩與限制顯示。"""
    stmt = (
        select(SalesOrderRow)
        .where(SalesOrderRow.workspace_id == ctx.require_workspace().id)
        .order_by(SalesOrderRow.doc_date.desc(), SalesOrderRow.doc_no.desc())  # type: ignore[attr-defined]
        .limit(limit)
    )
    rows = []
    docs = list(ctx.db.execute(stmt).scalars())
    prefetch(ctx, docs)
    for doc in docs:
        head = summary(ctx, doc)
        buyer = personal_view(ctx, doc, {"buyer": dict(doc.buyer or {})})["buyer"] or {}
        rows.append(
            [
                head.get("doc_no"),
                head.get("doc_date"),
                head.get("status_label") or head.get("status"),
                head.get("party_name"),
                buyer.get("phone"),
                buyer.get("email"),
                buyer.get("address"),
                head.get("total"),
            ]
        )
    return EXPORT_HEADER, rows


def prefetch(ctx: CommandContext, docs: list[SalesOrderRow]) -> None:
    """清單與匯出的一頁：一次查好限制顯示（`mask.prefetch_restricted`）。"""
    mask.prefetch_restricted(ctx, KIND, [d.id for d in docs])


def summary(ctx: CommandContext, doc: SalesOrderRow) -> dict[str, Any]:
    t = sl.totals(doc, order_lines(ctx, doc))  # type: ignore[arg-type]
    return personal_view(ctx, doc, sl.summary(doc, party_name(ctx, doc), t, doc.status))
