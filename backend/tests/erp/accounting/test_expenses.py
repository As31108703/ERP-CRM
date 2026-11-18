"""費用登錄（Task 10）：傳票、進項憑證、費用類別與權限。"""

import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.modules.erp.accounting.expense import expenses
from tests.erp.accounting.helpers import (
    ATTACHMENTS,
    BANK_ACCOUNTS,
    EXPENSE_CATEGORIES,
    EXPENSES,
    INPUT_DOCS,
    OPEN_ITEMS,
    PAYMENTS,
    VOUCHERS,
    AccUser,
)
from tests.erp.helpers import add_member
from tests.prod_helpers import CLOUD_MAIL, SITE, error

INVOICE = {
    "evidence": "invoice",
    "invoice_format": "e_invoice",
    "invoice_no": "AB12345678",
    "seller_tax_id": "12345675",
}


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    """附件存到這個測試自己的暫存目錄。"""
    return make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, storage_dir=str(tmp_path)
    )


def test_rent_with_invoice_paid_from_bank(acc_owner: AccUser):
    """情境第 5 步：房租 21,000 含稅、電子發票、從銀行付 → 借租金 20,000、進項稅額 1,000／
    貸銀行 21,000；建立格式 25 的進項憑證，申報期別 11512。"""
    acc_owner.books()
    bank = acc_owner.bank_account()
    assert acc_owner.bank_account_code(bank) == "1113-01"
    photo = acc_owner.ok(acc_owner.upload(b"\xff\xd8\xff\xe0 rent invoice"))["result"]
    expense = acc_owner.expense(
        "6112",
        21000,
        post=False,
        description="11 月店面房租",
        paid="paid",
        pay_from="bank",
        bank_account_id=bank,
        attachment_ids=[photo],
        **INVOICE,
    )
    draft = acc_owner.doc(EXPENSES, expense)
    assert draft["next_action"] == {"verb": "post", "label": "確認費用"}
    assert [a["verb"] for a in draft["secondary_actions"]] == ["update", "void"]
    assert draft["attachments"] == [{"id": photo, "file_name": "發票.jpg", "mime": "image/jpeg"}]
    res = acc_owner.verb(EXPENSES, expense, "post")
    assert res.status_code == 200, res.text
    rent = acc_owner.acc_account_id("6112")
    assert acc_owner.account("1268")["id"] == acc_owner.acc_account_id("input_vat")
    assert acc_owner.doc_voucher_lines(EXPENSES, expense) == {
        (rent, "debit"): 20000,
        (acc_owner.acc_account_id("1268"), "debit"): 1000,
        (acc_owner.acc_account_id("1113-01"), "credit"): 21000,
    }
    out = acc_owner.doc(EXPENSES, expense)
    assert out["status_label"] == "已過帳"
    assert out["category_label"] == "租金支出"
    assert out["invoice_format_label"] == "電子發票"
    assert out["payment_label"] == "已從台北富邦活存付"
    assert out["hint"] is None and out["next_action"] is None
    assert out["void"]["allowed"] is True
    docs = acc_owner.input_docs("11512")
    [item] = docs["items"]
    assert item["id"] == out["input_doc_id"]
    assert (item["format_code"], item["vat_period"], item["status"]) == ("25", "11512", "active")
    cells = item["cells"]
    assert (cells["doc_no"], cells["seller_tax_id"], cells["net"], cells["tax"]) == (
        "AB12345678",
        "12345675",
        20000,
        1000,
    )
    assert cells["source"] == f"費用單 {out['doc_no']}"
    # 清單
    listed = acc_owner.ok(acc_owner.get(EXPENSES))
    assert [i["id"] for i in listed["items"]] == [expense]
    assert listed["items"][0]["total"] == 21000 and listed["items"][0]["party_name"] is None
    assert listed["create_actions"] == [
        {"verb": "create", "label": "新增費用", "to": "/erp/money/expenses/new"}
    ]
    # 作廢：沖回傳票、進項憑證跟著作廢
    res = acc_owner.verb(EXPENSES, expense, "void", {"reason": "打錯金額"})
    assert res.status_code == 200, res.text
    assert len(acc_owner.doc(EXPENSES, expense)["vouchers"]) == 2
    [item] = acc_owner.input_docs("11512")["items"]
    assert (item["status"], item["status_label"]) == ("voided", "已作廢")


def test_receipt_no_invoice_unpaid_other(acc_owner: AccUser):
    """收據 800 元、還沒付、沒有供應商 → 借費用 800／貸其他應付款 800，產生沒有往來對象的應付
    項目；付款單（付給「其他」）沖掉之後，費用單不能作廢。"""
    acc_owner.books()
    bank = acc_owner.bank_account()
    expense = acc_owner.expense("6113", 800, paid="unpaid", pay_from=None)
    assert acc_owner.doc_voucher_lines(EXPENSES, expense) == {
        (acc_owner.acc_account_id("6113"), "debit"): 800,
        (acc_owner.acc_account_id("other_payable"), "credit"): 800,
    }
    out = acc_owner.doc(EXPENSES, expense)
    assert out["payment_label"] == "還沒付" and out["supplier_name"] is None
    assert acc_owner.input_docs("11512")["items"] == []
    listed = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}?side=payable&party_kind=none&status=open"))
    [item] = listed["items"]
    assert (item["doc_kind"], item["doc_id"], item["open_amount"]) == ("acc_expense", expense, 800)
    payment = acc_owner.create_doc(
        PAYMENTS,
        {
            "party_kind": None,
            "party_id": None,
            "doc_date": "2026-11-12",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 800,
            "fee": 0,
            "allocations": [{"open_item_id": item["id"], "amount": 800}],
        },
    )
    assert acc_owner.verb(PAYMENTS, payment, "post").status_code == 200
    assert acc_owner.open_item(item["id"])["status"] == "settled"
    out = acc_owner.doc(EXPENSES, expense)
    assert out["void"]["allowed"] is False
    assert "付款單" in out["void"]["reason"]
    res = acc_owner.verb(EXPENSES, expense, "void", {"reason": "重複登記"})
    assert error(res) == (409, "doc_has_downstream")


def test_unpaid_to_supplier_and_draft_edit(acc_owner: AccUser):
    """未付款給供應商：其他應付款帶往來對象；草稿修改整份取代（附件也是），bank_line_id 只在
    建立時接受，而且只能是從銀行付的費用。"""
    acc_owner.books()
    bank = acc_owner.bank_account()
    supplier = acc_owner.supplier("大同茶行")
    body = acc_owner.expense_body("6115", 1200, paid="unpaid", pay_from=None, supplier_id=supplier)
    expense = acc_owner.create_doc(EXPENSES, body)
    out = acc_owner.doc(EXPENSES, expense)
    assert (out["supplier_name"], out["payment_label"]) == ("大同茶行", "還沒付，付給大同茶行")
    listed = acc_owner.ok(acc_owner.get(EXPENSES))["items"]
    assert listed[0]["party_name"] == "大同茶行"
    # 收據不能帶發票欄位；未付款不能選帳戶
    assert error(acc_owner.update_doc(EXPENSES, expense, {**body, "invoice_no": "AB1"})) == (
        422,
        "payload_invalid",
    )
    assert error(acc_owner.update_doc(EXPENSES, expense, {**body, "bank_account_id": bank})) == (
        422,
        "payload_invalid",
    )
    statement = acc_owner.import_statement([["2026-11-05", "付款", "1200", "", "98800"]], bank)
    line = acc_owner.statement_line(statement, "2026-11-05", -1200)["id"]
    assert error(acc_owner.update_doc(EXPENSES, expense, {**body, "bank_line_id": line})) == (
        422,
        "payload_invalid",
    )
    assert error(acc_owner.post(EXPENSES, {**body, "bank_line_id": line})) == (
        409,
        "bank_line_mismatch",
    )
    from_bank = acc_owner.create_doc(
        EXPENSES,
        acc_owner.expense_body(
            "6115", 1200, pay_from="bank", bank_account_id=bank, bank_line_id=line
        ),
    )
    assert acc_owner.doc(EXPENSES, from_bank)["bank_line_id"] == line
    assert acc_owner.verb(EXPENSES, from_bank, "post").status_code == 200
    assert acc_owner.statement_line(statement, "2026-11-05", -1200)["matched"]["id"] == from_bank
    # 草稿改成付現：供應商清掉
    paid = acc_owner.expense_body("6115", 1300)
    assert acc_owner.update_doc(EXPENSES, expense, paid).status_code == 200
    out = acc_owner.doc(EXPENSES, expense)
    assert (out["amount"], out["paid"], out["supplier_id"]) == (1300, "paid", None)
    assert acc_owner.verb(EXPENSES, expense, "post").status_code == 200
    supplier_body = acc_owner.expense_body(
        "6115", 500, paid="unpaid", pay_from=None, supplier_id=supplier
    )
    unpaid = acc_owner.create_doc(EXPENSES, supplier_body)
    assert acc_owner.verb(EXPENSES, unpaid, "post").status_code == 200
    payable = acc_owner.ok(
        acc_owner.get(f"{OPEN_ITEMS}?side=payable&party_kind=supplier&party_id={supplier}")
    )["items"]
    assert [(i["doc_id"], i["open_amount"]) for i in payable] == [(unpaid, 500)]


def test_categories_recent_first_and_hint(acc_owner: AccUser):
    """用過兩次的「水電瓦斯費」排第一；製造業的 5151 有分攤提示；1111 不是費用科目。"""
    acc_owner.books(industry="manufacturing")
    first = acc_owner.ok(acc_owner.get(EXPENSE_CATEGORIES))
    codes = [c["code"] for c in first]
    assert "5151" in codes and "6112" in codes and "1111" not in codes
    assert not any(c["recent"] for c in first)
    utilities = acc_owner.acc_account_id("6119")
    acc_owner.expense("6119", 3000)
    acc_owner.expense("6119", 2800)
    acc_owner.expense("6112", 21000)
    rows = acc_owner.ok(acc_owner.get(EXPENSE_CATEGORIES))
    assert [r["account_id"] for r in rows[:2]] == [utilities, acc_owner.acc_account_id("6112")]
    assert rows[0] == {
        "account_id": utilities,
        "code": "6119",
        "label": "水電瓦斯費",
        "explanation": "水費、電費、瓦斯費。",
        "recent": True,
        "hint": None,
    }
    [labor] = [r for r in rows if r["code"] == "5151"]
    assert labor["hint"] == "這筆會在月底分攤到工單成本"
    overhead = acc_owner.expense("5151", 1200, post=False)
    assert acc_owner.doc(EXPENSES, overhead)["hint"] == "這筆會在月底分攤到工單成本"
    res = acc_owner.post(EXPENSES, acc_owner.expense_body("1111", 100))
    assert error(res) == (422, "payload_invalid")


def test_categories_recent_counts_only_visible_expenses(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    """沒有 accounting:read 的業務，「最近用過」只算自己建立的費用單：看不出老闆登記過薪資；
    老闆照舊算全公司的。"""
    company = acc_owner.books()
    acc_owner.expense("6111", 42000, description="11 月薪資")
    acc_owner.expense("6111", 41000, description="10 月薪資")
    seller = AccUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    rows = seller.ok(seller.get(EXPENSE_CATEGORIES))
    assert not any(r["recent"] for r in rows)
    seller.create_doc(EXPENSES, acc_owner.expense_body("6115", 630))
    rows = seller.ok(seller.get(EXPENSE_CATEGORIES))
    assert [r["code"] for r in rows if r["recent"]] == ["6115"]
    assert rows[0]["code"] == "6115"
    owner_rows = acc_owner.ok(acc_owner.get(EXPENSE_CATEGORIES))
    assert [r["code"] for r in owner_rows if r["recent"]] == ["6111", "6115"]


def test_category_label_shows_official_name(acc_owner: AccUser):
    """使用者加的細項顯示「店面房租（租金支出）」；沒有製造模組時製造費用科目不能選。"""
    acc_owner.books()
    acc_owner.add_child("6112", "店面房租")
    rows = acc_owner.ok(acc_owner.get(EXPENSE_CATEGORIES))
    [row] = [r for r in rows if r["code"].startswith("6112")]
    assert (row["code"], row["label"]) == ("6112-01", "店面房租（租金支出）")
    assert "5151" not in [r["code"] for r in rows]
    res = acc_owner.post(EXPENSES, acc_owner.expense_body("5151", 100))
    assert error(res) == (422, "payload_invalid")


def test_warehouse_can_expense_but_not_read_vouchers(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    company = acc_owner.books()
    bank = acc_owner.bank_account()
    keeper = AccUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    rows = keeper.ok(keeper.get(BANK_ACCOUNTS))["items"]
    assert [r["id"] for r in rows] == [bank]
    accounts = keeper.ok(keeper.get(EXPENSE_CATEGORIES))
    freight = next(r["account_id"] for r in accounts if r["code"] == "6115")
    body = {
        "doc_date": "2026-11-05",
        "account_id": freight,
        "description": "貨運行運費",
        "amount": 630,
        "evidence": "receipt",
        "paid": "paid",
        "pay_from": "cash",
        "attachment_ids": [],
    }
    expense = keeper.create_doc(EXPENSES, body)
    res = keeper.verb(EXPENSES, expense, "post")
    assert res.status_code == 200, res.text
    out = keeper.doc(EXPENSES, expense)
    assert out["status"] == "posted" and out["payment_label"] == "已用現金付"
    assert out["void"]["allowed"] is True
    assert keeper.ok(keeper.get(EXPENSES))["create_actions"][0]["verb"] == "create"
    assert error(keeper.get(VOUCHERS)) == (403, "permission_denied")
    assert error(keeper.get(f"{VOUCHERS}/{out['vouchers'][0]['id']}")) == (
        403,
        "permission_denied",
    )


def test_non_deductible_invoice(acc_owner: AccUser):
    """C5：交際費的發票不能扣抵 → 稅額計入費用，傳票沒有進項稅額；進項憑證扣抵代號 3、稅額照列。
    確認後在進項憑證改變能不能扣抵 → 409（要重開費用單）。"""
    acc_owner.books()
    bank = acc_owner.bank_account()
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))
    assert [o["value"] for o in options["deduction_codes"]] == ["1", "3"]
    body = acc_owner.expense_body(
        "6121",
        1050,
        description="請客戶吃飯",
        pay_from="bank",
        bank_account_id=bank,
        **INVOICE,
    )
    expense = acc_owner.create_doc(EXPENSES, body)
    assert acc_owner.doc(EXPENSES, expense)["deduction_code"] == "1"
    # 草稿改成不能扣抵
    assert (
        acc_owner.update_doc(EXPENSES, expense, {**body, "deduction_code": "3"}).status_code == 200
    )
    out = acc_owner.doc(EXPENSES, expense)
    assert (out["deduction_code"], out["deduction_label"]) == (
        "3",
        "不能扣抵（例如交際費、送禮、員工私人用途）",
    )
    assert acc_owner.verb(EXPENSES, expense, "post").status_code == 200
    assert acc_owner.doc_voucher_lines(EXPENSES, expense) == {
        (acc_owner.acc_account_id("6121"), "debit"): 1050,
        (acc_owner.bank_sub_account(bank), "credit"): 1050,
    }
    voucher = acc_owner.voucher(acc_owner.doc(EXPENSES, expense)["vouchers"][0]["id"])
    assert "發票稅額 50 元不能扣抵，計入費用" in voucher["summary"]
    [doc] = acc_owner.input_docs("11512")["items"]
    assert (doc["deduction_code"], doc["cells"]["net"], doc["cells"]["tax"]) == ("3", 1000, 50)
    path = f"{INPUT_DOCS}/{doc['id']}"
    res = acc_owner.patch(path, {"deduction_code": "1"}, record_version=doc["row_version"])
    assert error(res) == (409, "doc_has_downstream")
    res = acc_owner.patch(path, {"deduction_code": "4"}, record_version=doc["row_version"])
    assert res.status_code == 200, res.text
    # 收據不能選扣抵
    receipt = acc_owner.expense_body("6121", 300, deduction_code="3")
    assert error(acc_owner.post(EXPENSES, receipt)) == (422, "payload_invalid")


def test_import_row_fixed_and_non_deductible(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    """I3：從大平台進項發票建立的費用，建立後不能把發票改掉（422），確認時一定核對那一列；
    不能扣抵時匯入的稅額也計入費用。"""
    acc_owner.books()
    row_id = uuid.uuid4()
    row = expenses.ImportRow(seller_tax_id="12345675", invoice_no="EF12345678", net=1001, tax=49)
    links: list[uuid.UUID] = []
    hooks = expenses.ImportRowHooks(
        load=lambda _ctx, _rid: row,
        link=lambda _ctx, rid, _doc: links.append(rid),
        unlink=lambda _ctx, _rid: None,
    )
    monkeypatch.setattr(expenses, "_IMPORT_ROWS", [hooks])
    invoice = {**INVOICE, "invoice_no": "EF12345678"}
    body = acc_owner.expense_body("6121", 1050, import_row_id=str(row_id), **invoice)
    # 建立時號碼就要和那一列相同
    wrong = {**body, "invoice_no": "EF12345670"}
    assert error(acc_owner.post(EXPENSES, wrong)) == (409, "import_row_mismatch")
    expense = acc_owner.create_doc(EXPENSES, body)
    patched = {k: v for k, v in body.items() if k != "import_row_id"}
    for change in (
        {"evidence": "receipt", "invoice_format": None, "invoice_no": None, "seller_tax_id": None},
        {"invoice_no": "EF12345679"},
        {"seller_tax_id": "22099131"},
        {"invoice_format": "triplicate"},
    ):
        res = acc_owner.update_doc(EXPENSES, expense, {**patched, **change})
        assert error(res) == (422, "import_row_mismatch"), change
    ok = {**patched, "deduction_code": "3", "description": "請客戶吃飯"}
    assert acc_owner.update_doc(EXPENSES, expense, ok).status_code == 200
    assert acc_owner.verb(EXPENSES, expense, "post").status_code == 200
    assert acc_owner.doc_voucher_lines(EXPENSES, expense) == {
        (acc_owner.acc_account_id("6121"), "debit"): 1050,
        (acc_owner.acc_account_id("cash"), "credit"): 1050,
    }
    [doc] = acc_owner.input_docs("11512")["items"]
    assert (doc["deduction_code"], doc["cells"]["net"], doc["cells"]["tax"]) == ("3", 1001, 49)
    assert links == [row_id]


def test_invoice_date_sets_period(acc_owner: AccUser):
    """發票日期是上一期的（例如 10 月的發票 11 月才付）：進項憑證以發票日期決定日期與申報期別。"""
    acc_owner.books()
    acc_owner.expense("6119", 1050, invoice_date="2026-10-28", **INVOICE)
    [doc] = acc_owner.input_docs("11510")["items"]
    assert (doc["cells"]["doc_date"], doc["vat_period"]) == ("2026-10-28", "11510")


def test_tax_included_flag_on_format_22(acc_owner: AccUser):
    """Ruling T19-m4（法規待查證）：格式 22 的費用發票可以勾「金額含稅」，確認時帶到進項憑證；
    其他格式勾了 422；選項標出哪些種類可以勾、哪一種預設勾。"""
    acc_owner.books()
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))["invoice_formats"]
    by_value = {o["value"]: o for o in options}
    assert by_value["cash_register_duplicate"]["tax_included_label"]
    assert by_value["cash_register_duplicate"]["tax_included_default"] is True
    assert by_value["other_with_tax"]["tax_included_label"]
    assert by_value["other_with_tax"]["tax_included_default"] is False
    assert by_value["e_invoice"]["tax_included_label"] is None
    ticket = {**INVOICE, "invoice_format": "other_with_tax", "invoice_no": "THSR-0001"}
    body = acc_owner.expense_body("6119", 1490, amount_includes_tax=True, **ticket)
    expense = acc_owner.create_doc(EXPENSES, body)
    assert acc_owner.doc(EXPENSES, expense)["amount_includes_tax"] is True
    assert acc_owner.verb(EXPENSES, expense, "post").status_code == 200
    [doc] = acc_owner.input_docs("11512")["items"]
    assert doc["amount_includes_tax"] is True
    assert doc["cells"]["format"].endswith("（金額含稅）")
    # 電子發票不能勾；只有收據時也不能勾
    wrong = acc_owner.expense_body("6119", 1050, amount_includes_tax=True, **INVOICE)
    assert error(acc_owner.post(EXPENSES, wrong)) == (422, "payload_invalid")
    receipt = acc_owner.expense_body("6119", 300, amount_includes_tax=True)
    assert error(acc_owner.post(EXPENSES, receipt)) == (422, "payload_invalid")


def test_sales_sees_and_voids_only_own_expenses(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    """沒有 accounting:read 的角色只看得到自己建立的費用單與它的附件；別人的與找不到一樣 404，
    也不能作廢（Ruling FINAL-I2-expense）。"""
    company = acc_owner.books()
    payslip = acc_owner.ok(acc_owner.upload(b"%PDF-1.7\n" + b"\x07" * 64, "薪資單.pdf"))["result"]
    salary = acc_owner.expense("6111", 42000, attachment_ids=[payslip], description="11 月薪資")
    seller = AccUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    mine = seller.create_doc(EXPENSES, acc_owner.expense_body("6115", 630))
    # 清單只有自己的；明細、附件與找不到一樣 404
    assert [r["id"] for r in seller.ok(seller.get(EXPENSES))["items"]] == [mine]
    assert error(seller.get(f"{EXPENSES}/{salary}")) == (404, "doc_missing")
    assert error(seller.get(f"{ATTACHMENTS}/{payslip}")) == (404, "record_missing")
    # 不能作廢、修改別人的（帶對的版本也一樣）
    version = acc_owner.doc(EXPENSES, salary)["row_version"]
    res = seller.post(f"{EXPENSES}/{salary}/void", {"reason": "x"}, record_version=version)
    assert error(res) == (404, "doc_missing")
    body = acc_owner.expense_body("6111", 1)
    res = seller.patch(f"{EXPENSES}/{salary}", body, record_version=version)
    assert error(res) == (404, "doc_missing")
    assert acc_owner.doc(EXPENSES, salary)["status"] == "posted"
    # 自己的可以確認、作廢
    out = seller.doc(EXPENSES, mine)
    assert out["next_action"] == {"verb": "post", "label": "確認費用"}
    assert seller.verb(EXPENSES, mine, "post").status_code == 200
    assert seller.doc(EXPENSES, mine)["void"]["allowed"] is True
    # 老闆（有 accounting:read、accounting:write）看得到全部，也能作廢業務登記的
    assert {r["id"] for r in acc_owner.ok(acc_owner.get(EXPENSES))["items"]} == {salary, mine}
    assert acc_owner.doc(EXPENSES, mine)["void"]["allowed"] is True
    res = acc_owner.verb(EXPENSES, mine, "void", {"reason": "重複登記"})
    assert res.status_code == 200, res.text
