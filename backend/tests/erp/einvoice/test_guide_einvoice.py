"""新手引導的「開通電子發票」流程（Task 15）：五步都只看設定精靈目前的狀態（與精靈畫面的
`steps[].done` 相同），依序完成後走到 `done`；模擬模式的流程不變。"""

from typing import Any

from src.modules.guide import flows
from tests.erp.einvoice.helpers import EINV, SELLER, EinvUser
from tests.erp.test_guide_production import _setup

GUIDE = "/api/v1/guide"


def _guide(o: EinvUser) -> dict[str, Any]:
    return o.ok(o.get(GUIDE))


def test_einvoice_flow_definition():
    flow = flows.PRODUCTION_FLOWS["einvoice-setup"]
    assert (flow.title, flow.modules, flow.setup) == ("開通電子發票", ("einvoice",), ())
    assert [(s.id, s.action, s.module, s.kind) for s in flow.steps] == [
        ("seller", "einvoice.setting.update", "einvoice", "erp-einv-setup"),
        ("credentials", "einvoice.credential.update", "einvoice", "erp-einv-setup"),
        ("tracks", "einvoice.track.sync", "einvoice", "erp-einv-setup"),
        ("trial", "einvoice.trial.issue", "einvoice", "erp-einv-setup"),
        ("live", "einvoice.setting.activate", "einvoice", "erp-einv-setup"),
    ]
    # 不加入第一段的設定步驟（沒有綠界合約也能先用其他功能）
    assert {s.id for s in flows.PRODUCTION_SETUP_STEPS}.isdisjoint({s.id for s in flow.steps})
    # 模擬模式的流程不變
    assert list(flows.FLOWS) == ["sales", "service", "manufacturing"]


def test_einvoice_flow_progress(einv_owner: EinvUser):
    o = einv_owner
    _setup(o)
    guide = _guide(o)
    assert guide["stage"] == "choose"
    assert [f["id"] for f in guide["available_flows"]] == [
        "retail-store",
        "customer-order",
        "einvoice-setup",
        "channel-connect",
    ]
    assert guide["available_flows"][2] == {
        "id": "einvoice-setup",
        "title": "開通電子發票",
        "modules": ["einvoice"],
    }

    guide = o.ok(o.post(f"{GUIDE}/flow", {"flow": "einvoice-setup"}))
    assert (guide["stage"], guide["flow"]) == ("flow", "einvoice-setup")
    assert [s["id"] for s in guide["steps"] if s["stage"] == "flow"] == [
        "seller",
        "credentials",
        "tracks",
        "trial",
        "live",
    ]
    assert guide["current"] == "seller"

    # 賣方四欄只填三欄不算完成
    assert o.patch_einvoice({k: v for k, v in SELLER.items() if k != "phone"}).status_code == 200
    assert _guide(o)["current"] == "seller"
    assert o.patch_einvoice(SELLER).status_code == 200
    assert _guide(o)["current"] == "credentials"

    # 測試金鑰存好、測試連線成功
    keys = ("MERCHANT1", "HK_TEST_KEY_00001", "IV_TEST_IV_000001")
    assert o.put_keys("test", *keys).status_code == 200
    # 金鑰存好但還沒測試連線：和精靈一樣仍停在這一步
    assert _guide(o)["current"] == "credentials"
    assert {s["key"]: s["done"] for s in o.einv_settings()["steps"]}["credentials"] is False
    assert o.check_connection("test").status_code == 200
    assert _guide(o)["current"] == "tracks"

    # 本期有字軌
    res = o.post(f"{EINV}/tracks/sync", {})
    assert res.status_code == 200, res.text
    assert _guide(o)["current"] == "trial"

    # B2C 與 B2B 都試開過並作廢；只作廢一張不算
    b2c = o.ok(o.trial("b2c"))["result"]
    b2b = o.ok(o.trial("b2b"))["result"]
    assert o.void_trial(b2c).status_code == 200
    assert _guide(o)["current"] == "trial"
    assert o.void_trial(b2b).status_code == 200
    assert _guide(o)["current"] == "live"

    # 啟用（status == "live"）
    assert o.put_keys("live", *keys).status_code == 200
    assert o.check_connection("live").status_code == 200
    assert _guide(o)["current"] == "live"
    res = o.activate()
    assert res.status_code == 200, res.text
    guide = _guide(o)
    assert (guide["stage"], guide["current"]) == ("done", None)
    assert (guide["flow_done"], guide["flow_total"]) == (5, 5)
    # 與設定精靈畫面的判定一致
    wizard = {s["key"]: s["done"] for s in o.einv_settings()["steps"]}
    assert all(wizard[k] for k in ("seller", "credentials", "tracks", "trial", "live"))
