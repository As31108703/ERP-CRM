"""平台物流（子專案 5 Task 11）：平台訂單帶單號時建立 `platform` 託運單、出貨單寫上單號；
貨態去重而且只往前推進。"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import clock
from src.modules.logistics import consignments
from src.modules.logistics.adapters.base import StatusEvent
from src.modules.logistics.entity import advances
from tests.erp.logistics.helpers import LogUser

CVS_SHIPPED = {
    "kind": "platform_logistics",
    "carrier": "cvs_family",
    "tracking_number": "F12345678901",
}
# 真實轉接器存的品牌是物流業者代碼（蝦皮、平面報表都是 `cvs_family` 這類值）
CVS = {
    "name": "王小明",
    "phone": "0912345678",
    "cvs": {"brand": "cvs_family", "store_id": "", "store_name": "中和店"},
}


def test_platform_tracking_creates_consignment(shop: LogUser) -> None:
    order = shop.unified(status="shipped", fulfillment=CVS_SHIPPED, recipient=CVS)
    shop.ingest(order)
    channel_order_id = str(shop.last_outcome.channel_order_id)
    [c] = shop.rows("SELECT * FROM consignment WHERE channel_order_id = :o", o=channel_order_id)
    assert (c["provider"], c["carrier"], c["tracking_number"], c["status"]) == (
        "platform",
        "cvs_family",
        "F12345678901",
        "in_transit",
    )
    assert c["service"] == "cvs_c2c"
    # 門市代號是空字串：視為沒有，只留品牌
    assert c["cvs_store"] == {"brand": "cvs_family", "store_id": None, "store_name": "中和店"}
    [shipment] = shop.shipments_of(str(c["sales_order_id"]))
    assert shipment["tracking_no"] == "F12345678901"
    assert str(c["shipment_id"]) == str(shipment["id"])

    # 同內容再進一次（不同時間、不同來源）：不重複建立
    again = order.model_copy(update={"source": order.source.model_copy(update={"origin": "api"})})
    shop.ingest(again)
    assert len(shop.rows("SELECT id FROM consignment")) == 1

    # 平台說已送達：託運單結案
    delivered = shop.unified(
        source={"external_order_id": order.source.external_order_id},
        status="delivered",
        fulfillment=CVS_SHIPPED,
        recipient=CVS,
    )
    shop.ingest(delivered)
    [c] = shop.rows("SELECT status, closed_at FROM consignment")
    assert c["status"] == "delivered" and c["closed_at"] is not None
    [changed] = shop.events("consignment.status_changed")
    assert changed["payload"]["status"] == "delivered"
    assert changed["payload"]["channel_order_id"] == channel_order_id
    assert shop.consignments(group="platform")["items"][0]["label"] == "已取貨（全家中和店）"


def test_platform_tracking_changed_updates_shipment(shop: LogUser) -> None:
    first = {"kind": "platform_logistics", "carrier": "platform", "tracking_number": "TW1"}
    order = shop.unified(status="shipped", fulfillment=first)
    shop.ingest(order)
    changed = shop.unified(
        source={"external_order_id": order.source.external_order_id},
        status="shipped",
        fulfillment={**first, "tracking_number": "tw2"},
    )
    shop.ingest(changed)
    [c] = shop.rows("SELECT tracking_number, sales_order_id FROM consignment")
    assert c["tracking_number"] == "TW2"
    [shipment] = shop.shipments_of(str(c["sales_order_id"]))
    assert shipment["tracking_no"] == "TW2"


def test_status_event_dedup_and_forward_only(shop: LogUser) -> None:
    order = shop.accepted()
    assert shop.attach(order["doc_no"], "8012345678").status_code == 200
    [row] = shop.consignments()["items"]
    cid = uuid.UUID(row["id"])
    at = clock.utcnow().replace(microsecond=0)

    def apply(code: str, status: str | None, when, key: str | None = None):
        return consignments.run_apply_status(
            shop.engine,
            shop.app_settings,
            company_id=uuid.UUID(shop.company_id),
            consignment_id=cid,
            event=StatusEvent("P1", code, status, when, "通知"),
            source="push",
            key=key or uuid.uuid4().hex,
        )

    apply("3003", "delivered", at)
    apply("3003", "delivered", at)
    events = shop.rows(
        "SELECT provider_status_code FROM consignment_event WHERE consignment_id = :c "
        "AND source = 'push'",
        c=str(cid),
    )
    assert len(events) == 1
    apply("2001", "in_transit", at + timedelta(minutes=5))
    [current] = shop.rows("SELECT status, row_version FROM consignment WHERE id = :c", c=str(cid))
    assert current["status"] == "delivered"
    assert len(shop.events("consignment.status_changed")) == 1
    # 第二筆貨態照樣記錄（只是不改狀態）
    assert (
        len(shop.rows("SELECT id FROM consignment_event WHERE consignment_id = :c", c=str(cid)))
        == 3
    )

    # 別家公司的 id 或不存在：404
    res = None
    try:
        consignments.run_apply_status(
            shop.engine,
            shop.app_settings,
            company_id=uuid.UUID(shop.company_id),
            consignment_id=uuid.uuid4(),
            event=StatusEvent(None, "x", None, at, None),
            source="poll",
            key=uuid.uuid4().hex,
        )
    except Exception as exc:  # noqa: BLE001
        res = exc
    assert getattr(res, "code", None) == "record_missing"


def test_advances_rules() -> None:
    assert advances("created", "in_transit")
    assert advances("in_transit", "arrived_store")
    assert advances("arrived_store", "returning")
    assert not advances("returning", "delivered")
    assert advances("returning", "returned")
    assert not advances("delivered", "in_transit")
    assert not advances("returned", "delivered")
    assert not advances("created", "void")
    assert not advances("in_transit", None)
    assert advances("failed", "in_transit")


def test_consignment_event_append_only(shop: LogUser) -> None:
    order = shop.accepted()
    assert shop.attach(order["doc_no"], "8012345678").status_code == 200
    for sql in (
        "UPDATE consignment_event SET message = 'x'",
        "DELETE FROM consignment_event",
    ):
        with pytest.raises(DBAPIError, match="貨態紀錄只能新增"):
            with shop.engine.begin() as conn:
                conn.execute(text(sql))
    assert len(shop.rows("SELECT id FROM consignment_event")) == 1
