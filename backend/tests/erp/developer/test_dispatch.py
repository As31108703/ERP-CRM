"""官網 webhook 分派（`channels.dispatch`，子專案 5 Task 8）：出貨、發票、作廢、註銷重開的通知，
平台訂單不通知，同一個事件重讀不重複發布。"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.channels import dispatch
from tests.erp.developer.helpers import Receiver
from tests.erp.developer.open_helpers import OpenUser, order_body
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.prod_helpers import error


@pytest.fixture
def shop(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=10, price_cents=15000)
    return user


def _of(bodies: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [b for b in bodies if b["type"] == kind]


def _invoice_id(shop: OpenUser, shipment_id: str) -> str:
    [row] = shop.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment_id)
    return str(shop.invoice_of(int(row["sale_request_id"]))["id"])


def test_shipped_delivered_invoice_webhooks(shop: OpenUser) -> None:
    shop.open_hook()
    receiver = Receiver().install()
    assert shop.create_order().status_code == 201
    shop.dispatch()

    row = shop.channel_row("W1001")
    shipment = shop.ship_with_tracking(str(row["sales_order_id"]), "TC0000000001")
    shop.dispatch()
    [shipped] = _of(receiver.bodies(), "order.shipped")
    assert shipped["data"]["shipment"] == {
        "carrier": "tcat",
        "tracking_number": "TC0000000001",
        "cvs_payment_no": None,
        "shipped_on": shipped["data"]["shipment"]["shipped_on"],
    }
    assert shipped["data"]["order"]["status"] == "shipped"

    # 子專案 4 的模擬加值中心開立發票
    shop.run_jobs()
    shop.dispatch()
    invoice_id = _invoice_id(shop, shipment)
    number = shop.invoice(invoice_id)["number"]
    [issued] = _of(receiver.bodies(), "invoice.issued")
    assert issued["data"]["invoice"]["number"] == number
    assert issued["data"]["invoice"]["total_amount"] == 360
    assert issued["data"]["order"]["external_order_id"] == "W1001"

    versions = [
        b["data"]["order"]["version"]
        for b in receiver.bodies()
        if b["type"] in ("order.accepted", "order.shipped", "invoice.issued")
    ]
    assert versions == sorted(versions) and len(set(versions)) == 3

    # 子專案 4 開折讓（`allowance.issued` 只帶發票 id，經 invoice_ref 找到訂單）
    res = shop.manual_allowance(invoice_id, 150)
    assert res.status_code == 200, res.text
    shop.run_jobs()
    shop.dispatch()
    [allowance] = _of(receiver.bodies(), "allowance.issued")
    assert allowance["data"]["order"]["external_order_id"] == "W1001"
    assert allowance["data"]["allowance"]["invoice_number"] == number
    assert allowance["data"]["allowance"]["number"]
    assert (
        allowance["data"]["allowance"]["amount"] + allowance["data"]["allowance"]["tax_amount"]
        == 150
    )
    last = allowance["data"]["order"]["version"]
    assert last > max(versions)

    # 查詢與最後一次通知的版本相同；出貨與發票都看得到
    got = shop.api_get("/orders/W1001").json()
    assert got["version"] == last
    assert got["status"] == "shipped"
    assert got["shipments"][0]["tracking_number"] == "TC0000000001"
    assert got["invoice"]["number"] == number

    # 通知內容沒有個資
    raw = b"".join(r.content for r in receiver.requests).decode("utf-8")
    for pii in ("陳收件", "0922333444", "林買家", "0911222333", "測試路"):
        assert pii not in raw


def test_full_return_voids_invoice(shop: OpenUser) -> None:
    """整張退回：發票作廢，`invoice.voided` 經 invoice_ref 找到官網訂單。"""
    shop.open_hook()
    receiver = Receiver().install()
    body = order_body(amounts={"items_total": 300, "order_total": 300})
    assert shop.create_order(body).status_code == 201
    row = shop.channel_row("W1001")
    shipment = shop.ship_with_tracking(str(row["sales_order_id"]))
    shop.run_jobs()
    invoice_id = _invoice_id(shop, shipment)
    number = shop.invoice(invoice_id)["number"]
    shop.return_shipment(shipment, "2")
    shop.run_jobs()
    shop.dispatch()
    assert shop.invoice(invoice_id)["status"] == "voided"
    [voided] = _of(receiver.bodies(), "invoice.voided")
    assert voided["data"]["invoice"]["number"] == number
    assert voided["data"]["invoice"]["voided_on"]
    assert voided["data"]["order"]["external_order_id"] == "W1001"
    [issued] = _of(receiver.bodies(), "invoice.issued")
    assert voided["data"]["order"]["version"] > issued["data"]["order"]["version"]


def test_cancel_reissue_notifies_void_then_issue(shop: OpenUser) -> None:
    shop.open_hook()
    receiver = Receiver().install()
    assert shop.create_order().status_code == 201
    row = shop.channel_row("W1001")
    shipment = shop.ship_with_tracking(str(row["sales_order_id"]))
    shop.run_jobs()
    shop.dispatch()
    invoice_id = _invoice_id(shop, shipment)
    old_number = shop.invoice(invoice_id)["number"]
    res = shop.cancel_reissue(invoice_id, {"reason": "品名打錯", "corrections": {}})
    assert res.status_code == 200, res.text
    shop.run_jobs()
    shop.dispatch()
    [voided] = _of(receiver.bodies(), "invoice.voided")
    assert voided["data"]["invoice"]["number"] == old_number
    assert voided["data"]["invoice"]["reason"] == "註銷重開"
    issued = _of(receiver.bodies(), "invoice.issued")
    assert len(issued) == 2
    assert issued[-1]["data"]["invoice"]["number"] != old_number


def test_platform_orders_never_webhooked(shop: OpenUser) -> None:
    shop.open_hook()
    receiver = Receiver().install()
    shop.channel_account("shopee", "蝦皮賣場")
    shop.item("A002", qty_on_hand=10, price_cents=10000)
    shop.ingest(shop.unified())
    [row] = shop.rows(
        "SELECT sales_order_id FROM channel_order WHERE workspace_id = :w",
        w=shop.company_id,
    )
    assert row["sales_order_id"] is not None
    shop.ship_with_tracking(str(row["sales_order_id"]))
    shop.run_jobs()
    shop.dispatch()
    assert shop.outbound() == []
    assert receiver.requests == []
    # 讀取方照常推進，沒有失敗紀錄
    failures = shop.rows("SELECT * FROM evt_consumer_failure WHERE consumer = :n", n=dispatch.NAME)
    assert failures == []


def test_dispatch_idempotent(shop: OpenUser) -> None:
    shop.open_hook()
    Receiver().install()
    assert shop.create_order().status_code == 201
    shop.dispatch()
    assert len(shop.outbound()) == 1
    deliveries = shop.rows(
        "SELECT * FROM webhook_delivery WHERE workspace_id = :w", w=shop.company_id
    )
    assert len(deliveries) == 1
    # 游標倒回：同一個事件再讀一次
    with shop.engine.begin() as conn:
        conn.execute(
            text("UPDATE evt_consumer_cursor SET last_seq = 0 WHERE consumer = :n"),
            {"n": dispatch.NAME},
        )
    assert shop.dispatch() >= 1
    assert len(shop.outbound()) == 1
    deliveries = shop.rows(
        "SELECT * FROM webhook_delivery WHERE workspace_id = :w", w=shop.company_id
    )
    assert len(deliveries) == 1
    assert shop.channel_row("W1001")["public_version"] == 1


def test_erp_void_notifies_cancelled(shop: OpenUser) -> None:
    """在本系統作廢官網訂單的銷售訂單：官網收到 order.cancelled，版本加 1。"""
    shop.open_hook()
    receiver = Receiver().install()
    assert shop.create_order(order_body("W5")).status_code == 201
    row = shop.channel_row("W5")
    res = shop.verb(
        "/api/v1/sales/sales-orders", str(row["sales_order_id"]), "void", {"reason": "缺料"}
    )
    assert res.status_code == 200, res.text
    shop.dispatch()
    [cancelled] = _of(receiver.bodies(), "order.cancelled")
    assert cancelled["data"]["order"] == {
        "external_order_id": "W5",
        "status": "cancelled",
        "version": 2,
        "reason": "缺料",
    }
    got = shop.api_get("/orders/W5").json()
    assert (got["status"], got["version"]) == ("cancelled", 2)
    # 已取消的訂單再取消：原樣回傳
    again = shop.api_post("/orders/W5/cancel", {})
    assert again.status_code == 200 and again.json()["version"] == 2
    assert error(shop.api_post("/orders/NOPE/cancel", {})) == (404, "order_missing")
