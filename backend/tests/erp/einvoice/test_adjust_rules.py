"""退回時自動判斷作廢或折讓（Task 5）：同期全數退回作廢、跨期改折讓、按月申報同月才能作廢、
原發票還沒開出時等待（裁定 R-13）與撤回（裁定 R-14）、訂金扣抵拆成訂金發票的折讓（裁定 R-24）、
自動折讓的尾差與超額（裁定 R-31）。"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.einvoice import issuing
from src.modules.einvoice.periods import TAIPEI
from tests.erp.einvoice.helpers import EinvUser, PinnedClock
from tests.erp.helpers import SALES_ORDERS, SALES_RETURNS, SHIPMENTS, erp_ctx
from tests.prod_helpers import error


def tpe(y: int, m: int, d: int, h: int = 10, minute: int = 0) -> datetime:
    """臺灣時間 → UTC。"""
    return datetime(y, m, d, h, minute, tzinfo=TAIPEI).astimezone(UTC)


def _adjustment_requests(o: EinvUser) -> list[dict]:
    return o.rows("SELECT * FROM evt_invoice_request WHERE kind = 'adjustment' ORDER BY id")


def test_full_return_same_period_voids(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert inv["status"] == "issued"
    clk.set(tpe(2026, 11, 20), o)
    ret = o.return_shipment(shipment, "1")
    [void] = o.voids_of(inv["id"])
    assert (void["kind"], void["status"], void["reason"]) == ("void", "queued", void["reason"])
    assert void["reason"].startswith("銷貨退回 SR-")
    assert o.invoice(inv["id"])["status"] == "void_pending"
    # 在退回過帳的命令內建立作廢：稽核目標仍是退回單
    [posted] = o.rows(
        "SELECT target_kind, target_id FROM audit_log WHERE event = 'sales_return.post'"
    )
    assert (posted["target_kind"], posted["target_id"]) == ("sales_return", ret)
    o.run_jobs()
    assert o.invoice(inv["id"])["status"] == "voided"
    assert o.voids_of(inv["id"])[0]["status"] == "done"
    [event] = o.events_of("invoice.voided")
    payload = event["payload"]
    assert (payload["number"], payload["voided_on"], payload["period"]) == (
        inv["number"],
        "2026-11-20",
        "11512",
    )
    assert payload["request_id"] == rid
    assert str(event["occurred_on"]) == "2026-11-20"
    doc = o.doc(SALES_RETURNS, ret)
    assert doc["adjustment_label"] == "原發票已作廢"
    assert o.doc(SHIPMENTS, shipment)["invoice_voided_at"] is not None
    [request] = _adjustment_requests(o)
    assert (request["status"], request["invoice_no"]) == ("done", inv["number"])
    assert o.allowances_of(inv["id"]) == []


def test_full_return_next_period_allowance(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 12, 28))
    o.login()
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    clk.set(tpe(2027, 1, 3), o)
    ret = o.return_shipment(shipment, "1")
    assert o.voids_of(inv["id"]) == []
    o.run_jobs()
    [allowance] = o.allowances_of(inv["id"])
    assert allowance["allowance_number"] == "AL-202701-0001"
    assert (allowance["status"], allowance["source_kind"]) == ("issued", "sales_return")
    assert str(allowance["source_id"]) == ret
    assert (allowance["amount"], allowance["tax_amount"], allowance["total"]) == (10000, 500, 10500)
    assert allowance["period"] == "11602"
    [event] = o.events_of("allowance.issued")
    payload = event["payload"]
    assert (payload["invoice_period"], payload["period"], payload["issued_on"]) == (
        "11512",
        "11602",
        "2027-01-03",
    )
    assert (payload["amount"], payload["tax_amount"], payload["tax_type"]) == (10000, 500, "1")
    assert o.invoice(inv["id"])["status"] == "issued"
    doc = o.doc(SALES_RETURNS, ret)
    assert doc["adjustment_label"] == "已開折讓單 AL-202701-0001"
    lines = o.rows(
        "SELECT * FROM einvoice_allowance_line WHERE allowance_id = :a ORDER BY seq",
        a=str(allowance["id"]),
    )
    assert [(x["amount"], x["tax"], x["tax_type"]) for x in lines] == [(10000, 500, "1")]


def test_monthly_filer_void_same_month_only(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 28))
    o.login()
    company = o.ready_einvoice()
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_company_setting SET vat_cycle = 'monthly' WHERE company_id = :c"),
            {"c": company},
        )
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    clk.set(tpe(2026, 12, 2), o)
    o.return_shipment(shipment, "1")
    assert o.voids_of(inv["id"]) == []
    o.run_jobs()
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["total"]) == ("issued", 10500)


def _release_held(o: EinvUser, engine: Engine, settings: Settings, company: str, rid: int) -> None:
    """設定改為已啟用，把暫停的發票放行送出。"""
    o.set_einvoice(status="live")
    inv = o.invoice_of(rid)
    with erp_ctx(engine, settings, company) as ctx:
        row = issuing.lock_invoice(ctx, inv["id"])
        assert row is not None
        row.held_reason = None
        issuing.touch(ctx, row)
        issuing.enqueue_issue(ctx, row)


def test_return_waits_for_original_invoice(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    """裁定 R-13／R-14：原發票還沒開出 → 退回只接手不建立；這時作廢退回單可以撤回。原發票開出後
    以當下日期處理等待中的退回；之後退回單不能作廢（折讓已在處理）。"""
    o = einv_owner
    company = o.ready_einvoice(live=False)
    shipment, rid = o.sell_qty(10500, "10")
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("queued", "not_live")
    first = o.return_shipment(shipment, "3")
    [request] = _adjustment_requests(o)
    assert request["status"] == "accepted"
    assert o.allowances_of(inv["id"]) == [] and o.voids_of(inv["id"]) == []
    res = o.verb(SALES_RETURNS, first, "void", {"reason": "打錯"})
    assert res.status_code == 200, res.text
    assert _adjustment_requests(o)[0]["status"] == "withdrawn"
    second = o.return_shipment(shipment, "3")
    assert o.allowances_of(inv["id"]) == []
    _release_held(o, prod_engine, prod_settings, company, rid)
    o.run_jobs("einvoice.issue")
    assert o.invoice_of(rid)["status"] == "issued"
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["total"]) == ("queued", 315)
    assert (allowance["amount"], allowance["tax_amount"]) == (300, 15)
    # 折讓已經建立：退回單不能作廢（裁定 R-14）
    res = o.verb(SALES_RETURNS, second, "void", {"reason": "打錯"})
    assert error(res) == (409, "invoice_in_progress")
    o.run_jobs()
    allowance = o.allowance_row(allowance["id"])
    assert allowance["status"] == "issued"
    assert o.doc(SALES_RETURNS, second)["adjustment_label"] == (
        f"已開折讓單 {allowance['allowance_number']}"
    )


def test_deposit_share_becomes_deposit_allowance(einv_owner: EinvUser):
    """裁定 R-24：整筆退回扣抵過訂金的出貨 → 出貨發票（9,450）同期作廢、訂金發票折讓 1,050；
    子專案 2 只收到出貨發票的結果。"""
    o = einv_owner
    o.ready_einvoice()
    order = o.sale_order()
    assert o.verb(SALES_ORDERS, order, "set_deposit", {"total": 1050}).status_code == 200
    o.run_jobs()
    [deposit] = o.rows("SELECT * FROM sal_deposit")
    deposit_inv = o.invoice_of(deposit["request_id"])
    shipment = o.ship(order)
    o.run_jobs()
    [row] = o.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
    sale_inv = o.invoice_of(int(row["sale_request_id"]))
    assert sale_inv["total_amount"] == 9450
    ret = o.return_shipment(shipment, "1")
    [request] = _adjustment_requests(o)
    o.run_jobs()
    assert o.invoice(sale_inv["id"])["status"] == "voided"
    [allowance] = o.allowances_of(deposit_inv["id"])
    assert (allowance["status"], allowance["amount"], allowance["tax_amount"]) == (
        "issued",
        1000,
        50,
    )
    assert allowance["request_id"] == request["id"]
    assert o.invoice(deposit_inv["id"])["status"] == "issued"
    assert len(o.events_of("allowance.issued")) == 1
    adjusted = [j for j in o.jobs_of("einvoice.callback") if j["payload"]["op"] == "adjusted"]
    assert [(j["payload"]["result"], j["payload"]["number"]) for j in adjusted] == [
        ("voided", sale_inv["number"])
    ]
    assert o.doc(SALES_RETURNS, ret)["adjustment_label"] == "原發票已作廢"


CONTENT = {
    "buyer_email": "a@example.com",
    "lines": [
        {
            "item_id": None,
            "description": "茶葉",
            "qty": "1",
            "unit_price_minor": 105000,
            "tax_type": "taxable",
            "amount": 1050,
        }
    ],
    "price_includes_tax": True,
    "net": 1000,
    "tax": 50,
    "total": 1050,
}


def test_auto_allowance_rounding_and_excess(einv_owner: EinvUser):
    """裁定 R-31：自動折讓超過剩餘額 1 元以內扣成剩餘額；超過更多建立 rejected 等人處理，
    不讓子專案 2 的過帳失敗。"""
    o = einv_owner
    o.ready_einvoice()
    sale = o.make_request("sale", CONTENT)
    o.run_jobs()
    inv = o.invoice_of(sale)
    partial = {**CONTENT, "net": 400, "tax": 20, "total": 420}
    partial["lines"] = [{**CONTENT["lines"][0], "amount": 420}]
    o.make_request("adjustment", partial, source_kind="sales_return", original_request_id=sale)
    over_by_one = {**CONTENT, "net": 601, "tax": 30, "total": 631}
    over_by_one["lines"] = [{**CONTENT["lines"][0], "amount": 631}]
    o.make_request("adjustment", over_by_one, source_kind="sales_return", original_request_id=sale)
    first, second = o.allowances_of(inv["id"])
    assert (first["total"], first["status"]) == (420, "queued")
    assert (second["total"], second["amount"], second["tax_amount"], second["status"]) == (
        630,
        600,
        30,
        "queued",
    )
    too_much = {**CONTENT, "net": 10, "tax": 0, "total": 10}
    too_much["lines"] = [{**CONTENT["lines"][0], "amount": 10}]
    adj = o.make_request(
        "adjustment", too_much, source_kind="sales_return", original_request_id=sale
    )
    third = o.allowances_of(inv["id"])[2]
    assert (third["status"], third["last_error_code"]) == ("rejected", "allowance_exceeds")
    assert "這張發票還能折讓 0 元" in third["last_error_message"]
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=adj)
    assert request["status"] == "accepted"
    assert uuid.UUID(str(third["id"]))
