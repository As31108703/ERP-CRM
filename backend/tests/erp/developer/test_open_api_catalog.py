"""開放 API：商品、可賣量、補查事件、錯誤代碼表與 OpenAPI 文件（子專案 5 Task 8）。"""

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.developer import outbound
from src.modules.developer.open_api.models import OpenOrderIn
from src.modules.developer.open_api.orders import validate_amounts
from tests.erp.developer.helpers import FrozenClock, Receiver
from tests.erp.developer.open_helpers import OPEN, OpenUser, order_body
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


def test_products_inventory_events(frozen: FrozenClock, shop: OpenUser) -> None:
    shop.item("A001", qty_on_hand=12, price_cents=15000)
    shop.item("A002", qty_on_hand=0, price_cents=9900)
    old = shop.item("Z999", qty_on_hand=0, price_cents=100)
    _archive(shop, old)

    products = shop.api_get("/products").json()
    # 封存的不列；系統的運費商品也不列（運費填在 amounts.shipping_fee_buyer）
    assert [p["code"] for p in products["items"]] == ["A001", "A002"]
    assert products["items"][0] == {
        "code": "A001",
        "name": "A001",
        "unit": products["items"][0]["unit"],
        "unit_price_cents": 15000,
        "tax_type": "taxable",
    }
    assert products["next_cursor"] is None
    page = shop.api_get("/products?limit=1").json()
    assert [p["code"] for p in page["items"]] == ["A001"]
    rest = shop.api_get(f"/products?limit=1&cursor={page['next_cursor']}").json()
    assert [p["code"] for p in rest["items"]] == ["A002"] and rest["next_cursor"] is None
    assert shop.api_get("/products?code=SHIPPING").json()["items"] == []
    # 編號以子專案 2 的規則正規化後完全相符；封存的查不到
    assert [p["code"] for p in shop.api_get("/products?code=a001").json()["items"]] == ["A001"]
    assert shop.api_get("/products?code=Z999").json()["items"] == []
    assert error(shop.api_get("/products?limit=0")) == (422, "query_invalid")

    inventory = shop.api_get("/inventory?code=A001").json()
    assert inventory == {
        "items": [{"code": "A001", "available": "12", "warehouse_code": None}],
        "next_cursor": None,
    }
    houses = shop.ok(shop.get(WAREHOUSES))["items"]
    main = next(h for h in houses if h["name"] == "總倉")
    by_house = shop.api_get(f"/inventory?code=A001&warehouse_code={main['code']}").json()
    assert by_house["items"] == [
        {"code": "A001", "available": "12", "warehouse_code": main["code"]}
    ]
    first = shop.api_get("/inventory?limit=1").json()
    assert first["items"] == [{"code": "A001", "available": "12", "warehouse_code": None}]
    second = shop.api_get(f"/inventory?limit=1&cursor={first['next_cursor']}").json()
    assert second == {
        "items": [{"code": "A002", "available": "0", "warehouse_code": None}],
        "next_cursor": None,
    }
    assert error(shop.api_get("/inventory?warehouse_code=NOPE")) == (422, "warehouse_unknown")
    assert error(shop.api_get("/inventory?cursor=x")) == (422, "query_invalid")

    # 事件：只回 30 天內、屬於 webhook 事件的
    shop.open_hook()
    Receiver().install()
    assert shop.create_order().status_code == 201
    shop.dispatch()
    ref = str(shop.channel_row("W1001")["id"])
    with shop.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO outbound_event (workspace_id, id, type, payload, dedup_key, "
                "channel_order_ref, created_at) VALUES "
                "(:w, :i, 'order.accepted', '{}'::jsonb, 'old', :r, :at), "
                "(:w, :p, 'ping', '{}'::jsonb, 'ping-1', :r, :now)"
            ),
            {
                "w": shop.company_id,
                "i": "evt_" + "0" * 26,
                "p": "evt_" + "1" * 26,
                "r": ref,
                "at": frozen.now - timedelta(days=31),
                "now": frozen.now,
            },
        )
    reader = shop.new_key(["events:read"])
    # 剛發布的事件要等提交延遲的視窗過了才列出
    assert shop.api_get("/events", token=reader).json()["items"] == []
    frozen.advance(seconds=61)
    got = shop.api_get("/events", token=reader).json()
    assert [e["type"] for e in got["items"]] == ["order.accepted"]
    event = got["items"][0]
    assert set(event) == {"id", "type", "created_at", "data"}
    assert event["data"]["order"]["external_order_id"] == "W1001"
    old_since = (frozen.now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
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


def test_events_scoped_to_website_and_late_commit(frozen: FrozenClock, shop: OpenUser) -> None:
    """補查事件只列金鑰綁定的官網；游標之前、較晚提交的事件不會被跳過（提交延遲視窗）。"""
    shop.item("A001", qty_on_hand=10, price_cents=15000)
    second = shop.channel_account("website", "第二官網")
    token_b = shop.new_key(["orders:write", "events:read"], second)
    reader_a = shop.new_key(["events:read"], shop.website_id)
    shop.open_hook()
    Receiver().install()
    assert shop.create_order(order_body("A-1")).status_code == 201
    assert shop.create_order(order_body("B-1"), token=token_b).status_code == 201
    shop.dispatch()
    frozen.advance(seconds=61)
    mine = shop.api_get("/events", token=reader_a).json()["items"]
    assert [e["data"]["order"]["external_order_id"] for e in mine] == ["A-1"]
    theirs = shop.api_get("/events", token=token_b).json()["items"]
    assert [e["data"]["order"]["external_order_id"] for e in theirs] == ["B-1"]

    # 游標停在 A-1 之後，再出現一筆 id 時間在游標之前、剛提交的事件：它的 id 時間還在視窗內，
    # 所以游標當時不會越過它；視窗過了之後照樣讀得到
    cursor = mine[-1]["id"]
    assert shop.api_get(f"/events?cursor={cursor}", token=reader_a).json()["items"] == []
    late_at = frozen.now - timedelta(seconds=30)
    late_id = outbound.event_id_floor(late_at)[:14] + "0000000000000001"
    ref = str(shop.channel_row("A-1")["id"])
    with shop.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO outbound_event (workspace_id, id, type, payload, dedup_key, "
                "channel_order_ref, created_at) VALUES "
                "(:w, :i, 'invoice.issued', '{}'::jsonb, 'late', :r, :at)"
            ),
            {"w": shop.company_id, "i": late_id, "r": ref, "at": late_at},
        )
    assert late_id > cursor
    assert shop.api_get(f"/events?cursor={cursor}", token=reader_a).json()["items"] == []
    frozen.advance(seconds=31)
    after = shop.api_get(f"/events?cursor={cursor}", token=reader_a).json()["items"]
    assert [e["id"] for e in after] == [late_id]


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
