"""統一訂單格式（子專案 5 Task 3，細部設計 §5.3）：內容雜湊、金額與時間的解析規則。"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.modules.channels.unified import (
    ORDER_STATUSES,
    STATUS_LABELS,
    STATUS_RANK,
    RowError,
    UnifiedOrder,
    money_digest,
    parse_amount,
    parse_order,
    parse_platform_time,
    raw_digest,
    with_digest,
)

ACCOUNT = "7f2a3c1e-0000-4000-8000-000000000001"


def _order(**changes) -> UnifiedOrder:
    data = {
        "source": {
            "channel_account_id": ACCOUNT,
            "external_order_id": "2411030ABC",
            "origin": "file",
            "observed_at": datetime(2026, 11, 3, 6, 0, tzinfo=UTC),
        },
        "status": "awaiting_shipment",
        "placed_at": datetime(2026, 11, 3, 5, 0, tzinfo=UTC),
        "fulfillment": {"kind": "platform_logistics", "carrier": "platform"},
        "amounts": {"items_total": 300, "shipping_fee_buyer": 60, "order_total": 360},
        "lines": [
            {
                "external_line_id": "1",
                "seller_sku": "A001",
                "name": "商品甲",
                "quantity": Decimal("2"),
                "unit_price_cents": 15000,
            }
        ],
    }
    data.update(changes)
    return with_digest(UnifiedOrder.model_validate(data))


def test_digest_ignores_observed_and_origin():
    base = _order()
    assert base.raw_digest == raw_digest(base) and len(base.raw_digest) == 64
    moved = _order(
        source={
            "channel_account_id": ACCOUNT,
            "external_order_id": "2411030ABC",
            "origin": "api",
            "observed_at": datetime(2026, 11, 5, 1, 0, tzinfo=UTC),
        }
    )
    assert moved.raw_digest == base.raw_digest

    line = base.lines[0].model_copy(update={"quantity": Decimal("3")})
    changed = with_digest(base.model_copy(update={"lines": [line]}))
    assert changed.raw_digest != base.raw_digest
    assert money_digest(changed) != money_digest(base)

    # Decimal 的寫法不影響雜湊
    line = base.lines[0].model_copy(update={"quantity": Decimal("2.0")})
    same = with_digest(base.model_copy(update={"lines": [line]}))
    assert same.raw_digest == base.raw_digest
    assert money_digest(same) == money_digest(base)
    # 備註不影響金額雜湊，但內容雜湊會變
    noted = with_digest(base.model_copy(update={"note": "請小心包裝"}))
    assert noted.raw_digest != base.raw_digest
    assert money_digest(noted) == money_digest(base)


def test_amount_and_time_rules():
    with pytest.raises(RowError) as caught:
        parse_amount("199.5", row_no=18, field="order_total")
    assert (caught.value.code, caught.value.row_no, caught.value.field) == (
        "amount_not_integer",
        18,
        "order_total",
    )
    assert caught.value.params == {"value": "199.5"}
    assert parse_amount("NT$1,234", row_no=1, field="order_total") == 1234
    assert parse_amount("１２０.００", row_no=1, field="order_total") == 120
    with pytest.raises(RowError) as bad:
        parse_amount("免運", row_no=2, field="shipping_fee_buyer")
    assert bad.value.code == "amount_invalid"

    assert parse_platform_time("2026-11-03 14:20") == datetime(2026, 11, 3, 6, 20, tzinfo=UTC)
    assert parse_platform_time("2026/11/3 14:20:05") == datetime(2026, 11, 3, 6, 20, 5, tzinfo=UTC)
    assert parse_platform_time("2026-11-03T14:20:00+00:00") == datetime(
        2026, 11, 3, 14, 20, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        parse_platform_time("昨天")


def test_statuses():
    assert set(STATUS_RANK) == set(ORDER_STATUSES) == set(STATUS_LABELS)
    assert STATUS_LABELS["unknown"] == "無法辨識的平台狀態"
    assert STATUS_RANK["shipped"] > STATUS_RANK["awaiting_shipment"]
    with pytest.raises(ValueError):
        _order(status="closed")
    with pytest.raises(ValueError):
        # 時間一定要有時區
        _order(placed_at=datetime(2026, 11, 3, 5, 0))


def _raw(**changes) -> dict:
    data = _order().model_dump(mode="json", exclude={"raw_digest"})
    for key, value in changes.items():
        data[key] = value
    return data


@pytest.mark.parametrize(
    ("change", "loc"),
    [
        ({"lines": []}, "lines"),
        ({"amounts": {"items_total": 300, "order_total": -5}}, "amounts.order_total"),
        ({"amounts": {"items_total": 300, "order_total": True}}, "amounts.order_total"),
        ({"amounts": {"items_total": 300, "order_total": "360"}}, "amounts.order_total"),
        ({"amounts": {"items_total": 300, "order_total": 360.0}}, "amounts.order_total"),
        ({"amounts": {"items_total": 300, "order_total": 10**13}}, "amounts.order_total"),
        ({"amounts": {"items_total": 300, "order_total": 360, "seller_discount": -1}}, None),
    ],
)
def test_amounts_and_lines_validated(change, loc):
    with pytest.raises(RowError) as caught:
        parse_order(_raw(**change), row_no=7)
    assert caught.value.code == "order_invalid" and caught.value.row_no == 7
    if loc is not None:
        assert caught.value.field == loc
    # 不帶輸入值（可能是個資）
    assert set(caught.value.params) == {"type"}


@pytest.mark.parametrize("quantity", ["0", "-3", "1E+400", "0.00001", "1" * 15 + ".5"])
def test_quantity_validated(quantity):
    data = _raw()
    data["lines"][0]["quantity"] = quantity
    with pytest.raises(RowError) as caught:
        parse_order(data, row_no=1)
    assert caught.value.field == "lines.0.quantity"
    data["lines"][0]["quantity"] = "99999999999999.9999"
    assert parse_order(data, row_no=1).lines[0].quantity == Decimal("99999999999999.9999")


def test_text_limits_and_account_id():
    for source_change in (
        {"external_order_id": ""},
        {"external_order_id": "X" * 101},
        {"channel_account_id": "not-a-uuid"},
    ):
        data = _raw()
        data["source"].update(source_change)
        with pytest.raises(RowError):
            parse_order(data, row_no=1)
    data = _raw()
    data["source"]["external_order_id"] = "X" * 100
    data["source"]["channel_account_id"] = ACCOUNT.upper()
    order = parse_order(data, row_no=1)
    assert order.source.channel_account_id == ACCOUNT
    for line_change in ({"external_line_id": ""}, {"name": ""}):
        data = _raw()
        data["lines"][0].update(line_change)
        with pytest.raises(RowError):
            parse_order(data, row_no=1)
    with pytest.raises(ValidationError):
        UnifiedOrder.model_validate({**_raw(), "raw_digest": "not-a-digest"})


def test_digest_always_filled():
    """M-1：沒有給 raw_digest 的訂單在驗證時就算好，不會以空字串寫進資料庫。"""
    order = UnifiedOrder.model_validate(_raw())
    assert order.raw_digest == raw_digest(order) == _order().raw_digest
    # JSON 來回一次（帶著雜湊）結果相同
    again = UnifiedOrder.model_validate(order.model_dump(mode="json"))
    assert again.raw_digest == order.raw_digest


def test_digest_recomputed_not_trusted():
    """N-1：外部帶來的 raw_digest 一律不採用，驗證時由內容重新計算。"""
    order = _order()
    data = order.model_dump(mode="json")
    data["amounts"]["order_total"] = 999
    changed = UnifiedOrder.model_validate(data)
    assert changed.raw_digest != order.raw_digest
    assert changed.raw_digest == raw_digest(changed)


def test_extra_key_not_echoed():
    """N-2：多出來的鍵名可能含個資，錯誤位置只到上一層。"""
    data = _raw()
    data["buyer"]["王小明 0912345678"] = "x"
    with pytest.raises(RowError) as caught:
        parse_order(data, row_no=3)
    assert caught.value.field == "buyer"
    assert caught.value.params == {"type": "extra_forbidden"}
    data = _raw()
    data["秘密"] = 1
    with pytest.raises(RowError) as top:
        parse_order(data, row_no=3)
    assert top.value.field is None
    assert "秘密" not in repr(top.value) and "王小明" not in repr(caught.value)
