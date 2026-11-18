"""手動作廢與註銷重開（Task 5）：作廢規則、訂金發票作廢回呼、註銷重開的連結與回呼、事件日期是
臺灣日期、加值中心不支援註銷時改送作廢。"""

import dataclasses
import uuid
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice import api
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import (
    Capabilities,
    ProviderAck,
    ProviderError,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay import b2b, b2c
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import http
from tests.erp.einvoice.helpers import EinvUser, PinnedClock
from tests.erp.einvoice.test_api import _channel_sale
from tests.erp.helpers import SALES_ORDERS, SHIPMENTS, add_member
from tests.prod_helpers import TAX_IDS, error

BUYER = {"name": "甲公司", "email": "buyer@example.com"}


def tpe(y: int, m: int, d: int, h: int = 10, minute: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=TAIPEI).astimezone(UTC)


def _deposit_invoice(o: EinvUser, **order_fields: object) -> tuple[str, dict]:
    """下一張訂單收 1,050 元訂金並開出訂金發票，回傳（訂單 id, 訂金發票）。"""
    order = o.sale_order(**order_fields)
    res = o.verb(SALES_ORDERS, order, "set_deposit", {"total": 1050})
    assert res.status_code == 200, res.text
    o.run_jobs()
    [deposit] = o.rows("SELECT * FROM sal_deposit WHERE order_id = :o", o=order)
    inv = o.invoice_of(deposit["request_id"])
    assert inv["status"] == "issued"
    return order, inv


def test_manual_void_rules(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 20))
    o.login()
    company = o.ready_einvoice()
    # 出貨單的發票：要退貨請開退回單
    _shipment, sale_rid = o.sell()
    o.run_jobs()
    sale_inv = o.invoice_of(sale_rid)
    res = o.void_invoice(sale_inv["id"], {"reason": "客戶取消"})
    assert error(res) == (409, "invoice_void_use_return")
    assert sale_inv["source_doc_no"] in res.json()["error"]["message"]
    assert "註銷重開" in res.json()["error"]["message"]
    # 原因空白
    assert error(o.void_invoice(sale_inv["id"], {"reason": "  "})) == (422, "reason_required")
    assert error(o.void_invoice(sale_inv["id"], {})) == (422, "reason_required")
    # 訂金發票作廢 → 子專案 2 寫 sales.deposit_invoice_voided
    _order, dep_inv = _deposit_invoice(o)
    res = o.void_invoice(dep_inv["id"], {"reason": "訂金退回"})
    assert res.status_code == 200, res.text
    assert o.invoice(dep_inv["id"])["status"] == "void_pending"
    [void] = o.voids_of(dep_inv["id"])
    assert (void["kind"], void["reason"], void["request_id"]) == ("void", "訂金退回", None)
    assert void["requested_by"] == o.account_id
    o.run_jobs()
    assert o.invoice(dep_inv["id"])["status"] == "voided"
    [voided] = o.events_of("sales.deposit_invoice_voided")
    assert voided["payload"]["invoice_no"] == dep_inv["number"]
    [deposit] = o.rows("SELECT * FROM sal_deposit WHERE request_id = :r", r=dep_inv["request_id"])
    assert (deposit["status"], deposit["invoice_no"]) == ("requested", None)
    [event] = o.events_of("invoice.voided")
    assert event["payload"]["request_id"] == dep_inv["request_id"]
    # 已扣抵到出貨發票的訂金發票不能作廢（裁定 R-30）
    order, applied_inv = _deposit_invoice(o)
    o.ship(order)
    res = o.void_invoice(applied_inv["id"], {"reason": "訂金退回"})
    assert error(res) == (409, "invoice_void_deposit_applied")
    # 註銷重開同樣擋下（綠界的註銷是作廢再重開；SP4 最終審查 M-8），明細也不給按
    res = o.cancel_reissue(applied_inv["id"], {"reason": "買方打錯", "corrections": {}})
    assert error(res) == (409, "invoice_void_deposit_applied")
    detail = o.get(f"/api/v1/einvoice/invoices/{applied_inv['id']}").json()
    assert detail["actions"]["cancel_reissue"] == {
        "allowed": False,
        "explanation": "這張訂金發票已經扣抵到出貨發票，不能作廢；請改開折讓單",
    }
    # B2B 沒勾「已聯絡買方」
    _order, b2b_inv = _deposit_invoice(o, buyer_tax_id=TAX_IDS[1], buyer=BUYER)
    assert b2b_inv["kind"] == "b2b"
    res = o.void_invoice(b2b_inv["id"], {"reason": "訂金退回"})
    assert error(res) == (422, "payload_invalid")
    assert res.json()["error"]["message"] == "作廢 B2B 發票前，請先聯絡買方取回或確認作廢"
    # 業務角色不能作廢
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    res = sales.void_invoice(b2b_inv["id"], {"reason": "訂金退回", "buyer_contacted": True})
    assert res.status_code == 403, res.text
    res = o.void_invoice(b2b_inv["id"], {"reason": "訂金退回", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    # 上一期的發票 → 409 void_not_allowed，提示改開全額折讓單
    _order, old_inv = _deposit_invoice(o)
    clk.set(tpe(2027, 1, 5), o)
    res = o.void_invoice(old_inv["id"], {"reason": "訂金退回"})
    assert error(res) == (409, "void_not_allowed")
    detail = res.json()["error"]["detail"]
    assert detail["alternative"] == {"kind": "allowance", "label": "改開全額折讓單"}
    assert detail["reason"] == "這張發票是上一期的，不能作廢，系統會改開一張全額折讓單"
    assert o.invoice(old_inv["id"])["status"] == "issued"
    # 舊的紀錄版本 → 409 record_stale
    stale = o.einv_post(f"/invoices/{old_inv['id']}/void", 999, {"reason": "x"})
    assert error(stale) == (409, "record_stale")
    # 有折讓的發票不能作廢
    clk.set(tpe(2026, 11, 21), o)
    assert o.manual_allowance(old_inv["id"], 100).status_code == 200
    res = o.void_invoice(old_inv["id"], {"reason": "訂金退回"})
    assert error(res) == (409, "void_not_allowed")
    assert res.json()["error"]["detail"]["reason"] == (
        "這張發票已經開過折讓單，不能再作廢，請改開折讓單"
    )


def test_cancel_reissue_links_and_callback(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    o = einv_owner
    company = o.ready_einvoice()
    shipment, rid = o.sell(buyer_tax_id=TAX_IDS[1], buyer=BUYER)
    o.run_jobs()
    old = o.invoice_of(rid)
    assert (old["kind"], old["buyer_tax_id"]) == ("b2b", TAX_IDS[1])
    bad = o.cancel_reissue(
        old["id"],
        {
            "reason": "統編打錯",
            "buyer_contacted": True,
            "corrections": {"buyer_tax_id": "12345678"},
        },
    )
    assert error(bad) == (422, "payload_invalid")
    assert error(o.cancel_reissue(old["id"], {"corrections": {}})) == (422, "reason_required")
    fix = {"reason": "統編打錯", "corrections": {"buyer_tax_id": TAX_IDS[2]}}
    # B2B 註銷重開同樣要先聯絡買方（修正回合 M-8）
    res = o.cancel_reissue(old["id"], fix)
    assert error(res) == (422, "payload_invalid")
    assert res.json()["error"]["message"] == "作廢 B2B 發票前，請先聯絡買方取回或確認作廢"
    res = o.cancel_reissue(old["id"], {**fix, "buyer_contacted": True})
    assert res.status_code == 200, res.text
    assert o.invoice(old["id"])["status"] == "cancel_pending"
    o.run_jobs()
    first, new = o.invoices_of(rid)
    assert first["id"] == old["id"]
    assert (first["status"], first["reissued_to_id"]) == ("cancelled", new["id"])
    assert (new["status"], new["purpose"], new["reissued_from_id"]) == (
        "issued",
        "reissue",
        old["id"],
    )
    assert new["buyer_tax_id"] == TAX_IDS[2] and new["number"] != old["number"]
    assert (new["total_amount"], new["sales_amount"], new["tax_amount"]) == (
        old["total_amount"],
        old["sales_amount"],
        old["tax_amount"],
    )
    assert [x["amount"] for x in o.lines_of(new["id"])] == [
        x["amount"] for x in o.lines_of(old["id"])
    ]
    assert o.doc(SHIPMENTS, shipment)["invoice_no"] == new["number"]
    [event] = o.events_of("invoice.cancelled")
    assert event["payload"] == {
        "schema": 1,
        "invoice_id": str(old["id"]),
        "number": old["number"],
        "reissued_invoice_id": str(new["id"]),
    }
    assert len(o.events_of("invoice.issued")) == 2
    [void] = o.voids_of(old["id"])
    assert (void["kind"], void["status"]) == ("cancel", "done")
    assert void["corrections"] == {"buyer_tax_id": TAX_IDS[2]}
    # 裁定 R-22：註銷重開的新發票帶著原發票的通路欄位；B2C 改成 B2B 時明細改為未稅額
    channel_rid = _channel_sale(o, prod_engine, prod_settings, company)
    o.run_jobs()
    channel_old = o.invoice_of(channel_rid)
    res = o.cancel_reissue(
        channel_old["id"],
        {"reason": "要打統編", "corrections": {"buyer_tax_id": TAX_IDS[3], "buyer_name": "乙公司"}},
    )
    assert res.status_code == 200, res.text
    o.run_jobs()
    _cancelled, channel_new = o.invoices_of(channel_rid)
    assert (channel_new["channel_account_id"], channel_new["channel_order_no"]) == (
        channel_old["channel_account_id"],
        "SP-0001",
    )
    assert (channel_new["kind"], channel_new["sales_amount"], channel_new["tax_amount"]) == (
        "b2b",
        10000,
        500,
    )
    assert sum(x["amount"] for x in o.lines_of(channel_new["id"])) == 10000
    with Session(prod_engine) as db:
        ref = api.invoice_ref(db, uuid.UUID(company), channel_new["id"])
    assert ref is not None
    assert (ref.channel_account_id, ref.channel_order_no) == (
        channel_old["channel_account_id"],
        "SP-0001",
    )


def test_event_occurred_on_dates(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """2027-01-01 00:30（臺灣）時 UTC 還是 2026-12-31：事件日期都是臺灣日期。"""
    o = einv_owner
    PinnedClock(monkeypatch, tpe(2027, 1, 1, 0, 30))
    o.login()
    o.ready_einvoice()
    _order, dep_inv = _deposit_invoice(o)
    _sh, allowance_rid = o.sell()
    _sh, cancel_rid = o.sell()
    o.run_jobs()
    assert o.void_invoice(dep_inv["id"], {"reason": "訂金退回"}).status_code == 200
    res = o.manual_allowance(o.invoice_of(allowance_rid)["id"], 100)
    assert res.status_code == 200, res.text
    allowance_id = res.json()["result"]
    o.run_jobs()
    assert o.void_allowance(allowance_id).status_code == 200
    cancel_inv = o.invoice_of(cancel_rid)
    res = o.cancel_reissue(cancel_inv["id"], {"reason": "品名打錯", "corrections": {}})
    assert res.status_code == 200, res.text
    o.run_jobs()
    for event_type in (
        "invoice.voided",
        "allowance.issued",
        "allowance.voided",
        "invoice.cancelled",
    ):
        [event] = o.events_of(event_type)
        assert event["occurred_on"] == date(2027, 1, 1), event_type
    [voided] = o.events_of("invoice.voided")
    assert (voided["payload"]["voided_on"], voided["payload"]["period"]) == ("2027-01-01", "11602")
    [issued] = o.events_of("allowance.issued")
    assert issued["payload"]["issued_on"] == "2027-01-01"
    assert o.allowance_row(allowance_id)["allowance_number"] == "AL-202701-0001"


class _NoCancel(SimulatedProvider):
    calls: list[str] = []

    def void(self, req: VoidRequest) -> ProviderAck:
        _NoCancel.calls.append("void")
        return super().void(req)

    def cancel_for_reissue(self, req: VoidRequest) -> ProviderAck:
        _NoCancel.calls.append("cancel_for_reissue")
        return super().cancel_for_reissue(req)

    def capabilities(self) -> Capabilities:
        return dataclasses.replace(super().capabilities(), cancel_for_reissue=False)


def test_cancel_unsupported_falls_back_to_void(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    _NoCancel.calls = []
    with factory.override(lambda cid, _env: _NoCancel(cid)):
        shipment, rid = o.sell()
        o.run_jobs()
        old = o.invoice_of(rid)
        res = o.cancel_reissue(
            old["id"], {"reason": "Email 打錯", "corrections": {"buyer_email": "new@example.com"}}
        )
        assert res.status_code == 200, res.text
        o.run_jobs()
    assert _NoCancel.calls == ["void"]
    first, new = o.invoices_of(rid)
    assert first["status"] == "cancelled"
    [void] = o.voids_of(first["id"])
    assert (void["kind"], void["status"]) == ("cancel", "done")
    assert (new["status"], new["buyer_email"]) == ("issued", "new@example.com")
    assert o.doc(SHIPMENTS, shipment)["invoice_no"] == new["number"]


def test_ambiguous_void_recovers_by_query(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """作廢送出後沒有回應 → 下一次先查詢，加值中心已作廢就記為完成，不再送一次。"""
    o = einv_owner
    o.ready_einvoice()
    _order, dep_inv = _deposit_invoice(o)
    real_void = SimulatedProvider.void
    calls: list[str] = []

    def void_then_timeout(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
        calls.append(req.number)
        real_void(self, req)
        raise ProviderError("ambiguous", "TIMEOUT", "連線逾時，沒有收到回應")

    monkeypatch.setattr(SimulatedProvider, "void", void_then_timeout)
    assert o.void_invoice(dep_inv["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs("einvoice.void")
    [void] = o.voids_of(dep_inv["id"])
    assert (void["status"], void["needs_query"]) == ("issuing", True)
    assert o.invoice(dep_inv["id"])["status"] == "void_pending"
    o.make_due()
    o.run_jobs()
    [void] = o.voids_of(dep_inv["id"])
    assert (void["status"], void["attempts"]) == ("done", 1)
    assert o.invoice(dep_inv["id"])["status"] == "voided"
    assert calls == [dep_inv["number"]]
    assert len(o.events_of("invoice.voided")) == 1


def test_rejected_void_restores_invoice(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    _order, dep_inv = _deposit_invoice(o)

    def refuse(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
        raise ProviderError("rejected", "SIM_REFUSED", "模擬情境：加值中心退回這次作廢。")

    monkeypatch.setattr(SimulatedProvider, "void", refuse)
    assert o.void_invoice(dep_inv["id"], {"reason": "訂金退回"}).status_code == 200
    o.run_jobs()
    [void] = o.voids_of(dep_inv["id"])
    assert (void["status"], void["last_error_code"]) == ("rejected", "SIM_REFUSED")
    inv = o.invoice(dep_inv["id"])
    assert (inv["status"], inv["last_error_code"]) == ("issued", "SIM_REFUSED")
    assert o.events_of("invoice.voided") == []


def test_tax_id_invoice_void_and_allowance_use_b2c_api(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """T5／T6 合併點：有統編的發票（kind=b2b）在綠界走 B2C API，折讓、折讓作廢與作廢也都走 B2C
    端點，不碰 B2B 存證 API。"""
    o = einv_owner
    monkeypatch.setattr(clock, "utcnow", lambda: tpe(2026, 11, 5))
    o.login()
    stub = EcpayStub()
    http.set_transport_for_tests(stub.transport())
    provider = EcpayProvider(
        o.app_settings,
        environment="test",
        merchant_id=STUB_MERCHANT_ID,
        hash_key=SecretStr(STUB_HASH_KEY),
        hash_iv=SecretStr(STUB_HASH_IV),
    )
    with factory.override(lambda _cid, _env: provider):
        o.ready_einvoice()
        shipment, rid = o.sell(buyer_tax_id=TAX_IDS[1], buyer=BUYER)
        o.run_jobs()
        inv = o.invoice_of(rid)
        assert (inv["status"], inv["kind"]) == ("issued", "b2b")
        res = o.manual_allowance(inv["id"], 1000)  # B2B 單價是未稅：折讓 1,000 + 稅 50
        assert res.status_code == 200, res.text
        allowance_id = res.json()["result"]
        o.run_jobs()
        allowance = o.allowance_row(allowance_id)
        assert (allowance["status"], allowance["total"]) == ("issued", 1050)
        assert allowance["provider_allowance_no"]
        assert o.void_allowance(allowance_id).status_code == 200
        o.run_jobs()
        assert o.allowance_row(allowance_id)["status"] == "voided"
        o.return_shipment(shipment, "1")  # 同期整筆退回 → 作廢
        o.run_jobs()
    assert o.invoice(inv["id"])["status"] == "voided"
    [sent_allowance] = stub.data_of(b2c.ALLOWANCE)
    assert sent_allowance["InvoiceNo"] == inv["number"]
    assert sent_allowance["AllowanceAmount"] == 1050
    assert len(stub.data_of(b2c.ALLOWANCE_INVALID)) == 1
    [sent_void] = stub.data_of(b2c.INVALID)
    assert sent_void["InvoiceNo"] == inv["number"]
    for path in (b2b.ISSUE, b2b.INVALID, b2b.ALLOWANCE, b2b.CANCEL_ALLOWANCE):
        assert stub.data_of(path) == [], path
