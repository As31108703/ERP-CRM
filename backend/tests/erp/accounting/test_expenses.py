"""費用登錄（Task 10）：傳票、進項憑證、費用類別與權限。"""

from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.erp.accounting.helpers import (
    BANK_ACCOUNTS,
    EXPENSE_CATEGORIES,
    EXPENSES,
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
    line = "8b0f7a3e-1c55-4d5e-9b6f-2c1d0e9f8a7b"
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
