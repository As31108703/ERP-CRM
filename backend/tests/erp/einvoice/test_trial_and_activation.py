"""試開、啟用、暫停與恢復（Task 8；Review Focus 3：試開的發票不混進正式資料）。"""

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.modules.einvoice.providers import factory, simulated
from src.modules.einvoice.providers.base import ProviderError
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.modules.einvoice.vat_source import EInvoiceVatSource
from src.modules.erp.accounting.vat import output_sources
from src.platform import http
from tests.erp.einvoice.helpers import EINV, SELLER, EinvUser
from tests.erp.helpers import add_member
from tests.prod_helpers import error

SETTINGS = f"{EINV}/settings"


def test_trial_isolated(einv_owner: EinvUser):
    o = einv_owner
    company = o.ready_einvoice(live=False)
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
    # 401 的銷項來源也看不到試開的發票
    period = invoice_period(taipei_date(clock.utcnow()))
    with Session(o.engine) as db:
        summary = EInvoiceVatSource().period_summary(db, uuid.UUID(company), period)
        details = output_sources.all_details(EInvoiceVatSource(), db, uuid.UUID(company), period)
    assert (summary.invoices_used, summary.voided_count, summary.b2c_inclusive_total) == (0, 0, 0)
    assert summary.einvoice_taxable_net == 0 and summary.voided_invoice_nos == []
    assert details == []
    rows = o.rows("SELECT kind, status, created_by FROM einvoice_trial ORDER BY created_at")
    assert [(r["kind"], r["status"]) for r in rows] == [("b2c", "voided"), ("b2b", "voided")]
    assert all(str(r["created_by"]) == str(o.account_id) for r in rows)


def _missing(res: object) -> list[str]:
    """`detail.missing` 的鍵；每項都帶精靈步驟與說明（Task 13 附錄 9）。"""
    items = res.json()["error"]["detail"]["missing"]  # type: ignore[attr-defined]
    assert all(set(i) == {"key", "step", "label"} and i["label"] for i in items)
    # 正式金鑰的表單在「啟用」那一步（T13 M-8）
    steps = {i["key"]: i["step"] for i in items}
    assert steps.get("live_credentials", "live") == "live"
    return [i["key"] for i in items]


def test_activation_preconditions(einv_owner: EinvUser):
    o = einv_owner
    o.ready_books()
    res = o.activate()
    assert error(res) == (409, "einvoice_not_ready")
    assert _missing(res) == ["seller", "live_credentials", "trial"]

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
    assert _missing(res) == ["live_credentials"]
    assert (
        o.put_keys("live", "MERCHANT1", "HK_LIVE_KEY_00001", "IV_LIVE_IV_000001").status_code == 200
    )
    # 正式金鑰還沒測試連線
    res = o.activate()
    assert error(res) == (409, "einvoice_not_ready")
    assert _missing(res) == ["live_credentials"]
    assert o.check_connection("live").status_code == 200
    # 沒有確認
    res = o.activate(confirm=False)
    assert _missing(res) == ["confirm"]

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

    # 恢復前要確認正式金鑰可用（例如金鑰外洩後換了新的、要再測一次）
    res = o.post(f"{SETTINGS}/resume", {})
    assert error(res) == (409, "einvoice_not_ready")
    assert _missing(res) == ["live_credentials"]
    assert (
        o.put_keys("live", "MERCHANT1", "HK_LIVE_KEY_00002", "IV_LIVE_IV_000002").status_code == 200
    )
    assert o.check_connection("live").status_code == 200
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


def test_resume_recomputes_to_paused(einv_owner: EinvUser):
    """恢復時依目前設定重算：暫停期間關掉自動開立 → 發票改成 `paused`，不送出。"""
    o = einv_owner
    o.ready_einvoice()
    assert (
        o.put_keys("live", "MERCHANT1", "HK_LIVE_KEY_00001", "IV_LIVE_IV_000001").status_code == 200
    )
    assert o.check_connection("live").status_code == 200
    assert o.post(f"{SETTINGS}/suspend", {"reason": "盤點"}).status_code == 200
    _shipment, rid = o.sell()
    assert o.invoice_of(rid)["held_reason"] == "suspended"
    assert o.patch_einvoice({"auto_issue": False}).status_code == 200
    assert o.post(f"{SETTINGS}/resume", {}).status_code == 200
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("queued", "paused")


class _IssueRejected(simulated.SimulatedProvider):
    def issue(self, req):  # type: ignore[no-untyped-def]
        raise ProviderError("rejected", "SIM_NO", "加值中心不受理")


def test_trial_failure_writes_nothing(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice(live=False)
    with factory.override(lambda cid, _env: _IssueRejected(cid)):
        res = o.trial("b2c")
    assert error(res) == (502, "provider_error")
    assert res.json()["error"]["message"] == "加值中心不受理"
    assert o.rows("SELECT id FROM einvoice_trial") == []
    assert o.rows("SELECT id FROM audit_log WHERE event = 'einvoice.trial.issue'") == []


def test_concurrent_trial_void_audited_once(einv_owner: EinvUser):
    """兩個作廢同時進來：後到的在鎖內看到已作廢 → 409，稽核只有先到的那一筆。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    trial_id = o.ok(o.trial("b2c"))["result"]

    class _OtherVoidCommits(simulated.SimulatedProvider):
        def void(self, req):  # type: ignore[no-untyped-def]
            # 先到的作廢在這一刻於鎖內記下（直接寫入，模擬另一個請求已提交）
            with o.engine.begin() as conn:
                conn.execute(
                    text("UPDATE einvoice_trial SET status = 'voided' WHERE id = :i"),
                    {"i": trial_id},
                )
            return super().void(req)

    with factory.override(lambda cid, _env: _OtherVoidCommits(cid)):
        assert error(o.void_trial(trial_id)) == (409, "trial_status")
    assert o.rows("SELECT id FROM audit_log WHERE event = 'einvoice.trial.void'") == []


@pytest.fixture
def stub() -> Iterator[EcpayStub]:
    s = EcpayStub()
    http.set_transport_for_tests(s.transport())
    yield s


def test_leftover_trial_does_not_block_activation(einv_owner: EinvUser, stub: EcpayStub):
    """先用綠界公開的測試特店（A）試開一張沒有作廢，再改填自己的測試特店（B）：A 的試開在 B 查不到、
    作廢不了，但 B 上各有一張已作廢的 B2C、B2B，仍然可以啟用（修正回合 I-2）。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    # 特店 A（模擬）：試開一張 B2C，沒有作廢
    leftover = o.ok(o.trial("b2c"))["result"]
    with factory.override(None):
        for environment in ("test", "live"):
            res = o.put_keys(environment, STUB_MERCHANT_ID, STUB_HASH_KEY, STUB_HASH_IV)
            assert res.status_code == 200, res.text
            assert o.check_connection(environment).status_code == 200
        # A 的試開在 B 作廢不了
        assert error(o.void_trial(leftover)) == (502, "provider_error")
        for kind in ("b2c", "b2b"):
            assert o.void_trial(o.ok(o.trial(kind))["result"]).status_code == 200
        trial = o.einv_settings()["trial"]
        assert (trial["b2c_voided"], trial["b2b_voided"], trial["all_voided"]) == (
            True,
            True,
            False,
        )
        res = o.activate()
        assert res.status_code == 200, res.text
    assert o.einv_settings()["status"] == "live"
