"""託運單事件的官網通知（裁定 R-18）：帶回單號 → `order.shipped`（與出貨單過帳只通知一次）、
送達 → `order.delivered`、退回 → `order.returned`；事件帶 `channel_order_ref`（開放 API 的
`GET /events` 以它限定官網）；平台訂單不通知。"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.channels import dispatch
from src.modules.logistics import consignments
from src.modules.logistics.adapters.base import StatusEvent
from src.platform import events
from tests.erp.developer.open_helpers import OpenUser, order_body
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.helpers import SHIPMENTS

LOG = "/api/v1/logistics"


@pytest.fixture
def web(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=10, price_cents=15000)
    return user


def _consume(user: OpenUser) -> None:
    events.consume(user.engine, dispatch.NAME, settings=user.app_settings)


def _attach(user: OpenUser, ref: str, tracking: str) -> str:
    res = user.post(
        f"{LOG}/consignments/attach",
        {"order_ref": ref, "carrier": "tcat", "tracking_number": tracking},
    )
    assert res.status_code == 200, res.text
    return str(res.json()["result"])


def _status(user: OpenUser, cid: str, code: str, status: str) -> None:
    consignments.run_apply_status(
        user.engine,
        user.app_settings,
        company_id=uuid.UUID(user.company_id),
        consignment_id=uuid.UUID(cid),
        event=StatusEvent(None, code, status, clock.utcnow(), None),
        source="poll",
        key=uuid.uuid4().hex,
    )


def _of(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["type"] == kind]


def test_attach_and_delivered_notify_website(web: OpenUser) -> None:
    assert web.create_order().status_code == 201
    _consume(web)
    row = web.channel_row("W1001")
    cid = _attach(web, "W1001", "TC0000000001")
    _consume(web)
    outbound = web.outbound()
    [shipped] = _of(outbound, "order.shipped")
    assert shipped["payload"]["shipment"]["tracking_number"] == "TC0000000001"
    assert shipped["payload"]["shipment"]["carrier"] == "tcat"
    assert shipped["channel_order_ref"] == str(row["id"])

    _status(web, cid, "arrived", "in_transit")
    _status(web, cid, "3003", "delivered")
    _consume(web)
    outbound = web.outbound()
    [delivered] = _of(outbound, "order.delivered")
    assert delivered["channel_order_ref"] == str(row["id"])
    assert delivered["dedup_key"] == f"delivered:{cid}"
    order = delivered["payload"]["order"]
    assert order["status"] == "delivered"
    assert order["version"] > shipped["payload"]["order"]["version"]
    assert delivered["payload"]["shipment"]["tracking_number"] == "TC0000000001"
    assert web.channel_row("W1001")["status"] == "delivered"
    assert web.api_get("/orders/W1001").json()["version"] == order["version"]
    assert len(_of(outbound, "order.shipped")) == 1


def test_returned_notifies_and_platform_orders_do_not(web: OpenUser) -> None:
    body = order_body(external_order_id="W2002")
    assert web.create_order(body).status_code == 201
    cid = _attach(web, "W2002", "TC0000000002")
    for code, status in (("in", "arrived_store"), ("back", "returning"), ("done", "returned")):
        _status(web, cid, code, status)
    _consume(web)
    [returned] = _of(web.outbound(), "order.returned")
    assert returned["dedup_key"] == f"returned:{cid}"
    assert returned["payload"]["order"]["external_order_id"] == "W2002"

    # 平台訂單：託運單事件照樣寫，但不通知官網
    web.channel_account("shopee", "蝦皮")
    before = len(web.outbound())
    web.ingest(
        web.unified(
            status="shipped",
            fulfillment={
                "kind": "platform_logistics",
                "carrier": "platform",
                "tracking_number": "SP1",
            },
            lines=[
                {
                    "external_line_id": "1",
                    "seller_sku": "A001",
                    "name": "A001",
                    "quantity": "1",
                    "unit_price_cents": 15000,
                }
            ],
            amounts={"items_total": 150, "shipping_fee_buyer": 0, "order_total": 150},
        )
    )
    _consume(web)
    assert len(web.outbound()) == before


def test_relink_after_shipment_void(web: OpenUser) -> None:
    """已有貨態的託運單在出貨單作廢後只清掉出貨單；重開草稿、刷新的出貨單號與同一個單號 →
    草稿過帳、託運單接回新出貨單，每張出貨單各通知一次 order.shipped。"""
    body = order_body(external_order_id="W4004")
    assert web.create_order(body).status_code == 201
    row = web.channel_row("W4004")
    so = str(row["sales_order_id"])
    cid = _attach(web, "W4004", "TC0000000004")
    _status(web, cid, "arrived", "arrived_store")
    _consume(web)
    [first] = web.rows("SELECT id FROM sal_shipment WHERE order_id = :o", o=so)
    res = web.verb(SHIPMENTS, str(first["id"]), "void", {"reason": "批號選錯"})
    assert res.status_code == 200, res.text
    events.consume(web.engine, consignments.SHIPMENT_CONSUMER, settings=web.app_settings)
    [kept] = web.rows("SELECT status, shipment_id FROM consignment WHERE id = :c", c=cid)
    assert kept == {"status": "arrived_store", "shipment_id": None}

    draft = web.create_doc(SHIPMENTS, {"source_kind": "sal_order", "source_id": so})
    doc_no = web.doc(SHIPMENTS, draft)["doc_no"]
    res = web.post(
        f"{LOG}/scan",
        {"order_barcode": doc_no, "tracking_barcode": "TC0000000004", "carrier": "tcat"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["result"] == cid
    [posted] = web.rows("SELECT status, tracking_no FROM sal_shipment WHERE id = :s", s=draft)
    assert posted == {"status": "posted", "tracking_no": "TC0000000004"}
    [linked] = web.rows("SELECT shipment_id, status FROM consignment WHERE id = :c", c=cid)
    assert str(linked["shipment_id"]) == draft and linked["status"] == "arrived_store"
    attached = [
        e["payload"]["shipment_id"]
        for e in web.rows(
            "SELECT payload FROM evt_business_event WHERE event_type = :t ORDER BY seq",
            t="consignment.tracking_attached",
        )
    ]
    assert attached == [str(first["id"]), draft]
    _consume(web)
    shipped = sorted(r["dedup_key"] for r in _of(web.outbound(), "order.shipped"))
    assert shipped == sorted(
        [f"shipped:{first['id']}:TC0000000004", f"shipped:{draft}:TC0000000004"]
    )
    assert len(web.rows("SELECT id FROM consignment")) == 1
