"""進項憑證（Task 10）：進貨事件自動建立、退出折讓、唯一鍵與期別換算。"""

import uuid
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.accounting.expense import expenses
from src.modules.erp.accounting.vat import input_docs, periods
from tests.erp.accounting.helpers import (
    EXPENSES,
    INPUT_DOCS,
    AccUser,
    consume_all,
    emit_test_event,
    posting_logs,
)
from tests.erp.helpers import RECEIPTS, RETURNS
from tests.prod_helpers import CLOUD_MAIL, SITE, error

SELLER = "12345675"


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    return make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, storage_dir=str(tmp_path)
    )


def _receipt(owner: AccUser, supplier: str, item: str, qty: str, **fields: Any) -> str:
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-05",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": qty, "unit_price_minor": 10000}],
    }
    receipt = owner.create_doc(RECEIPTS, body)
    if fields:
        res = owner.verb(RECEIPTS, receipt, "set_supplier_invoice", fields)
        assert res.status_code == 200, res.text
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    return receipt


def _missing(engine: Engine, company: str) -> list[dict[str, Any]]:
    with Session(engine) as db:
        return input_docs.missing_supplier_invoices(db, uuid.UUID(company), "202611")


def _by_no(owner: AccUser) -> dict[str, dict[str, Any]]:
    return {i["cells"]["doc_no"]: i for i in owner.input_docs("11512")["items"]}


def test_from_purchase_events(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    company = acc_owner.books()
    supplier = acc_owner.supplier("供應商甲", tax_id=SELLER)
    item = acc_owner.item("醬油")
    # 進貨時已有發票號碼 → 建立憑證（格式預設 25）
    with_invoice = _receipt(
        acc_owner, supplier, item, "10", invoice_no="AB11111111", invoice_date="2026-11-04"
    )
    # 沒有發票號碼 → 列在缺發票的進貨單
    without = _receipt(acc_owner, supplier, item, "2")
    consume_all(prod_engine, prod_settings)
    docs = _by_no(acc_owner)
    first = docs["AB11111111"]
    assert (first["format_code"], first["vat_period"], first["status"]) == ("25", "11512", "active")
    assert (first["cells"]["net"], first["cells"]["tax"], first["cells"]["doc_date"]) == (
        1000,
        50,
        "2026-11-04",
    )
    missing = _missing(prod_engine, company)
    assert missing == [
        {
            "receipt_id": without,
            "doc_no": acc_owner.doc(RECEIPTS, without)["doc_no"],
            "supplier_name": "供應商甲",
            "total": 210,
        }
    ]
    listed = acc_owner.input_docs("11512")
    assert [m["receipt_id"] for m in listed["missing_receipts"]] == [without]
    assert listed["missing_receipts_explanation"]
    assert listed["create_actions"][0]["to"] == "/erp/accounting/input-docs/import?vat_period=11512"
    # 補填供應商發票 → 建立憑證（金額取進貨傳票），從清單消失
    fill = {"invoice_no": "AB22222222", "invoice_date": "2026-11-06"}
    assert acc_owner.verb(RECEIPTS, without, "set_supplier_invoice", fill).status_code == 200
    consume_all(prod_engine, prod_settings)
    second = _by_no(acc_owner)["AB22222222"]
    assert (second["cells"]["net"], second["cells"]["tax"]) == (200, 10)
    assert second["source_id"] == without
    assert _missing(prod_engine, company) == []
    # 補填改號碼：同一張憑證改號碼，不另建
    fix = {"invoice_no": "AB22222223", "invoice_date": "2026-11-06"}
    assert acc_owner.verb(RECEIPTS, without, "set_supplier_invoice", fix).status_code == 200
    consume_all(prod_engine, prod_settings)
    docs = _by_no(acc_owner)
    assert "AB22222222" not in docs and docs["AB22222223"]["id"] == second["id"]
    # 進貨退出 → 格式 23 的退出折讓，連原憑證
    ret = acc_owner.create_doc(RETURNS, {"receipt_id": with_invoice})
    line = acc_owner.doc(RETURNS, ret)["lines"][0]["receipt_line_id"]
    two = {"lines": [{"receipt_line_id": line, "qty": "2"}]}
    assert acc_owner.update_doc(RETURNS, ret, two).status_code == 200
    assert acc_owner.verb(RETURNS, ret, "post").status_code == 200
    consume_all(prod_engine, prod_settings)
    return_no = acc_owner.doc(RETURNS, ret)["doc_no"]
    allowance = _by_no(acc_owner)[return_no]
    assert (allowance["format_code"], allowance["original_doc_id"]) == ("23", first["id"])
    assert (allowance["cells"]["net"], allowance["cells"]["tax"]) == (200, 10)
    assert allowance["cells"]["seller_tax_id"] == SELLER
    assert [a["verb"] for a in allowance["actions"]] == ["update"]
    # 作廢退出單 → 退出折讓作廢
    assert acc_owner.verb(RETURNS, ret, "void", {"reason": "退錯"}).status_code == 200
    consume_all(prod_engine, prod_settings)
    assert _by_no(acc_owner)[return_no]["status"] == "voided"
    assert acc_owner.posting_pending() == []


def test_unique_and_period_lock(acc_owner: AccUser):
    acc_owner.books()
    invoice = {
        "evidence": "invoice",
        "invoice_format": "triplicate",
        "invoice_no": " ab12345678 ",
        "seller_tax_id": SELLER,
    }
    first = acc_owner.expense("6119", 1050, **invoice)
    first_no = acc_owner.doc(EXPENSES, first)["doc_no"]
    assert acc_owner.doc(EXPENSES, first)["invoice_no"] == "AB12345678"
    [doc] = acc_owner.input_docs("11512")["items"]
    assert doc["format_code"] == "21"
    # 同賣方同號碼：第二張費用確認時 409，訊息帶原來的費用單號
    second = acc_owner.expense("6119", 1050, post=False, **invoice)
    res = acc_owner.verb(EXPENSES, second, "post")
    assert error(res) == (409, "input_doc_taken")
    assert res.json()["error"]["message"] == (
        f"發票 AB12345678（賣方 {SELLER}）已經登錄過了，在 費用單 {first_no}"
    )
    manual = {
        "doc_no": "AB12345678",
        "seller_tax_id": SELLER,
        "doc_date": "2026-11-05",
        "invoice_format": "triplicate",
        "net": 1000,
        "tax": 50,
    }
    assert error(acc_owner.post(INPUT_DOCS, manual)) == (409, "input_doc_taken")
    # 手動登錄另一張：申報期別只能延後，不能提前
    other = acc_owner.ok(acc_owner.post(INPUT_DOCS, {**manual, "doc_no": "AB87654321"}))["result"]
    row = {i["id"]: i for i in acc_owner.input_docs("11512")["items"]}[other]
    assert row["vat_period"] == "11512"
    assert [a["verb"] for a in row["actions"]] == ["update", "void"]
    early = acc_owner.patch(
        f"{INPUT_DOCS}/{other}", {"vat_period": "11510"}, record_version=row["row_version"]
    )
    assert error(early) == (422, "payload_invalid")
    later = acc_owner.patch(
        f"{INPUT_DOCS}/{other}", {"vat_period": "11602"}, record_version=row["row_version"]
    )
    assert later.status_code == 200, later.text
    assert [i["id"] for i in acc_owner.input_docs("11602")["items"]] == [other]
    # 自動建立的只能改格式、扣抵代號與期別
    res = acc_owner.patch(
        f"{INPUT_DOCS}/{doc['id']}", {"net": 1}, record_version=doc["row_version"]
    )
    assert error(res) == (422, "payload_invalid")
    res = acc_owner.post(f"{INPUT_DOCS}/{doc['id']}/void", {"reason": "x"}, record_version=1)
    assert error(res) == (409, "doc_has_downstream")
    # 期別換算
    assert periods.period_of(date(2026, 11, 5), "bimonthly") == "11512"
    assert periods.period_of(date(2026, 11, 5), "monthly") == "11511"
    assert periods.period_of(date(2027, 1, 31), "bimonthly") == "11602"
    assert periods.months_of("11512", "bimonthly") == ["202611", "202612"]
    assert periods.months_of("11511", "monthly") == ["202611"]
    assert periods.due_date("11512", "bimonthly") == date(2027, 1, 15)
    assert periods.due_date("11510", "bimonthly") == date(2026, 11, 15)
    assert periods.parse("11511", "bimonthly") is None
    assert acc_owner.get(f"{INPUT_DOCS}?vat_period=11511").status_code == 422


def test_subcontract_fee_duplicate_and_receipt_void(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """委外加工費有發票號碼 → 建立憑證；號碼已被使用時不建立、傳票加提醒；進貨單作廢 → 憑證作廢。"""
    company = acc_owner.books()
    supplier = acc_owner.supplier("精工加工廠", tax_id=SELLER)
    fee = {
        "supplier_id": supplier,
        "supplier_tax_id": SELLER,
        "payment_terms": {"kind": "cash", "terms_days": 0},
        "work_order_no": "WO-202611-0002",
        "net": 3000,
        "tax": 150,
        "total": 3150,
        "supplier_invoice_no": "CD12345678",
        "supplier_invoice_date": "2026-11-07",
    }
    fg = str(uuid.uuid4())
    emit_test_event(
        prod_engine,
        prod_settings,
        company,
        "purchasing.subcontract_fee_posted",
        fee,
        doc=("mfg_fg_receipt", fg, "FG-202611-0001"),
        occurred_on=date(2026, 11, 7),
    )
    # 同一個號碼再來一次（另一張完工入庫單）：不建立，傳票帶提醒
    other = str(uuid.uuid4())
    emit_test_event(
        prod_engine,
        prod_settings,
        company,
        "purchasing.subcontract_fee_posted",
        fee,
        doc=("mfg_fg_receipt", other, "FG-202611-0002"),
        occurred_on=date(2026, 11, 7),
    )
    consume_all(prod_engine, prod_settings)
    [doc] = acc_owner.input_docs("11512")["items"]
    assert (doc["format_code"], doc["source_id"], doc["cells"]["net"]) == ("25", fg, 3000)
    logs = posting_logs(prod_engine)
    assert [log["status"] for log in logs] == ["posted", "posted"]
    second = acc_owner.voucher(str(logs[1]["voucher_id"]))
    assert [w["code"] for w in second["warnings"]] == ["input_doc_duplicate"]
    # 進貨單作廢 → 它的憑證作廢
    item = acc_owner.item("醬油")
    receipt = _receipt(
        acc_owner, supplier, item, "1", invoice_no="AB33333333", invoice_date="2026-11-05"
    )
    consume_all(prod_engine, prod_settings)
    assert _by_no(acc_owner)["AB33333333"]["status"] == "active"
    assert acc_owner.verb(RECEIPTS, receipt, "void", {"reason": "重複"}).status_code == 200
    consume_all(prod_engine, prod_settings)
    assert _by_no(acc_owner)["AB33333333"]["status"] == "voided"
    assert acc_owner.posting_pending() == []


def test_expense_from_import_row(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    """R-I1：從大平台進項發票建立的費用，未稅與稅額取匯入那一列；確認時只檢查賣方統編、
    發票號碼與「金額 = 未稅 + 稅額」；作廢時那一列回到還沒入帳。"""
    acc_owner.books()
    row_id = uuid.uuid4()
    calls: list[tuple[str, uuid.UUID]] = []
    row = expenses.ImportRow(seller_tax_id=SELLER, invoice_no="EF12345678", net=1001, tax=49)

    def load(_ctx: Any, rid: uuid.UUID) -> expenses.ImportRow:
        assert rid == row_id
        return row

    hooks = expenses.ImportRowHooks(
        load=load,
        link=lambda _ctx, rid, doc_id: calls.append(("link", rid)),
        unlink=lambda _ctx, rid: calls.append(("unlink", rid)),
    )
    monkeypatch.setattr(expenses, "_IMPORT_ROWS", [hooks])
    invoice = {
        "evidence": "invoice",
        "invoice_format": "e_invoice",
        "invoice_no": "EF12345678",
        "seller_tax_id": SELLER,
    }
    body = acc_owner.expense_body("6119", 1050, import_row_id=str(row_id), **invoice)
    expense = acc_owner.create_doc(EXPENSES, body)
    assert acc_owner.doc(EXPENSES, expense)["import_row_id"] == str(row_id)
    # 草稿改了號碼 → 確認 409
    patched = {k: v for k, v in body.items() if k != "import_row_id"}
    wrong = {**patched, "invoice_no": "EF12345679"}
    assert acc_owner.update_doc(EXPENSES, expense, wrong).status_code == 200
    assert error(acc_owner.verb(EXPENSES, expense, "post")) == (409, "import_row_mismatch")
    assert acc_owner.update_doc(EXPENSES, expense, {**patched, "amount": 1051}).status_code == 200
    assert error(acc_owner.verb(EXPENSES, expense, "post")) == (409, "import_row_mismatch")
    assert acc_owner.update_doc(EXPENSES, expense, patched).status_code == 200
    res = acc_owner.verb(EXPENSES, expense, "post")
    assert res.status_code == 200, res.text
    assert acc_owner.doc_voucher_lines(EXPENSES, expense) == {
        (acc_owner.acc_account_id("6119"), "debit"): 1001,
        (acc_owner.acc_account_id("input_vat"), "debit"): 49,
        (acc_owner.acc_account_id("cash"), "credit"): 1050,
    }
    [doc] = acc_owner.input_docs("11512")["items"]
    assert (doc["cells"]["net"], doc["cells"]["tax"]) == (1001, 49)
    assert calls == [("link", row_id)]
    assert acc_owner.verb(EXPENSES, expense, "void", {"reason": "不是我們的"}).status_code == 200
    assert calls == [("link", row_id), ("unlink", row_id)]
