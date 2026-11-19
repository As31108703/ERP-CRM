"""新手引導的「連接第一個銷售通路」流程（子專案 5 Task 18，裁定 R-33）：兩步都只看目前狀態
（有沒有未封存的通路帳號、有沒有任何一張平台訂單），報表匯入或開放 API 送進來的訂單都算完成；
模擬模式的流程不變。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.guide import flows
from tests.erp.channels import fixture_builder as fb
from tests.erp.channels.helpers import ChnUser
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.test_guide_production import _setup

GUIDE = "/api/v1/guide"
BIG5 = "shopee_orders_big5.csv"


def _guide(o: ChnUser) -> dict[str, Any]:
    return o.ok(o.get(GUIDE))


def _start(o: ChnUser) -> dict[str, Any]:
    """完成零售範本的設定步驟後選「連接第一個銷售通路」。"""
    _setup(o)
    guide = _guide(o)
    assert guide["stage"] == "choose"
    assert {"id": "channel-connect", "title": "連接第一個銷售通路", "modules": ["channels"]} in (
        guide["available_flows"]
    )
    guide = o.ok(o.post(f"{GUIDE}/flow", {"flow": "channel-connect"}))
    assert (guide["stage"], guide["flow"]) == ("flow", "channel-connect")
    assert [s["id"] for s in guide["steps"] if s["stage"] == "flow"] == ["account", "first-order"]
    return guide


def test_channel_flow_definition():
    flow = flows.PRODUCTION_FLOWS["channel-connect"]
    assert (flow.title, flow.modules, flow.setup) == ("連接第一個銷售通路", ("channels",), ())
    assert [(s.id, s.action, s.module, s.kind) for s in flow.steps] == [
        ("account", "channel_account.create", "sales", "erp-channel-connect"),
        ("first-order", "channel_import.upload", "channels", "erp-channels"),
    ]
    # 兩步都只看目前狀態，不加入第一段的設定步驟
    assert all(s.state_done is not None for s in flow.steps)
    assert {s.id for s in flows.PRODUCTION_SETUP_STEPS}.isdisjoint({s.id for s in flow.steps})
    # 模擬模式的流程不變
    assert list(flows.FLOWS) == ["sales", "service", "manufacturing"]


def test_channel_flow_progress(chn_owner: ChnUser):
    o = chn_owner
    guide = _start(o)
    assert guide["current"] == "account"

    # 建通路帳號
    account = o.channel_account("shopee", "蝦皮旗艦店")
    guide = _guide(o)
    assert guide["current"] == "first-order"
    assert (guide["flow_done"], guide["flow_total"]) == (1, 2)

    # 上傳報表但還沒確認：沒有平台訂單，仍停在這一步
    for code in ("A001", "A002", "A003"):
        o.item(code)
    data = (fb.FIXTURES / BIG5).read_bytes()
    batch = o.ok(o.upload_report(data, BIG5, account))["batch_id"]
    assert _guide(o)["current"] == "first-order"

    # 確認並寫入後完成
    o.ok(o.confirm_import(batch))
    o.run_jobs()
    guide = _guide(o)
    assert (guide["stage"], guide["current"]) == ("done", None)
    assert (guide["flow_done"], guide["flow_total"]) == (2, 2)


def test_open_api_order_alone_completes(erp_app: TestClient, prod_engine: Engine):
    """官網只以開放 API 送一張訂單（沒有上傳過任何報表）也算完成。"""
    o = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    _start(o)
    o.website_id = o.channel_account("website", "官網")
    o.token = o.new_key(["orders:write"])
    o.item("A001")
    assert _guide(o)["current"] == "first-order"
    res = o.create_order()
    assert res.status_code == 201, res.text
    guide = _guide(o)
    assert (guide["stage"], guide["current"]) == ("done", None)


def test_archived_account_does_not_count(chn_owner: ChnUser):
    """封存的通路帳號不算（只看目前狀態，沒有帳號時回到這一步）。"""
    o = chn_owner
    _start(o)
    account = o.channel_account("shopee", "蝦皮旗艦店")
    assert _guide(o)["current"] == "first-order"
    res = o.post(f"/api/v1/sales/channel-accounts/{account}/archive", {}, record_version=1)
    assert res.status_code == 200, res.text
    assert _guide(o)["current"] == "account"
