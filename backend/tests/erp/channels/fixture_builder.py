"""產生平台訂單報表的測試檔（`tests/fixtures/channels/`）。

欄名一律取自各轉接器的 `ORDER_COLUMNS`：取得樣本檔、校正欄名之後重新執行
`uv run python -m tests.erp.channels.fixture_builder [shopee|momo_store|momo_supplier|pchome_24h …]`
（不給參數時全部重產），檔案跟著變；`EXPECTED`（期望的統一訂單）
是手寫的，不依欄名而定，所以欄名改了黃金測試仍然有效。個資一律是假資料。

5 張訂單、7 列（第 1 列是表頭，資料在第 2–8 列）：
- 2411010001AAAA：兩列合成一張兩行；第二行的規格貨號空白，取主商品貨號；7-ELEVEN 取貨。
- 2411010002BBBB：一列，宅配（蝦皮物流）。
- 2411010003CCCC：兩列，全家取貨。
- 2411010004DDDD：一列，兩個貨號都空白（匯入後待處理 sku_missing）。
- 2411010005EEEE：一列，萊爾富取貨。

momo 商店 E106、momo 購物網供應商、PChome 24h（Task 9）各一份 XLSX 與手寫的 `*_expected.json`，
說明見各自的 `*_ROWS`。
"""

import csv
import io
import json
from pathlib import Path
from typing import Any

from src.modules.channels.adapters import momo_store, momo_supplier, pchome_24h
from src.modules.channels.adapters.shopee import ORDER_COLUMNS

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "channels"
ACCOUNT_ID = "00000000-0000-0000-0000-000000000001"
SHOP_ID = "shop-001"


def _row(order_id: str, **values: str) -> dict[str, str]:
    return {"order_id": order_id, **values}


_A = {
    "status": "待出貨",
    "seller_discount": "10",
    "platform_discount": "20",
    "shipping_fee": "60",
    "order_total": "430",
    "shipping_method": "7-ELEVEN",
    "tracking_number": "",
    "placed_at": "2026-11-01 10:15",
    "paid_at": "2026-11-01 10:16",
    "buyer_account": "buyer_a",
    "recipient_name": "測試買家甲",
    "phone": "0900000001",
    "address": "",
    "store_name": "測試門市一",
    "note": "請小心包裝",
}
_B = {
    "status": "待出貨",
    "seller_discount": "0",
    "platform_discount": "0",
    "shipping_fee": "0",
    "order_total": "199",
    "shipping_method": "蝦皮店到家",
    "tracking_number": "",
    "placed_at": "2026/11/01 11:00:00",
    "paid_at": "2026/11/01 11:05:00",
    "buyer_account": "buyer_b",
    "recipient_name": "測試買家乙",
    "phone": "0900000002",
    "address": "臺北市中正區測試路 1 號",
    "store_name": "",
    "note": "",
}
_C = {
    "status": "待出貨",
    "seller_discount": "0",
    "platform_discount": "0",
    "shipping_fee": "60",
    "order_total": "260",
    "shipping_method": "全家",
    "tracking_number": "",
    "placed_at": "2026-11-02 09:00",
    "paid_at": "2026-11-02 09:01",
    "buyer_account": "buyer_c",
    "recipient_name": "測試買家丙",
    "phone": "0900000003",
    "address": "",
    "store_name": "測試門市二",
    "note": "",
}
_D = {
    "status": "待出貨",
    "seller_discount": "0",
    "platform_discount": "0",
    "shipping_fee": "0",
    "order_total": "100",
    "shipping_method": "蝦皮店到家",
    "tracking_number": "",
    "placed_at": "2026-11-02 12:00",
    "paid_at": "2026-11-02 12:00",
    "buyer_account": "buyer_d",
    "recipient_name": "測試買家丁",
    "phone": "0900000004",
    "address": "新北市板橋區測試路 2 號",
    "store_name": "",
    "note": "",
}
_E = {
    "status": "待出貨",
    "seller_discount": "0",
    "platform_discount": "0",
    "shipping_fee": "0",
    "order_total": "150",
    "shipping_method": "萊爾富",
    "tracking_number": "",
    "placed_at": "2026-11-03 08:30",
    "paid_at": "",
    "buyer_account": "buyer_e",
    "recipient_name": "測試買家戊",
    "phone": "0900000005",
    "address": "",
    "store_name": "測試門市三",
    "note": "",
}


def _item(variant_sku: str, parent_sku: str, name: str, variant: str, qty: str, price: str):
    return {
        "variant_sku": variant_sku,
        "parent_sku": parent_sku,
        "product_name": name,
        "variant_name": variant,
        "quantity": qty,
        "unit_price": price,
    }


ROWS: list[dict[str, str]] = [
    _row("2411010001AAAA", **_item("A001", "P100", "帆布包", "藍", "1", "100"), **_A),
    _row("2411010001AAAA", **_item("", "A002", "筆記本", "", "2", "150"), **_A),
    _row("2411010002BBBB", **_item("A001", "P100", "帆布包", "藍", "1", "199"), **_B),
    _row("2411010003CCCC", **_item("A002", "", "筆記本", "", "1", "150"), **_C),
    _row("2411010003CCCC", **_item("A003", "", "原子筆", "黑", "1", "50"), **_C),
    _row("2411010004DDDD", **_item("", "", "貼紙", "", "1", "100"), **_D),
    _row("2411010005EEEE", **_item("A003", "P300", "原子筆", "紅", "3", "50"), **_E),
]


def _line(order_id: str, n: int, sku: str | None, name: str, qty: str, cents: int):
    return {
        "external_line_id": f"{order_id}-{n}",
        "seller_sku": sku,
        "external_item_ref": None,
        "name": name,
        "quantity": qty,
        "unit_price_cents": cents,
        "line_discount": 0,
    }


def _expected(
    order_id: str,
    values: dict[str, str],
    *,
    placed_at: str,
    paid_at: str | None,
    carrier: str,
    lines: list[dict[str, Any]],
    items_total: int,
) -> dict[str, Any]:
    store = values["store_name"] or None
    return {
        "schema_version": 1,
        "source": {
            "channel_account_id": ACCOUNT_ID,
            "external_order_id": order_id,
            "external_shop_id": SHOP_ID,
            "origin": "file",
        },
        "status": "awaiting_shipment",
        "status_raw": "待出貨",
        "placed_at": placed_at,
        "paid_at": paid_at,
        "payment_note": None,
        "buyer": {
            "account_name": values["buyer_account"],
            "name": None,
            "phone": None,
            "email": None,
        },
        "recipient": {
            "name": values["recipient_name"],
            "phone": values["phone"],
            "address": values["address"] or None,
            "cvs": (
                {"brand": carrier, "store_id": "", "store_name": store}
                if store is not None
                else None
            ),
        },
        "fulfillment": {
            "kind": "platform_logistics",
            "carrier": carrier,
            "tracking_number": None,
            "cod_amount": None,
        },
        "amounts": {
            "items_total": items_total,
            "seller_discount": int(values["seller_discount"]),
            "platform_discount": int(values["platform_discount"]),
            "shipping_fee_buyer": int(values["shipping_fee"]),
            "order_total": int(values["order_total"]),
        },
        "lines": lines,
        "invoice_hint": None,
        "note": values["note"] or None,
    }


# 手寫的期望結果（不含 source.observed_at 與 raw_digest）
EXPECTED: list[dict[str, Any]] = [
    _expected(
        "2411010001AAAA",
        _A,
        placed_at="2026-11-01T10:15:00+08:00",
        paid_at="2026-11-01T10:16:00+08:00",
        carrier="cvs_711",
        lines=[
            _line("2411010001AAAA", 1, "A001", "帆布包 藍", "1", 10000),
            _line("2411010001AAAA", 2, "A002", "筆記本", "2", 15000),
        ],
        items_total=400,
    ),
    _expected(
        "2411010002BBBB",
        _B,
        placed_at="2026-11-01T11:00:00+08:00",
        paid_at="2026-11-01T11:05:00+08:00",
        carrier="platform",
        lines=[_line("2411010002BBBB", 1, "A001", "帆布包 藍", "1", 19900)],
        items_total=199,
    ),
    _expected(
        "2411010003CCCC",
        _C,
        placed_at="2026-11-02T09:00:00+08:00",
        paid_at="2026-11-02T09:01:00+08:00",
        carrier="cvs_family",
        lines=[
            _line("2411010003CCCC", 1, "A002", "筆記本", "1", 15000),
            _line("2411010003CCCC", 2, "A003", "原子筆 黑", "1", 5000),
        ],
        items_total=200,
    ),
    _expected(
        "2411010004DDDD",
        _D,
        placed_at="2026-11-02T12:00:00+08:00",
        paid_at="2026-11-02T12:00:00+08:00",
        carrier="platform",
        lines=[_line("2411010004DDDD", 1, None, "貼紙", "1", 10000)],
        items_total=100,
    ),
    _expected(
        "2411010005EEEE",
        _E,
        placed_at="2026-11-03T08:30:00+08:00",
        paid_at=None,
        carrier="cvs_hilife",
        lines=[_line("2411010005EEEE", 1, "A003", "原子筆 紅", "3", 5000)],
        items_total=150,
    ),
]


def header() -> list[str]:
    return list(ORDER_COLUMNS.values())


def table(rows: list[dict[str, str]] | None = None) -> list[list[str]]:
    keys = list(ORDER_COLUMNS)
    return [header(), *[[r.get(k, "") for k in keys] for r in (rows or ROWS)]]


def csv_text(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue()


def csv_bytes(encoding: str = "utf-8-sig", rows: list[list[str]] | None = None) -> bytes:
    return csv_text(rows or table()).encode(encoding)


def xlsx_bytes(rows: list[list[str]] | None = None) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "orders"
    for r in rows or table():
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --- Task 9：momo 商店、momo 購物網供應商、PChome 24h ---------------------------------------


def report_table(columns: dict[str, str], rows: list[dict[str, str]]) -> list[list[str]]:
    """欄位鍵 → 欄名的表格（第一列是表頭）。"""
    keys = list(columns)
    return [list(columns.values()), *[[r.get(k, "") for k in keys] for r in rows]]


def _flat_line(
    order_id: str, n: int, sku: str | None, ref: str | None, name: str, qty: str, cents: int
) -> dict[str, Any]:
    return {**_line(order_id, n, sku, name, qty, cents), "external_item_ref": ref}


def _flat(
    order_id: str,
    *,
    status: str,
    status_raw: str,
    placed_at: str,
    recipient: dict[str, Any],
    fulfillment: dict[str, Any],
    amounts: tuple[int, int, int],
    lines: list[dict[str, Any]],
) -> dict[str, Any]:
    """期望的統一訂單；`amounts` 是 (商品小計, 運費, 訂單金額)，沒有折扣。"""
    items_total, shipping, total = amounts
    return {
        "schema_version": 1,
        "source": {
            "channel_account_id": ACCOUNT_ID,
            "external_order_id": order_id,
            "external_shop_id": SHOP_ID,
            "origin": "file",
        },
        "status": status,
        "status_raw": status_raw,
        "placed_at": placed_at,
        "paid_at": None,
        "payment_note": None,
        "buyer": {"account_name": None, "name": None, "phone": None, "email": None},
        "recipient": {"cvs": None, **recipient},
        "fulfillment": {"tracking_number": None, "cod_amount": None, **fulfillment},
        "amounts": {
            "items_total": items_total,
            "seller_discount": 0,
            "platform_discount": 0,
            "shipping_fee_buyer": shipping,
            "order_total": total,
        },
        "lines": lines,
        "invoice_hint": None,
        "note": None,
    }


def _person(n: int, address: str | None) -> dict[str, Any]:
    return {"name": f"測試收件人{n}", "phone": f"090000010{n}", "address": address}


# momo 商店 E106：3 張訂單、4 列
# - 20261101000001：兩列合成一張兩行，宅配（店家自行出貨 seller_home）。
# - 20261101000002：一列，「7-11超取店出」→ seller_cvs、cvs_711。
# - 20261101000003：一列，已出貨、第三方物流（seller_home）、有配送單號。
_MS1 = {
    "status": "未出貨",
    "shipping_fee": "60",
    "order_total": "460",
    "payment_method": "信用卡",
    "settle_date": "",
    "shipping_method": "宅配",
    "placed_at": "2026/11/01 10:15",
    "recipient_name": "測試收件人1",
    "phone": "0900000101",
    "address": "臺北市中正區測試路 1 號",
}
_MS2 = {
    "status": "已付款",
    "shipping_fee": "0",
    "order_total": "100",
    "payment_method": "ATM",
    "shipping_method": "7-11超取店出",
    "placed_at": "2026/11/01 11:00:00",
    "recipient_name": "測試收件人2",
    "phone": "0900000102",
    "store_name": "測試門市一",
}
_MS3 = {
    "status": "已出貨",
    "shipping_fee": "0",
    "order_total": "199",
    "payment_method": "信用卡",
    "shipping_method": "第三方",
    "tracking_number": "T000000003",
    "placed_at": "2026-11-02 09:00",
    "recipient_name": "測試收件人3",
    "phone": "0900000103",
    "address": "新北市板橋區測試路 3 號",
}


def _ms_item(sku: str, ref: str, name: str, spec: str, qty: str, price: str) -> dict[str, str]:
    return {
        "sku": sku,
        "item_ref": ref,
        "product_name": name,
        "spec": spec,
        "quantity": qty,
        "unit_price": price,
    }


MOMO_STORE_ROWS: list[dict[str, str]] = [
    _row("20261101000001", **_ms_item("A001", "TP0001", "帆布包", "藍", "1", "100"), **_MS1),
    _row("20261101000001", **_ms_item("A002", "TP0002", "筆記本", "", "2", "150"), **_MS1),
    _row("20261101000002", **_ms_item("A003", "TP0003", "原子筆", "黑", "2", "50"), **_MS2),
    _row("20261101000003", **_ms_item("A001", "TP0001", "帆布包", "藍", "1", "199"), **_MS3),
]
MOMO_STORE_EXPECTED: list[dict[str, Any]] = [
    _flat(
        "20261101000001",
        status="awaiting_shipment",
        status_raw="未出貨",
        placed_at="2026-11-01T10:15:00+08:00",
        recipient=_person(1, "臺北市中正區測試路 1 號"),
        fulfillment={"kind": "seller_home", "carrier": None},
        amounts=(400, 60, 460),
        lines=[
            _flat_line("20261101000001", 1, "A001", "TP0001", "帆布包 藍", "1", 10000),
            _flat_line("20261101000001", 2, "A002", "TP0002", "筆記本", "2", 15000),
        ],
    ),
    _flat(
        "20261101000002",
        status="awaiting_shipment",
        status_raw="已付款",
        placed_at="2026-11-01T11:00:00+08:00",
        recipient={
            **_person(2, None),
            "cvs": {"brand": "cvs_711", "store_id": "", "store_name": "測試門市一"},
        },
        fulfillment={"kind": "seller_cvs", "carrier": "cvs_711"},
        amounts=(100, 0, 100),
        lines=[_flat_line("20261101000002", 1, "A003", "TP0003", "原子筆 黑", "2", 5000)],
    ),
    _flat(
        "20261101000003",
        status="shipped",
        status_raw="已出貨",
        placed_at="2026-11-02T09:00:00+08:00",
        recipient=_person(3, "新北市板橋區測試路 3 號"),
        fulfillment={"kind": "seller_home", "carrier": None, "tracking_number": "T000000003"},
        amounts=(199, 0, 199),
        lines=[_flat_line("20261101000003", 1, "A001", "TP0001", "帆布包 藍", "1", 19900)],
    ),
]

# momo 購物網供應商：2 張訂單、3 列，一律 momo 物流（platform_logistics、platform）
# - B26110100001：兩列合成一張兩行。
# - B26110100002：一列，已出貨、有配送單號。
_SU1 = {
    "status": "未出貨",
    "shipping_fee": "0",
    "order_total": "250",
    "placed_at": "2026-11-01 08:00",
    "recipient_name": "測試收件人4",
    "phone": "0900000104",
    "address": "臺中市西區測試路 4 號",
}
_SU2 = {
    "status": "已出貨",
    "shipping_fee": "0",
    "order_total": "200",
    "tracking_number": "M000000002",
    "placed_at": "2026-11-01 09:30",
    "recipient_name": "測試收件人5",
    "phone": "0900000105",
    "address": "高雄市前金區測試路 5 號",
}


def _su_item(ref: str, sku: str, name: str, qty: str, price: str) -> dict[str, str]:
    return {"item_ref": ref, "sku": sku, "product_name": name, "quantity": qty, "unit_price": price}


MOMO_SUPPLIER_ROWS: list[dict[str, str]] = [
    _row("B26110100001", **_su_item("10001", "A001", "帆布包", "1", "100"), **_SU1),
    _row("B26110100001", **_su_item("10002", "A002", "筆記本", "1", "150"), **_SU1),
    _row("B26110100002", **_su_item("10003", "A003", "原子筆", "4", "50"), **_SU2),
]
_MOMO_LOGISTICS = {"kind": "platform_logistics", "carrier": "platform"}
MOMO_SUPPLIER_EXPECTED: list[dict[str, Any]] = [
    _flat(
        "B26110100001",
        status="awaiting_shipment",
        status_raw="未出貨",
        placed_at="2026-11-01T08:00:00+08:00",
        recipient=_person(4, "臺中市西區測試路 4 號"),
        fulfillment=_MOMO_LOGISTICS,
        amounts=(250, 0, 250),
        lines=[
            _flat_line("B26110100001", 1, "A001", "10001", "帆布包", "1", 10000),
            _flat_line("B26110100001", 2, "A002", "10002", "筆記本", "1", 15000),
        ],
    ),
    _flat(
        "B26110100002",
        status="shipped",
        status_raw="已出貨",
        placed_at="2026-11-01T09:30:00+08:00",
        recipient=_person(5, "高雄市前金區測試路 5 號"),
        fulfillment={**_MOMO_LOGISTICS, "tracking_number": "M000000002"},
        amounts=(200, 0, 200),
        lines=[_flat_line("B26110100002", 1, "A003", "10003", "原子筆", "4", 5000)],
    ),
]

# PChome 24h：3 張訂單、4 列
# - 20261101123401：一列，寄倉（PChome 出貨 platform_logistics、platform）。
# - 20261101123402：兩列，轉單宅配（seller_home），運費 60。
# - 20261101123403：一列，轉單「全家超商取貨」→ seller_cvs、cvs_family。
_PC1 = {
    "status": "待出貨",
    "shipping_fee": "0",
    "order_total": "100",
    "shipping_method": "寄倉",
    "placed_at": "2026-11-01 12:00",
    "recipient_name": "測試收件人6",
    "phone": "0900000106",
    "address": "臺南市中西區測試路 6 號",
}
_PC2 = {
    "status": "待出貨",
    "shipping_fee": "60",
    "order_total": "260",
    "shipping_method": "宅配",
    "placed_at": "2026-11-01 13:00",
    "recipient_name": "測試收件人7",
    "phone": "0900000107",
    "address": "桃園市桃園區測試路 7 號",
}
_PC3 = {
    "status": "待出貨",
    "shipping_fee": "0",
    "order_total": "100",
    "shipping_method": "全家超商取貨",
    "placed_at": "2026-11-02 14:00",
    "recipient_name": "測試收件人8",
    "phone": "0900000108",
    "store_name": "測試門市二",
}


def _pc_item(ref: str, sku: str, name: str, spec: str, qty: str, price: str) -> dict[str, str]:
    return {
        "item_ref": ref,
        "sku": sku,
        "product_name": name,
        "spec": spec,
        "quantity": qty,
        "unit_price": price,
    }


PCHOME_ROWS: list[dict[str, str]] = [
    _row("20261101123401", **_pc_item("DXAA01-A001", "A001", "帆布包", "", "1", "100"), **_PC1),
    _row("20261101123402", **_pc_item("DXAA02-A001", "A002", "筆記本", "", "1", "150"), **_PC2),
    _row("20261101123402", **_pc_item("DXAA03-A001", "A003", "原子筆", "紅", "1", "50"), **_PC2),
    _row("20261101123403", **_pc_item("DXAA01-A001", "A001", "帆布包", "", "1", "100"), **_PC3),
]
PCHOME_EXPECTED: list[dict[str, Any]] = [
    _flat(
        "20261101123401",
        status="awaiting_shipment",
        status_raw="待出貨",
        placed_at="2026-11-01T12:00:00+08:00",
        recipient=_person(6, "臺南市中西區測試路 6 號"),
        fulfillment={"kind": "platform_logistics", "carrier": "platform"},
        amounts=(100, 0, 100),
        lines=[_flat_line("20261101123401", 1, "A001", "DXAA01-A001", "帆布包", "1", 10000)],
    ),
    _flat(
        "20261101123402",
        status="awaiting_shipment",
        status_raw="待出貨",
        placed_at="2026-11-01T13:00:00+08:00",
        recipient=_person(7, "桃園市桃園區測試路 7 號"),
        fulfillment={"kind": "seller_home", "carrier": None},
        amounts=(200, 60, 260),
        lines=[
            _flat_line("20261101123402", 1, "A002", "DXAA02-A001", "筆記本", "1", 15000),
            _flat_line("20261101123402", 2, "A003", "DXAA03-A001", "原子筆 紅", "1", 5000),
        ],
    ),
    _flat(
        "20261101123403",
        status="awaiting_shipment",
        status_raw="待出貨",
        placed_at="2026-11-02T14:00:00+08:00",
        recipient={
            **_person(8, None),
            "cvs": {"brand": "cvs_family", "store_id": "", "store_name": "測試門市二"},
        },
        fulfillment={"kind": "seller_cvs", "carrier": "cvs_family"},
        amounts=(100, 0, 100),
        lines=[_flat_line("20261101123403", 1, "A001", "DXAA01-A001", "帆布包", "1", 10000)],
    ),
]

# 轉接器種類 → (欄名, 列, 期望結果, 檔名主幹)
REPORTS: dict[str, tuple[dict[str, str], list[dict[str, str]], list[dict[str, Any]], str]] = {
    "momo_store": (
        momo_store.ORDER_COLUMNS,
        MOMO_STORE_ROWS,
        MOMO_STORE_EXPECTED,
        "momo_store_e106",
    ),
    "momo_supplier": (
        momo_supplier.ORDER_COLUMNS,
        MOMO_SUPPLIER_ROWS,
        MOMO_SUPPLIER_EXPECTED,
        "momo_supplier_orders",
    ),
    "pchome_24h": (
        pchome_24h.ORDER_COLUMNS,
        PCHOME_ROWS,
        PCHOME_EXPECTED,
        "pchome_24h_orders",
    ),
}


def rows_of(columns: dict[str, str], table: list[list[str]], start: int = 2) -> list[Any]:
    """表格（第一列是表頭）→ 轉接器的列 `(列號, 欄位鍵 → 原值)`，依表頭的欄名找欄位鍵。"""
    by_label = {label: key for key, label in columns.items()}
    keys = [by_label.get(h) for h in table[0]]
    return [
        (start + i, {k: v for k, v in zip(keys, cells, strict=False) if k is not None})
        for i, cells in enumerate(table[1:])
    ]


def report_path(kind: str) -> Path:
    return FIXTURES / f"{REPORTS[kind][3]}.xlsx"


def expected_of(kind: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / f"{REPORTS[kind][3]}_expected.json").read_text("utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(kinds: list[str] | None = None) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    targets = kinds or ["shopee", *REPORTS]
    if "shopee" in targets:
        (FIXTURES / "shopee_orders_utf8bom.csv").write_bytes(csv_bytes("utf-8-sig"))
        (FIXTURES / "shopee_orders_big5.csv").write_bytes(csv_bytes("cp950"))
        (FIXTURES / "shopee_orders.xlsx").write_bytes(xlsx_bytes())
        _write_json(FIXTURES / "shopee_orders_expected.json", EXPECTED)
    for kind in targets:
        if kind == "shopee":
            continue
        columns, rows, expected, stem = REPORTS[kind]
        (FIXTURES / f"{stem}.xlsx").write_bytes(xlsx_bytes(report_table(columns, rows)))
        _write_json(FIXTURES / f"{stem}_expected.json", expected)


if __name__ == "__main__":
    import sys

    build(sys.argv[1:])
