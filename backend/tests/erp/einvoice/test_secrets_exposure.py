"""金鑰與載具號碼不出現在日誌、錯誤、背景工作、收據、事件、稽核與 API 回應（Task 8；
Review Focus 2）。

整個流程走綠界替身（`EcpayStub`，`httpx.MockTransport`）與真的綠界轉接器（`factory.override(None)`
讓工廠從資料庫讀特店編號與金鑰）：設定金鑰、連線測試、試開並作廢、啟用、一次含金鑰的錯誤
（替身退回的訊息帶著 HashKey 與 HashIV）、一張手機條碼 `/ABC1234` 的發票，最後掃資料表全文、
攔截的日誌與 API 回應全文。
"""

from collections.abc import Iterator

import pytest
from loguru import logger

from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.ecpay import b2c
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.platform import http
from tests.erp.einvoice.helpers import EINV, EinvUser

CARRIER = "/ABC1234"
SECRETS = (STUB_HASH_KEY, STUB_HASH_IV, CARRIER)
# 未知的錯誤代碼：轉接器會把綠界的原始訊息（遮蔽後）放進給人看的訊息
UNKNOWN_CODE = 9999123
TABLES = ("audit_log", "receipt", "bg_job", "evt_business_event", "history", "einvoice_trial")


@pytest.fixture
def stub() -> Iterator[EcpayStub]:
    s = EcpayStub()
    http.set_transport_for_tests(s.transport())
    yield s


@pytest.fixture
def log_lines() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


def _clean(text: str, where: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{where} 含有不該出現的值"


def test_secrets_never_in_logs_errors_audit_api(
    einv_owner: EinvUser, stub: EcpayStub, log_lines: list[str]
):
    o = einv_owner
    o.ready_einvoice(live=False)
    responses: list[str] = []
    with factory.override(None):
        for environment in ("test", "live"):
            res = o.put_keys(environment, STUB_MERCHANT_ID, STUB_HASH_KEY, STUB_HASH_IV)
            assert res.status_code == 200, res.text
            responses.append(res.text)
            res = o.check_connection(environment)
            assert res.status_code == 200, res.text
        # 試開被退回、訊息帶著金鑰：502 的訊息要遮蔽
        stub.set_mode(
            "reject_next",
            code=UNKNOWN_CODE,
            message=f"簽章錯誤 HashKey={STUB_HASH_KEY} HashIV={STUB_HASH_IV}",
        )
        res = o.trial("b2c")
        assert res.status_code == 502, res.text
        assert "***" in res.json()["error"]["message"]
        responses.append(res.text)
        for kind in ("b2c", "b2b"):
            res = o.trial(kind)
            assert res.status_code == 200, res.text
            res = o.void_trial(res.json()["result"])
            assert res.status_code == 200, res.text
        res = o.activate()
        assert res.status_code == 200, res.text

        # 連線失敗的錯誤回應
        stub.set_mode("down")
        res = o.check_connection("live")
        assert res.status_code == 502
        responses.append(res.text)
        stub.set_mode("ok")

        # 綠界退回、訊息帶著金鑰：發票的 last_error_message 要遮蔽
        stub.set_mode(
            "reject_next",
            code=UNKNOWN_CODE,
            message=f"簽章錯誤 HashKey={STUB_HASH_KEY} HashIV={STUB_HASH_IV} 載具 {CARRIER}",
        )
        _shipment, rejected_rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
        o.run_jobs()
        rejected = o.invoice_of(rejected_rid)
        assert rejected["status"] == "rejected"
        # 綠界的原始訊息確實進到了錯誤訊息（金鑰與載具被換成 ***），掃描才有意義
        assert "***" in rejected["last_error_message"]

        # 正常開出的手機條碼發票
        _shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
        o.run_jobs()
        issued = o.invoice_of(rid)
        assert issued["status"] == "issued"
        # 綠界確實收到了載具號碼（只在送出那一刻解開）
        assert any(d.get("CarrierNum") == CARRIER for d in stub.data_of(b2c.ISSUE))

    # 資料表全文
    for table in TABLES:
        for row in o.rows(f"SELECT t::text AS text FROM {table} t"):
            _clean(row["text"], table)
    for row in o.rows("SELECT last_error_message, carrier_id_enc FROM einvoice"):
        _clean(row["last_error_message"] or "", "einvoice.last_error_message")
        _clean(row["carrier_id_enc"] or "", "einvoice.carrier_id_enc")
    for row in o.rows("SELECT ciphertext FROM integration_credential"):
        _clean(row["ciphertext"], "integration_credential.ciphertext")

    # API 回應全文
    responses.append(o.get(f"{EINV}/settings").text)
    responses.append(o.get(f"{EINV}/backlog").text)
    listing = o.get(f"{EINV}/invoices")
    assert listing.status_code == 200
    responses.append(listing.text)
    ids = {item["id"] for item in listing.json()["items"]}
    assert {str(rejected["id"]), str(issued["id"])} <= ids
    for invoice_id in ids:
        detail = o.get(f"{EINV}/invoices/{invoice_id}")
        assert detail.status_code == 200
        responses.append(detail.text)
    responses.append(o.get("/api/v1/company/audit").text)
    for i, text in enumerate(responses):
        _clean(text, f"API 回應 {i}")

    # 攔截的日誌
    assert log_lines, "應該有對外連線的日誌"
    _clean("\n".join(log_lines), "日誌")
