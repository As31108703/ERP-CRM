"""官網測試替身（`developer.website_stub`，子專案 5 Task 18）：以設定的密鑰驗簽章、依路徑分開記錄，
匯入時不啟動任何服務（裁定 R-28）；正式程式真的送出的 webhook 在替身上驗得過。"""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.developer import signing, website_stub
from tests.erp.developer.helpers import Receiver
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401

PATH = "/hooks/e2e-1"


def _post(stub: TestClient, path: str, secret: str, body: dict, event_type: str = "order.accepted"):
    raw = json.dumps(body).encode()
    header = signing.signature_header(int(time.time()), [secret], raw)
    headers = {"Erp-Signature": header, "Erp-Event-Id": "evt_1", "Erp-Event-Type": event_type}
    return stub.post(path, content=raw, headers=headers)


def test_verifies_with_path_secret_and_filters():
    stub = TestClient(website_stub.create_app())
    assert stub.get("/health").json() == {"ok": True}
    assert stub.post("/__stub/secret", json={"path": PATH, "secret": "whsec_a"}).json() == {
        "path": PATH
    }
    assert stub.post("/__stub/secret", json={"path": "/x", "secret": "s"}).status_code == 422
    assert stub.post("/__stub/secret", json={"path": "/hooks/x", "secret": ""}).status_code == 422

    body = {"type": "order.accepted", "data": {"order": {"external_order_id": "W1"}}}
    assert _post(stub, PATH, "whsec_a", body).status_code == 200
    # 密鑰不對：照樣回 200，但記成沒驗過
    assert _post(stub, PATH, "whsec_wrong", body).status_code == 200
    # 沒有設定密鑰的路徑（也沒有預設密鑰）：沒驗過
    assert _post(stub, "/hooks/other", "whsec_a", body).status_code == 200

    mine = stub.get("/received", params={"path": PATH}).json()
    assert [(e["type"], e["verified"], e["event_id"]) for e in mine] == [
        ("order.accepted", True, "evt_1"),
        ("order.accepted", False, "evt_1"),
    ]
    assert mine[0]["data"] == {"order": {"external_order_id": "W1"}}
    assert len(stub.get("/received").json()) == 3

    stub.post("/__stub/reset")
    assert stub.get("/received").json() == []


def test_default_secret():
    stub = TestClient(website_stub.create_app("whsec_default"))
    _post(stub, "/hooks/any", "whsec_default", {"data": {}})
    assert [e["verified"] for e in stub.get("/received").json()] == [True]


def test_import_safe():
    """匯入模組不啟動服務；只有 `main()` 會呼叫 uvicorn。"""
    assert callable(website_stub.main)
    assert not hasattr(website_stub, "app")


@pytest.fixture
def shop(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=10, price_cents=15000)
    return user


def test_real_delivery_verifies_on_stub(shop: OpenUser):
    """正式程式送出的 `order.accepted`（真的簽章與本文）轉給替身，替身驗得過。"""
    stub = TestClient(website_stub.create_app())
    url = "https://hooks.example.com/hooks/real"
    secret = shop.open_hook(url)
    stub.post("/__stub/secret", json={"path": "/hooks/real", "secret": secret})

    def forward(request: httpx.Request) -> httpx.Response:
        reply = stub.post(request.url.path, content=request.content, headers=request.headers)
        return httpx.Response(reply.status_code, content=reply.content)

    Receiver(forward).install()
    assert shop.create_order().status_code == 201
    shop.dispatch()
    received = stub.get("/received", params={"path": "/hooks/real"}).json()
    accepted = [e for e in received if e["type"] == "order.accepted"]
    assert len(accepted) == 1 and accepted[0]["verified"] is True
    assert accepted[0]["data"]["order"]["external_order_id"] == "W1001"
