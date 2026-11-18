"""開放 API：建立、查詢、取消官網訂單與 order.accepted／order.cancelled webhook
（子專案 5 Task 8）。"""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core import clock
from tests.erp.developer.helpers import FrozenClock, Receiver
from tests.erp.developer.open_helpers import OpenUser, order_body, verify_erp_signature
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.helpers import SALES_ORDERS
from tests.prod_helpers import TAX_IDS, error

DOC_PREFIX = "/#/developers?error="


@pytest.fixture
def shop(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    return user


def _assert_doc_url(res: object, code: str) -> None:
    error_body = res.json()["error"]  # type: ignore[attr-defined]
    assert error_body["code"] == code
    assert DOC_PREFIX in error_body["doc_url"]
    assert error_body["doc_url"].endswith(f"{DOC_PREFIX}{code}")


def test_create_order_and_accepted_webhook(frozen: FrozenClock, shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    secret = shop.open_hook()
    receiver = Receiver().install()

    res = shop.create_order()
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["external_order_id"] == "W1001"
    assert out["version"] == 1
    assert out["status"] == "awaiting_shipment"
    assert out["status_label"] == "待出貨"
    assert out["backorder"] is False and out["shortages"] == []
    assert out["shipments"] == [] and out["invoice"] is None
    # 回應不含收件人與買方
    assert "陳收件" not in res.text and "0922333444" not in res.text and "林買家" not in res.text

    row = shop.channel_row("W1001")
    assert row["public_version"] == 1
    order = shop.doc(SALES_ORDERS, str(row["sales_order_id"]))
    assert order["status"] == "confirmed"
    assert order["payment_status"] == "paid"
    assert order["payment_note"] == "信用卡"

    shop.dispatch()
    assert len(receiver.requests) == 1
    request = receiver.requests[0]
    verify = verify_erp_signature()
    now = int(frozen.now.timestamp())
    assert verify(request.headers["Erp-Signature"], secret, request.content, now) is True
    body = json.loads(request.content)
    assert body["type"] == "order.accepted"
    assert body["data"] == {
        "order": {
            "external_order_id": "W1001",
            "status": "awaiting_shipment",
            "version": 1,
            "backorder": False,
            "shortages": [],
        }
    }
    raw = request.content.decode("utf-8")
    for pii in ("陳收件", "0922333444", "林買家", "0911222333", "測試路"):
        assert pii not in raw

    # 查詢與第一次的回應相同
    got = shop.api_get("/orders/W1001")
    assert got.status_code == 200
    assert got.json() == out


def test_same_id_same_body_200_diff_409(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    first = shop.create_order(key="order-W1001-a")
    assert first.status_code == 201, first.text
    # 同一個 Idempotency-Key：回放原本的回應
    replay = shop.create_order(key="order-W1001-a")
    assert replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    # 不同的 Idempotency-Key、同一份內容（鍵的順序、數量寫法不同也一樣）
    same = dict(reversed(list(order_body().items())))
    same["lines"] = [{"unit_price_cents": 15000, "quantity": "2", "code": "A001"}]
    again = shop.create_order(same, key="order-W1001-b")
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    rows = shop.rows("SELECT id FROM channel_order WHERE workspace_id = :w", w=shop.company_id)
    assert len(rows) == 1
    orders = shop.rows(
        "SELECT id FROM sal_order WHERE workspace_id = :w AND channel_order_no = 'W1001'",
        w=shop.company_id,
    )
    assert len(orders) == 1

    changed = order_body(
        lines=[{"code": "A001", "quantity": 3, "unit_price_cents": 10000}],
    )
    res = shop.create_order(changed, key="order-W1001-c")
    assert error(res) == (409, "order_conflict")
    assert "W1001" in res.json()["error"]["message"]
    _assert_doc_url(res, "order_conflict")


def test_validation_errors(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=10, price_cents=15000)

    res = shop.create_order(
        order_body(
            lines=[
                {"code": "A001", "quantity": 1, "unit_price_cents": 15000},
                {"code": "X-9", "quantity": 1, "unit_price_cents": 15000},
            ],
            amounts={"items_total": 300, "shipping_fee_buyer": 60, "order_total": 360},
        )
    )
    assert error(res) == (422, "product_unknown")
    assert res.json()["error"]["detail"]["codes"] == ["X-9"]
    _assert_doc_url(res, "product_unknown")
    assert shop.channel_order_ids() == []

    res = shop.create_order(
        order_body(amounts={"items_total": 290, "shipping_fee_buyer": 60, "order_total": 350})
    )
    assert error(res) == (422, "amount_mismatch")
    assert res.json()["error"]["detail"]["computed"]["items_total"] == 300
    _assert_doc_url(res, "amount_mismatch")

    res = shop.create_order(
        order_body(
            lines=[{"code": "A001", "quantity": 1, "unit_price_cents": 1050}],
            amounts={"items_total": 10, "order_total": 10},
        )
    )
    assert error(res) == (422, "amount_not_integer")
    _assert_doc_url(res, "amount_not_integer")

    res = shop.create_order(
        order_body(lines=[{"code": "A001", "quantity": 1.5, "unit_price_cents": 10000}])
    )
    assert error(res) == (422, "quantity_invalid")
    _assert_doc_url(res, "quantity_invalid")

    res = shop.create_order(order_body(payment={"status": "unpaid"}))
    assert error(res) == (422, "payment_unpaid")
    assert res.json()["error"]["message"] == "請在收款後再送單；貨到付款請用 cod"
    _assert_doc_url(res, "payment_unpaid")

    # 超商取貨沒有門市、宅配沒有地址
    res = shop.create_order(order_body(fulfillment={"kind": "seller_cvs"}))
    assert error(res) == (422, "payload_invalid")
    res = shop.create_order(order_body(recipient={"name": "陳收件", "phone": "0922333444"}))
    assert error(res) == (422, "payload_invalid")
    # 錯誤訊息與 detail 不帶送來的值
    assert "陳收件" not in res.text and "0922333444" not in res.text

    # 載具類型照子專案 2 的規則（裁定 R-34）
    res = shop.create_order(order_body(invoice_hint={"carrier_type": "XX"}))
    assert error(res) == (422, "carrier_type_invalid")
    res = shop.create_order(order_body(invoice_hint={"buyer_tax_id": "12345678"}))
    assert error(res) == (422, "tax_id_invalid")

    # 多餘的欄位
    res = shop.create_order(order_body(channel_account_id="x"))
    assert error(res) == (422, "payload_invalid")
    assert "channel_account_id" not in res.text

    # 沒有 Idempotency-Key
    res = shop.api.post(
        "/api/open/v1/orders",
        json=order_body(),
        headers={"Authorization": f"Bearer {shop.token}"},
    )
    assert error(res) == (422, "idempotency_key_required")
    _assert_doc_url(res, "idempotency_key_required")
    assert shop.channel_order_ids() == []


def test_backorder_accepted(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=0, price_cents=15000)
    shop.open_hook()
    receiver = Receiver().install()

    res = shop.create_order()
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["backorder"] is True
    assert out["shortages"][0]["code"] == "A001"
    assert out["shortages"][0]["shortfall"] == "2"
    assert out["status_label"] == "缺貨待補"

    shop.dispatch()
    [body] = receiver.bodies()
    assert body["data"]["order"]["backorder"] is True
    assert body["data"]["order"]["shortages"] == [{"code": "A001", "shortfall": "2"}]

    listed = shop.channel_orders()["items"]
    [item] = [i for i in listed if i["external_order_id"] == "W1001"]
    assert item["status_label"] == "缺貨待補"
    detail = shop.channel_order(item["id"])
    assert detail["status_label"] == "缺貨待補"


def test_cancel_and_already_shipped(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    shop.open_hook()
    receiver = Receiver().install()

    assert shop.create_order().status_code == 201
    res = shop.api_post("/orders/W1001/cancel", {"reason": "買家改變心意"})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["status"] == "cancelled"
    assert out["status_label"] == "已取消"
    assert out["version"] == 2
    row = shop.channel_row("W1001")
    order = shop.doc(SALES_ORDERS, str(row["sales_order_id"]))
    assert order["status"] == "voided"
    # 再取消一次：原樣回傳
    again = shop.api_post("/orders/W1001/cancel", {})
    assert again.status_code == 200 and again.json()["version"] == 2

    shop.dispatch()
    bodies = {b["type"]: b for b in receiver.bodies()}
    assert set(bodies) == {"order.accepted", "order.cancelled"}
    cancelled = bodies["order.cancelled"]["data"]["order"]
    assert cancelled == {
        "external_order_id": "W1001",
        "status": "cancelled",
        "version": 2,
        "reason": "買家改變心意",
    }

    # 已出貨的訂單不能取消
    assert shop.create_order(order_body("W1002")).status_code == 201
    row = shop.channel_row("W1002")
    shop.ship_with_tracking(str(row["sales_order_id"]))
    res = shop.api_post("/orders/W1002/cancel", {})
    assert error(res) == (409, "already_shipped")
    _assert_doc_url(res, "already_shipped")
    assert shop.channel_row("W1002")["status"] != "cancelled"

    # 不存在的訂單
    assert error(shop.api_post("/orders/NOPE/cancel", {})) == (404, "order_missing")


def test_cross_company_order_hidden(
    erp_app: TestClient, prod_engine: Engine, shop: OpenUser
) -> None:
    other = OpenUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_open(tax_id=TAX_IDS[1])
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    other.item("A001", qty_on_hand=10, price_cents=15000)
    assert shop.create_order(order_body("W1001")).status_code == 201
    assert other.create_order(order_body("W1001", note="B 公司")).status_code == 201
    assert other.create_order(order_body("W2002")).status_code == 201

    mine = shop.api_get("/orders/W1001")
    assert mine.status_code == 200
    assert mine.json()["external_order_id"] == "W1001"
    assert mine.json()["created_at"] == clock.iso(shop.channel_row("W1001")["created_at"])
    assert shop.channel_row("W1001")["id"] != other.channel_row("W1001")["id"]

    hidden = shop.api_get("/orders/W2002")
    missing = shop.api_get("/orders/W9999")
    assert error(hidden) == (404, "order_missing")
    assert hidden.json() == missing.json()
    # 清單也只有自己的
    listed = shop.api_get("/orders").json()["items"]
    assert [o["external_order_id"] for o in listed] == ["W1001"]
    # 取消別家的訂單也是 404
    assert error(shop.api_post("/orders/W2002/cancel", {})) == (404, "order_missing")
    assert other.channel_row("W2002")["status"] == "awaiting_shipment"


def test_orders_list_paging(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    for n in range(3):
        assert shop.create_order(order_body(f"W{n}")).status_code == 201
    first = shop.api_get("/orders?limit=2").json()
    assert [o["external_order_id"] for o in first["items"]] == ["W0", "W1"]
    assert first["next_cursor"]
    second = shop.api_get(f"/orders?limit=2&cursor={first['next_cursor']}").json()
    assert [o["external_order_id"] for o in second["items"]] == ["W2"]
    assert second["next_cursor"] is None
    assert error(shop.api_get("/orders?cursor=bad")) == (422, "query_invalid")
    assert error(shop.api_get("/orders?updated_since=yesterday")) == (422, "query_invalid")
    future = shop.api_get("/orders?updated_since=2999-01-01T00:00:00%2B08:00").json()
    assert future["items"] == []


def test_channels_module_off_and_scope(shop: OpenUser) -> None:
    reader = shop.new_key(["orders:read"])
    res = shop.create_order(token=reader)
    assert error(res) == (403, "scope_missing")
    _assert_doc_url(res, "scope_missing")
    bad = shop.api_get("/orders/W1001", token="erp_live_nope")
    assert error(bad) == (401, "api_key_invalid")
    _assert_doc_url(bad, "api_key_invalid")
    # 公司關閉通路模組：讀寫都 403 module_disabled
    with shop.engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'channels') WHERE id = :c"),
            {"c": shop.company_id},
        )
    assert error(shop.api_get("/orders/W1001")) == (403, "module_disabled")
    assert error(shop.create_order()) == (403, "module_disabled")
