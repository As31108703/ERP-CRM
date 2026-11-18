"""通路頁的後端欄位（Task 10 發現、Task 11 補上）：連線方式名稱、平台的連線選項與店鋪編號規則、
訂單清單的版本、待處理可以按的動作，以及「標記已處理」的待處理代碼檢查。"""

from decimal import Decimal
from typing import Any

from src.modules.channels.attention import actions
from tests.erp.channels.helpers import CHN, ChnUser


def err(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def _no_sku() -> dict[str, Any]:
    return {
        "lines": [
            {
                "external_line_id": "1",
                "seller_sku": None,
                "name": "贈品",
                "quantity": Decimal("1"),
                "unit_price_cents": 30000,
                "line_discount": 0,
            }
        ],
        "amounts": {"items_total": 300, "shipping_fee_buyer": 60, "order_total": 360},
    }


def test_connection_label_and_platform_fields(chn_owner: ChnUser) -> None:
    chn_owner.ready_channels()
    account = chn_owner.channel_account("shopee", "蝦皮旗艦店")
    view = chn_owner.channel_account_view(account)
    assert (view["connection"], view["connection_label"]) == ("file", "上傳報表")
    platforms = {p["kind"]: p for p in chn_owner.ok(chn_owner.get(f"{CHN}/platforms"))}
    assert platforms["shopee"]["connections"] == [{"value": "file", "label": "上傳報表"}]
    assert platforms["shopee"]["shop_id_required"] is True
    assert platforms["website"]["shop_id_required"] is False
    assert platforms["website"]["connections"] == []


def test_list_row_version_actions_and_resolve_guard(chn_owner: ChnUser) -> None:
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    chn_owner.ingest(chn_owner.unified(**_no_sku()))
    order_id = str(chn_owner.last_outcome.channel_order_id)
    [row] = chn_owner.channel_orders()["items"]
    assert row["attention"] == "sku_missing"
    assert row["row_version"] == chn_owner.channel_order(order_id)["row_version"]
    assert row["attention_actions"] == [
        {"code": "rematch", "label": "重新比對"},
        {"code": "resolve", "label": "標記已處理"},
    ]

    # 畫面看到的待處理與目前不同：不標記已處理
    body = {"note": "贈品不出貨", "attention": "return_requested"}
    res = chn_owner.order_cmd(order_id, "resolve", body, record_version=row["row_version"])
    assert err(res) == (409, "record_stale")
    assert chn_owner.channel_order(order_id)["attention"] == "sku_missing"
    res = chn_owner.order_cmd(order_id, "resolve", {"note": "x", "attention": 3})
    assert err(res) == (422, "fields_invalid")
    body["attention"] = "sku_missing"
    res = chn_owner.order_cmd(order_id, "resolve", body, record_version=row["row_version"])
    assert res.status_code == 200, res.text
    [row] = chn_owner.channel_orders()["items"]
    assert row["attention"] is None and row["attention_actions"] == []


def test_actions_by_code() -> None:
    assert [a["code"] for a in actions("stock_insufficient")] == ["rematch", "resolve"]
    assert [a["code"] for a in actions("cancelled_after_shipped")] == ["resolve"]
    assert [a["code"] for a in actions("invoice_hint_invalid")] == ["resolve"]
    assert [a["code"] for a in actions("something_new")] == ["rematch", "resolve"]
    assert actions(None) == []
