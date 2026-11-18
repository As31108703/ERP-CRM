"""電子發票設定精靈：賣方資料、金鑰、連線測試、模擬模式沒有這些路徑（Task 8）。"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.ecpay import tracks
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import http
from tests.erp.einvoice.helpers import EINV, SELLER, EinvUser
from tests.erp.helpers import add_member
from tests.prod_helpers import error

SETTINGS = f"{EINV}/settings"
HASH_KEY = "HK_TEST_9876543210ab"
HASH_IV = "IV_TEST_1234567890cd"


@pytest.fixture
def stub() -> Iterator[EcpayStub]:
    s = EcpayStub()
    http.set_transport_for_tests(s.transport())
    yield s


def test_credentials_flow(einv_owner: EinvUser, prod_engine: Engine, erp_app: TestClient):
    o = einv_owner
    company = o.ready_books()
    before = o.einv_settings()
    assert before["status"] == "not_configured"
    assert before["credentials"]["test"] == {"configured": False, "last4": None, "updated_at": None}
    assert [s["key"] for s in before["steps"]] == [
        "seller",
        "apply_tracks",
        "contract",
        "credentials",
        "tracks",
        "trial",
        "live",
    ]
    assert not any(s["done"] for s in before["steps"])
    # Task 13 附錄 10、11：步驟名稱、狀態名稱與動作
    assert before["steps"][3]["label"] == "填入測試環境金鑰並測試連線"
    assert before["status_label"] == "尚未設定"
    assert before["actions"] == {"activate": True, "suspend": False, "resume": False}

    res = o.put_keys("test", "MERCHANT1", HASH_KEY, HASH_IV)
    assert res.status_code == 200, res.text
    assert res.json()["credential"]["last4"] == HASH_KEY[-4:]
    assert HASH_KEY not in res.text and HASH_IV not in res.text

    res = o.get(SETTINGS)
    after = res.json()
    assert after["status"] == "testing"
    assert after["merchant_id_test"] == "MERCHANT1"
    assert after["credentials"]["test"]["configured"] is True
    assert after["credentials"]["test"]["last4"] == HASH_KEY[-4:]
    assert after["credentials"]["live"]["configured"] is False
    assert HASH_KEY not in res.text and HASH_IV not in res.text
    [audit] = o.rows(
        "SELECT target_kind, target_id, changes FROM audit_log "
        "WHERE event = 'einvoice.credential.update'"
    )
    assert audit == {
        "target_kind": "einvoice_setting",
        "target_id": company,
        "changes": {"changed": True},
    }

    # 缺欄位、特店編號格式不對：422，訊息不帶任何值
    res = o.send("PUT", f"{EINV}/credentials/test", {"merchant_id": "M1", "hash_key": HASH_KEY})
    assert error(res) == (422, "credential_invalid")
    assert HASH_KEY not in res.text
    res = o.put_keys("test", "M-1 !", HASH_KEY, HASH_IV)
    assert error(res) == (422, "credential_invalid")
    assert "M-1 !" not in res.text and HASH_KEY not in res.text
    assert o.put_keys("prod", "M1", HASH_KEY, HASH_IV).status_code == 404

    # 正式金鑰不改變狀態；換測試金鑰會清掉測試連線的結果
    assert o.put_keys("live", "MERCHANT2", HASH_KEY + "x", HASH_IV).status_code == 200
    assert o.ok(o.check_connection("test"))
    assert o.einv_settings()["test_ok_at"] is not None
    assert o.put_keys("test", "MERCHANT1", HASH_KEY, HASH_IV).status_code == 200
    again = o.einv_settings()
    assert again["status"] == "testing"
    assert again["test_ok_at"] is None
    assert again["credentials"]["live"]["last4"] == (HASH_KEY + "x")[-4:]

    # 業務角色：看得到設定，但不能改金鑰
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    o.patch_einvoice(SELLER)
    res = sales.get(SETTINGS)
    assert res.status_code == 200
    seen = res.json()
    # 只有 einvoice:read：看得到狀態、旗標與精靈進度，看不到特店編號、金鑰狀態、負責人與電話
    # （裁定 T8-c2）
    for key in ("merchant_id_test", "merchant_id_live", "credentials", "person_in_charge", "phone"):
        assert key not in seen
    assert "items" not in seen["trial"]
    assert seen["status"] == "testing" and seen["steps"]
    assert "MERCHANT1" not in res.text and HASH_KEY[-4:] not in res.text
    assert SELLER["person_in_charge"] not in res.text and SELLER["phone"] not in res.text
    assert error(sales.put_keys("test", "M1", HASH_KEY, HASH_IV)) == (403, "permission_denied")
    assert error(sales.check_connection("test")) == (403, "permission_denied")


def test_update_settings(einv_owner: EinvUser):
    o = einv_owner
    o.ready_books()
    version = o.einv_settings()["row_version"]
    res = o.patch(SETTINGS, {**SELLER, "wizard_acks": {"contract": True}}, record_version=version)
    assert res.status_code == 200, res.text
    out = o.einv_settings()
    assert {k: out[k] for k in SELLER} == SELLER
    assert out["wizard_acks"] == {"apply_tracks": False, "contract": True}
    done = {s["key"]: s["done"] for s in out["steps"]}
    assert (done["seller"], done["contract"], done["apply_tracks"]) == (True, True, False)
    # 負責人與電話是個資：稽核只記「已變更」
    [audit] = o.rows(
        "SELECT changes FROM audit_log WHERE event = 'einvoice.setting.update' ORDER BY id"
    )
    assert audit["changes"]["person_in_charge"] == {"changed": True}
    assert audit["changes"]["seller_name"] == {"from": None, "to": SELLER["seller_name"]}

    assert error(o.patch(SETTINGS, {"auto_issue": False})) == (428, "record_version_required")
    stale = o.patch(SETTINGS, {"auto_issue": False}, record_version=version)
    assert error(stale) == (409, "record_stale")
    secret = "x" * 61
    res = o.patch_einvoice({"seller_name": secret})
    assert error(res) == (422, "payload_invalid")
    assert secret not in res.text
    assert error(o.patch_einvoice({"seller_name": "甲\x00乙"})) == (422, "payload_invalid")
    assert error(o.patch_einvoice({"default_zero_tax_reason": "70"})) == (422, "payload_invalid")
    assert error(o.patch_einvoice({"wizard_acks": {"other": True}})) == (422, "payload_invalid")
    assert error(o.patch_einvoice({"status": "live"})) == (422, "payload_invalid")
    assert o.patch_einvoice({"seller_name": "  新名稱\n 有限公司 "}).status_code == 200
    assert o.einv_settings()["seller_name"] == "新名稱 有限公司"


def test_test_connection_with_stub(einv_owner: EinvUser, stub: EcpayStub):
    o = einv_owner
    o.ready_books()
    assert o.put_keys("test", STUB_MERCHANT_ID, STUB_HASH_KEY, STUB_HASH_IV).status_code == 200
    with factory.override(None):
        res = o.check_connection("test")
        assert res.status_code == 200, res.text
        assert o.einv_settings()["test_ok_at"] is not None
        assert stub.data_of(tracks.path("b2c", tracks.GOV))

        stub.set_mode("down")
        res = o.check_connection("test")
        assert error(res) == (502, "provider_error")
        assert res.json()["error"]["message"]
        assert STUB_HASH_KEY not in res.text and STUB_HASH_IV not in res.text
        stub.set_mode("ok")

        # 還沒填正式金鑰
        assert error(o.check_connection("live")) == (409, "credential_missing")
        # 金鑰錯誤：綠界不受理
        assert (
            o.put_keys("live", STUB_MERCHANT_ID, "WRONGKEY12345678", STUB_HASH_IV).status_code
            == 200
        )
        res = o.check_connection("live")
        assert error(res) == (502, "provider_error")
        assert "WRONGKEY12345678" not in res.text
        assert o.einv_settings()["live_ok_at"] is None
    assert error(o.post(f"{SETTINGS}/test-connection", {"environment": "prod"})) == (
        422,
        "payload_invalid",
    )


def test_connection_credential_changed_race(einv_owner: EinvUser):
    """連線測試呼叫加值中心期間有人換了金鑰：409 credential_changed，不記下測試成功。"""
    o = einv_owner
    o.ready_books()
    assert o.put_keys("test", "MERCHANT1", HASH_KEY, HASH_IV).status_code == 200

    class _Racing(SimulatedProvider):
        def list_tracks(self, period):  # type: ignore[no-untyped-def]
            with o.engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE integration_credential SET updated_at = updated_at + "
                        "interval '1 second' WHERE company_id = :c"
                    ),
                    {"c": o.company_id},
                )
            return super().list_tracks(period)

    with factory.override(lambda cid, _env: _Racing(cid)):
        assert error(o.check_connection("test")) == (409, "credential_changed")
    assert o.einv_settings()["test_ok_at"] is None


def test_provider_not_called_without_idempotency_key(einv_owner: EinvUser):
    """呼叫加值中心的命令沒有 Idempotency-Key 時先擋下（422 key_required），不會在外部留下發票。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    calls: list[str] = []

    class _Counting(SimulatedProvider):
        def issue(self, req):  # type: ignore[no-untyped-def]
            calls.append("issue")
            return super().issue(req)

        def list_tracks(self, period):  # type: ignore[no-untyped-def]
            calls.append("list_tracks")
            return super().list_tracks(period)

    headers = {k: v for k, v in o.headers().items() if k != "Idempotency-Key"}
    with factory.override(lambda cid, _env: _Counting(cid)):
        res = o.client.post(f"{EINV}/trials", json={"kind": "b2c"}, headers=headers)
        assert error(res) == (422, "key_required")
        res = o.client.post(
            f"{SETTINGS}/test-connection", json={"environment": "test"}, headers=headers
        )
        assert error(res) == (422, "key_required")
    assert calls == []
    assert o.rows("SELECT id FROM einvoice_trial") == []


def test_routes_404_in_simulation(client: TestClient):
    """設定精靈的路徑只在正式模式掛上；模擬模式與路徑不存在相同。"""
    assert client.get(SETTINGS).status_code == 404
    assert client.get(f"{EINV}/backlog").status_code == 404
    assert client.post(f"{EINV}/trials", json={"kind": "b2c"}).status_code == 404
