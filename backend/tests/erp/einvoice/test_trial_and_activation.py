"""試開、啟用、暫停與恢復（Task 8；Review Focus 3：試開的發票不混進正式資料）。"""

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.einvoice.providers import factory, simulated
from src.modules.einvoice.providers.base import ProviderError
from tests.erp.einvoice.helpers import EINV, SELLER, EinvUser
from tests.erp.helpers import add_member
from tests.prod_helpers import error

SETTINGS = f"{EINV}/settings"


def test_trial_isolated(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice(live=False)
    b2c = o.ok(o.trial("b2c"))["result"]
    b2b = o.ok(o.trial("b2b"))["result"]
    trial = o.einv_settings()["trial"]
    assert (trial["b2c_issued"], trial["b2b_issued"], trial["all_voided"]) == (True, True, False)
    assert [(t["id"], t["kind"], t["status"]) for t in trial["items"]] == [
        (b2c, "b2c", "issued"),
        (b2b, "b2b", "issued"),
    ]
    assert all(t["number"] for t in trial["items"])
    for trial_id in (b2c, b2b):
        res = o.void_trial(trial_id)
        assert res.status_code == 200, res.text
    assert error(o.void_trial(b2c)) == (409, "trial_status")
    assert error(o.void_trial("00000000-0000-0000-0000-000000000000")) == (404, "record_missing")
    assert error(o.trial("b2x")) == (422, "payload_invalid")

    out = o.einv_settings()
    assert out["trial"]["all_voided"] is True
    assert {s["key"]: s["done"] for s in out["steps"]}["trial"] is True
    assert o.rows("SELECT id FROM einvoice") == []
    assert (
        o.rows(
            "SELECT id FROM evt_business_event "
            "WHERE event_type LIKE 'invoice.%' OR event_type LIKE 'allowance.%'"
        )
        == []
    )
    assert o.rows("SELECT id FROM bg_job WHERE kind LIKE 'einvoice.%'") == []
    assert o.ok(o.get(f"{EINV}/invoices"))["items"] == []
    rows = o.rows("SELECT kind, status, created_by FROM einvoice_trial ORDER BY created_at")
    assert [(r["kind"], r["status"]) for r in rows] == [("b2c", "voided"), ("b2b", "voided")]
    assert all(str(r["created_by"]) == str(o.account_id) for r in rows)


def test_activation_preconditions(einv_owner: EinvUser):
    o = einv_owner
    o.ready_books()
    res = o.activate()
    assert error(res) == (409, "einvoice_not_ready")
    assert res.json()["error"]["detail"]["missing"] == ["seller", "credentials", "trial"]

    assert o.patch_einvoice(SELLER).status_code == 200
    assert (
        o.put_keys("test", "MERCHANT1", "HK_TEST_KEY_00001", "IV_TEST_IV_000001").status_code == 200
    )
    assert o.check_connection("test").status_code == 200
    for kind in ("b2c", "b2b"):
        assert o.void_trial(o.ok(o.trial(kind))["result"]).status_code == 200
    # 缺正式金鑰
    res = o.activate()
    assert error(res) == (409, "einvoice_not_ready")
    assert res.json()["error"]["detail"]["missing"] == ["credentials"]
    assert (
        o.put_keys("live", "MERCHANT1", "HK_LIVE_KEY_00001", "IV_LIVE_IV_000001").status_code == 200
    )
    # 正式金鑰還沒測試連線
    res = o.activate()
    assert error(res) == (409, "einvoice_not_ready")
    assert res.json()["error"]["detail"]["missing"] == ["credentials"]
    assert o.check_connection("live").status_code == 200
    # 沒有確認
    res = o.activate(confirm=False)
    assert res.json()["error"]["detail"]["missing"] == ["live"]

    res = o.activate()
    assert res.status_code == 200, res.text
    out = o.einv_settings()
    assert out["status"] == "live"
    assert out["activated_at"] is not None
    assert {s["key"]: s["done"] for s in out["steps"]}["live"] is True
    audit = o.ok(o.get("/api/v1/company/audit?event=einvoice.setting.activate"))
    assert audit["items"][0]["event_label"] == "啟用電子發票"
    assert error(o.activate()) == (409, "einvoice_status")


def test_suspend_and_resume(einv_owner: EinvUser, prod_engine: Engine, erp_app: TestClient):
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, queued_rid = o.sell()  # 已排入、還沒送出
    assert error(o.post(f"{SETTINGS}/suspend", {})) == (422, "reason_required")
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert error(sales.post(f"{SETTINGS}/suspend", {"reason": "x"})) == (403, "permission_denied")

    res = o.post(f"{SETTINGS}/suspend", {"reason": "金鑰可能外洩"})
    assert res.status_code == 200, res.text
    out = o.einv_settings()
    assert (out["status"], out["suspended_reason"]) == ("suspended", "金鑰可能外洩")
    assert o.invoice_of(queued_rid)["held_reason"] == "suspended"

    _shipment, rid = o.sell()
    assert o.invoice_of(rid)["held_reason"] == "suspended"
    o.run_jobs()
    assert o.invoice_of(rid)["status"] == "queued"
    assert o.invoice_of(queued_rid)["status"] == "queued"
    assert error(o.activate()) == (409, "einvoice_status")
    assert error(o.post(f"{SETTINGS}/suspend", {"reason": "again"})) == (409, "einvoice_status")

    res = o.post(f"{SETTINGS}/resume", {})
    assert res.status_code == 200, res.text
    assert o.einv_settings()["status"] == "live"
    o.run_jobs()
    for request_id in (queued_rid, rid):
        inv = o.invoice_of(request_id)
        assert (inv["status"], inv["held_reason"]) == ("issued", None)
    assert error(o.post(f"{SETTINGS}/resume", {})) == (409, "einvoice_status")


def test_trial_uses_test_environment(einv_owner: EinvUser):
    """試開一律用測試環境（正式送出用 live）。"""
    seen: list[str] = []

    def make(cid, env):  # type: ignore[no-untyped-def]
        seen.append(env)
        return simulated.SimulatedProvider(cid)

    o = einv_owner
    o.ready_einvoice(live=False)
    with factory.override(make):
        trial_id = o.ok(o.trial("b2c"))["result"]
        assert o.void_trial(trial_id).status_code == 200
        assert o.check_connection("live").status_code == 200
    assert seen == ["test", "test", "live"]


class _VoidLost(simulated.SimulatedProvider):
    """作廢其實做了，但回應遺失。"""

    def void(self, req):  # type: ignore[no-untyped-def]
        super().void(req)
        raise ProviderError("ambiguous", "SIM_TIMEOUT", "沒有收到回應")


class _VoidRejected(simulated.SimulatedProvider):
    def void(self, req):  # type: ignore[no-untyped-def]
        raise ProviderError("rejected", "SIM_NO", "加值中心不受理")


def test_trial_void_recovers_when_provider_already_voided(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice(live=False)
    lost, rejected = (o.ok(o.trial(kind))["result"] for kind in ("b2c", "b2b"))
    with factory.override(lambda cid, _env: _VoidRejected(cid)):
        res = o.void_trial(rejected)
        assert error(res) == (502, "provider_error")
        assert res.json()["error"]["message"] == "加值中心不受理"
    with factory.override(lambda cid, _env: _VoidLost(cid)):
        assert o.void_trial(lost).status_code == 200
    statuses = {t["id"]: t["status"] for t in o.einv_settings()["trial"]["items"]}
    assert statuses == {lost: "voided", rejected: "issued"}
