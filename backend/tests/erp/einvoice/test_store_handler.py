"""門市銷售的發票登錄處理器（Task 10，裁定 R-15、R-17、R-33）：門市銷售匯入時登錄、作廢門市
銷售單時撤回、啟用前匯入的門市銷售單在累積待送補登。"""

import csv
import io
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import text

from src.modules.einvoice.store_handler import EInvoiceStoreHandler
from src.modules.erp import store_invoice_hooks
from src.platform.events import TAIPEI
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.erp.helpers import STORE_SALES
from tests.prod_helpers import error

HEADER = ["日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式", "發票狀態"]
TEA = "4710000000017"
RICE = "4710000000031"
BACKLOG = f"{EINV}/backlog"


def _today() -> str:
    return datetime.now(TAIPEI).date().isoformat()


def _csv(rows: list[list[str]], header: list[str] = HEADER) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows([header, *rows])
    return buf.getvalue().encode("utf-8-sig")


def _setup(o: EinvUser) -> str:
    o.ready_einvoice()
    store = o.warehouse("中山店", kind="store")
    tea = o.item("茉莉綠茶", barcode=TEA, sale_price_minor=5000)
    rice = o.item("白米", barcode=RICE, sale_price_minor=10000, tax_type="exempt")
    o.stock(tea, store, "20")
    o.stock(rice, store, "20")
    return store


def _import(o: EinvUser, store: str, rows: list[list[str]]) -> list[str]:
    batch = o.upload_import(
        "store_sale", _csv(rows), {"warehouse_id": store, "key_type": "barcode"}, "pos.csv"
    )
    res = o.import_verb(batch, "confirm")
    assert res.status_code == 200, res.text
    return o.import_batch(batch)["result"]["store_sale_ids"]


def _external(o: EinvUser) -> list[dict[str, Any]]:
    return o.rows("SELECT * FROM einvoice WHERE origin = 'external' ORDER BY number, created_at")


def _register_csv(o: EinvUser, number: str) -> None:
    header = ["發票號碼", "發票日期", "發票種類", "課稅別", "含稅金額"]
    data = _csv([[number, _today(), "e_invoice", "taxable", "50"]], header)
    batch = o.upload_import("einvoice_external", data, {}, "ext.csv")
    assert o.import_verb(batch, "confirm").status_code == 200


SALE = [
    [None, TEA, "1", "50", "GH-00000001", "cash", "valid"],
    [None, RICE, "1", "100", "GH-00000001", "cash", "valid"],
    [None, TEA, "1", "50", "GH-00000002", "cash", "voided"],
    [None, TEA, "1", "50", "GH-00000003", "card", "valid"],
]


def _sale() -> list[list[str]]:
    return [[_today(), *row[1:]] for row in SALE]  # type: ignore[list-item]


def test_store_sale_import_registers(einv_owner: EinvUser):
    o = einv_owner
    store = _setup(o)
    _register_csv(o, "GH00000003")  # 已被 CSV 登錄
    [sale_id] = _import(o, store, _sale())
    doc = o.doc(STORE_SALES, sale_id)
    assert doc["invoices_registered"] is True
    assert doc["registered_invoice_nos"] == ["GH00000001", "GH00000002"]
    assert doc["skipped_invoice_nos"] == ["GH00000003"]

    rows = [r for r in _external(o) if r["source_kind"] == "store_sale"]
    assert [(r["number"], r["status"], r["external_kind"]) for r in rows] == [
        ("GH00000001", "registered", "e_invoice"),
        ("GH00000002", "voided", "e_invoice"),
    ]
    mixed, voided = rows
    assert (str(mixed["source_id"]), mixed["source_doc_no"]) == (sale_id, doc["doc_no"])
    # 混合稅別：依門市銷售單自己的明細拆開（裁定 R-17）
    assert (mixed["tax_type"], mixed["kind"]) == ("9", "b2c")
    assert (mixed["taxable_net"], mixed["taxable_tax"], mixed["free_tax_sales_amount"]) == (
        48,
        2,
        100,
    )
    assert (mixed["sales_amount"], mixed["total_amount"]) == (50, 150)
    assert [(line["tax_type"], line["amount"]) for line in o.lines_of(mixed["id"])] == [
        ("1", 50),
        ("3", 100),
    ]
    # 作廢的發票沒有明細：用掛鉤給的稅別與金額
    assert (voided["tax_type"], voided["total_amount"]) == ("1", 50)
    events = o.events_of("invoice.registered")
    assert [e["payload"]["number"] for e in events] == ["GH00000003", "GH00000001", "GH00000002"]
    assert events[-1]["payload"]["voided"] is True
    # 門市銷售事件標出作廢的號碼；傳票摘要不算作廢的發票（裁定 R-33）
    [posted] = o.events_of("retail.store_sale_posted")
    assert posted["payload"]["voided_invoice_nos"] == ["GH00000002"]
    assert posted["payload"]["invoice_nos"] == ["GH00000001", "GH00000002", "GH00000003"]
    assert o.jobs_of("einvoice.issue") == []


def test_withdraw_and_reimport(einv_owner: EinvUser):
    o = einv_owner
    store = _setup(o)
    rows = _sale()[2:]  # GH00000002（作廢）、GH00000003
    [sale_id] = _import(o, store, rows)
    assert len(_external(o)) == 2
    res = o.verb(STORE_SALES, sale_id, "void", {"reason": "匯錯檔案"})
    assert res.status_code == 200, res.text
    assert [r["status"] for r in _external(o)] == ["withdrawn", "withdrawn"]
    withdrawn = o.events_of("invoice.registration_withdrawn")
    assert sorted(e["payload"]["number"] for e in withdrawn) == ["GH00000002", "GH00000003"]
    assert {e["payload"]["source_id"] for e in withdrawn} == {sale_id}
    # 同一份檔案重新匯入：撤回的發票不占號碼
    [again] = _import(o, store, rows)
    doc = o.doc(STORE_SALES, again)
    assert doc["registered_invoice_nos"] == ["GH00000002", "GH00000003"]
    live = [r for r in _external(o) if r["status"] != "withdrawn"]
    assert [(r["number"], r["status"], str(r["source_id"])) for r in live] == [
        ("GH00000002", "voided", again),
        ("GH00000003", "registered", again),
    ]


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_backfill_store_sales(einv_owner: EinvUser):
    o = einv_owner
    store = _setup(o)
    # 電子發票啟用前（沒有處理器）匯入：門市銷售單沒有登錄發票
    [sale_id] = _import(o, store, _sale())
    doc = o.doc(STORE_SALES, sale_id)
    assert doc["invoices_registered"] is False
    assert _external(o) == []

    store_invoice_hooks.register(EInvoiceStoreHandler())
    page = o.ok(o.get(BACKLOG))
    assert page["store_sales"] == [
        {
            "store_sale_id": sale_id,
            "doc_no": doc["doc_no"],
            "business_date": _today(),
            "invoice_count": 3,
        }
    ]
    path = f"{BACKLOG}/store-sales"
    assert error(o.post(path, {})) == (422, "payload_invalid")
    assert error(o.post(path, {"store_sale_ids": ["x"]})) == (422, "payload_invalid")
    res = o.post(path, {"store_sale_ids": [sale_id]})
    assert res.status_code == 200, res.text
    assert res.json()["result"] == "1"
    doc = o.doc(STORE_SALES, sale_id)
    assert doc["invoices_registered"] is True
    assert doc["registered_invoice_nos"] == ["GH00000001", "GH00000002", "GH00000003"]
    assert [r["status"] for r in _external(o)] == ["registered", "voided", "registered"]
    assert o.ok(o.get(BACKLOG))["store_sales"] == []
    # 再補一次：已登錄的略過不算
    assert o.ok(o.post(path, {"store_sale_ids": [sale_id]}))["result"] == "0"
    audit = o.ok(o.get("/api/v1/company/audit?event=einvoice.backlog.register_store_sales"))
    assert audit["items"][0]["event_label"] == "補登門市銷售發票"


def test_company_without_einvoice_not_registered(einv_owner: EinvUser):
    """沒有啟用電子發票的公司：處理器不適用（裁定 R-15），門市銷售單不標示已登錄。"""
    o = einv_owner
    store = _setup(o)
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'einvoice') WHERE id = :c"),
            {"c": o.company_id},
        )
    [sale_id] = _import(o, store, _sale()[:1])
    assert o.doc(STORE_SALES, sale_id)["invoices_registered"] is False
    assert _external(o) == []
