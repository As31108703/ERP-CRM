"""momo 商店（mo店+ E106）與 momo 購物網供應商訂單報表轉接器（子專案 5 Task 9）：只用轉接器本身，
不需要資料庫。"""

import uuid
from datetime import UTC, datetime

import pytest

from src.modules.channels.adapters import momo_store, momo_supplier
from src.modules.channels.adapters.base import get_adapter
from src.modules.channels.adapters.flat_report import map_status
from src.modules.channels.imports.detect import detect_file
from src.modules.channels.unified import ORDER_STATUSES, RowError, UnifiedOrder
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.fileimport import reader
from tests.erp.channels import fixture_builder as fb

OBSERVED = datetime(2026, 11, 4, 1, 0, tzinfo=UTC)


def _account(kind: str) -> ChannelAccountRow:
    return ChannelAccountRow(
        company_id=uuid.uuid4(),
        id=uuid.UUID(fb.ACCOUNT_ID),
        kind=kind,
        display_name="測試 momo 店",
        external_shop_id=fb.SHOP_ID,
    )


def _parse(kind: str, rows: list) -> list[UnifiedOrder | RowError]:
    return list(get_adapter(kind).parse_orders(rows, _account(kind), observed_at=OBSERVED))


def _dump(order: UnifiedOrder) -> dict:
    data = order.model_dump(mode="json")
    data["source"].pop("observed_at")
    data.pop("raw_digest")
    return data


def _golden(kind: str) -> list[UnifiedOrder]:
    columns, rows, _expected, _stem = fb.REPORTS[kind]
    path = fb.report_path(kind)
    table = reader.read_table(path.read_bytes(), path.name)
    assert table.rows[0] == list(columns.values())  # 測試檔的表頭就是 ORDER_COLUMNS
    assert len(table.rows) == len(rows) + 1
    parsed = _parse(kind, fb.rows_of(columns, table.rows))
    assert all(isinstance(p, UnifiedOrder) for p in parsed), parsed
    orders = [p for p in parsed if isinstance(p, UnifiedOrder)]
    assert [_dump(o) for o in orders] == fb.expected_of(kind)
    assert all(o.source.observed_at == OBSERVED and o.source.origin == "file" for o in orders)
    found = detect_file(path.name, path.read_bytes())
    assert [c.import_kind for c in found.candidates] == [f"channel_orders_{kind}"]
    return orders


def test_e106_golden():
    orders = _golden("momo_store")
    assert get_adapter("momo_store").__class__ is momo_store.MomoStoreAdapter
    # mo店+ 一律店家自行出貨：宅配／第三方 → seller_home，超商 → seller_cvs
    assert [(o.fulfillment.kind, o.fulfillment.carrier) for o in orders] == [
        ("seller_home", None),
        ("seller_cvs", "cvs_711"),
        ("seller_home", None),
    ]
    assert len(orders[0].lines) == 2


def test_supplier_golden():
    orders = _golden("momo_supplier")
    assert get_adapter("momo_supplier").__class__ is momo_supplier.MomoSupplierAdapter
    assert {(o.fulfillment.kind, o.fulfillment.carrier) for o in orders} == {
        ("platform_logistics", "platform")
    }
    assert [line.external_item_ref for line in orders[0].lines] == ["10001", "10002"]


def test_adapter_declarations():
    store = get_adapter("momo_store")
    supplier = get_adapter("momo_supplier")
    for adapter in (store, supplier):
        assert adapter.capabilities == {"file_orders", "file_settlement"}
        assert not hasattr(adapter, "label")  # 裁定 R-9
        assert "商品貨號" in adapter.sku_fix_hint
    assert store.credential_kind is None
    assert supplier.credential_kind == "momo_supplier_api"
    # Task 14 加入撥款報表
    assert [f.import_kind for f in store.file_kinds()] == [
        "channel_orders_momo_store",
        "payout_momo_store_h101",
        "payout_momo_store_h102",
    ]
    assert [f.import_kind for f in supplier.file_kinds()] == [
        "channel_orders_momo_supplier",
        "payout_momo_supplier_settlement",
    ]
    assert store.file_kinds()[0].label == "mo店+ E106 訂單總覽"


@pytest.mark.parametrize("module", [momo_store, momo_supplier], ids=lambda m: m.KIND)
def test_status_mapping(module):
    for raw, status in module.STATUS_MAP.items():
        assert status in ORDER_STATUSES and status != "unknown"
        assert map_status(module.REPORT, raw) == status
        assert map_status(module.REPORT, f" {raw} ") == status
    assert map_status(module.REPORT, "奇怪狀態") == "unknown"
    columns, rows, _e, _s = fb.REPORTS[module.KIND]
    weird = [{**rows[-1], "status": "奇怪狀態"}]
    (order,) = _parse(module.KIND, fb.rows_of(columns, fb.report_table(columns, weird)))
    assert isinstance(order, UnifiedOrder)
    assert order.status == "unknown" and order.status_raw == "奇怪狀態"


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("宅配", ("seller_home", None)),
        ("第三方", ("seller_home", None)),
        ("廠商宅配（冷藏）", ("seller_home", None)),
        ("超商取貨", ("seller_cvs", None)),
        ("7-11超取店出", ("seller_cvs", "cvs_711")),
        ("全家超取店出", ("seller_cvs", "cvs_family")),
        ("萊爾富", ("seller_cvs", "cvs_hilife")),
    ],
)
def test_store_fulfillment(method: str, expected: tuple[str, str | None]):
    assert momo_store.fulfillment_of(method) == expected


def test_store_amount_and_row_errors():
    columns, rows, _e, _s = fb.REPORTS["momo_store"]
    bad = fb.rows_of(columns, fb.report_table(columns, [{**rows[2], "order_total": "100.5"}]), 9)
    (error,) = _parse("momo_store", bad)
    assert isinstance(error, RowError)
    assert (error.code, error.row_no, error.field) == ("amount_not_integer", 9, "order_total")
    assert error.params["field_label"] == "訂單金額加總"
    second = {**rows[1], "shipping_method": "超商取貨"}
    (error,) = _parse(
        "momo_store", fb.rows_of(columns, fb.report_table(columns, [rows[0], second]))
    )
    assert isinstance(error, RowError)
    assert (error.code, error.row_no, error.params["first_row"]) == (
        "order_rows_inconsistent",
        3,
        2,
    )
    (missing, *_rest) = _parse(
        "momo_store", fb.rows_of(columns, fb.report_table(columns, [{**rows[2], "order_id": ""}]))
    )
    assert isinstance(missing, RowError) and missing.code == "order_id_missing"


def test_supplier_errors_carry_no_personal_data():
    columns, rows, _e, _s = fb.REPORTS["momo_supplier"]
    for change, code in (
        ({"quantity": "0"}, "quantity_invalid"),
        ({"unit_price": "abc"}, "amount_invalid"),
        ({"placed_at": "昨天"}, "time_invalid"),
    ):
        (error,) = _parse(
            "momo_supplier", fb.rows_of(columns, fb.report_table(columns, [{**rows[2], **change}]))
        )
        assert isinstance(error, RowError) and error.code == code
        text = repr(error.params)
        assert "測試收件人" not in text and "0900000105" not in text and "測試路" not in text
