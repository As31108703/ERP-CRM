"""手動開立、重新送出與修正被退回的發票（Task 7）。"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from src.core import clock
from src.modules.einvoice.providers.base import IssueRequest, IssueResult, ProviderError
from src.modules.einvoice.providers.simulated import SimulatedProvider
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import add_member
from tests.prod_helpers import error

INVOICES = f"{EINV}/invoices"
SERVICE = {
    "description": "顧問服務",
    "qty": "1",
    "unit_price_minor": 1000000,
    "tax_type": "taxable",
}
B2B_BUYER = {
    "buyer_tax_id": "12345675",
    "buyer_name": "乙公司",
    "buyer_address": "臺北市信義路 1 號",
}


def _manual(o: EinvUser, **fields: object) -> dict:
    body = {"price_includes_tax": False, "lines": [SERVICE], **B2B_BUYER, **fields}
    return body


def test_manual_b2b_service_invoice(einv_owner: EinvUser, erp_app: TestClient, prod_engine: Engine):
    o = einv_owner
    company = o.ready_einvoice()
    invoice_id = o.create_doc(INVOICES, {**_manual(o), "remark": "11 月顧問費"})
    inv = o.invoice(invoice_id)
    assert (inv["status"], inv["kind"], inv["source_kind"]) == ("queued", "b2b", "manual")
    assert inv["source_id"] is None and inv["request_id"] is None
    assert inv["created_by"] == o.account_id and inv["remark"] == "11 月顧問費"
    o.run_jobs()
    inv = o.invoice(invoice_id)
    assert inv["status"] == "issued" and inv["number"] is not None
    assert (inv["sales_amount"], inv["tax_amount"], inv["total_amount"]) == (10000, 500, 10500)
    [line] = o.lines_of(invoice_id)
    assert (line["description"], line["amount"], line["unit_price_minor"]) == (
        "顧問服務",
        10000,
        1000000,
    )
    [event] = o.events_of("invoice.issued")
    assert event["payload"]["source_kind"] == "manual"
    # 沒有請求：不回呼子專案 2
    assert o.jobs_of("einvoice.callback") == []
    [audit] = o.rows(
        "SELECT * FROM audit_log WHERE event = 'einvoice.issue_manual' AND target_id = :i",
        i=invoice_id,
    )
    assert audit["target_kind"] == "einvoice"

    # 含稅單價的 B2C 發票，手機條碼加密保存
    body = {
        "price_includes_tax": True,
        "lines": [
            {"description": "維修", "qty": "2", "unit_price_minor": 52500, "tax_type": "taxable"},
            {"description": "書", "qty": "1", "unit_price_minor": 30000, "tax_type": "exempt"},
        ],
        "carrier_type": "3J0002",
        "carrier_id": "/ABC1234",
    }
    b2c_id = o.create_doc(INVOICES, body)
    b2c = o.invoice(b2c_id)
    assert (b2c["kind"], b2c["tax_type"], b2c["carrier_type"]) == ("b2c", "9", "3J0002")
    assert b2c["carrier_id_enc"] and "/ABC1234" not in b2c["carrier_id_enc"]
    assert (b2c["sales_amount"], b2c["free_tax_sales_amount"], b2c["total_amount"]) == (
        1050,
        300,
        1350,
    )
    assert (b2c["taxable_net"], b2c["taxable_tax"]) == (1000, 50)
    assert [line["amount"] for line in o.lines_of(b2c_id)] == [1050, 300]

    # 檢查與自動開立相同：統編檢查碼、有統編的交付方式、載具格式；不建立發票
    before = len(o.rows("SELECT id FROM einvoice"))
    assert error(o.post(INVOICES, _manual(o, buyer_tax_id="12345678"))) == (
        422,
        "buyer_tax_id_invalid",
    )
    no_delivery = _manual(o, buyer_name=None, buyer_address=None)
    assert error(o.post(INVOICES, no_delivery)) == (422, "b2b_delivery_missing")
    bad_carrier = {**body, "carrier_id": "/AB12"}
    assert error(o.post(INVOICES, bad_carrier)) == (422, "carrier_invalid")
    assert error(o.post(INVOICES, {**body, "lines": []})) == (422, "payload_invalid")
    assert error(o.post(INVOICES, {**body, "extra": 1})) == (422, "payload_invalid")
    assert len(o.rows("SELECT id FROM einvoice")) == before

    # 設定不是 live
    o.set_einvoice(status="testing")
    res = o.post(INVOICES, _manual(o))
    assert error(res) == (409, "einvoice_not_live")
    assert res.json()["error"]["message"] == "電子發票還沒啟用，請先完成『電子發票設定』"
    o.set_einvoice(status="live")

    # 倉管不能開立
    keeper = EinvUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.post(INVOICES, _manual(o)).status_code == 403


def test_retry_and_fix_rejected(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    # 統編 00000000：模擬加值中心退回
    shipment, rid = o.sell(buyer_tax_id="00000000")
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert inv["status"] == "rejected"
    path = f"{INVOICES}/{inv['id']}"
    # 修正的欄位要重新檢查
    res = o.patch(path, {"buyer_tax_id": "12345678"}, record_version=inv["row_version"])
    assert error(res) == (422, "buyer_tax_id_invalid")
    assert error(o.patch(path, {"buyer_tax_id": "12345675"})) == (428, "record_version_required")
    res = o.patch(path, {"buyer_tax_id": "12345675"}, record_version=inv["row_version"] + 5)
    assert error(res) == (409, "record_stale")
    res = o.patch(path, {"buyer_tax_id": "12345675"}, record_version=inv["row_version"])
    assert res.status_code == 200, res.text
    fixed = o.invoice(inv["id"])
    assert (fixed["status"], fixed["buyer_tax_id"], fixed["last_error_code"]) == (
        "queued",
        "12345675",
        None,
    )
    o.run_jobs()
    fixed = o.invoice(inv["id"])
    assert fixed["status"] == "issued"
    [row] = o.rows("SELECT invoice_no FROM sal_shipment WHERE id = :s", s=shipment)
    assert row["invoice_no"] == fixed["number"]
    # 已開立的發票不能修正
    res = o.patch(path, {"buyer_name": "丙公司"}, record_version=fixed["row_version"])
    assert error(res) == (409, "invoice_status")

    # 修正時拿掉統編：改開 B2C，金額與明細改成含稅
    _s2, rid2 = o.sell(buyer_tax_id="00000000")
    o.run_jobs()
    inv2 = o.invoice_of(rid2)
    assert (inv2["status"], inv2["kind"], inv2["sales_amount"]) == ("rejected", "b2b", 10000)
    res = o.patch(
        f"{INVOICES}/{inv2['id']}", {"buyer_tax_id": None}, record_version=inv2["row_version"]
    )
    assert res.status_code == 200, res.text
    b2c = o.invoice(inv2["id"])
    assert (b2c["kind"], b2c["sales_amount"], b2c["tax_amount"], b2c["total_amount"]) == (
        "b2c",
        10500,
        0,
        10500,
    )
    assert [line["amount"] for line in o.lines_of(inv2["id"])] == [10500]
    assert b2c["carrier_type"] == "vendor"  # 買方有 Email：會員載具

    # 重新送出：只限等待送出、而且送出失敗過的發票
    original = SimulatedProvider.issue
    down = {"on": True}

    def flaky(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        if down["on"]:
            raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")
        return original(self, req)

    monkeypatch.setattr(SimulatedProvider, "issue", flaky)
    _s3, rid3 = o.sell()
    o.run_jobs()
    inv3 = o.invoice_of(rid3)
    assert (inv3["status"], inv3["last_error_code"]) == ("queued", "SIM_DOWN")
    generation = inv3["send_generation"]
    down["on"] = False
    res = o.post(f"{INVOICES}/{inv3['id']}/retry", {}, record_version=inv3["row_version"])
    assert res.status_code == 200, res.text
    assert o.invoice(inv3["id"])["send_generation"] == generation + 1
    o.run_jobs()
    assert o.invoice(inv3["id"])["status"] == "issued"
    again = o.invoice(inv3["id"])
    res = o.post(f"{INVOICES}/{inv3['id']}/retry", {}, record_version=again["row_version"])
    assert error(res) == (409, "invoice_status")


def test_b2b_delivery_checked_when_building(einv_owner: EinvUser):
    """Task 6 交接：有統編的發票沒有買方名稱與地址、也沒有 Email 時，組發票時就退回（模擬與正式
    一樣），不排入送出；補上 Email 修正後送出。"""
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell(buyer_tax_id="12345675", buyer={"name": "乙公司"})
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["kind"], inv["last_error_code"]) == (
        "rejected",
        "b2b",
        "b2b_delivery_missing",
    )
    assert o.jobs_of("einvoice.issue") == []
    detail = o.ok(o.get(f"{INVOICES}/{inv['id']}"))
    assert detail["actions"]["fix"] is True
    assert detail["last_error"]["code"] == "b2b_delivery_missing"
    path = f"{INVOICES}/{inv['id']}"
    res = o.patch(path, {"buyer_address": None}, record_version=inv["row_version"])
    assert error(res) == (422, "b2b_delivery_missing")
    res = o.patch(path, {"buyer_email": "ap@example.com"}, record_version=inv["row_version"])
    assert res.status_code == 200, res.text
    o.run_jobs()
    fixed = o.invoice(inv["id"])
    assert (fixed["status"], fixed["buyer_email"]) == ("issued", "ap@example.com")
    [row] = o.rows("SELECT invoice_no FROM sal_shipment WHERE id = :s", s=shipment)
    assert row["invoice_no"] == fixed["number"]


def test_number_unique_per_period(
    einv_owner: EinvUser, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """裁定 T7-c1：字軌號碼每期重新分配，同一個號碼在不同期別可以再用；同一期別仍然擋下。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, datetime(2026, 9, 15, 2, 0, tzinfo=UTC))
    o.login()
    o.ready_einvoice()
    sep = o.create_doc(INVOICES, _manual(o))
    o.run_jobs()
    clk.set(datetime(2026, 11, 20, 2, 0, tzinfo=UTC), o)
    nov = o.create_doc(INVOICES, _manual(o))
    o.run_jobs()
    first, second = o.invoice(sep), o.invoice(nov)
    assert (first["period"], second["period"]) == ("11510", "11512")
    assert first["number"] == second["number"] == "ZZ00000000"
    assert second["status"] == "issued"

    def same_number(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        return IssueResult("ZZ00000000", "1234", clock.utcnow())

    monkeypatch.setattr(SimulatedProvider, "issue", same_number)
    third = o.create_doc(INVOICES, _manual(o))
    o.run_jobs()
    inv = o.invoice(third)
    assert (inv["status"], inv["last_error_code"], inv["number"]) == (
        "rejected",
        "duplicate_number",
        None,
    )
    # 資料庫的唯一鍵也是（公司, 期別, 號碼）
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE einvoice SET number = 'ZZ00000000', random_number = '1234', "
                "issued_at = now(), period = '11512', status = 'issued' WHERE id = :i"
            ),
            {"i": third},
        )


def test_maybe_issued_cannot_be_edited(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """修正回合 1 I-1：`duplicate_number`（加值中心可能已開出）不能改欄位，只能原樣重新送出，
    送出工作先查詢。"""
    o = einv_owner
    o.ready_einvoice()
    _s1, rid1 = o.sell()
    o.run_jobs()
    taken = o.invoice_of(rid1)["number"]
    original = SimulatedProvider.issue
    same = {"on": True}

    def maybe_same(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        if same["on"]:
            return IssueResult(taken, "1234", clock.utcnow())
        return original(self, req)

    monkeypatch.setattr(SimulatedProvider, "issue", maybe_same)
    _s2, rid2 = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid2)
    assert (inv["status"], inv["last_error_code"], inv["needs_query"]) == (
        "rejected",
        "duplicate_number",
        True,
    )
    actions = o.ok(o.get(f"{INVOICES}/{inv['id']}"))["actions"]
    assert (actions["fix"], actions["retry"]) == (False, True)
    path = f"{INVOICES}/{inv['id']}"
    res = o.patch(path, {"buyer_name": "丙"}, record_version=inv["row_version"])
    assert error(res) == (409, "invoice_not_fixable")
    assert "可能已在加值中心開出" in res.json()["error"]["message"]
    same["on"] = False
    res = o.post(f"{path}/retry", {}, record_version=inv["row_version"])
    assert res.status_code == 200, res.text
    assert o.invoice(inv["id"])["status"] == "queued"
    o.run_jobs()
    done = o.invoice(inv["id"])
    assert done["status"] == "issued" and done["number"] != taken


def test_fix_keeps_paper_request(einv_owner: EinvUser):
    """裁定 T7-c4：修正時依發票自己的列印註記判斷交付方式：要紙本的有統編發票，拿掉地址後
    即使有 Email 也不行。"""
    o = einv_owner
    o.ready_einvoice()
    buyer = {"name": "乙公司", "address": "臺北市信義路 1 號", "email": "ap@example.com"}
    _s, rid = o.sell(buyer_tax_id="00000000", buyer=buyer, want_paper=True)
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["print_mark"]) == ("rejected", True)
    path = f"{INVOICES}/{inv['id']}"
    res = o.patch(
        path, {"buyer_tax_id": "12345675", "buyer_address": None}, record_version=inv["row_version"]
    )
    assert error(res) == (422, "b2b_delivery_missing")
    res = o.patch(path, {"buyer_tax_id": "12345675"}, record_version=inv["row_version"])
    assert res.status_code == 200, res.text
    assert o.invoice(inv["id"])["print_mark"] is True
