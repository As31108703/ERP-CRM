"""蝦皮訂單報表轉接器（子專案 5 Task 7）：只用轉接器本身，不需要資料庫。"""

import json
import uuid
from datetime import UTC, datetime

import pytest

from src.modules.channels.adapters.base import get_adapter
from src.modules.channels.adapters.shopee import (
    ORDER_COLUMNS,
    STATUS_MAP,
    ShopeeAdapter,
    carrier_of,
    map_status,
)
from src.modules.channels.imports.detect import detect_file
from src.modules.channels.unified import ORDER_STATUSES, RowError, UnifiedOrder
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.fileimport import reader
from tests.erp.channels import fixture_builder as fb

OBSERVED = datetime(2026, 11, 4, 1, 0, tzinfo=UTC)


def _account() -> ChannelAccountRow:
    return ChannelAccountRow(
        company_id=uuid.uuid4(),
        id=uuid.UUID(fb.ACCOUNT_ID),
        kind="shopee",
        display_name="測試蝦皮店",
        external_shop_id=fb.SHOP_ID,
    )


def _rows(table: list[list[str]], start: int = 2) -> list[tuple[int, dict[str, str]]]:
    """表格（第一列是表頭）→ `(列號, 欄位鍵 → 原值)`，依表頭的欄名找欄位鍵。"""
    by_label = {label: key for key, label in ORDER_COLUMNS.items()}
    keys = [by_label.get(h) for h in table[0]]
    return [
        (start + i, {k: v for k, v in zip(keys, cells, strict=False) if k is not None})
        for i, cells in enumerate(table[1:])
    ]


def _parse(rows: list[tuple[int, dict[str, str]]]) -> list[UnifiedOrder | RowError]:
    return list(ShopeeAdapter().parse_orders(rows, _account(), observed_at=OBSERVED))


def _dump(order: UnifiedOrder) -> dict:
    data = order.model_dump(mode="json")
    data["source"].pop("observed_at")
    data.pop("raw_digest")
    return data


def test_fixtures_follow_columns():
    """三個測試檔的表頭就是 `ORDER_COLUMNS`（欄名改了要重新產生 fixture）。"""
    for name in ("shopee_orders_utf8bom.csv", "shopee_orders_big5.csv", "shopee_orders.xlsx"):
        table = reader.read_table((fb.FIXTURES / name).read_bytes(), name)
        assert table.rows[0] == fb.header(), name
        # 讀檔時去掉每列結尾的空白格
        expected = [list(r) for r in fb.table()[1:]]
        for r in expected:
            while r and r[-1] == "":
                r.pop()
        assert table.rows[1:] == expected, name


def test_golden_parse():
    table = reader.read_table(
        (fb.FIXTURES / "shopee_orders_utf8bom.csv").read_bytes(), "shopee_orders_utf8bom.csv"
    )
    assert len(table.rows) == 8  # 表頭＋7 列
    parsed = _parse(_rows(table.rows))
    assert all(isinstance(p, UnifiedOrder) for p in parsed)
    orders = [p for p in parsed if isinstance(p, UnifiedOrder)]
    expected = json.loads((fb.FIXTURES / "shopee_orders_expected.json").read_text("utf-8"))
    assert [_dump(o) for o in orders] == expected
    assert all(o.source.observed_at == OBSERVED for o in orders)
    first = orders[0]
    # 兩列同訂單合成一張兩行；第二行規格貨號空白 → 取主商品貨號
    assert len(first.lines) == 2
    assert [line.seller_sku for line in first.lines] == ["A001", "A002"]
    assert get_adapter("shopee").__class__ is ShopeeAdapter


def test_detect_fixture():
    for name in ("shopee_orders_utf8bom.csv", "shopee_orders_big5.csv", "shopee_orders.xlsx"):
        found = detect_file(name, (fb.FIXTURES / name).read_bytes())
        assert [c.import_kind for c in found.candidates] == ["channel_orders_shopee"], name
        assert found.header_row == 0


def test_status_mapping():
    for raw, status in STATUS_MAP.items():
        assert status in ORDER_STATUSES
        assert map_status(raw) == status
    assert map_status("退貨／退款") == "return_requested"
    assert map_status("奇怪狀態") == "unknown"
    rows = fb.ROWS[5:6]
    weird = [{**rows[0], "status": "奇怪狀態"}]
    (order,) = _parse(_rows(fb.table(weird)))
    assert isinstance(order, UnifiedOrder)
    assert order.status == "unknown" and order.status_raw == "奇怪狀態"


def test_carrier_of():
    assert carrier_of("7-ELEVEN") == "cvs_711"
    assert carrier_of("全家") == "cvs_family"
    assert carrier_of("萊爾富") == "cvs_hilife"
    assert carrier_of("OK Mart") == "cvs_ok"
    assert carrier_of("蝦皮店到家") == "platform"


def test_amount_not_integer_row_error():
    rows = _rows(fb.table([{**fb.ROWS[2], "order_total": "199.5"}]), start=18)
    (error,) = _parse(rows)
    assert isinstance(error, RowError)
    assert error.code == "amount_not_integer" and error.row_no == 18
    assert error.field == "order_total"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"quantity": "0"}, "quantity_invalid"),
        ({"unit_price": "abc"}, "amount_invalid"),
        ({"placed_at": "昨天"}, "time_invalid"),
        ({"order_total": "-5"}, "order_invalid"),
    ],
)
def test_bad_rows_are_row_errors(change: dict[str, str], code: str):
    (error,) = _parse(_rows(fb.table([{**fb.ROWS[2], **change}])))
    assert isinstance(error, RowError) and error.code == code


def test_inconsistent_order_rows():
    second = {**fb.ROWS[1], "order_total": "999"}
    parsed = _parse(_rows(fb.table([fb.ROWS[0], second])))
    (error,) = parsed
    assert isinstance(error, RowError)
    assert error.code == "order_rows_inconsistent" and error.row_no == 3
    assert error.params["first_row"] == 2
