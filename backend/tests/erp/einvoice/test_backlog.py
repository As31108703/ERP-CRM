"""啟用前累積的發票與暫停的發票（Task 8）；發票請求清單的分頁（裁定 R-32）。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.einvoice.handler import EInvoiceRequestHandler
from src.modules.erp import invoice_hooks
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.erp.helpers import add_member
from tests.prod_helpers import error

BACKLOG = f"{EINV}/backlog"
RELEASE = f"{BACKLOG}/release"
REQUESTS = "/api/v1/erp/invoice-requests"


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_pending_requests_released_after_activation(
    einv_owner: EinvUser, prod_engine: Engine, erp_app: TestClient
):
    o = einv_owner
    company = o.ready_einvoice(live=False)
    # 上線前沒有處理器（`without_einvoice_hooks`）：請求停在 pending
    _s1, first = o.sell()
    _s2, second = o.sell()
    assert o.invoices_of(first) == [] and o.invoices_of(second) == []
    invoice_hooks.register(EInvoiceRequestHandler())
    # 設定中（testing）：發票建立但暫停
    _s3, third = o.sell()
    held = o.invoice_of(third)
    assert (held["status"], held["held_reason"]) == ("queued", "not_live")

    page = o.ok(o.get(BACKLOG))
    assert [r["request_id"] for r in page["pending_requests"]] == [first, second]
    assert page["pending_requests"][0]["kind"] == "sale"
    assert page["pending_requests"][0]["total"] == 10500
    assert page["pending_requests"][0]["source_doc_no"]
    assert page["held_invoices"] == [
        {
            "invoice_id": str(held["id"]),
            "source_doc_no": held["source_doc_no"],
            "total_amount": 10500,
            "held_reason": "not_live",
            "held_reason_label": "發票功能尚未啟用",
            "kind_label": "出貨發票",
        }
    ]
    body = {"request_ids": [first], "invoice_ids": [str(held["id"])]}
    assert error(o.post(RELEASE, body)) == (409, "einvoice_not_live")

    o.go_live()
    # 啟用後不自動送出，等使用者選
    page = o.ok(o.get(BACKLOG))
    assert len(page["pending_requests"]) == 2 and len(page["held_invoices"]) == 1
    # 分頁
    one = o.ok(o.get(f"{BACKLOG}?limit=1"))
    assert [r["request_id"] for r in one["pending_requests"]] == [first]
    assert one["pending_requests_next_cursor"] == str(first)
    assert one["held_invoices_next_cursor"] is None
    nxt = o.ok(o.get(f"{BACKLOG}?limit=1&requests_cursor={first}"))
    assert [r["request_id"] for r in nxt["pending_requests"]] == [second]
    assert nxt["pending_requests_next_cursor"] is None
    assert error(o.get(f"{BACKLOG}?limit=201")) == (422, "query_invalid")
    # 兩個游標不正確都是同一個錯誤碼
    assert error(o.get(f"{BACKLOG}?requests_cursor=abc")) == (422, "cursor_invalid")
    assert error(o.get(f"{BACKLOG}?invoices_cursor=abc")) == (422, "cursor_invalid")

    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert error(sales.post(RELEASE, body)) == (403, "permission_denied")
    assert error(o.post(RELEASE, {})) == (422, "payload_invalid")
    assert error(o.post(RELEASE, {"request_ids": ["x"]})) == (422, "payload_invalid")

    res = o.post(RELEASE, body)
    assert res.status_code == 200, res.text
    assert res.json()["result"] == "2"
    o.run_jobs()
    assert o.invoice_of(first)["status"] == "issued"
    assert o.invoice_of(third)["status"] == "issued"
    assert o.invoices_of(second) == []
    page = o.ok(o.get(BACKLOG))
    assert [r["request_id"] for r in page["pending_requests"]] == [second]
    assert page["held_invoices"] == []
    [row] = o.rows("SELECT status FROM evt_invoice_request WHERE id = :i", i=first)
    assert row["status"] in ("accepted", "done")
    # 再放行一次已處理的：略過不算
    assert o.ok(o.post(RELEASE, body))["result"] == "0"
    audit = o.ok(o.get("/api/v1/company/audit?event=einvoice.backlog.release"))
    assert audit["items"][0]["event_label"] == "送出啟用前累積的發票"


def test_paused_auto_issue_resumes(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    assert o.patch_einvoice({"auto_issue": False}).status_code == 200
    _shipment, rid = o.sell()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("queued", "paused")
    o.run_jobs()
    assert o.invoice_of(rid)["status"] == "queued"
    held = o.ok(o.get(BACKLOG))["held_invoices"]
    assert [(h["invoice_id"], h["held_reason"]) for h in held] == [(str(inv["id"]), "paused")]

    assert o.patch_einvoice({"auto_issue": True}).status_code == 200
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("issued", None)
    assert o.ok(o.get(BACKLOG))["held_invoices"] == []


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_released_request_ignores_auto_issue(einv_owner: EinvUser):
    """關閉自動開立時放行 pending 請求：與放行發票一致，使用者選了就送出（修正回合 M-5）。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    _shipment, rid = o.sell()
    invoice_hooks.register(EInvoiceRequestHandler())
    o.go_live()
    assert o.patch_einvoice({"auto_issue": False}).status_code == 200
    assert o.ok(o.post(RELEASE, {"request_ids": [rid]}))["result"] == "1"
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["held_reason"]) == ("issued", None)


def test_invoice_requests_pagination(einv_owner: EinvUser):
    """`GET /erp/invoice-requests` 以游標分頁（裁定 R-32）。"""
    o = einv_owner
    o.ready_einvoice()
    ids = [o.sell()[1] for _ in range(3)]
    first = o.ok(o.get(f"{REQUESTS}?limit=2"))
    assert [r["id"] for r in first["items"]] == ids[:2]
    assert first["next_cursor"] == str(ids[1])
    rest = o.ok(o.get(f"{REQUESTS}?limit=2&cursor={first['next_cursor']}"))
    assert [r["id"] for r in rest["items"]] == ids[2:]
    assert rest["next_cursor"] is None
    assert o.ok(o.get(REQUESTS))["next_cursor"] is None
    assert error(o.get(f"{REQUESTS}?cursor=abc")) == (422, "query_invalid")
    assert error(o.get(f"{REQUESTS}?limit=0")) == (422, "query_invalid")
