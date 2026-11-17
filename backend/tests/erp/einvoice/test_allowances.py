"""折讓與折讓作廢（Task 5）：部分退回兩張折讓與手動折讓上限、同時折讓不超過（Review Focus 5）、
折讓作廢後剩餘額回復、折讓送出沒有回應時的處理、沒有折讓時間時查詢補上。"""

import threading
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.einvoice import adjust, allowances
from src.modules.einvoice.entity import EinvoiceRow
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    ProviderError,
    ProviderRef,
    ProviderStatus,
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


def test_concurrent_allowances_cannot_exceed(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    """Review Focus 5：剩 1,000 元，兩個執行緒同時各折讓 600 → 一個成功、一個 422（鎖發票列）。"""
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, rid = o.sell([100000])
    o.run_jobs()
    invoice_id = uuid.UUID(str(o.invoice_of(rid)["id"]))
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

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
    assert sorted(outcomes) == ["422:allowance_exceeds", "ok"]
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
