"""折讓與折讓作廢（Task 5）：部分退回兩張折讓與手動折讓上限、同時折讓不超過（Review Focus 5）、
折讓作廢後剩餘額回復、折讓送出沒有回應時的處理、沒有折讓時間時查詢補上。"""

import threading
import time
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.einvoice import adjust, allowances
from src.modules.einvoice.entity import EinvoiceRow
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    ProviderAck,
    ProviderError,
    ProviderRef,
    ProviderStatus,
    VoidAllowanceRequest,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import erp_ctx
from tests.prod_helpers import error


def test_partial_return_and_cap(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell_qty(10500, "10")
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert inv["total_amount"] == 1050
    o.return_shipment(shipment, "3")
    o.return_shipment(shipment, "4")
    o.run_jobs()
    first, second = o.allowances_of(inv["id"])
    assert [(a["status"], a["total"]) for a in (first, second)] == [
        ("issued", 315),
        ("issued", 420),
    ]
    assert (first["amount"], first["tax_amount"]) == (300, 15)
    assert first["allowance_number"] != second["allowance_number"]
    assert o.voids_of(inv["id"]) == []
    res = o.manual_allowance(inv["id"], 500)
    assert error(res) == (422, "allowance_exceeds")
    body = res.json()["error"]
    assert body["message"] == "這張發票還能折讓 315 元，這次要折讓 500 元"
    assert body["detail"] == {"remaining": 315, "requested": 500}
    assert len(o.allowances_of(inv["id"])) == 2
    # 剛好剩下的金額可以
    res = o.manual_allowance(inv["id"], 315)
    assert res.status_code == 200, res.text
    manual = o.allowance_row(res.json()["result"])
    assert (manual["source_kind"], manual["total"], manual["request_id"]) == ("manual", 315, None)


def _create(
    engine: Engine, settings: Settings, company: str, invoice_id: uuid.UUID, total: int
) -> None:
    with erp_ctx(engine, settings, company) as ctx:
        inv = ctx.db.get(EinvoiceRow, invoice_id)
        assert inv is not None
        lines = allowances.manual_lines(
            inv,
            [
                {
                    "description": "折讓",
                    "qty": "1",
                    "unit_price_minor": total * 100,
                    "tax_type": "taxable",
                }
            ],
        )
        allowances.create_allowance(
            ctx,
            inv,
            source_kind="manual",
            source_id=None,
            request_id=None,
            lines=lines,
            amount=sum(x.amount for x in lines),
            tax_amount=sum(x.tax for x in lines),
            reason="同時折讓",
        )


def _wait_for_lock_waiter(engine: Engine, seconds: float = 20) -> bool:
    """等到資料庫裡有另一個連線正在等資料列鎖（另一個執行緒已經卡在鎖發票列）。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    return False


def test_concurrent_allowances_cannot_exceed(
    einv_owner: EinvUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """Review Focus 5：剩 1,000 元，兩個執行緒同時各折讓 600 → 一個成功、一個 422（鎖發票列）。
    先拿到鎖的執行緒在算剩餘額時停下，直到另一個執行緒確實卡在同一張發票的鎖上才繼續提交，
    保證兩者重疊（不是碰巧依序執行）。"""
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, rid = o.sell([100000])
    o.run_jobs()
    invoice_id = uuid.UUID(str(o.invoice_of(rid)["id"]))
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    first = threading.Lock()
    overlapped: list[bool] = []
    real = adjust.remaining_allowable

    def gated(db: Session, inv: EinvoiceRow) -> int:
        if first.acquire(blocking=False):
            overlapped.append(_wait_for_lock_waiter(prod_engine))
        return real(db, inv)

    monkeypatch.setattr(adjust, "remaining_allowable", gated)

    def worker() -> None:
        barrier.wait()
        try:
            _create(prod_engine, prod_settings, company, invoice_id, 600)
            outcomes.append("ok")
        except Problem as problem:
            outcomes.append(f"{problem.status}:{problem.code}")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert overlapped == [True]
    assert sorted(outcomes) == ["422:allowance_exceeds", "ok"]
    monkeypatch.setattr(adjust, "remaining_allowable", real)
    [row] = o.allowances_of(invoice_id)
    assert row["total"] == 600
    with Session(prod_engine) as db:
        inv = db.get(EinvoiceRow, invoice_id)
        assert inv is not None
        assert adjust.remaining_allowable(db, inv) == 400


def test_void_allowance(einv_owner: EinvUser, prod_engine: Engine):
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    inv = o.invoice_of(rid)
    res = o.manual_allowance(inv["id"], 210)
    assert res.status_code == 200, res.text
    allowance_id = res.json()["result"]
    assert error(o.void_allowance(allowance_id)) == (409, "allowance_void_not_allowed")
    o.run_jobs()
    assert o.allowance_row(allowance_id)["status"] == "issued"
    with Session(prod_engine) as db:
        row = db.get(EinvoiceRow, inv["id"])
        assert row is not None
        assert adjust.remaining_allowable(db, row) == 840
    version = o.allowance_row(allowance_id)["row_version"]
    blank = o.einv_post(f"/allowances/{allowance_id}/void", version, {"reason": " "})
    assert error(blank) == (422, "reason_required")
    res = o.void_allowance(allowance_id)
    assert res.status_code == 200, res.text
    assert o.allowance_row(allowance_id)["status"] == "void_pending"
    o.run_jobs()
    assert o.allowance_row(allowance_id)["status"] == "voided"
    with Session(prod_engine) as db:
        row = db.get(EinvoiceRow, inv["id"])
        assert row is not None
        assert adjust.remaining_allowable(db, row) == 1050
    [event] = o.events_of("allowance.voided")
    assert event["payload"] == {"schema": 1, "allowance_id": str(allowance_id)}
    assert (event["doc_kind"], event["doc_no"]) == (
        "einvoice_allowance",
        o.allowance_row(allowance_id)["allowance_number"],
    )
    # 作廢折讓後可以再折讓全額
    assert o.manual_allowance(inv["id"], 1050).status_code == 200


def test_ambiguous_allowance_needs_manual_check(
    einv_owner: EinvUser, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """Task 4 交接：折讓送出沒有回應、加值中心又只能以它自己的折讓單號查詢 → 不重送，記為
    `allowance_unconfirmed` 等人確認；這張折讓仍計入已折讓金額。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    inv = o.invoice_of(rid)
    sent: list[str] = []

    def no_answer(self: SimulatedProvider, req: AllowanceRequest) -> AllowanceResult:
        sent.append(req.allowance_number)
        raise ProviderError("ambiguous", "TIMEOUT", "連線逾時，沒有收到回應")

    def cannot_query(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        raise ProviderError("unsupported", "allowance_query_unavailable", "沒有折讓單號")

    monkeypatch.setattr(SimulatedProvider, "allowance", no_answer)
    res = o.manual_allowance(inv["id"], 300)
    assert res.status_code == 200, res.text
    allowance_id = res.json()["result"]
    o.run_jobs("einvoice.allowance")
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["needs_query"], row["last_error_code"]) == (
        "issuing",
        True,
        "TIMEOUT",
    )
    monkeypatch.setattr(SimulatedProvider, "query", cannot_query)
    o.make_due()
    o.run_jobs("einvoice.allowance")
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["needs_query"], row["last_error_code"]) == (
        "rejected",
        True,
        "allowance_unconfirmed",
    )
    assert "廠商後台確認" in row["last_error_message"]
    assert sent == [row["allowance_number"]]  # 沒有重送
    with Session(prod_engine) as db:
        current = db.get(EinvoiceRow, inv["id"])
        assert current is not None
        assert adjust.remaining_allowable(db, current) == 750
    assert o.events_of("allowance.issued") == []


def test_allowance_date_from_provider_query(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """Task 4 交接：加值中心回了折讓單號但沒有折讓時間 → 以該單號查詢時間，不以現在代替。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    inv = o.invoice_of(rid)
    when = datetime(2026, 11, 3, 2, 0, tzinfo=UTC)
    refs: list[ProviderRef] = []

    def no_date(self: SimulatedProvider, req: AllowanceRequest) -> AllowanceResult:
        return AllowanceResult("2026110300000001", None)

    def answer(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        refs.append(ref)
        return ProviderStatus(found=True, issued_at=when)

    monkeypatch.setattr(SimulatedProvider, "allowance", no_date)
    monkeypatch.setattr(SimulatedProvider, "query", answer)
    res = o.manual_allowance(inv["id"], 300)
    assert res.status_code == 200, res.text
    o.run_jobs("einvoice.allowance")
    row = o.allowance_row(res.json()["result"])
    assert (row["status"], row["provider_allowance_no"], row["issued_at"]) == (
        "issued",
        "2026110300000001",
        when,
    )
    [ref] = refs
    assert ref.provider_allowance_no == "2026110300000001"


def test_void_allowance_unconfirmed_goes_manual(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """修正回合 M-6：折讓作廢沒有回應、查詢又不支援 → 不一直重試；折讓回到已開立並寫上
    `allowance_void_unconfirmed`，請人到加值中心確認。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    res = o.manual_allowance(o.invoice_of(rid)["id"], 210)
    allowance_id = res.json()["result"]
    o.run_jobs()

    def no_answer(self: SimulatedProvider, req: VoidAllowanceRequest) -> ProviderAck:
        raise ProviderError("ambiguous", "TIMEOUT", "連線逾時，沒有收到回應")

    def cannot_query(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        raise ProviderError("unsupported", "allowance_query_unavailable", "沒有折讓單號")

    monkeypatch.setattr(SimulatedProvider, "void_allowance", no_answer)
    monkeypatch.setattr(SimulatedProvider, "query", cannot_query)
    assert o.void_allowance(allowance_id).status_code == 200
    o.run_jobs("einvoice.void_allowance")
    assert o.allowance_row(allowance_id)["status"] == "void_pending"
    o.make_due()
    o.run_jobs("einvoice.void_allowance")
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["last_error_code"]) == ("issued", "allowance_void_unconfirmed")
    assert "廠商後台確認" in row["last_error_message"]
    [job] = [j for j in o.jobs_of("einvoice.void_allowance")]
    assert job["status"] == "done"


def test_auto_allowance_void_warning(einv_owner: EinvUser):
    """銷貨退回自動開立的折讓在明細帶 `void_warning`（作廢不會調整庫存與銷貨，SP6 使用者決定）；
    使用者自己開的折讓沒有。文字由後端提供，前端照登。"""
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell_qty(10500, "10")
    o.run_jobs()
    inv = o.invoice_of(rid)
    return_id = o.return_shipment(shipment, "3")
    o.run_jobs()
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    o.run_jobs()
    [doc_no] = [
        r["doc_no"] for r in o.rows("SELECT doc_no FROM sal_return WHERE id = :i", i=return_id)
    ]
    detail = o.ok(o.get(f"/api/v1/einvoice/invoices/{inv['id']}"))
    auto, manual = detail["allowances"]
    assert auto["source_kind"] == "sales_return" and auto["actions"]["void"] is True
    assert auto["void_warning"] == (
        f"這張折讓單是系統依銷貨退回 {doc_no} 自動開立的。作廢折讓單只會作廢電子發票上的折讓："
        "庫存與銷貨不會自動調整，退回單也維持原狀（不能再作廢）。"
        "如需調整庫存，請另開庫存調整單；如需重新認列銷貨，請另開訂單並出貨"
    )
    assert manual["source_kind"] == "manual" and manual["void_warning"] is None


def test_auto_allowance_void_requires_acknowledge(einv_owner: EinvUser):
    """作廢系統自動開立的折讓要帶 `acknowledge_warning: true`；沒帶 409 `allowance_void_warning`，
    訊息與 `detail.warning` 是明細上的同一句提醒。使用者自己開的折讓不需要。"""
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell_qty(10500, "10")
    o.run_jobs()
    inv = o.invoice_of(rid)
    o.return_shipment(shipment, "3")
    o.run_jobs()
    res = o.manual_allowance(inv["id"], 100)
    assert res.status_code == 200, res.text
    manual_id = res.json()["result"]
    o.run_jobs()
    detail = o.ok(o.get(f"/api/v1/einvoice/invoices/{inv['id']}"))
    auto = next(a for a in detail["allowances"] if a["source_kind"] == "sales_return")
    warning = auto["void_warning"]
    assert warning

    res = o.void_allowance(auto["id"])
    assert error(res) == (409, "allowance_void_warning")
    body = res.json()["error"]
    assert body["message"] == warning and body["detail"] == {"warning": warning}
    assert o.allowance_row(auto["id"])["status"] == "issued"
    version = o.allowance_row(auto["id"])["row_version"]
    bad = o.einv_post(
        f"/allowances/{auto['id']}/void", version, {"reason": "x", "acknowledge_warning": "yes"}
    )
    assert error(bad) == (422, "payload_invalid")
    assert o.void_allowance(auto["id"], acknowledge=True).status_code == 200
    assert o.allowance_row(auto["id"])["status"] == "void_pending"
    # 手動開的折讓：不帶也可以
    assert o.void_allowance(manual_id).status_code == 200
