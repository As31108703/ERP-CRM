"""蝦皮轉接器（細部設計 §5.2、§5.4；使用者決定 2026-11-03：第一版只做檔案匯入）。

能力只有 `file_orders`、`file_settlement`（撥款報表「我的進帳」是 `INCOME`，Task 14）；
蝦皮 API 延後，
`credential_kind=None`、`rate_per_second=0`。平台名稱不在轉接器上（裁定 R-9），句子裡的「蝦皮」
取自 `einvoice.platforms.platform_name`；只有報表名稱「蝦皮訂單報表」是轉接器自己的。

**開工查證（2026-11-19）**：
- 查詢來源：蝦皮賣家學習中心與賣家中心說明（https://help.shopee.tw/、
  https://seller.shopee.tw/edu/）、蝦皮官方「大量更新」手冊
  （https://cdngarenanow-a.akamaihd.net/shopee/seller/help/tw/38c621b977a4867656ad359d827870f2/Mass%20edit.pdf，
  只有商品檔欄位）、第三方 ERP 的蝦皮訂單說明
  （https://docs.a1erp.digiwin.com/a1ordermanual/01-xia-pi-pai-mai/04-yi-chu-huo-ding-dan）。
- 結果：公開資料**沒有**列出賣家中心「我的銷售 → 匯出」訂單報表的完整欄名；可以確認的只有報表有
  「訂單編號」欄（與「我的進帳」報表以它對帳），以及「待出貨」「運送中」是賣家中心上的訂單狀態。
- repo 內沒有去識別化的樣本檔。因此 `ORDER_COLUMNS` 與 `STATUS_MAP` 全部以計畫列的暫定值實作，
  每一項都標「待樣本校正」，取得樣本檔後只改這兩個常數與 `REQUIRED_KEYS`（測試的 fixture 由
  `tests/erp/channels/fixture_builder.py` 依 `ORDER_COLUMNS` 產生，會跟著變）。

**報表規格**（外部格式的翻譯，不是別名表）：
- 一列是一張訂單的一個商品；同一個訂單編號的多列合成一張訂單。訂單層級的欄位（`ORDER_LEVEL_KEYS`）
  以第一列為準，後面的列有不同的值時這張訂單 `RowError(order_rows_inconsistent)`（列號是不同的
  那一列）。
- 貨號：「商品選項貨號」有值用它，否則用「主商品貨號」；都空白時 `seller_sku=None`（進件時
  待處理 `sku_missing`）。
- 金額：「商品活動價格」是含稅單價（元，可以有到分的小數），「賣家折扣」「蝦皮折扣」
  「買家支付運費」「訂單總金額」是訂單層級的整數元（`unified.parse_amount`，不是整數元時
  `amount_not_integer`）。商品小計是各行「單價 × 數量」的合計，不是整數元時同樣
  `amount_not_integer`。
- 狀態：`STATUS_MAP`（比對前做 NFKC 與去頭尾空白，所以「退貨／退款」與「退貨/退款」相同）；
  轉不出來的是 `unknown`，原值存在 `status_raw`。
- 寄送方式：含超商品牌（共用的 `cvs.CVS_BRANDS`，NFKC＋casefold 後的子字串）時 `fulfillment.kind =
  "platform_logistics"`、`carrier` 是對應的 `cvs_*`；其他寄送方式也是蝦皮物流，`carrier =
  "platform"`。包裹查詢號碼放在 `tracking_number`。
- 超商門市：報表只有「門市名稱」，沒有門市代號（待樣本校正），`recipient.cvs.store_id` 為空字串。
- 時間：「訂單成立日期」「付款時間」沒有時區，視為 Asia/Taipei（`parse_platform_time`）。
- `observed_at` 是上傳時間（由呼叫端傳入），`origin = "file"`。
- 賣場編號：報表沒有賣場編號欄（待樣本校正），`external_shop_id` 取通路帳號登記的值。
"""

import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from src.modules.channels.adapters.base import BaseAdapter, FileKind, Row, register_adapter
from src.modules.channels.adapters.cvs import cvs_carrier
from src.modules.channels.adapters.settlement_report import SettlementReport
from src.modules.channels.unified import (
    ParsedOrder,
    RowError,
    parse_amount,
    parse_order,
    parse_platform_time,
)
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.fileimport.header import normalize_header
from src.platform.fileimport.kinds import FieldDef
from src.platform.fileimport.values import parse_number

KIND = "shopee"
ORDERS_IMPORT_KIND = "channel_orders_shopee"
ORDERS_LABEL = "蝦皮訂單報表"

# 欄位鍵 → 蝦皮訂單報表的欄名（= FieldDef.label）。全部待樣本校正（見模組說明）。
ORDER_COLUMNS: dict[str, str] = {
    "order_id": "訂單編號",  # 已確認（與我的進帳報表對帳的欄位）
    "status": "訂單狀態",  # 待樣本校正
    "variant_sku": "商品選項貨號",  # 待樣本校正
    "parent_sku": "主商品貨號",  # 待樣本校正
    "product_name": "商品名稱",  # 待樣本校正
    "variant_name": "商品選項名稱",  # 待樣本校正
    "quantity": "數量",  # 待樣本校正
    "unit_price": "商品活動價格",  # 待樣本校正
    "seller_discount": "賣家折扣",  # 待樣本校正
    "platform_discount": "蝦皮折扣",  # 待樣本校正
    "shipping_fee": "買家支付運費",  # 待樣本校正
    "order_total": "訂單總金額",  # 待樣本校正
    "shipping_method": "寄送方式",  # 待樣本校正
    "tracking_number": "包裹查詢號碼",  # 待樣本校正
    "placed_at": "訂單成立日期",  # 待樣本校正
    "paid_at": "付款時間",  # 待樣本校正
    "buyer_account": "買家帳號",  # 待樣本校正（計畫未列，報表常見欄位）
    "recipient_name": "收件者姓名",  # 待樣本校正
    "phone": "電話",  # 待樣本校正
    "address": "地址",  # 待樣本校正
    "store_name": "門市名稱",  # 待樣本校正
    "note": "買家備註",  # 待樣本校正（計畫未列，報表常見欄位）
}
# 辨識報表時必須全部出現的欄（表頭正規化後完全相等），待樣本校正
REQUIRED_KEYS: tuple[str, ...] = (
    "order_id",
    "status",
    "variant_sku",
    "parent_sku",
    "product_name",
    "quantity",
    "unit_price",
    "order_total",
    "placed_at",
)
# 訂單層級的欄位：同一張訂單的每一列應該相同
ORDER_LEVEL_KEYS: tuple[str, ...] = (
    "status",
    "seller_discount",
    "platform_discount",
    "shipping_fee",
    "order_total",
    "shipping_method",
    "tracking_number",
    "placed_at",
    "paid_at",
    "buyer_account",
    "recipient_name",
    "phone",
    "address",
    "store_name",
    "note",
)

# 蝦皮訂單狀態 → 統一狀態（外部格式的翻譯，NFKC 後比對）。待樣本校正。
STATUS_MAP: dict[str, str] = {
    "待付款": "pending_payment",
    "待出貨": "awaiting_shipment",
    "運送中": "shipped",
    "已完成": "completed",
    "不成立": "cancelled",
    "已取消": "cancelled",
    "退貨/退款": "return_requested",
}
# --- 我的進帳（撥款）報表（Task 14）-----------------------------------------------------------
# 賣家中心「財務管理 → 我的進帳」匯出檔。開工查證（2026-11-19）：公開資料只確認報表位置、以「訂單
# 編號」與訂單報表對帳、費用有「成交手續費」與「金流與系統處理費」兩類（第三方說明，費率另計）；
# 欄名全部以計畫的暫定值實作，標「待樣本校正」。
INCOME_IMPORT_KIND = "payout_shopee_income"
INCOME_LABEL = "蝦皮我的進帳報表"
# 欄位鍵 → 欄名（非費用欄）
INCOME_COLUMNS: dict[str, str] = {
    "payout_id": "撥款編號",  # 待樣本校正（報表若沒有這欄，以檔案內容與撥款日辨認）
    "payout_date": "撥款日",  # 待樣本校正
    "order_id": "訂單編號",  # 已確認（與訂單報表對帳的欄位）
    "gross": "商品金額",  # 待樣本校正
    "net": "淨額",  # 待樣本校正
}
# 費用欄名 → fee_kind（外部格式的翻譯）。全部待樣本校正；公開說明寫的是「金流與系統處理費」，
# 計畫暫定為「金流服務費」。「賣家優惠券」「蝦幣回饋」是賣家負擔的折抵，歸到 voucher_subsidy。
INCOME_FEE_COLUMNS: dict[str, str] = {
    "成交手續費": "commission",
    "金流服務費": "payment_fee",
    "活動服務費": "service_fee",
    "運費": "shipping_fee",
    "運費補助": "shipping_subsidy",
    "賣家優惠券": "voucher_subsidy",
    "蝦幣回饋": "voucher_subsidy",
}
INCOME = SettlementReport(
    file_kind=FileKind("settlement", KIND, INCOME_IMPORT_KIND, INCOME_LABEL),
    columns=INCOME_COLUMNS,
    required=("payout_date", "order_id", "gross", "net"),
    fee_columns=INCOME_FEE_COLUMNS,
    dates=("payout_date",),
    mandatory=("payout_date", "net"),
    # 報表上的運費補助是正數，代表蝦皮補給商家（待樣本校正）
    credit_columns=frozenset({"運費補助"}),
)

SKU_FIX_HINT = (
    "請到蝦皮賣家中心 → 我的商品 → 編輯商品 → 規格，"
    "把「商品選項貨號」（沒有規格時是「主商品貨號」）填成本系統的商品編號"
)


def _key(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def map_status(raw: str) -> str:
    """蝦皮的訂單狀態 → 統一狀態；轉不出來的是 `unknown`。"""
    return STATUS_MAP.get(_key(raw), "unknown")


def carrier_of(shipping_method: str) -> str:
    """寄送方式 → 物流業者：含超商品牌時是 `cvs_*`，其他是 `platform`（蝦皮物流）。"""
    return cvs_carrier(shipping_method) or "platform"


def _text(values: dict[str, str], key: str) -> str:
    value = values.get(key)
    return value.strip() if isinstance(value, str) else ""


def _optional(values: dict[str, str], key: str) -> str | None:
    return _text(values, key) or None


def _amount(values: dict[str, str], key: str, row_no: int) -> int:
    """訂單層級的金額（整數元）；空白是 0。"""
    text = _text(values, key)
    if not text:
        return 0
    try:
        return parse_amount(text, row_no=row_no, field=key)
    except RowError as exc:
        exc.params = {**exc.params, "row_no": row_no, "field_label": ORDER_COLUMNS[key]}
        raise


def _unit_price_cents(values: dict[str, str], row_no: int) -> tuple[int, Decimal]:
    text = _text(values, "unit_price")
    price = parse_number(text) if text else None
    if price is None or price < 0:
        raise RowError(
            row_no,
            "unit_price",
            "amount_invalid",
            {"value": text, "row_no": row_no, "field_label": ORDER_COLUMNS["unit_price"]},
        )
    cents = price * 100
    if cents != cents.to_integral_value():
        raise RowError(
            row_no,
            "unit_price",
            "amount_invalid",
            {"value": text, "row_no": row_no, "field_label": ORDER_COLUMNS["unit_price"]},
        )
    return int(cents), price


def _quantity(values: dict[str, str], row_no: int) -> Decimal:
    text = _text(values, "quantity")
    qty = parse_number(text) if text else None
    if qty is None or qty <= 0:
        raise RowError(row_no, "quantity", "quantity_invalid", {"value": text, "row_no": row_no})
    return qty


def _time(values: dict[str, str], key: str, row_no: int) -> datetime | None:
    text = _text(values, key)
    if not text:
        return None
    try:
        return parse_platform_time(text)
    except ValueError:
        raise RowError(
            row_no, key, "time_invalid", {"row_no": row_no, "field_label": ORDER_COLUMNS[key]}
        ) from None


def _order(group: list[Row], account: ChannelAccountRow, observed_at: datetime) -> ParsedOrder:
    first_no, head = group[0]
    for row_no, values in group[1:]:
        for key in ORDER_LEVEL_KEYS:
            if _text(values, key) != _text(head, key):
                return RowError(
                    row_no,
                    key,
                    "order_rows_inconsistent",
                    {"row_no": row_no, "first_row": first_no, "field_label": ORDER_COLUMNS[key]},
                )
    try:
        order_id = _text(head, "order_id")
        lines: list[dict[str, Any]] = []
        items_total = Decimal(0)
        for n, (row_no, values) in enumerate(group, start=1):
            cents, price = _unit_price_cents(values, row_no)
            qty = _quantity(values, row_no)
            items_total += price * qty
            sku = _optional(values, "variant_sku") or _optional(values, "parent_sku")
            name = " ".join(
                p for p in (_text(values, "product_name"), _text(values, "variant_name")) if p
            )
            lines.append(
                {
                    "external_line_id": f"{order_id}-{n}",
                    "seller_sku": sku,
                    "name": name,
                    "quantity": qty,
                    "unit_price_cents": cents,
                }
            )
        if items_total != items_total.to_integral_value():
            raise RowError(
                first_no,
                "unit_price",
                "amount_not_integer",
                {
                    "value": format(items_total, "f"),
                    "row_no": first_no,
                    "field_label": ORDER_COLUMNS["unit_price"],
                },
            )
        order_total = _amount(head, "order_total", first_no)
        placed_at = _time(head, "placed_at", first_no)
        if placed_at is None:
            raise RowError(
                first_no,
                "placed_at",
                "time_invalid",
                {"row_no": first_no, "field_label": ORDER_COLUMNS["placed_at"]},
            )
        status_raw = _text(head, "status")
        carrier = carrier_of(_text(head, "shipping_method"))
        store_name = _optional(head, "store_name")
        cvs = (
            {"brand": carrier, "store_id": "", "store_name": store_name}
            if carrier.startswith("cvs_") and store_name is not None
            else None
        )
        data = {
            "source": {
                "channel_account_id": str(account.id),
                "external_order_id": order_id,
                "external_shop_id": account.external_shop_id,
                "origin": "file",
                "observed_at": observed_at,
            },
            "status": map_status(status_raw),
            "status_raw": status_raw or None,
            "placed_at": placed_at,
            "paid_at": _time(head, "paid_at", first_no),
            "buyer": {"account_name": _optional(head, "buyer_account")},
            "recipient": {
                "name": _optional(head, "recipient_name"),
                "phone": _optional(head, "phone"),
                "address": _optional(head, "address"),
                "cvs": cvs,
            },
            "fulfillment": {
                "kind": "platform_logistics",
                "carrier": carrier,
                "tracking_number": _optional(head, "tracking_number"),
            },
            "amounts": {
                "items_total": int(items_total),
                "seller_discount": _amount(head, "seller_discount", first_no),
                "platform_discount": _amount(head, "platform_discount", first_no),
                "shipping_fee_buyer": _amount(head, "shipping_fee", first_no),
                "order_total": order_total,
            },
            "lines": lines,
            "note": _optional(head, "note"),
        }
        return parse_order(data, row_no=first_no)
    except RowError as exc:
        return exc


class ShopeeAdapter(BaseAdapter):
    kind: ClassVar[str] = KIND
    capabilities: ClassVar[frozenset[str]] = frozenset({"file_orders", "file_settlement"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = SKU_FIX_HINT
    rate_per_second: ClassVar[float] = 0.0

    ORDERS: ClassVar[FileKind] = FileKind("orders", KIND, ORDERS_IMPORT_KIND, ORDERS_LABEL)
    SETTLEMENTS: ClassVar[tuple[SettlementReport, ...]] = (INCOME,)

    def file_kinds(self) -> list[FileKind]:
        return [self.ORDERS, *(s.file_kind for s in self.SETTLEMENTS)]

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None:
        present = {normalize_header(h) for h in header}
        needed = {normalize_header(ORDER_COLUMNS[k]) for k in REQUIRED_KEYS}
        if needed <= present:
            return self.ORDERS
        return next((s.file_kind for s in self.SETTLEMENTS if s.detect(header)), None)

    def fields(self, file_kind: FileKind) -> tuple[FieldDef, ...]:
        if file_kind != self.ORDERS:
            found = next((s for s in self.SETTLEMENTS if s.file_kind == file_kind), None)
            return found.fields() if found is not None else ()
        # 只有訂單編號由框架檢查必填；其他欄位的檢查在 parse_orders（錯誤一律是該訂單的
        # RowError，同一張訂單的列不會被框架拆開）
        return tuple(
            FieldDef(key, label, key == "order_id", "text") for key, label in ORDER_COLUMNS.items()
        )

    def parse_orders(
        self, rows: Iterable[Row], account: ChannelAccountRow, *, observed_at: datetime
    ) -> Iterator[ParsedOrder]:
        """依訂單編號分組（保留第一次出現的順序），每張訂單產生一個 `UnifiedOrder` 或
        `RowError`。訂單編號空白的列自成一個 `RowError(order_id_missing)`。"""
        groups: dict[str, list[Row]] = {}
        for row_no, values in rows:
            order_id = _text(values, "order_id")
            if not order_id:
                yield RowError(row_no, "order_id", "order_id_missing", {"row_no": row_no})
                continue
            groups.setdefault(order_id, []).append((row_no, values))
        for group in groups.values():
            yield _order(group, account, observed_at)


register_adapter(ShopeeAdapter())
