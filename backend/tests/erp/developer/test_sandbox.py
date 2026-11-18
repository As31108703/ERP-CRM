"""沙盒：模擬模式的開放 API、模擬出貨與發票事件、模擬選店（子專案 5 Task 12）。"""

import json
import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, text

from src.core import clock
from src.modules.developer.webhooks import WEBHOOK_EVENTS
from src.modules.workspace.retention import run_purge
from tests.conftest import TEST_SECRET_KEY
from tests.erp.developer.helpers import DEV, FrozenClock, Receiver, rows, run_jobs
from tests.erp.developer.open_helpers import (
    ALL_SCOPES,
    OPEN,
    OpenUser,
    order_body,
    verify_erp_signature,
)
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.helpers import ApiClient, stocked_product
from tests.prod_helpers import error

HOOK = "http://hooks.example.com/erp/webhook"
RETURN_HOST = "shop.example.com"


class Sandbox:
    """模擬工作區（零售範本以外的通用範本）的開發者：沙盒金鑰、webhook 端點與開放 API。"""

    def __init__(self, client: TestClient, engine: Engine) -> None:
        self.ui = ApiClient(client)
        self.engine = engine
        self.settings = client.app.state.settings  # type: ignore[attr-defined]
        self.ui.setup()
        # 有庫存的商品（T-001，5 件）；範本的示範商品庫存是 0
        self.product_id = stocked_product(self.ui, [(5, 100)])
        self.token = self.new_key(ALL_SCOPES, hosts=[RETURN_HOST])
        # 開放 API 的用戶端：沒有工作區的 cookie
        self.api = TestClient(client.app, base_url="http://testserver")

    def new_key(self, scopes: list[str], hosts: list[str] | None = None) -> str:
        body: dict[str, Any] = {"name": "沙盒官網", "scopes": scopes}
        if hosts is not None:
            body["return_url_hosts"] = hosts
        res = self.ui.mutate("POST", f"{DEV}/keys", body)
        assert res.status_code == 200, res.text
        return str(res.json()["reveal"]["key"])

    def hook(self) -> str:
        res = self.ui.mutate(
            "POST", f"{DEV}/webhooks", {"url": HOOK, "events": list(WEBHOOK_EVENTS)}
        )
        assert res.status_code == 200, res.text
        return str(res.json()["reveal"]["secret"])

    def workspace_id(self) -> str:
        return str(rows(self.engine, "SELECT id FROM workspace")[0]["id"])

    def post(self, path: str, body: dict[str, Any], *, token: str | None = None) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {token or self.token}",
            "Idempotency-Key": uuid.uuid4().hex,
        }
        return self.api.post(f"{OPEN}{path}", json=body, headers=headers)

    def get(self, path: str, *, token: str | None = None) -> httpx.Response:
        return self.api.get(
            f"{OPEN}{path}", headers={"Authorization": f"Bearer {token or self.token}"}
        )

    def order(self, external_order_id: str = "W1001", **overrides: Any) -> dict[str, Any]:
        body = order_body(external_order_id, **overrides)
        body["lines"] = [{"code": "t-001", "quantity": 2, "unit_price_cents": 15000}]
        return body

    def simulate(self, external_order_id: str, event: str, **extra: Any) -> httpx.Response:
        return self.post(f"/sandbox/orders/{external_order_id}/simulate", {"event": event, **extra})

    def run_jobs(self) -> int:
        return run_jobs(self.engine, self.settings)

    def counts(self) -> dict[str, Any]:
        """模擬工作區不能被沙盒改到的資料。"""
        return {
            "products": rows(self.engine, "SELECT id, on_hand, reserved FROM product ORDER BY id"),
            "history": rows(self.engine, "SELECT count(*) AS n FROM history")[0]["n"],
            "seq": rows(self.engine, "SELECT seq FROM workspace")[0]["seq"],
            # 快照的 version 是 session 的版本：沙盒寫入照裁定 I-1 遞增，讓開著的畫面重新讀取
            "snapshot": {k: v for k, v in self.ui.snapshot().items() if k != "version"},
        }


@pytest.fixture
def sandbox(make_client: Callable[..., TestClient], db_engine: Engine) -> Sandbox:
    return Sandbox(make_client(secret_key=SecretStr(TEST_SECRET_KEY)), db_engine)


@pytest.fixture
def shop(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    return user


def _flow(sb: Sandbox) -> list[dict[str, Any]]:
    """建單 → 模擬出貨 → 開立發票 → 送達；回傳每一步的回應本文。"""
    outs = []
    res = sb.post("/orders", sb.order())
    assert res.status_code == 201, res.text
    outs.append(res.json())
    for event in ("shipped", "invoice_issued", "delivered"):
        res = sb.simulate("W1001", event)
        assert res.status_code == 200, res.text
        outs.append(res.json())
    return outs


def test_full_website_flow_in_simulation(frozen: FrozenClock, sandbox: Sandbox) -> None:
    secret = sandbox.hook()
    receiver = Receiver().install()
    seen_before = rows(sandbox.engine, "SELECT last_seen_at FROM workspace_session")

    res = sandbox.post("/orders", sandbox.order())
    assert res.status_code == 201, res.text
    created = res.json()
    assert created["status"] == "awaiting_shipment" and created["status_label"] == "待出貨"
    assert created["version"] == 1
    assert created["backorder"] is False and created["shortages"] == []
    assert created["shipments"] == [] and created["invoice"] is None
    assert "陳收件" not in res.text and "林買家" not in res.text
    # 重送同一張訂單（鍵順序不同）：200、同一張
    again = sandbox.post("/orders", dict(reversed(list(sandbox.order().items()))))
    assert again.status_code == 200 and again.json()["version"] == 1

    sandbox.run_jobs()
    [accepted] = receiver.bodies()
    assert accepted["type"] == "order.accepted"
    assert accepted["data"] == {
        "order": {
            "external_order_id": "W1001",
            "status": "awaiting_shipment",
            "version": 1,
            "backorder": False,
            "shortages": [],
        }
    }
    verify = verify_erp_signature()
    first = receiver.requests[0]
    assert verify(
        first.headers["Erp-Signature"], secret, first.content, int(frozen.now.timestamp())
    )

    shipped = sandbox.simulate("W1001", "shipped")
    assert shipped.status_code == 200, shipped.text
    assert shipped.json()["version"] == 2 and shipped.json()["status"] == "shipped"
    issued = sandbox.simulate("W1001", "invoice_issued")
    assert issued.status_code == 200, issued.text
    delivered = sandbox.simulate("W1001", "delivered")
    assert delivered.status_code == 200, delivered.text
    sandbox.run_jobs()

    bodies = receiver.bodies()
    assert [b["type"] for b in bodies] == [
        "order.accepted",
        "order.shipped",
        "invoice.issued",
        "order.delivered",
    ]
    assert [b["data"]["order"]["version"] for b in bodies] == [1, 2, 3, 4]
    shipment = bodies[1]["data"]["shipment"]
    assert shipment["carrier"] == "tcat"
    assert re.fullmatch(r"SBX[0-9]{10}", shipment["tracking_number"])
    invoice = bodies[2]["data"]["invoice"]
    assert invoice["number"] == "ZZ00000000"
    assert invoice["simulated"] is True
    assert invoice["total_amount"] == 360
    assert bodies[3]["data"]["order"]["status"] == "delivered"
    for request in receiver.requests:
        raw = request.content.decode("utf-8")
        for pii in ("陳收件", "0922333444", "林買家", "測試路"):
            assert pii not in raw

    got = sandbox.get("/orders/W1001").json()
    assert got["version"] == 4 and got["status"] == "delivered"
    assert got["shipments"][0]["tracking_number"] == shipment["tracking_number"]
    assert got["invoice"]["number"] == "ZZ00000000"
    listed = sandbox.get("/orders").json()
    assert [o["external_order_id"] for o in listed["items"]] == ["W1001"]
    assert error(sandbox.get("/orders/NOPE")) == (404, "order_missing")

    # 補查事件：與 webhook 相同的內容（剛發生的事件 60 秒後才列出）
    assert sandbox.get("/events").json()["items"] == []
    frozen.advance(seconds=61)
    events = sandbox.get("/events").json()["items"]
    # 時鐘凍結時同一毫秒的事件 id 依隨機部分排序：以 id 對照
    assert {e["id"]: e for e in events} == {b["id"]: b for b in bodies}

    # 商品與可賣量讀模擬工作區
    products = sandbox.get("/products?code=T-001").json()["items"]
    assert products == [
        {
            "code": "T-001",
            "name": "測試商品",
            "unit": "個",
            "unit_price_cents": 900,
            "tax_type": "taxable",
        }
    ]
    stock = sandbox.get("/inventory?code=t-001").json()
    assert stock == {
        "items": [{"code": "T-001", "available": "5", "warehouse_code": None}],
        "next_cursor": None,
    }
    page = sandbox.get("/products?limit=1").json()
    assert len(page["items"]) == 1 and page["next_cursor"] is not None
    assert error(sandbox.get("/inventory?warehouse_code=W1")) == (422, "warehouse_unknown")

    # 沙盒 API 呼叫不延長工作區的閒置期限（只有瀏覽器操作會）
    assert rows(sandbox.engine, "SELECT last_seen_at FROM workspace_session") == seen_before
    # 開發者頁的摘要算沙盒訂單
    summary = sandbox.ui.get(f"{DEV}/summary").json()
    assert summary["orders_24h"] == 1 and summary["last_order_at"] is not None


def test_backorder_and_cancel(sandbox: Sandbox) -> None:
    sample = next(p for p in sandbox.ui.snapshot()["products"] if p["on_hand"] == 0)
    body = order_body("W2001")
    body["lines"] = [{"code": sample["sku"], "quantity": "1.5", "unit_price_cents": 20000}]
    body["amounts"] = {"items_total": 300, "shipping_fee_buyer": 60, "order_total": 360}
    res = sandbox.post("/orders", body)
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["backorder"] is True and out["status_label"] == "缺貨待補"
    assert out["shortages"] == [{"code": sample["sku"], "shortfall": "1.5"}]

    cancelled = sandbox.post("/orders/W2001/cancel", {"reason": "買家改單"})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled" and cancelled.json()["version"] == 2
    # 已取消再取消：原樣
    assert sandbox.post("/orders/W2001/cancel", {}).json()["version"] == 2
    data = [
        r["payload"]
        for r in rows(
            sandbox.engine, "SELECT payload FROM outbound_event WHERE type = 'order.cancelled'"
        )
    ]
    assert data == [
        {
            "order": {
                "external_order_id": "W2001",
                "status": "cancelled",
                "version": 2,
                "reason": "買家改單",
            }
        }
    ]
    assert error(sandbox.simulate("W2001", "invoice_issued")) == (409, "sandbox_transition")


def test_simulation_data_untouched(sandbox: Sandbox) -> None:
    sandbox.hook()
    Receiver().install()
    before = sandbox.counts()
    _flow(sandbox)
    res = sandbox.post("/orders", sandbox.order("W1002"))
    assert res.status_code == 201, res.text
    assert sandbox.post("/orders/W1002/cancel", {}).status_code == 200
    sandbox.run_jobs()
    assert sandbox.counts() == before
    assert rows(sandbox.engine, "SELECT count(*) AS n FROM dev_sandbox_order")[0]["n"] == 2


def test_transition_rules(sandbox: Sandbox) -> None:
    assert sandbox.post("/orders", sandbox.order()).status_code == 201
    res = sandbox.simulate("W1001", "delivered")
    assert error(res) == (409, "sandbox_transition")
    problem = res.json()["error"]
    assert problem["detail"] == {
        "status": "awaiting_shipment",
        "allowed": ["shipped", "invoice_issued"],
    }
    assert "待出貨" in problem["message"]
    assert problem["doc_url"].endswith("/#/developers?error=sandbox_transition")
    assert error(sandbox.simulate("W1001", "returned")) == (409, "sandbox_transition")
    assert sandbox.simulate("W1001", "invoice_issued").status_code == 200
    second = sandbox.simulate("W1001", "invoice_issued")
    assert error(second) == (409, "sandbox_transition")
    assert second.json()["error"]["detail"]["allowed"] == ["shipped"]

    # 指定物流業者與單號；出貨後不能取消
    shipped = sandbox.simulate("W1001", "shipped", carrier="hct", tracking_number="HCT123")
    assert shipped.status_code == 200, shipped.text
    assert shipped.json()["shipments"][0]["carrier"] == "hct"
    assert error(sandbox.post("/orders/W1001/cancel", {})) == (409, "already_shipped")
    # 退回與正式相同：狀態維持已出貨，版本加 1、發 order.returned；只能一次，退回後不能送達
    returned = sandbox.simulate("W1001", "returned")
    assert returned.status_code == 200, returned.text
    assert returned.json()["status"] == "shipped" and returned.json()["version"] == 4
    assert sandbox.get("/orders/W1001").json()["version"] == 4
    again = sandbox.simulate("W1001", "returned")
    assert error(again) == (409, "sandbox_transition")
    assert again.json()["error"]["detail"] == {"status": "shipped", "allowed": []}
    assert error(sandbox.simulate("W1001", "delivered")) == (409, "sandbox_transition")
    [event] = rows(
        sandbox.engine, "SELECT payload FROM outbound_event WHERE type = 'order.returned'"
    )
    assert event["payload"]["order"] == {
        "external_order_id": "W1001",
        "status": "shipped",
        "version": 4,
    }
    assert event["payload"]["shipment"]["tracking_number"] == "HCT123"

    # 同一個工作區的模擬發票號碼依序
    assert sandbox.post("/orders", sandbox.order("W1003")).status_code == 201
    third = sandbox.simulate("W1003", "invoice_issued").json()
    assert third["invoice"]["number"] == "ZZ00000001"

    assert error(sandbox.simulate("W1003", "teleport")) == (422, "payload_invalid")
    assert error(sandbox.simulate("W1003", "delivered", carrier="tcat")) == (
        409,
        "sandbox_transition",
    )
    assert error(sandbox.simulate("NOPE", "shipped")) == (404, "order_missing")


def test_same_errors_as_production(sandbox: Sandbox, shop: OpenUser) -> None:
    shop.item("T-001", qty_on_hand=10, price_cents=15000)
    bad_amounts = sandbox.order(
        amounts={"items_total": 299, "shipping_fee_buyer": 60, "order_total": 359}
    )
    unknown = sandbox.order(
        "W9", lines=[{"code": "NOPE-1", "quantity": 1, "unit_price_cents": 15000}]
    )
    unknown["amounts"] = {"items_total": 150, "shipping_fee_buyer": 60, "order_total": 210}
    missing = sandbox.order("W8")
    del missing["payment"]
    unpaid = sandbox.order("W7", payment={"status": "unpaid"})
    float_qty = sandbox.order("W6")
    float_qty["lines"][0]["quantity"] = 2.0
    for body in (bad_amounts, unknown, missing, unpaid, float_qty):
        # sandbox.order() 用小寫 t-001，兩邊都以 normalize_code 比對
        prod = shop.create_order(body)
        sand = sandbox.post("/orders", body)
        assert sand.status_code == prod.status_code, (sand.text, prod.text)
        p_err, s_err = prod.json()["error"], sand.json()["error"]
        assert s_err["code"] == p_err["code"]
        assert set(s_err.get("detail") or {}) == set(p_err.get("detail") or {})
        assert s_err["message"] == p_err["message"]
    assert error(sandbox.post("/orders", bad_amounts)) == (422, "amount_mismatch")


def test_live_key_rejected_and_simulate_404_in_production(sandbox: Sandbox, shop: OpenUser) -> None:
    res = sandbox.post("/orders", sandbox.order(), token=shop.token)
    assert error(res) == (401, "api_key_wrong_environment")
    assert "正式環境的金鑰" in res.json()["error"]["message"]
    assert error(sandbox.get("/orders", token=shop.token)) == (401, "api_key_wrong_environment")
    # 沙盒金鑰在正式環境
    assert error(shop.create_order(token=sandbox.token)) == (401, "api_key_wrong_environment")

    # 正式模式沒有沙盒路由：與不存在的路徑相同
    prod = shop.api_post("/sandbox/orders/W1001/simulate", {"event": "shipped"})
    assert error(prod) == (404, "not_found")
    assert error(shop.api.get(f"{OPEN}/sandbox/cvs-map/abc")) == (404, "not_found")
    doc = shop.api.get(f"{OPEN}/openapi.json").json()
    assert not any(p.startswith("/sandbox") for p in doc["paths"])
    sim_doc = sandbox.api.get(f"{OPEN}/openapi.json").json()
    assert "/sandbox/orders/{external_order_id}/simulate" in sim_doc["paths"]
    assert "SimulateIn" in sim_doc["components"]["schemas"]
    codes = {e["code"] for e in sandbox.api.get(f"{OPEN}/errors").json()}
    assert {"sandbox_transition", "return_url_not_allowed", "cvs_session_expired"} <= codes


def test_sandbox_data_purged_with_workspace(sandbox: Sandbox) -> None:
    sandbox.hook()
    Receiver().install()
    _flow(sandbox)
    sandbox.run_jobs()
    res = sandbox.post(
        "/cvs-map-sessions", {"sub_type": "UNIMARTC2C", "return_url": f"https://{RETURN_HOST}/cvs"}
    )
    assert res.status_code == 201, res.text
    workspace_id = sandbox.workspace_id()
    tables = (
        "api_key",
        "webhook_endpoint",
        "outbound_event",
        "webhook_delivery",
        "dev_sandbox_order",
        "dev_sandbox_cvs_session",
    )
    for table in tables:
        n = rows(
            sandbox.engine,
            f"SELECT count(*) AS n FROM {table} WHERE workspace_id = :w",
            w=workspace_id,
        )
        assert n[0]["n"] > 0, table
    receipts = "SELECT count(*) AS n FROM receipt WHERE company_id = :w AND api_key_id IS NOT NULL"
    assert rows(sandbox.engine, receipts, w=workspace_id)[0]["n"] > 0

    later = clock.utcnow() + timedelta(hours=73)
    assert run_purge(sandbox.engine, later, public_demo=True) >= 1
    assert (
        rows(sandbox.engine, "SELECT count(*) AS n FROM workspace WHERE id = :w", w=workspace_id)[
            0
        ]["n"]
        == 0
    )
    for table in tables:
        n = rows(
            sandbox.engine,
            f"SELECT count(*) AS n FROM {table} WHERE workspace_id = :w",
            w=workspace_id,
        )
        assert n[0]["n"] == 0, table
    assert rows(sandbox.engine, receipts, w=workspace_id)[0]["n"] == 0
    # 工作區清除後金鑰一起失效
    assert error(sandbox.get("/orders")) == (401, "api_key_invalid")


def test_cvs_map_page_and_return_host(sandbox: Sandbox) -> None:
    body = {"sub_type": "FAMIC2C", "return_url": "https://evil.example.com/cvs"}
    res = sandbox.post("/cvs-map-sessions", body)
    assert error(res) == (422, "return_url_not_allowed")
    for bad in ("javascript:alert(1)", f"https://user@{RETURN_HOST}/x", f"ftp://{RETURN_HOST}/x"):
        assert error(sandbox.post("/cvs-map-sessions", {**body, "return_url": bad})) == (
            422,
            "return_url_not_allowed",
        )
    assert error(sandbox.post("/cvs-map-sessions", {**body, "sub_type": "SEVEN"})) == (
        422,
        "payload_invalid",
    )
    no_scope = sandbox.new_key(["orders:write"], hosts=[RETURN_HOST])
    res = sandbox.post(
        "/cvs-map-sessions", {**body, "return_url": f"https://{RETURN_HOST}/c"}, token=no_scope
    )
    assert error(res) == (403, "scope_missing")

    res = sandbox.post(
        "/cvs-map-sessions",
        {**body, "return_url": "https://SHOP.example.com/cvs?cart=7&flag&q=a%20b#/shipping"},
    )
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["url"].startswith(f"http://testserver{OPEN}/sandbox/cvs-map/")
    assert set(out) == {"url", "expires_at"}
    path = out["url"].removeprefix("http://testserver")

    page = sandbox.api.get(path)
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "沙盒測試門市一" in page.text and "沙盒測試門市三" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert "<script" not in page.text and "src=" not in page.text and "http" not in page.text
    # 權杖不寫進頁面
    assert path.rsplit("/", 1)[1] not in page.text

    bad = sandbox.api.post(
        path, content=b"store=9", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert bad.status_code == 422

    chosen = sandbox.api.post(
        path,
        content=b"store=2",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert chosen.status_code == 302
    location = chosen.headers["location"]
    target = httpx.URL(location)
    assert target.host == "shop.example.com" and target.path == "/cvs"
    # 原本的 query 不重新編碼、fragment 保留
    assert location.startswith("https://SHOP.example.com/cvs?cart=7&flag&q=a%20b&store_id=")
    assert location.endswith("#/shipping")
    params = dict(target.params)
    assert params["cart"] == "7"
    assert params["store_id"] == "SBX002" and params["store_name"] == "沙盒測試門市二"
    assert params["brand"] == "FAMIC2C" and params["store_address"]
    stored = rows(sandbox.engine, "SELECT id, store FROM dev_sandbox_cvs_session")[0]
    assert params["session"] == str(stored["id"])
    assert stored["store"]["store_id"] == "SBX002"
    assert "store_id=" in location and "session=" in location

    for again in (
        sandbox.api.get(path),
        sandbox.api.post(path, content=b"store=1", follow_redirects=False),
        sandbox.api.get(f"{OPEN}/sandbox/cvs-map/not-a-token"),
    ):
        assert again.status_code == 410
        assert "這個選店連結已經過期，請回到原網站重新選擇" in again.text
        assert "cvs_session_expired" in again.text

    # 30 分鐘後過期
    res = sandbox.post("/cvs-map-sessions", {**body, "return_url": f"https://{RETURN_HOST}/c"})
    path = res.json()["url"].removeprefix("http://testserver")
    with sandbox.engine.begin() as conn:
        conn.execute(
            text("UPDATE dev_sandbox_cvs_session SET expires_at = now() - interval '1 second'")
        )
    assert sandbox.api.get(path).status_code == 410


def test_cvs_map_revoked_key(sandbox: Sandbox) -> None:
    """撤銷金鑰後，它建立的選店連結立即失效（不必等 30 分鐘）。"""
    body = {"sub_type": "UNIMARTC2C", "return_url": f"https://{RETURN_HOST}/cvs"}
    res = sandbox.post("/cvs-map-sessions", body)
    assert res.status_code == 201, res.text
    path = res.json()["url"].removeprefix("http://testserver")
    assert sandbox.api.get(path).status_code == 200
    key_id = rows(sandbox.engine, "SELECT api_key_id FROM dev_sandbox_cvs_session")[0]["api_key_id"]
    revoked = sandbox.ui.mutate("POST", f"{DEV}/keys/{key_id}/revoke", {})
    assert revoked.status_code == 200, revoked.text
    assert sandbox.api.get(path).status_code == 410
    chosen = sandbox.api.post(path, content=b"store=1", follow_redirects=False)
    assert chosen.status_code == 410
    assert rows(sandbox.engine, "SELECT used_at FROM dev_sandbox_cvs_session")[0]["used_at"] is None


def test_duplicate_codes_listed_once(sandbox: Sandbox) -> None:
    """正規化後相同的商品編號：商品、可賣量與下單都只看最早建立的那一筆。"""
    with sandbox.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO product (workspace_id, id, sku, name, price_minor, cost_minor, "
                "on_hand, reserved) SELECT workspace_id, gen_random_uuid(), 't-001', '重複', "
                "1, 1, 99, 0 FROM product WHERE sku = 'T-001'"
            )
        )
    products = sandbox.get("/products?code=T-001").json()["items"]
    assert [p["name"] for p in products] == ["測試商品"]
    stock = sandbox.get("/inventory").json()["items"]
    assert [i["available"] for i in stock if i["code"].casefold() == "t-001"] == ["5"]
    every = sandbox.get("/products").json()["items"]
    assert sum(1 for p in every if p["code"].casefold() == "t-001") == 1
    # 分頁時重複的那一筆也不會出現在後面的頁
    codes: list[str] = []
    cursor = ""
    while True:
        page = sandbox.get(f"/products?limit=1{cursor}").json()
        codes += [p["code"] for p in page["items"]]
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert sum(1 for c in codes if c.casefold() == "t-001") == 1


def test_record_limit(make_client: Callable[..., TestClient], db_engine: Engine) -> None:
    sb = Sandbox(make_client(secret_key=SecretStr(TEST_SECRET_KEY), record_limit=2), db_engine)
    for n in (1, 2):
        assert sb.post("/orders", sb.order(f"W{n}")).status_code == 201
    res = sb.post("/orders", sb.order("W3"))
    assert error(res) == (422, "record_limit")
    assert rows(db_engine, "SELECT count(*) AS n FROM dev_sandbox_order")[0]["n"] == 2
    assert rows(db_engine, "SELECT count(*) AS n FROM outbound_event")[0]["n"] == 2
    # 同一張的重送不受上限影響
    assert sb.post("/orders", sb.order("W1")).status_code == 200
    assert json.loads(res.text)["error"]["doc_url"].endswith("record_limit")
