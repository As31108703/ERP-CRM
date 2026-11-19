"""平台訂單的待處理（子專案 5 Task 6）：白話說明、重新比對、標記已處理、個資遮蔽與跨公司隔離。"""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.channels.attention import explain, helpers
from tests.erp.channels.helpers import ChnUser, FakeAdapter, registered
from tests.erp.helpers import add_member
from tests.prod_helpers import TAX_IDS

SHOPEE_HINT = "請到蝦皮賣家中心 → 我的商品 → 編輯 → 規格，把貨號填成本系統的商品編號"
BAG = "經典帆布包 藍 / M"


def err(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def _one_line(sku: str | None, name: str = BAG) -> dict[str, Any]:
    return {
        "lines": [
            {
                "external_line_id": "1",
                "seller_sku": sku,
                "name": name,
                "quantity": Decimal("1"),
                "unit_price_cents": 59000,
                "line_discount": 0,
            }
        ],
        "amounts": {"items_total": 590, "shipping_fee_buyer": 60, "order_total": 650},
    }


@pytest.fixture
def shopee() -> Iterator[FakeAdapter]:
    adapter = FakeAdapter("shopee", ("file_orders",))
    adapter.sku_fix_hint = SHOPEE_HINT  # type: ignore[misc]
    with registered(adapter):
        yield adapter


@pytest.fixture
def shop(chn_owner: ChnUser, shopee: FakeAdapter) -> ChnUser:
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    return chn_owner


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
                )
            )
        }


def test_sku_missing_text_and_rematch(shop: ChnUser, prod_engine: Engine):
    tables_before = _tables(prod_engine)
    shop.ingest(shop.unified(**_one_line(None)))
    missing = shop.last_outcome
    assert missing.attention == "sku_missing" and missing.sales_order_id is None
    [item] = shop.channel_orders(attention="sku_missing")["items"]
    assert item["id"] == str(missing.channel_order_id)
    words = item["attention_text"]
    assert words["problem"] == f"蝦皮商品『{BAG}』沒有填貨號。"
    assert words["reason"] == "系統用貨號（＝本系統的商品編號）對商品，不用品名猜。"
    assert words["fix"].startswith(SHOPEE_HINT)
    assert words["fix"] == f"{SHOPEE_HINT}，再重新匯入或按『重新比對』。"

    shop.ingest(shop.unified(**_one_line("BAG-01-BL-M")))
    unknown = shop.last_outcome
    assert unknown.attention == "sku_unknown"
    detail = shop.channel_order(str(unknown.channel_order_id))
    assert detail["attention_params"] == {"line_no": 1, "sku": "BAG-01-BL-M", "name": BAG}
    assert "BAG-01-BL-M" in detail["attention_text"]["problem"]
    assert shop.attention_count()["total"] == 2

    # 建立商品（編號大小寫、全形與前後空白不同也對得上：同一套機械正規化）後重新比對
    shop.item("ｂａｇ-01-bl-m ", qty_on_hand=3)
    res = shop.order_cmd(str(unknown.channel_order_id), "rematch")
    assert res.status_code == 200, res.text
    detail = shop.channel_order(str(unknown.channel_order_id))
    assert detail["attention"] is None and detail["sales_order"] is not None
    assert detail["row_version"] == 2
    assert shop.attention_count() == {
        "total": 1,
        "by_account": {shop.last_channel_account_id: 1},
    }
    # 資料庫沒有任何新的對照表或對照列：比對只用商品編號
    assert _tables(prod_engine) == tables_before
    assert shop.rows(
        "SELECT count(*) AS n FROM channel_order_revision WHERE workspace_id = :c",
        c=shop.company_id,
    ) == [{"n": 2}]
    # 舊版本重新比對 409 record_stale
    assert err(shop.order_cmd(str(unknown.channel_order_id), "rematch", record_version=1)) == (
        409,
        "record_stale",
    )


def test_list_filters_and_cursor(shop: ChnUser):
    shop.item("A001", qty_on_hand=10)
    shop.item("A002", qty_on_hand=10)
    orders = [shop.unified() for _ in range(3)]
    for order in orders:
        shop.ingest(order)
    shop.ingest(shop.unified(**_one_line(None)))
    page = shop.channel_orders(limit="2")
    assert len(page["items"]) == 2 and page["next_cursor"]
    rest = shop.channel_orders(limit="2", cursor=page["next_cursor"])
    assert rest["next_cursor"] is None
    seen = [i["id"] for i in page["items"] + rest["items"]]
    assert len(set(seen)) == 4
    assert len(shop.channel_orders(attention="any")["items"]) == 1
    assert len(shop.channel_orders(status="awaiting_shipment")["items"]) == 4
    target = orders[1].source.external_order_id
    [found] = shop.channel_orders(q=target[-6:].lower())["items"]
    assert found["external_order_id"] == target
    assert found["status_label"] == "待出貨" and found["attention_text"] is None
    assert err(shop.get("/api/v1/channels/orders?status=nope")) == (422, "query_invalid")
    assert err(shop.get("/api/v1/channels/orders?cursor=bad")) == (422, "query_invalid")


def test_resolve_requires_note(shop: ChnUser):
    shop.ingest(shop.unified(**_one_line(None)))
    order_id = str(shop.last_outcome.channel_order_id)
    for body in ({}, {"note": "   "}):
        assert err(shop.order_cmd(order_id, "resolve", body)) == (422, "reason_required")
    assert err(shop.order_cmd(order_id, "resolve", {"note": "ok"}, record_version=9)) == (
        409,
        "record_stale",
    )
    res = shop.order_cmd(order_id, "resolve", {"note": "這是贈品，不出貨"})
    assert res.status_code == 200, res.text
    detail = shop.channel_order(order_id)
    assert detail["attention"] is None and detail["attention_params"] == {}
    assert detail["timeline"][-1]["text"] == "標記已處理：這是贈品，不出貨"
    [note] = shop.rows(
        "SELECT note, status_before, status_after FROM channel_order_revision "
        "WHERE channel_order_id = :o AND note IS NOT NULL",
        o=order_id,
    )
    assert note == {
        "note": "這是贈品，不出貨",
        "status_before": "awaiting_shipment",
        "status_after": "awaiting_shipment",
    }
    [audit] = shop.rows(
        "SELECT target_kind, changes FROM audit_log WHERE event = 'channel_order.resolve'"
    )
    assert audit["target_kind"] == "channel_order"
    assert audit["changes"]["attention"] == {"from": "sku_missing", "to": None}


def test_cross_company_order_hidden(shop: ChnUser, erp_app: TestClient, prod_engine: Engine):
    shop.ingest(shop.unified(**_one_line(None)))
    order_id = str(shop.last_outcome.channel_order_id)
    other = ChnUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    assert err(other.get(f"/api/v1/channels/orders/{order_id}")) == (404, "record_missing")
    for verb, body in (("rematch", {}), ("resolve", {"note": "看不到"})):
        res = other.order_cmd(order_id, verb, body, record_version=1)
        assert err(res) == (404, "record_missing"), verb
    assert err(other.get("/api/v1/channels/orders/not-a-uuid")) == (404, "record_missing")
    assert other.channel_orders()["items"] == []
    assert other.attention_count() == {"total": 0, "by_account": {}}
    assert shop.channel_order(order_id)["attention"] == "sku_missing"


def test_recipient_masked_for_accountant(shop: ChnUser, erp_app: TestClient, prod_engine: Engine):
    shop.ingest(shop.unified(**_one_line(None), note="請放管理室"))
    order_id = str(shop.last_outcome.channel_order_id)
    full = shop.channel_order(order_id)["unified"]
    assert full["recipient"]["address"] == "臺北市中正區重慶南路一段 1 號"
    assert full["buyer"]["name"] == "王小明"

    clerk = ChnUser(erp_app.app, prod_engine, "warehouse@example.com")
    add_member(prod_engine, clerk, shop.company_id, "warehouse")
    assert clerk.channel_order(order_id)["unified"]["recipient"] == full["recipient"]

    accountant = ChnUser(erp_app.app, prod_engine, "accountant@example.com")
    add_member(prod_engine, accountant, shop.company_id, "accountant")
    masked = accountant.channel_order(order_id)["unified"]
    assert masked["buyer"] == {
        "account_name": None,
        "name": "王○○",
        "phone": "•••678",
        "email": None,
    }
    assert masked["recipient"] == {"name": "王○○", "phone": "•••678", "address": None, "cvs": None}
    assert masked["note"] is None
    assert "重慶南路" not in str(accountant.get(f"/api/v1/channels/orders/{order_id}").text)
    # 會計只能看，不能重新比對
    res = accountant.order_cmd(order_id, "rematch")
    assert err(res) == (403, "permission_denied")


def test_explain_covers_every_code():
    adapter = FakeAdapter("shopee")
    params = {
        "stock_insufficient": {"warehouse_name": "台中倉", "item_name": "帆布包"},
        "amount_mismatch": {"computed": 1360, "order_total": 1300},
        "unknown_status": {"status_raw": "WEIRD"},
        "amount_not_integer": {"value": "12.5"},
    }
    codes = (
        "sku_missing",
        "sku_unknown",
        "amount_mismatch",
        "amount_changed_after_accept",
        "stock_insufficient",
        "cancelled_after_shipped",
        "return_requested",
        "unknown_status",
        "amount_not_integer",
        "sync_failed",
        "invoice_hint_invalid",
        "so_not_open",
    )
    for code in codes:
        out = explain(code, params.get(code, {"name": "包", "sku": "X"}), adapter, platform="蝦皮")
        assert out.problem and out.reason and out.fix, code
    assert explain("stock_insufficient", params["stock_insufficient"], adapter).fix == (
        "請補進貨或調撥到台中倉後按『重試』"
    )
    assert "1,360" in explain("amount_mismatch", params["amount_mismatch"], adapter).problem
    assert "WEIRD" in explain("unknown_status", params["unknown_status"], adapter).problem
    assert "12.5" in explain("amount_not_integer", params["amount_not_integer"], None).problem


def test_attention_helpers():
    """待處理旁邊的輔助工具由後端宣告（畫面不依代碼前綴推論，最終審查前端 M1）。"""
    assert helpers("sku_missing") == ["item_search"]
    assert helpers("sku_unknown") == ["item_search"]
    assert helpers("amount_mismatch") == []
    assert helpers(None) == []
