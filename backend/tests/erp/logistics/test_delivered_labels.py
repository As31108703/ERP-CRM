"""送達的用詞依出貨方式（SP6 使用者決定）：超商與自取是「已取貨」，宅配是「已送達」。

純函式測試，不連資料庫：託運單看自己的服務種類（`service`），通路訂單看自己的出貨方式、
物流業者與收件門市。
"""

from types import SimpleNamespace
from typing import Any

import pytest

from src.modules.channels import unified
from src.modules.logistics import labels


def _consignment(service: str, carrier: str, **over: Any) -> Any:
    base = {
        "status": "delivered",
        "service": service,
        "carrier": carrier,
        "tracking_number": "T123",
        "cvs_store": None,
        "provider_ref": None,
    }
    return SimpleNamespace(**{**base, **over})


def test_consignment_home_is_delivered():
    c = _consignment("home", "tcat")
    assert labels.status_label("delivered", "home") == "已送達"
    assert labels.consignment_label(c).startswith("已送達（")
    assert "T123" in labels.consignment_label(c)


def test_consignment_cvs_is_picked_up():
    store = {"brand": "cvs_family", "store_name": "中和店"}
    with_store = _consignment("cvs_c2c", "cvs_family", cvs_store=store)
    assert labels.status_label("delivered", "cvs_c2c") == "已取貨"
    assert labels.consignment_label(with_store).startswith("已取貨（")
    no_store = _consignment("cvs_b2c", "cvs_711")
    assert labels.consignment_label(no_store).startswith("已取貨（")
    # 其他狀態不受影響
    assert labels.status_label("in_transit", "home") == labels.status_label("in_transit", "cvs_c2c")


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"fulfillment": {"kind": "seller_home", "carrier": "tcat"}}, "已送達"),
        ({"fulfillment": {"kind": "seller_cvs", "carrier": "cvs_711"}}, "已取貨"),
        ({"fulfillment": {"kind": "buyer_pickup"}}, "已取貨"),
        ({"fulfillment": {"kind": "platform_logistics", "carrier": "cvs_family"}}, "已取貨"),
        (
            {"fulfillment": {"kind": "platform_logistics"}, "recipient": {"cvs": {"id": "1"}}},
            "已取貨",
        ),
        ({"fulfillment": {"kind": "platform_logistics", "carrier": "hct"}}, "已送達"),
        (None, "已送達"),
    ],
)
def test_channel_order_delivered_label(data: Any, expected: str):
    assert unified.status_label("delivered", data) == expected
    assert unified.status_label("shipped", data) == "已出貨"


def test_pickup_rule_shared_with_consignment_service():
    """建立託運單時的服務種類與訂單用詞共用 `unified.is_pickup`（M-3）：品牌對不上（carrier 為
    None）的超商訂單，託運單也是取貨，同一條時間軸不會一邊「已取貨」一邊「已送達」。"""
    cvs_no_brand = {"fulfillment": {"kind": "seller_cvs", "carrier": None}}
    assert unified.is_pickup(cvs_no_brand, "other")
    assert unified.status_label("delivered", cvs_no_brand) == "已取貨"
    home = {"fulfillment": {"kind": "seller_home", "carrier": "tcat"}}
    assert not unified.is_pickup(home, "tcat")
    # 託運單實際走超商物流時，即使訂單沒寫也算取貨
    assert unified.is_pickup(home, "cvs_711")
