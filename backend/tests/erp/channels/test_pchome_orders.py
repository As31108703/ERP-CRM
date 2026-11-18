"""PChome 24h 訂單報表轉接器（子專案 5 Task 9）：只用轉接器本身，不需要資料庫。"""

import uuid
from datetime import UTC, datetime

import pytest

from src.modules.channels.adapters import pchome_24h
from src.modules.channels.adapters.base import get_adapter
from src.modules.channels.adapters.flat_report import map_status
from src.modules.channels.imports.detect import detect_file
from src.modules.channels.unified import ORDER_STATUSES, RowError, UnifiedOrder
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.fileimport import reader
from tests.erp.channels import fixture_builder as fb

OBSERVED = datetime(2026, 11, 4, 1, 0, tzinfo=UTC)
KIND = "pchome_24h"
COLUMNS, ROWS, _EXPECTED, _STEM = fb.REPORTS[KIND]


def _parse(rows: list) -> list[UnifiedOrder | RowError]:
    account = ChannelAccountRow(
        company_id=uuid.uuid4(),
        id=uuid.UUID(fb.ACCOUNT_ID),
        kind=KIND,
        display_name="測試 PChome",
        external_shop_id=fb.SHOP_ID,
    )
    return list(get_adapter(KIND).parse_orders(rows, account, observed_at=OBSERVED))


def _table(rows: list[dict[str, str]]) -> list[list[str]]:
    return fb.report_table(COLUMNS, rows)


def _dump(order: UnifiedOrder) -> dict:
    data = order.model_dump(mode="json")
    data["source"].pop("observed_at")
    data.pop("raw_digest")
    return data


def test_golden():
    path = fb.report_path(KIND)
    table = reader.read_table(path.read_bytes(), path.name)
    assert table.rows[0] == list(COLUMNS.values())
    parsed = _parse(fb.rows_of(COLUMNS, table.rows))
    assert all(isinstance(p, UnifiedOrder) for p in parsed), parsed
    orders = [p for p in parsed if isinstance(p, UnifiedOrder)]
    assert [_dump(o) for o in orders] == fb.expected_of(KIND)
    # 寄倉 → PChome 出貨；轉單 → 廠商自行出貨（宅配或超商）
    assert [(o.fulfillment.kind, o.fulfillment.carrier) for o in orders] == [
        ("platform_logistics", "platform"),
        ("seller_home", None),
        ("seller_cvs", "cvs_family"),
    ]
    found = detect_file(path.name, path.read_bytes())
    assert [c.import_kind for c in found.candidates] == ["channel_orders_pchome_24h"]
    adapter = get_adapter(KIND)
    assert adapter.__class__ is pchome_24h.Pchome24hAdapter
    assert adapter.capabilities == {"file_orders", "file_settlement"}
    assert adapter.credential_kind == "pchome_24h_api"
    assert not hasattr(adapter, "label")  # 裁定 R-9
    assert "廠商料號" in adapter.sku_fix_hint


def test_status_mapping():
    for raw, status in pchome_24h.STATUS_MAP.items():
        assert status in ORDER_STATUSES and status != "unknown"
        assert map_status(pchome_24h.REPORT, raw) == status
    assert map_status(pchome_24h.REPORT, "奇怪狀態") == "unknown"
    (order,) = _parse(fb.rows_of(COLUMNS, _table([{**ROWS[0], "status": "奇怪狀態"}])))
    assert isinstance(order, UnifiedOrder)
    assert order.status == "unknown" and order.status_raw == "奇怪狀態"


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("寄倉", ("platform_logistics", "platform")),
        ("宅配", ("seller_home", None)),
        ("超商取貨", ("seller_cvs", None)),
        ("7-ELEVEN 超商取貨", ("seller_cvs", "cvs_711")),
        ("全家超商取貨", ("seller_cvs", "cvs_family")),
    ],
)
def test_fulfillment(method: str, expected: tuple[str, str | None]):
    assert pchome_24h.fulfillment_of(method) == expected


def test_amount_not_integer():
    (error,) = _parse(fb.rows_of(COLUMNS, _table([{**ROWS[0], "order_total": "99.5"}]), start=12))
    assert isinstance(error, RowError)
    assert (error.code, error.row_no, error.field) == ("amount_not_integer", 12, "order_total")
    assert error.params["field_label"] == "訂單金額"
    # 商品小計不是整數元（單價到分 × 數量）
    (error,) = _parse(fb.rows_of(COLUMNS, _table([{**ROWS[0], "unit_price": "100.25"}])))
    assert isinstance(error, RowError) and error.code == "amount_not_integer"
    assert error.field == "unit_price"


# 數字與日期儲存格（修正輪 M4）：平台匯出的 XLSX 常把訂單編號、數量、金額存成數字，訂購日期存成
# 日期時間；讀檔後的結果要與文字儲存格的黃金結果相同
_NUMERIC = ("order_id", "quantity", "unit_price", "shipping_fee", "order_total")


def _typed(key: str, value: str) -> object:
    if key in _NUMERIC and value:
        number = float(value)
        return int(number) if number.is_integer() else number
    if key == "placed_at" and value:
        return datetime.strptime(value, "%Y-%m-%d %H:%M")
    return value


def test_golden_with_numeric_and_datetime_cells():
    import io

    from openpyxl import Workbook

    keys = list(COLUMNS)
    wb = Workbook()
    ws = wb.active
    ws.append(list(COLUMNS.values()))
    for row in ROWS:
        ws.append([_typed(k, row.get(k, "")) for k in keys])
    ws["A3"].number_format = "0"  # 訂單編號以數字格式顯示
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    table = reader.read_table(data, "pchome_typed.xlsx")
    parsed = _parse(fb.rows_of(COLUMNS, table.rows))
    assert all(isinstance(p, UnifiedOrder) for p in parsed), parsed
    assert [_dump(p) for p in parsed if isinstance(p, UnifiedOrder)] == fb.expected_of(KIND)
    found = detect_file("pchome_typed.xlsx", data)
    assert [c.import_kind for c in found.candidates] == ["channel_orders_pchome_24h"]
