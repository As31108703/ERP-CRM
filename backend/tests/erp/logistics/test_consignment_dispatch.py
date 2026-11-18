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
