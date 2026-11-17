"""發票請求的處理器（Task 3）：冪等、暫停、沒有啟用電子發票、撤回與送出同時發生。"""

import threading
import uuid

from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.einvoice import issuing
from src.modules.einvoice.handler import EInvoiceRequestHandler
from src.modules.einvoice.providers import simulated
from src.modules.erp import invoice_requests
from src.platform import jobs
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import SALES_ORDERS, SHIPMENTS, erp_ctx
from tests.prod_helpers import error

CONTENT = {
    "buyer_name": "王小明",
    "buyer_email": "wang@example.com",
    "lines": [
        {
            "item_id": None,
            "description": "茶葉",
            "qty": "2",
            "unit_price_minor": 52500,
            "tax_type": "taxable",
            "amount": 1050,
        }
    ],
    "price_includes_tax": True,
    "net": 1000,
    "tax": 50,
    "total": 1050,
}


def _relates(company_id: str) -> set[str]:
    with simulated._LOCK:
        return {rn for (cid, rn) in simulated._STATE.invoices if cid == uuid.UUID(company_id)}


def test_accept_idempotent(einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings):
    o = einv_owner
    company = o.ready_einvoice()
    rid = o.make_request("sale", CONTENT)
    [inv] = o.invoices_of(rid)
    assert (inv["status"], inv["held_reason"], inv["send_generation"]) == ("queued", None, 1)
    assert [line["amount"] for line in o.lines_of(inv["id"])] == [1050]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        request = invoice_requests.get(ctx.db, uuid.UUID(company), rid)
        assert request.status == "accepted"
        result = EInvoiceRequestHandler().accept(ctx, request)
    assert result.accepted is True
    assert len(o.invoices_of(rid)) == 1
    assert len(o.jobs_of("einvoice.issue")) == 1


def test_held_when_not_live_or_paused(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice(live=False)
    _sh, rid = o.sell()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("queued", "not_live")
    assert o.jobs_of("einvoice.issue") == []
    o.set_einvoice(status="live", auto_issue=False)
    _sh, rid = o.sell()
    assert o.invoice_of(rid)["held_reason"] == "paused"
    o.set_einvoice(status="suspended", auto_issue=True)
    _sh, rid = o.sell()
    assert o.invoice_of(rid)["held_reason"] == "suspended"
    assert o.jobs_of("einvoice.issue") == []
    # 暫停的發票顯示暫停原因
    view = o.ok(o.get(f"/api/v1/einvoice/requests/{rid}/status"))
    assert (view["status"], view["status_label"]) == ("queued", "電子發票已暫停")


def test_disabled_company_keeps_pending(einv_owner: EinvUser, prod_engine: Engine):
    """裁定 R-15：公司沒有啟用 einvoice 時處理器不接手，請求停在 pending，撤回照常。"""
    o = einv_owner
    company = o.ready_einvoice()
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'einvoice') WHERE id = :c"),
            {"c": company},
        )
    shipment, rid = o.sell()
    [request] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :r", r=rid)
    assert request["status"] == "pending"
    assert o.invoices_of(rid) == []
    res = o.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert res.status_code == 200, res.text


def test_withdraw_queued_vs_too_late(einv_owner: EinvUser):
    o = einv_owner
    company = o.ready_einvoice()
    shipment, rid = o.sell()
    res = o.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert res.status_code == 200, res.text
    assert o.invoice_of(rid)["status"] == "withdrawn"
    # 已排入的工作在開始段直接結束，加值中心沒有收到
    o.run_jobs()
    assert o.invoice_of(rid)["status"] == "withdrawn"
    assert _relates(company) == set()
    # 開始段之後（issuing）不能撤回
    shipment, rid = o.sell(carrier_type="3J0002", carrier_id="/SIMFAIL")
    o.run_jobs("einvoice.issue")
    assert o.invoice_of(rid)["status"] == "issuing"
    res = o.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert error(res) == (409, "invoice_in_progress")
    assert o.doc(SHIPMENTS, shipment)["status"] == "posted"
    assert o.invoice_of(rid)["status"] == "issuing"


def test_withdraw_races_with_issue_job(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    """Review Focus 5：送出工作與出貨單作廢同時執行 50 次，每次恰為「撤回且加值中心沒收到」或
    「來不及撤回且出貨單維持過帳」。"""
    o = einv_owner
    company = o.ready_einvoice()
    main = o.main_warehouse()
    item = o.item("茉莉綠茶", sale_price_minor=10500)
    o.stock(item, main, "60")
    customer = o.create_customer("客戶甲")
    order = o.create_doc(
        SALES_ORDERS,
        {
            "customer_id": customer,
            "lines": [{"item_id": item, "qty": "50", "unit_price_minor": 10500}],
            "price_includes_tax": True,
            "buyer": {"email": "buyer@example.com"},
        },
    )
    assert o.verb(SALES_ORDERS, order, "confirm").status_code == 200
    line = o.doc(SALES_ORDERS, order)["lines"][0]["id"]
    outcomes = {"withdrawn": 0, "too_late": 0}
    for _ in range(50):
        shipment = o.ship(order, {line: "1"})
        [row] = o.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=shipment)
        rid = int(row["sale_request_id"])
        version = o.doc(SHIPMENTS, shipment)["row_version"]
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def run_job() -> None:
            barrier.wait()
            results["job"] = jobs.run_once(prod_engine, prod_settings, kind="einvoice.issue")

        thread = threading.Thread(target=run_job)
        thread.start()
        barrier.wait()
        res = o.post(f"{SHIPMENTS}/{shipment}/void", {"reason": "取消"}, record_version=version)
        thread.join(timeout=60)
        assert not thread.is_alive()
        # 開始段先到時工作已排入下一筆之前就做完；作廢先到時工作只是結束
        o.run_jobs("einvoice.issue")
        inv = o.invoice_of(rid)
        doc = o.doc(SHIPMENTS, shipment)
        relate = issuing.relate_number(uuid.UUID(str(inv["id"])))
        if res.status_code == 200:
            assert inv["status"] == "withdrawn" and doc["status"] == "voided"
            assert relate not in _relates(company)
            outcomes["withdrawn"] += 1
        else:
            assert error(res) == (409, "invoice_in_progress")
            assert inv["status"] == "issued" and doc["status"] == "posted"
            assert relate in _relates(company)
            outcomes["too_late"] += 1
    assert sum(outcomes.values()) == 50
    with Session(prod_engine) as db:
        live = db.execute(
            text("SELECT count(*) FROM einvoice WHERE status = 'issued'")
        ).scalar_one()
    assert live == outcomes["too_late"] == len(_relates(company))
