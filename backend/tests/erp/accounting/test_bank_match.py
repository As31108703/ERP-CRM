"""銀行明細的自動比對（Task 15）：只用權威鍵（發票號碼、單號、銀行帳號、已登錄的單據），
不以戶名或摘要文字比對往來對象。"""

from typing import Any

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from tests.erp.accounting.closing_helpers import pin_clock
from tests.erp.accounting.helpers import BANK_STATEMENTS, PAYMENTS, RECEIPTS, AccUser, consume_all
from tests.prod_helpers import error

CUSTOMERS = "/api/v1/crm/customers"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _confirm(owner: AccUser, statement: str, ids: list[str]) -> Any:
    return owner.post(f"{BANK_STATEMENTS}/{statement}/confirm-matches", {"suggestion_ids": ids})


def _vouchers(engine: Engine, company: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM acc_voucher WHERE company_id = :c"), {"c": company}
            ).scalar_one()
        )


def _set_bank(owner: AccUser, customer: str, account_no: str) -> None:
    profile = owner.ok(owner.get(f"{CUSTOMERS}/{customer}/profile"))
    res = owner.patch(
        f"{CUSTOMERS}/{customer}/profile",
        {"bank_accounts": [{"bank_code": "004", "account_no": account_no}]},
        record_version=profile["row_version"],
    )
    assert res.status_code == 200, res.text


def test_invoice_number_in_memo(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    item = owner.item("茉莉綠茶", sale_price_minor=1050000)
    customer = owner.create_customer("好客商行")
    owner.stock(item, owner.main_warehouse(), "5")
    shipment = owner.ship(owner.confirmed_order(customer, [{"item_id": item, "qty": "1"}]))
    consume_all(prod_engine, prod_settings)
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE sal_shipment SET invoice_no = 'AB12345678' WHERE id = :s"),
            {"s": shipment},
        )
    query = f"side=receivable&party_kind=customer&party_id={customer}&status=open"
    [due] = owner.ok(owner.get(f"/api/v1/accounting/open-items?{query}"))["items"]
    assert due["open_amount"] == 10500
    today = clock.utcnow().astimezone(clock.TAIPEI).date().isoformat()
    statement = owner.import_statement([[today, "貨款 ab12345678", "", "10500", "110500"]])
    line = owner.statement_line(statement, today, 10500)
    [suggestion] = line["suggestions"]
    assert (suggestion["kind"], suggestion["confidence"]) == ("receipt", "exact")
    assert suggestion["label"] == f"沖銷 {due['doc_no']} 的應收帳款"
    assert "AB12345678" in suggestion["reason"] and "好客商行" in suggestion["reason"]
    assert suggestion["confidence_label"] == "對得上"
    res = _confirm(owner, statement, [suggestion["id"]])
    assert res.status_code == 200, res.text
    line = owner.statement_line(statement, today, 10500)
    assert line["status"] == "matched" and line["status_label"] == "已對上"
    assert line["matched"]["kind"] == "acc_receipt" and line["suggestions"] == []
    assert line["actions"] == []
    receipt = owner.doc(RECEIPTS, line["matched"]["id"])
    assert receipt["status"] == "posted" and receipt["doc_no"] == line["matched"]["doc_no"]
    assert (receipt["amount"], receipt["fee"], receipt["doc_date"]) == (10500, 0, today)
    assert receipt["bank_line_id"] == line["id"]
    assert owner.doc_voucher_lines(RECEIPTS, receipt["id"]) == {
        (owner.bank_sub_account(bank), "debit"): 10500,
        (owner.acc_account_id("ar"), "credit"): 10500,
    }
    assert owner.open_item(due["id"])["status"] == "settled"
    assert owner.statement(statement)["statement"]["unmatched_count"] == 0
    # 已經處理的明細再確認：建議已經不在
    assert error(_confirm(owner, statement, [suggestion["id"]])) == (409, "suggestion_stale")


def test_same_name_customers_not_matched_by_name(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    first = owner.create_customer("好客商行")
    second = owner.create_customer("好客商行")
    _set_bank(owner, first, "1234567890")
    _set_bank(owner, second, "5555666677")
    first_item = owner.receivable(first, 10500)
    owner.receivable(second, 10500)
    statement = owner.import_statement(
        [
            ["2026-11-05", "跨行匯入", "", "10500", "110500", "", "1234-567-890"],
            ["2026-11-06", "好客商行", "", "10500", "121000"],
        ]
    )
    by_account = owner.statement_line(statement, "2026-11-05", 10500)
    [suggestion] = by_account["suggestions"]
    assert (suggestion["kind"], suggestion["confidence"]) == ("receipt", "exact")
    assert "對方帳號是客戶 好客商行登記的銀行帳號" in suggestion["reason"]
    by_name = owner.statement_line(statement, "2026-11-06", 10500)
    # 只有戶名：不比對；金額相同的應收有兩筆，也不是唯一金額
    assert by_name["suggestions"] == []
    assert _confirm(owner, statement, [suggestion["id"]]).status_code == 200
    assert owner.open_item(first_item)["status"] == "settled"
    # 第二筆明細現在只剩一筆 10,500 的應收：重新比對後是「可能是」
    res = owner.post(f"{BANK_STATEMENTS}/{statement}/rematch", {})
    assert res.status_code == 200, res.text
    [maybe] = owner.statement_line(statement, "2026-11-06", 10500)["suggestions"]
    assert maybe["confidence"] == "possible"


def test_payment_clear_within_3_days(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = owner.books()
    bank = owner.bank_account()
    supplier = owner.supplier("大同茶行")
    item = owner.payable(supplier, 15750)
    payment = owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-03",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 15750,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 15750}],
        },
    )
    assert owner.verb(PAYMENTS, payment, "post").status_code == 200
    doc_no = owner.doc(PAYMENTS, payment)["doc_no"]
    statement = owner.import_statement(
        [
            ["2026-11-05", "轉帳支出", "15750", "", "84250"],
            ["2026-11-09", "轉帳支出", "15750", "", "68500"],
        ]
    )
    near = owner.statement_line(statement, "2026-11-05", -15750)
    [suggestion] = near["suggestions"]
    assert (suggestion["kind"], suggestion["confidence"]) == ("clear_payment", "exact")
    assert suggestion["label"] == f"對上付款單 {doc_no}"
    # 相差 6 天的那一筆不是這張付款單
    far = owner.statement_line(statement, "2026-11-09", -15750)
    assert all(s["kind"] != "clear_payment" for s in far["suggestions"])
    before = _vouchers(prod_engine, company)
    assert _confirm(owner, statement, [suggestion["id"]]).status_code == 200
    assert _vouchers(prod_engine, company) == before
    near = owner.statement_line(statement, "2026-11-05", -15750)
    assert near["matched"] == {"kind": "acc_payment", "id": payment, "doc_no": doc_no}
    # 已經對上的付款單不會再被建議
    res = owner.post(f"{BANK_STATEMENTS}/{statement}/rematch", {})
    assert res.status_code == 200
    far = owner.statement_line(statement, "2026-11-09", -15750)
    assert all(s["kind"] != "clear_payment" for s in far["suggestions"])
    # 作廢付款單：明細放回「還沒對上」，重新出現建議
    res = owner.verb(PAYMENTS, payment, "void", {"reason": "付錯了"})
    assert res.status_code == 200, res.text
    near = owner.statement_line(statement, "2026-11-05", -15750)
    assert near["status"] == "unmatched" and near["matched"] is None


def test_unique_amount_possible_only(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    customer = owner.create_customer("好客商行")
    item = owner.receivable(customer, 8400, "2026-11-01")
    later = owner.create_customer("晚來商行")
    owner.receivable(later, 7000, "2026-11-20")
    statement = owner.import_statement(
        [
            ["2026-11-08", "匯款", "", "8400", "108400"],
            ["2026-11-09", "匯款", "", "7000", "115400"],
        ]
    )
    line = owner.statement_line(statement, "2026-11-08", 8400)
    [suggestion] = line["suggestions"]
    assert (suggestion["kind"], suggestion["confidence"]) == ("receipt", "possible")
    assert suggestion["confidence_label"] == "可能是，請確認"
    assert line["status"] == "unmatched"
    # 應收的日期比交易日晚：不建議
    assert owner.statement_line(statement, "2026-11-09", 7000)["suggestions"] == []
    assert owner.open_item(item)["status"] == "open"
    assert _confirm(owner, statement, [suggestion["id"]]).status_code == 200
    assert owner.statement_line(statement, "2026-11-08", 8400)["status"] == "matched"
    assert owner.open_item(item)["status"] == "settled"


def test_confirm_is_all_or_nothing(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    customer = owner.create_customer("好客商行")
    owner.receivable(customer, 8400, "2026-11-01")
    supplier = owner.supplier("大同茶行")
    owner.payable(supplier, 3000, "2026-11-01")
    statement = owner.import_statement(
        [
            ["2026-11-08", "匯款", "", "8400", "108400"],
            ["2026-11-09", "付款", "3000", "", "105400"],
        ]
    )
    [first] = owner.statement_line(statement, "2026-11-08", 8400)["suggestions"]
    [second] = owner.statement_line(statement, "2026-11-09", -3000)["suggestions"]
    assert second["label"].startswith("付清 ")
    ghost = "6f1f0c4e-0000-4000-8000-000000000000"
    assert error(_confirm(owner, statement, [first["id"], ghost])) == (409, "suggestion_stale")
    assert owner.statement_line(statement, "2026-11-08", 8400)["status"] == "unmatched"
    assert error(_confirm(owner, statement, [])) == (422, "payload_invalid")
    # 過時之後系統已經重算建議：要用重新整理後的建議確認
    [fresh] = owner.statement_line(statement, "2026-11-08", 8400)["suggestions"]
    assert fresh["id"] != first["id"] and fresh["label"] == first["label"]
    assert error(_confirm(owner, statement, [first["id"]])) == (409, "suggestion_stale")
    [first] = owner.statement_line(statement, "2026-11-08", 8400)["suggestions"]
    [second] = owner.statement_line(statement, "2026-11-09", -3000)["suggestions"]
    res = _confirm(owner, statement, [first["id"], second["id"]])
    assert res.status_code == 200, res.text
    lines = owner.statement(statement)["lines"]
    assert {line["status"] for line in lines} == {"matched"}
    assert {line["matched"]["kind"] for line in lines} == {"acc_receipt", "acc_payment"}
