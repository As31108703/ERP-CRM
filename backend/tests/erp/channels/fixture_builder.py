"""產生蝦皮訂單報表的測試檔（`tests/fixtures/channels/shopee_orders_*`）。

欄名一律取自 `shopee.ORDER_COLUMNS`：取得樣本檔、校正欄名之後重新執行
`uv run python -m tests.erp.channels.fixture_builder`，三個檔案跟著變；`EXPECTED`（期望的統一訂單）
是手寫的，不依欄名而定，所以欄名改了黃金測試仍然有效。個資一律是假資料。

5 張訂單、7 列（第 1 列是表頭，資料在第 2–8 列）：
- 2411010001AAAA：兩列合成一張兩行；第二行的規格貨號空白，取主商品貨號；7-ELEVEN 取貨。
- 2411010002BBBB：一列，宅配（蝦皮物流）。
- 2411010003CCCC：兩列，全家取貨。
- 2411010004DDDD：一列，兩個貨號都空白（匯入後待處理 sku_missing）。
- 2411010005EEEE：一列，萊爾富取貨。
"""

import csv
import io
import json
from pathlib import Path
from typing import Any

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


def build() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / "shopee_orders_utf8bom.csv").write_bytes(csv_bytes("utf-8-sig"))
    (FIXTURES / "shopee_orders_big5.csv").write_bytes(csv_bytes("cp950"))
    (FIXTURES / "shopee_orders.xlsx").write_bytes(xlsx_bytes())
    (FIXTURES / "shopee_orders_expected.json").write_text(
        json.dumps(EXPECTED, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    build()
