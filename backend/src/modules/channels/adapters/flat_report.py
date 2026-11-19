"""「一列是一張訂單的一個商品」的平台訂單報表的共用解析（Task 9：momo 商店、momo 購物網供應商、
PChome 24h）。

這裡只有解析的機制，沒有任何平台的欄名或狀態值：欄名（`columns`）、辨識必要欄、訂單層級欄位、
狀態對照與配送方式的判斷都由各平台的轉接器以 `FlatReport` 傳入（外部格式的翻譯放在各自的轉接器，
與蝦皮相同）。

規則（與蝦皮轉接器一致）：
- 同一個訂單編號的多列合成一張訂單；訂單層級的欄位以第一列為準，後面的列有不同的值時這張訂單
  `RowError(order_rows_inconsistent)`（列號是不同的那一列）。訂單編號空白的列自成一個
  `RowError(order_id_missing)`。
- 單價是含稅單價（元，可到分）→ 整數「分」；數量大於 0；商品小計（各行單價 × 數量）不是整數元
  時 `amount_not_integer`。訂單層級的金額以 `unified.parse_amount` 解析（整數元，空白是 0）。
- 時間沒有時區時視為臺灣時間；訂購日期必填。
- 狀態比對前做 NFKC 與去頭尾空白；轉不出來的是 `unknown`，原值存在 `status_raw`。
- 錯誤一律是該訂單的 `RowError`，參數不帶個資（只有列號、欄名與金額／數量原值）。
"""

import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from src.modules.channels.adapters.base import BaseAdapter, FileKind, Row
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

# 配送方式原值 → (fulfillment.kind, carrier)
FulfillmentOf = Callable[[str], tuple[str, str | None]]


@dataclass(frozen=True)
class FlatReport:
    """一份平台訂單報表的格式。欄位鍵固定（`order_id`、`status`、`sku`、`product_name`、
    `quantity`、`unit_price`、`order_total`、`placed_at` 必須有欄名；`item_ref`、`spec`、
    `shipping_fee`、`seller_discount`、`shipping_method`、`tracking_number`、`paid_at`、
    `recipient_name`、`phone`、`address`、`store_name`、`note` 可以沒有），欄名由轉接器決定。"""

    # 欄位鍵 → 報表欄名（= FieldDef.label）
    columns: Mapping[str, str]
    # 辨識報表時必須全部出現的欄
    required: tuple[str, ...]
    # 同一張訂單的每一列應該相同的欄位
    order_level: tuple[str, ...]
    # 平台狀態（NFKC、去頭尾空白後）→ 統一狀態
    status_map: Mapping[str, str]
    # 配送方式 → (fulfillment.kind, carrier)
    fulfillment_of: FulfillmentOf


def key_of(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def map_status(report: FlatReport, raw: str) -> str:
    return report.status_map.get(key_of(raw), "unknown")


def detect(report: FlatReport, header: Sequence[str]) -> bool:
    present = {normalize_header(h) for h in header}
    return {normalize_header(report.columns[k]) for k in report.required} <= present


def fields(report: FlatReport) -> tuple[FieldDef, ...]:
    # 只有訂單編號由框架檢查必填；其他欄位的檢查在 parse_orders（同一張訂單的列不會被框架拆開）
    return tuple(
        FieldDef(key, label, key == "order_id", "text") for key, label in report.columns.items()
    )


def _text(values: dict[str, str], key: str) -> str:
    value = values.get(key)
    return value.strip() if isinstance(value, str) else ""


def _optional(values: dict[str, str], key: str) -> str | None:
    return _text(values, key) or None


def _label(report: FlatReport, key: str) -> str:
    return report.columns.get(key, key)


def _amount(report: FlatReport, values: dict[str, str], key: str, row_no: int) -> int:
    text = _text(values, key)
    if not text:
        return 0
    try:
        return parse_amount(text, row_no=row_no, field=key)
    except RowError as exc:
        exc.params = {**exc.params, "row_no": row_no, "field_label": _label(report, key)}
        raise


def _price_error(report: FlatReport, text: str, row_no: int) -> RowError:
    params = {"value": text, "row_no": row_no, "field_label": _label(report, "unit_price")}
    return RowError(row_no, "unit_price", "amount_invalid", params)


def _unit_price(report: FlatReport, values: dict[str, str], row_no: int) -> tuple[int, Decimal]:
    text = _text(values, "unit_price")
    price = parse_number(text) if text else None
    if price is None or price < 0:
        raise _price_error(report, text, row_no)
    cents = price * 100
    if cents != cents.to_integral_value():
        raise _price_error(report, text, row_no)
    return int(cents), price


def _quantity(values: dict[str, str], row_no: int) -> Decimal:
    text = _text(values, "quantity")
    qty = parse_number(text) if text else None
    if qty is None or qty <= 0:
        raise RowError(row_no, "quantity", "quantity_invalid", {"value": text, "row_no": row_no})
    return qty


def _time(report: FlatReport, values: dict[str, str], key: str, row_no: int) -> datetime | None:
    text = _text(values, key)
    if not text:
        return None
    try:
        return parse_platform_time(text)
    except ValueError:
        params = {"row_no": row_no, "field_label": _label(report, key)}
        raise RowError(row_no, key, "time_invalid", params) from None


def _order(
    report: FlatReport, group: list[Row], account: ChannelAccountRow, observed_at: datetime
) -> ParsedOrder:
    first_no, head = group[0]
    for row_no, values in group[1:]:
        for key in report.order_level:
            if _text(values, key) != _text(head, key):
                params = {
                    "row_no": row_no,
                    "first_row": first_no,
                    "field_label": _label(report, key),
                }
                return RowError(row_no, key, "order_rows_inconsistent", params)
    try:
        order_id = _text(head, "order_id")
        lines: list[dict[str, Any]] = []
        items_total = Decimal(0)
        for n, (row_no, values) in enumerate(group, start=1):
            cents, price = _unit_price(report, values, row_no)
            qty = _quantity(values, row_no)
            items_total += price * qty
            name = " ".join(p for p in (_text(values, "product_name"), _text(values, "spec")) if p)
            lines.append(
                {
                    "external_line_id": f"{order_id}-{n}",
                    "seller_sku": _optional(values, "sku"),
                    "external_item_ref": _optional(values, "item_ref"),
                    "name": name,
                    "quantity": qty,
                    "unit_price_cents": cents,
                }
            )
        if items_total != items_total.to_integral_value():
            params = {
                "value": format(items_total, "f"),
                "row_no": first_no,
                "field_label": _label(report, "unit_price"),
            }
            raise RowError(first_no, "unit_price", "amount_not_integer", params)
        placed_at = _time(report, head, "placed_at", first_no)
        if placed_at is None:
            params = {"row_no": first_no, "field_label": _label(report, "placed_at")}
            raise RowError(first_no, "placed_at", "time_invalid", params)
        status_raw = _text(head, "status")
        kind, carrier = report.fulfillment_of(_text(head, "shipping_method"))
        store_name = _optional(head, "store_name")
        cvs = (
            {"brand": carrier, "store_id": "", "store_name": store_name}
            if carrier is not None and carrier.startswith("cvs_") and store_name is not None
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
            "status": map_status(report, status_raw),
            "status_raw": status_raw or None,
            "placed_at": placed_at,
            "paid_at": _time(report, head, "paid_at", first_no),
            "recipient": {
                "name": _optional(head, "recipient_name"),
                "phone": _optional(head, "phone"),
                "address": _optional(head, "address"),
                "cvs": cvs,
            },
            "fulfillment": {
                "kind": kind,
                "carrier": carrier,
                "tracking_number": _optional(head, "tracking_number"),
            },
            "amounts": {
                "items_total": int(items_total),
                "seller_discount": _amount(report, head, "seller_discount", first_no),
                "platform_discount": 0,
                "shipping_fee_buyer": _amount(report, head, "shipping_fee", first_no),
                "order_total": _amount(report, head, "order_total", first_no),
            },
            "lines": lines,
            "note": _optional(head, "note"),
        }
        return parse_order(data, row_no=first_no)
    except RowError as exc:
        return exc


def parse_orders(
    report: FlatReport, rows: Iterable[Row], account: ChannelAccountRow, observed_at: datetime
) -> Iterator[ParsedOrder]:
    """依訂單編號分組（保留第一次出現的順序），每張訂單產生一個 `UnifiedOrder` 或 `RowError`。"""
    groups: dict[str, list[Row]] = {}
    for row_no, values in rows:
        order_id = _text(values, "order_id")
        if not order_id:
            yield RowError(row_no, "order_id", "order_id_missing", {"row_no": row_no})
            continue
        groups.setdefault(order_id, []).append((row_no, values))
    for group in groups.values():
        yield _order(report, group, account, observed_at)


class FlatReportAdapter(BaseAdapter):
    """只有一份訂單報表（`ORDERS`，格式 `REPORT`）的檔案轉接器的共同實作；撥款報表
    （Task 14）以 `SETTLEMENTS` 宣告，格式見 `settlement_report`。"""

    REPORT: ClassVar[FlatReport]
    ORDERS: ClassVar[FileKind]
    SETTLEMENTS: ClassVar[tuple[SettlementReport, ...]] = ()

    def file_kinds(self) -> list[FileKind]:
        return [self.ORDERS, *(s.file_kind for s in self.SETTLEMENTS)]

    def detect(self, header: Sequence[str], filename: str) -> FileKind | None:
        if detect(self.REPORT, header):
            return self.ORDERS
        return next((s.file_kind for s in self.SETTLEMENTS if s.detect(header)), None)

    def fields(self, file_kind: FileKind) -> tuple[FieldDef, ...]:
        if file_kind == self.ORDERS:
            return fields(self.REPORT)
        found = next((s for s in self.SETTLEMENTS if s.file_kind == file_kind), None)
        return found.fields() if found is not None else ()

    def parse_orders(
        self, rows: Iterable[Row], account: ChannelAccountRow, *, observed_at: datetime
    ) -> Iterator[ParsedOrder]:
        return parse_orders(self.REPORT, rows, account, observed_at)
