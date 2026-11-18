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
from src.modules.einvoice.providers.base import ProviderAck, ProviderError, VoidRequest
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.modules.erp import invoice_requests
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
    # 尾差後的單價跟著金額重算（修正回合 M-2）
    [line] = o.rows(
        "SELECT * FROM einvoice_allowance_line WHERE allowance_id = :a", a=str(second["id"])
    )
    assert (line["amount"], line["tax"]) == (600, 30)
    assert line["qty"] * line["unit_price_minor"] == line["amount"] * 100
    # 剩餘額已經是 0、又來 1 元的尾差：沒有東西可以折讓，不建立（修正回合 M-1）
    one = {**CONTENT, "net": 1, "tax": 0, "total": 1}
    one["lines"] = [{**CONTENT["lines"][0], "amount": 1}]
    o.make_request("adjustment", one, source_kind="sales_return", original_request_id=sale)
    assert len(o.allowances_of(inv["id"])) == 2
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


def _adjust(o: EinvUser, sale: int, lines: list[dict], net: int, tax: int) -> int:
    content = {**CONTENT, "lines": lines, "net": net, "tax": tax, "total": net + tax}
    return o.make_request(
        "adjustment", content, source_kind="sales_return", original_request_id=sale
    )


def _line(amount: int, tax_type: str = "taxable", item: object = "x") -> dict:
    return {**CONTENT["lines"][0], "amount": amount, "tax_type": tax_type, "item_id": item}


def test_negative_rows_on_allowance_path(einv_owner: EinvUser):
    """裁定 R-12（修正回合 M-9）：退回裡的平台折扣負數列（`item_id` 空白）併入同稅別的列，明細
    都是正數、合計等於銷貨部分；併完不是正數時建立 rejected，請求照樣接手、不拋錯。"""
    o = einv_owner
    o.ready_einvoice()
    content = {**CONTENT, "lines": [_line(1050, item=None), _line(1050, item=None)]}
    content |= {"net": 2000, "tax": 100, "total": 2100}
    sale = o.make_request("sale", content)
    o.run_jobs()
    inv = o.invoice_of(sale)
    _adjust(
        o, sale, [_line(630, item=None), _line(420, item=None), _line(-105, item=None)], 900, 45
    )
    [allowance] = o.allowances_of(inv["id"])
    lines = o.rows(
        "SELECT * FROM einvoice_allowance_line WHERE allowance_id = :a ORDER BY seq",
        a=str(allowance["id"]),
    )
    assert all(x["amount"] > 0 and x["tax"] >= 0 for x in lines)
    assert sum(x["amount"] for x in lines) == allowance["amount"] == 900
    assert sum(x["tax"] for x in lines) == allowance["tax_amount"] == 45
    assert allowance["status"] == "queued"
    # 應稅部分併完是負的（免稅部分是正的，整筆仍是正數）→ rejected，不拋錯
    adj = _adjust(
        o, sale, [_line(50, item=None), _line(-100, item=None), _line(200, "exempt")], 150, 0
    )
    rejected = o.allowances_of(inv["id"])[1]
    assert (rejected["status"], rejected["last_error_code"]) == ("rejected", "negative_lines")
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=adj)
    assert request["status"] == "accepted"


def test_tax_only_remainder_does_not_raise(einv_owner: EinvUser):
    """修正回合 M-3：扣完訂金後銷貨部分是未稅 0、稅額 1：開一列只有稅額的折讓，不讓過帳失敗。"""
    o = einv_owner
    o.ready_einvoice()
    sale = o.make_request("sale", CONTENT)
    o.run_jobs()
    inv = o.invoice_of(sale)
    _adjust(o, sale, [_line(1)], 0, 1)
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["amount"], allowance["tax_amount"]) == ("queued", 0, 1)
    [line] = o.rows(
        "SELECT * FROM einvoice_allowance_line WHERE allowance_id = :a", a=str(allowance["id"])
    )
    assert (line["amount"], line["tax"]) == (0, 1)


def test_rejected_auto_allowance_return_can_be_voided(einv_owner: EinvUser):
    """裁定 R-14 補充（修正回合 I-1）：退回產生的折讓全部是確定沒開出的 rejected 時，退回單可以
    作廢；那些紀錄改成 withdrawn、不計入已折讓金額。"""
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell_qty(10500, "10")
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert o.manual_allowance(inv["id"], 1050).status_code == 200
    ret = o.return_shipment(shipment, "3")
    _manual, auto = o.allowances_of(inv["id"])
    assert (auto["status"], auto["last_error_code"], auto["needs_query"]) == (
        "rejected",
        "allowance_exceeds",
        False,
    )
    res = o.verb(SALES_RETURNS, ret, "void", {"reason": "金額打錯"})
    assert res.status_code == 200, res.text
    auto = o.allowance_row(auto["id"])
    assert auto["status"] == "withdrawn"
    [request] = _adjustment_requests(o)
    assert request["status"] == "withdrawn"
    # 有一筆可能已開出（rejected + needs_query）時仍然不能撤回
    ret2 = o.return_shipment(shipment, "2")
    _m, _w, pending = o.allowances_of(inv["id"])
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE einvoice_allowance SET needs_query = true WHERE id = :i"),
            {"i": pending["id"]},
        )
    res = o.verb(SALES_RETURNS, ret2, "void", {"reason": "金額打錯"})
    assert error(res) == (409, "invoice_in_progress")


def test_return_waits_for_deposit_invoice_reissue(einv_owner: EinvUser):
    """修正回合 I-2：扣抵過的訂金發票正在註銷重開時整筆退回：什麼都不建立（不略過、不建成退件）；
    新的訂金發票開出後，出貨發票作廢、新的訂金發票開出折讓。"""
    o = einv_owner
    o.ready_einvoice()
    order = o.sale_order()
    assert o.verb(SALES_ORDERS, order, "set_deposit", {"total": 1050}).status_code == 200
    o.run_jobs()
    [deposit] = o.rows("SELECT * FROM sal_deposit")
    old_dep = o.invoice_of(deposit["request_id"])
    # 已扣抵的訂金發票不能註銷重開（SP4 最終審查 M-8）：出貨前申請，註銷中出貨扣抵
    res = o.cancel_reissue(old_dep["id"], {"reason": "買方名稱打錯", "corrections": {}})
    assert res.status_code == 200, res.text
    shipment = o.ship(order)
    o.run_jobs("einvoice.issue")
    [row] = o.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
    sale_inv = o.invoice_of(int(row["sale_request_id"]))
    assert sale_inv["status"] == "issued"
    assert o.invoice(old_dep["id"])["status"] == "cancel_pending"
    o.return_shipment(shipment, "1")
    assert o.voids_of(sale_inv["id"]) == []
    assert o.allowances_of(old_dep["id"]) == []
    assert _adjustment_requests(o)[0]["status"] == "accepted"
    o.run_jobs()
    old_row, new_dep = o.invoices_of(deposit["request_id"])
    assert (old_row["status"], new_dep["status"]) == ("cancelled", "issued")
    assert o.invoice(sale_inv["id"])["status"] == "voided"
    assert o.allowances_of(old_dep["id"]) == []
    [allowance] = o.allowances_of(new_dep["id"])
    assert (allowance["status"], allowance["amount"], allowance["tax_amount"]) == (
        "issued",
        1000,
        50,
    )


def test_rejected_cancel_wakes_waiting_return(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """修正回合 M-4：註銷中過帳的退回在等新發票；註銷被退件、發票回到已開立後照樣處理。"""
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)

    def refuse(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
        raise ProviderError("rejected", "SIM_REFUSED", "模擬情境：加值中心退回這次註銷。")

    monkeypatch.setattr(SimulatedProvider, "cancel_for_reissue", refuse)
    assert o.cancel_reissue(inv["id"], {"reason": "品名打錯", "corrections": {}}).status_code == 200
    o.return_shipment(shipment, "1")
    assert o.voids_of(inv["id"])[0]["kind"] == "cancel"
    assert len(o.voids_of(inv["id"])) == 1
    o.run_jobs()
    cancel, void = o.voids_of(inv["id"])
    assert (cancel["status"], void["kind"], void["status"]) == ("rejected", "void", "done")
    assert o.invoice(inv["id"])["status"] == "voided"


def test_void_after_deadline_becomes_allowance(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """修正回合 M-7：期末最後一天排入的作廢到下一期才送出 → 不送作廢，依當下日期改開全額折讓。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 12, 31, 23, 0))
    o.login()
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    ret = o.return_shipment(shipment, "1")
    [void] = o.voids_of(inv["id"])
    assert void["status"] == "queued"
    sent: list[str] = []
    real_void = SimulatedProvider.void

    def track(self: SimulatedProvider, req: VoidRequest) -> ProviderAck:
        sent.append(req.number)
        return real_void(self, req)

    monkeypatch.setattr(SimulatedProvider, "void", track)
    clk.set(tpe(2027, 1, 1, 1, 0), o)
    o.run_jobs()
    assert sent == []
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["last_error_code"]) == ("withdrawn", "void_deadline_passed")
    assert o.invoice(inv["id"])["status"] == "issued"
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["total"], allowance["period"]) == (
        "issued",
        10500,
        "11602",
    )
    assert o.doc(SALES_RETURNS, ret)["adjustment_label"] == (
        f"已開折讓單 {allowance['allowance_number']}"
    )


def test_void_after_deadline_with_deposit(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """修正回合 2 RI-1：扣抵過訂金的整筆退回在期末排入作廢、下一期才送出 → 銷貨發票改開 9,450 的
    全額折讓（期別 11602），訂金發票的折讓維持一張 1,050；回報子專案 2 的是銷貨折讓。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 12, 31, 22, 0))
    o.login()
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
    ret = o.return_shipment(shipment, "1")
    [void] = o.voids_of(sale_inv["id"])
    assert void["status"] == "queued"
    assert len(o.allowances_of(deposit_inv["id"])) == 1
    clk.set(tpe(2027, 1, 1, 1, 0), o)
    o.run_jobs()
    [void] = o.voids_of(sale_inv["id"])
    assert (void["status"], void["last_error_code"]) == ("withdrawn", "void_deadline_passed")
    assert o.invoice(sale_inv["id"])["status"] == "issued"
    [sale_allowance] = o.allowances_of(sale_inv["id"])
    assert (sale_allowance["status"], sale_allowance["total"], sale_allowance["period"]) == (
        "issued",
        9450,
        "11602",
    )
    [dep_allowance] = o.allowances_of(deposit_inv["id"])
    assert (dep_allowance["status"], dep_allowance["total"]) == ("issued", 1050)
    adjusted = [j for j in o.jobs_of("einvoice.callback") if j["payload"]["op"] == "adjusted"]
    assert [(j["payload"]["result"], j["payload"]["number"]) for j in adjusted] == [
        ("allowance", sale_allowance["allowance_number"])
    ]
    assert o.doc(SALES_RETURNS, ret)["adjustment_label"] == (
        f"已開折讓單 {sale_allowance['allowance_number']}"
    )


def test_monthly_filer_void_deadline_is_month_end(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """修正回合 2 RM-1：按月申報的公司，11/30 排入的作廢到 12/1 才送出 → 不送作廢，改開折讓
    （雙月期的期限是 12/31，但按月申報要同一個月）。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 30, 23, 0))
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
    o.return_shipment(shipment, "1")
    [void] = o.voids_of(inv["id"])
    assert void["status"] == "queued"
    clk.set(tpe(2026, 12, 1, 1, 0), o)
    o.run_jobs()
    [void] = o.voids_of(inv["id"])
    assert (void["status"], void["last_error_code"]) == ("withdrawn", "void_deadline_passed")
    [allowance] = o.allowances_of(inv["id"])
    assert (allowance["status"], allowance["total"]) == ("issued", 10500)


def test_return_waiting_on_void_gets_record_after_void(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    """修正回合 2 RM-2：作廢中（void_pending）進來的調整請求先等待；作廢完成後建出 rejected
    `invoice_not_issued`（請求仍是 accepted，讓人看得到），之後可以依 R-14 補充撤回。"""
    o = einv_owner
    company = o.ready_einvoice()
    sale = o.make_request("sale", CONTENT)
    o.run_jobs()
    inv = o.invoice_of(sale)
    o.make_request("adjustment", CONTENT, source_kind="sales_return", original_request_id=sale)
    assert o.invoice(inv["id"])["status"] == "void_pending"
    small = {**CONTENT, "net": 95, "tax": 5, "total": 100}
    small["lines"] = [{**CONTENT["lines"][0], "amount": 100}]
    second = o.make_request(
        "adjustment", small, source_kind="sales_return", original_request_id=sale
    )
    assert o.allowances_of(inv["id"]) == []
    assert len(o.voids_of(inv["id"])) == 1
    o.run_jobs("einvoice.void")
    assert o.invoice(inv["id"])["status"] == "voided"
    [record] = o.allowances_of(inv["id"])
    assert (record["status"], record["last_error_code"], record["request_id"]) == (
        "rejected",
        "invoice_not_issued",
        second,
    )
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=second)
    assert request["status"] == "accepted"
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        row = invoice_requests.get(ctx.db, uuid.UUID(company), second)
        assert invoice_requests.withdraw(ctx, row) == "withdrawn"
    assert o.allowance_row(record["id"])["status"] == "withdrawn"
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=second)
    assert request["status"] == "withdrawn"
