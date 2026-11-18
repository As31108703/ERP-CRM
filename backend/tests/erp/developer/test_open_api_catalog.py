"""開放 API：商品、可賣量、補查事件、錯誤代碼表與 OpenAPI 文件（子專案 5 Task 8）。"""

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core import clock
from src.modules.developer.open_api.models import OpenOrderIn
from src.modules.developer.open_api.orders import validate_amounts
from tests.erp.developer.helpers import Receiver
from tests.erp.developer.open_helpers import OPEN, OpenUser
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.helpers import WAREHOUSES
from tests.prod_helpers import error

ITEMS = "/api/v1/inventory/items"
QUICKSTART = (
    Path(__file__).resolve().parents[4]
    / "frontend/src/modules/developer/docs/examples/quickstart.sh"
)
_CJK = re.compile(r"[一-鿿]")


@pytest.fixture
def shop(erp_app: TestClient, prod_engine: Engine) -> OpenUser:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    return user


def _archive(shop: OpenUser, item_id: str) -> None:
    [row] = shop.rows("SELECT row_version FROM inv_item WHERE id = :i", i=item_id)
    res = shop.post(f"{ITEMS}/{item_id}/archive", record_version=row["row_version"])
    assert res.status_code == 200, res.text


def test_products_inventory_events(shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=12, price_cents=15000)
    shop.item("A002", qty_on_hand=0, price_cents=9900)
    old = shop.item("Z999", qty_on_hand=0, price_cents=100)
    _archive(shop, old)

    products = shop.api_get("/products").json()
    codes = [p["code"] for p in products["items"]]
    # 建立公司時的系統商品（例如運費）也是啟用中的商品；封存的不列
    assert codes[-2:] == ["A001", "A002"] and "Z999" not in codes
    a001 = next(p for p in products["items"] if p["code"] == "A001")
    assert a001 == {
        "code": "A001",
        "name": "A001",
        "unit": a001["unit"],
        "unit_price_cents": 15000,
        "tax_type": "taxable",
    }
    assert products["next_cursor"] is None
    paged: list[str] = []
    cursor = ""
    while True:
        page = shop.api_get(f"/products?limit=1{f'&cursor={cursor}' if cursor else ''}").json()
        assert len(page["items"]) == 1
        paged.append(page["items"][0]["code"])
        if page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    assert paged == codes
    # 編號以子專案 2 的規則正規化後完全相符；封存的查不到
    assert [p["code"] for p in shop.api_get("/products?code=a001").json()["items"]] == ["A001"]
    assert shop.api_get("/products?code=Z999").json()["items"] == []
    assert error(shop.api_get("/products?limit=0")) == (422, "query_invalid")

    inventory = shop.api_get("/inventory?code=A001").json()
    assert inventory == {"items": [{"code": "A001", "available": "12", "warehouse_code": None}]}
    houses = shop.ok(shop.get(WAREHOUSES))["items"]
    main = next(h for h in houses if h["name"] == "總倉")
    by_house = shop.api_get(f"/inventory?code=A001&warehouse_code={main['code']}").json()
    assert by_house["items"] == [
        {"code": "A001", "available": "12", "warehouse_code": main["code"]}
    ]
    all_items = shop.api_get("/inventory").json()["items"]
    available = {i["code"]: i["available"] for i in all_items}
    assert (available["A001"], available["A002"]) == ("12", "0") and "Z999" not in available
    assert error(shop.api_get("/inventory?warehouse_code=NOPE")) == (422, "warehouse_unknown")

    # 事件：只回 30 天內、屬於 webhook 事件的
    shop.open_hook()
    Receiver().install()
    assert shop.create_order().status_code == 201
    shop.dispatch()
    with shop.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO outbound_event (workspace_id, id, type, payload, dedup_key, "
                "created_at) VALUES (:w, :i, 'order.accepted', '{}'::jsonb, 'old', :at), "
                "(:w, :p, 'ping', '{}'::jsonb, 'ping-1', now())"
            ),
            {
                "w": shop.company_id,
                "i": "evt_" + "0" * 26,
                "p": "evt_" + "1" * 26,
                "at": clock.utcnow() - timedelta(days=31),
            },
        )
    reader = shop.new_key(["events:read"])
    got = shop.api_get("/events", token=reader).json()
    assert [e["type"] for e in got["items"]] == ["order.accepted"]
    event = got["items"][0]
    assert set(event) == {"id", "type", "created_at", "data"}
    assert event["data"]["order"]["external_order_id"] == "W1001"
    old_since = (clock.utcnow() - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert len(shop.api_get(f"/events?since={old_since}", token=reader).json()["items"]) == 1
    future = shop.api_get("/events?since=2999-01-01T00:00:00Z", token=reader).json()
    assert future["items"] == []
    assert error(shop.api_get("/events?cursor=bad", token=reader)) == (422, "query_invalid")

    # 預設權限範圍沒有 events:read
    plain = shop.new_key(["orders:read"])
    res = shop.api_get("/events", token=plain)
    assert error(res) == (403, "scope_missing")
    assert res.json()["error"]["detail"] == {"missing": "events:read"}
    assert error(shop.api_get("/products", token=plain)) == (403, "scope_missing")


def test_openapi_document(shop: OpenUser) -> None:
    res = shop.api.get(f"{OPEN}/openapi.json")
    assert res.status_code == 200
    doc = res.json()
    assert doc["openapi"].startswith("3.1")
    paths = doc["paths"]
    assert "/orders" in paths
    assert "/orders/{external_order_id}/cancel" in paths
    assert paths["/orders"]["post"]["security"] == [{"ApiKey": ["orders:write"]}]
    assert paths["/orders"]["get"]["security"] == [{"ApiKey": ["orders:read"]}]
    assert paths["/events"]["get"]["security"] == [{"ApiKey": ["events:read"]}]
    assert paths["/products"]["get"]["security"] == [{"ApiKey": ["products:read"]}]
    assert paths["/inventory"]["get"]["security"] == [{"ApiKey": ["inventory:read"]}]
    assert "security" not in paths["/errors"]["get"]
    body_ref = paths["/orders"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body_ref == {"$ref": "#/components/schemas/OpenOrderIn"}
    schemas = doc["components"]["schemas"]
    assert _CJK.search(schemas["OpenOrderIn"]["description"])
    assert _CJK.search(paths["/orders"]["post"]["summary"])
    assert schemas["OpenOrderIn"]["additionalProperties"] is False
    assert "PaymentIn" in schemas and "OrderOut" in schemas
    codes = {e["code"] for e in doc["x-error-codes"]}
    assert {"order_conflict", "product_unknown", "amount_mismatch", "payment_unpaid"} <= codes
    # 不提供互動文件頁
    assert shop.api.get(f"{OPEN}/docs").status_code == 404
    assert shop.api.get(f"{OPEN}/redoc").status_code == 404
    # 開放 API 不發 cookie
    assert "set-cookie" not in res.headers

    # 錯誤代碼表：公開、不需要金鑰
    errors = shop.api.get(f"{OPEN}/errors")
    assert errors.status_code == 200
    table = {e["code"]: e for e in errors.json()}
    assert table["order_conflict"]["status"] == 409
    assert set(table["order_conflict"]) == {"code", "status", "title", "fix"}
    assert table == {e["code"]: e for e in doc["x-error-codes"]}
    # 沒有的路徑：錯誤也帶文件連結
    missing = shop.api.get(f"{OPEN}/nope")
    assert error(missing) == (404, "not_found")
    assert missing.json()["error"]["doc_url"].endswith("/#/developers?error=not_found")


def test_quickstart_body_matches_model() -> None:
    """公開文件的快速開始範例（quickstart.sh）的訂單本文要符合真正的 `OpenOrderIn`。"""
    script = QUICKSTART.read_text(encoding="utf-8")
    start = script.index('"$API/orders"')
    body = script[script.index("-d '", start) + 4 : script.index("}'", start) + 1]
    order = OpenOrderIn.model_validate_json(body)
    validate_amounts(order)
    assert order.lines[0].code
