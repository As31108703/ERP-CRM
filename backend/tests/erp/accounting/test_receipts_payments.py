"""收款單、付款單與支票（Task 9）。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.erp.accounting.helpers import (
    BANK_ACCOUNTS,
    CHECKS,
    OPEN_ITEMS,
    PARTY_BALANCE,
    PAYMENTS,
    RECEIPTS,
    VOUCHERS,
    AccUser,
)
from tests.erp.helpers import add_member
from tests.prod_helpers import TAX_IDS, error


def _events(engine: Engine, kind: str, item_id: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT * FROM evt_business_event WHERE event_type = :k"
                " AND payload->>'open_item_id' = :i ORDER BY id"
            ),
            {"k": kind, "i": item_id},
        ).all()
    return [dict(r._mapping) for r in rows]


def _receipt(owner: AccUser, customer: str, amount: int, allocations: list, **fields: Any) -> str:
    body: dict[str, Any] = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-12",
        "method": "cash",
        "amount": amount,
        "fee": 0,
        "allocations": allocations,
        **fields,
    }
    return owner.create_doc(RECEIPTS, body)


def _post(owner: AccUser, base: str, doc_id: str) -> None:
    res = owner.verb(base, doc_id, "post")
    assert res.status_code == 200, res.text


def test_receipt_suggest_and_post(acc_owner: AccUser):
    acc_owner.books()
    bank = acc_owner.bank_account()
    customer = acc_owner.create_customer("好客商行")
    first = acc_owner.receivable(customer, 10500, "2026-11-01")
    second = acc_owner.receivable(customer, 5000, "2026-11-10")
    query = f"side=receivable&party_kind=customer&party_id={customer}"
    listed = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}?{query}&status=open"))["items"]
    assert [i["id"] for i in listed] == [first, second]
    assert {"doc_no", "doc_date", "due_date", "amount", "open_amount", "overdue"} <= set(listed[0])
    suggested = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}&amount=15450&fee=50"))
    assert suggested == {
        "items": [
            {"open_item_id": first, "amount": 10500},
            {"open_item_id": second, "amount": 5000},
        ],
        "usable": 15500,
        "excess_label": None,
    }
    receipt = _receipt(
        acc_owner,
        customer,
        15450,
        suggested["items"],
        method="bank",
        bank_account_id=bank,
        fee=50,
    )
    draft = acc_owner.doc(RECEIPTS, receipt)
    assert draft["next_action"] == {"verb": "post", "label": "確認收款"}
    assert {"verb": "update", "label": "修改收款單"} in draft["secondary_actions"]
    assert draft["status_label"] == "草稿" and draft["method_label"] == "匯款"
    assert draft["bank_account_name"] == "台北富邦活存"
    _post(acc_owner, RECEIPTS, receipt)
    lines = acc_owner.doc_voucher_lines(RECEIPTS, receipt)
    assert lines == {
        (acc_owner.bank_sub_account(bank), "debit"): 15450,
        (acc_owner.acc_account_id("bank_fee"), "debit"): 50,
        (acc_owner.acc_account_id("ar"), "credit"): 15500,
    }
    assert acc_owner.bank_account_code(bank) == "1113-01"
    assert [acc_owner.open_item(i)["status"] for i in (first, second)] == ["settled", "settled"]
    posted = acc_owner.doc(RECEIPTS, receipt)
    assert posted["status"] == "posted" and posted["next_action"] is None
    assert posted["void"]["allowed"] is True
    assert [a["amount"] for a in posted["allocations"]] == [10500, 5000]
    assert posted["excess_label"] is None and posted["attachments"] == []
    assert len(posted["vouchers"]) == 1 and posted["vouchers"][0]["doc_no"].startswith("JV-")
    listing = acc_owner.ok(acc_owner.get(f"{RECEIPTS}?limit=50"))
    assert listing["items"][0] == {
        **listing["items"][0],
        "party_name": "好客商行",
        "total": 15450,
        "status_label": "已過帳",
    }
    assert listing["create_actions"] == [
        {"verb": "create", "label": "新增收款", "to": "/erp/money/receipts/new"}
    ]
    # 自動傳票不能從傳票頁直接沖回（要從收款單作廢）
    voucher = posted["vouchers"][0]["id"]
    version = acc_owner.voucher(voucher)["row_version"]
    res = acc_owner.post(f"{VOUCHERS}/{voucher}/reverse", {"reason": "x"}, record_version=version)
    assert error(res) == (409, "auto_voucher_reverse_blocked")


def test_receipt_overpay_becomes_advance(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    item = acc_owner.receivable(customer, 3000)
    query = f"side=receivable&party_kind=customer&party_id={customer}"
    hint = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}&amount=5000&fee=0"))
    assert hint["excess_label"] == "多收的 2,000 元記為預收，下次出貨時可以抵"
    ticked = acc_owner.ok(
        acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}&amount=5000&fee=0&allocated=1000")
    )
    assert ticked["excess_label"] == "多收的 4,000 元記為預收，下次出貨時可以抵"
    over = acc_owner.ok(
        acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}&amount=5000&fee=0&allocated=6000")
    )
    assert over["excess_label"] is None and over["usable"] == 5000
    receipt = _receipt(acc_owner, customer, 5000, [{"open_item_id": item, "amount": 3000}])
    _post(acc_owner, RECEIPTS, receipt)
    lines = acc_owner.doc_voucher_lines(RECEIPTS, receipt)
    assert lines == {
        (acc_owner.acc_account_id("cash"), "debit"): 5000,
        (acc_owner.acc_account_id("ar"), "credit"): 3000,
        (acc_owner.acc_account_id("advance_receipts"), "credit"): 2000,
    }
    assert acc_owner.doc(RECEIPTS, receipt)["excess_label"] == (
        "多收的 2,000 元記為預收，下次出貨時可以抵"
    )
    balance = acc_owner.ok(
        acc_owner.get(f"{PARTY_BALANCE}?party_kind=customer&party_id={customer}")
    )
    assert balance["advance"] == 2000 and balance["receivable"] == 0
    other = acc_owner.receivable(customer, 1000)
    res = acc_owner.post(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-12",
            "method": "cash",
            "amount": 5000,
            "fee": 0,
            "allocations": [{"open_item_id": other, "amount": 6000}],
        },
    )
    assert error(res) == (409, "settlement_exceeds_open")
    third = acc_owner.receivable(customer, 6000)
    res = acc_owner.post(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-12",
            "method": "cash",
            "amount": 5000,
            "allocations": [{"open_item_id": third, "amount": 6000}],
        },
    )
    assert error(res) == (422, "allocation_exceeds_receipt")


def test_payment_and_check_cycle(acc_owner: AccUser):
    acc_owner.books()
    bank = acc_owner.bank_account()
    supplier = acc_owner.supplier("大同茶行")
    item = acc_owner.payable(supplier, 15750)
    payment = acc_owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-12",
            "method": "check",
            "check_no": "CD0009999",
            "check_due_date": "2026-11-30",
            "amount": 15750,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 15750}],
        },
    )
    assert acc_owner.doc(PAYMENTS, payment)["next_action"]["label"] == "確認付款"
    _post(acc_owner, PAYMENTS, payment)
    assert acc_owner.doc_voucher_lines(PAYMENTS, payment) == {
        (acc_owner.acc_account_id("ap"), "debit"): 15750,
        (acc_owner.acc_account_id("notes_payable"), "credit"): 15750,
    }
    assert acc_owner.open_item(item)["status"] == "settled"
    [check] = acc_owner.ok(acc_owner.get(CHECKS))["items"]
    assert (check["direction"], check["status"], check["payment_id"]) == ("out", "holding", payment)
    assert check["status_label"] == "還沒兌現" and check["party_name"] == "大同茶行"
    assert [a["verb"] for a in check["actions"]] == ["clear", "bounce"]
    path = f"{CHECKS}/{check['id']}"
    body = {"bank_account_id": bank, "date": "2026-11-30"}
    res = acc_owner.post(f"{path}/clear", body, record_version=check["row_version"])
    assert res.status_code == 200, res.text
    [cleared] = acc_owner.ok(acc_owner.get(f"{CHECKS}?status=cleared"))["items"]
    assert cleared["actions"] == [] and cleared["status_label"] == "已兌現"
    with acc_owner.engine.connect() as conn:
        voucher = conn.execute(
            text("SELECT cleared_voucher_id FROM acc_check WHERE id = :i"), {"i": check["id"]}
        ).scalar_one()
    lines = {
        (line["account"]["id"], line["debit"], line["credit"])
        for line in acc_owner.voucher(str(voucher))["lines"]
    }
    assert lines == {
        (acc_owner.acc_account_id("notes_payable"), 15750, 0),
        (acc_owner.bank_sub_account(bank), 0, 15750),
    }
    res = acc_owner.post(f"{path}/clear", body, record_version=cleared["row_version"])
    assert error(res) == (409, "check_status")
    # 已兌現的票：付款單不能作廢
    assert acc_owner.doc(PAYMENTS, payment)["void"]["allowed"] is False

    # 收票後退票：客戶多一筆應收，單號是票號
    customer = acc_owner.create_customer("好客商行")
    ar_item = acc_owner.receivable(customer, 8000)
    receipt = _receipt(
        acc_owner,
        customer,
        8000,
        [{"open_item_id": ar_item, "amount": 8000}],
        method="check",
        check_no="AB0001234",
        check_due_date="2026-12-31",
    )
    _post(acc_owner, RECEIPTS, receipt)
    assert (
        acc_owner.doc_voucher_lines(RECEIPTS, receipt)[
            (acc_owner.acc_account_id("notes_receivable"), "debit")
        ]
        == 8000
    )
    [incoming] = [c for c in acc_owner.ok(acc_owner.get(CHECKS))["items"] if c["direction"] == "in"]
    res = acc_owner.post(
        f"{CHECKS}/{incoming['id']}/bounce",
        {"date": "2026-11-20", "reason": "存款不足"},
        record_version=incoming["row_version"],
    )
    assert res.status_code == 200, res.text
    items = acc_owner.ok(
        acc_owner.get(
            f"{OPEN_ITEMS}?side=receivable&party_kind=customer&party_id={customer}&status=open"
        )
    )["items"]
    assert [(i["doc_no"], i["open_amount"]) for i in items] == [("AB0001234", 8000)]
    assert acc_owner.open_item(ar_item)["status"] == "settled"


def test_void_posted_receipt(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    item = acc_owner.receivable(customer, 10500)
    receipt = _receipt(acc_owner, customer, 10500, [{"open_item_id": item, "amount": 10500}])
    _post(acc_owner, RECEIPTS, receipt)
    assert acc_owner.open_item(item)["status"] == "settled"
    res = acc_owner.verb(RECEIPTS, receipt, "void", {"reason": "客戶匯錯"})
    assert res.status_code == 200, res.text
    voided = acc_owner.doc(RECEIPTS, receipt)
    assert voided["status"] == "voided" and voided["void"]["allowed"] is False
    assert len(voided["vouchers"]) == 2
    reversal = acc_owner.voucher(voided["vouchers"][1]["id"])
    assert reversal["kind"] == "reversal"
    assert acc_owner.open_item(item)["status"] == "open"
    assert len(_events(prod_engine, "arap.open_item_reopened", item)) == 1

    # 期間鎖定後作廢 409 period_locked
    second = _receipt(acc_owner, customer, 10500, [{"open_item_id": item, "amount": 10500}])
    _post(acc_owner, RECEIPTS, second)
    acc_owner.lock_period("202611")
    res = acc_owner.verb(RECEIPTS, second, "void", {"reason": "客戶匯錯"})
    assert error(res) == (409, "period_locked")
    assert acc_owner.doc(RECEIPTS, second)["status"] == "posted"
    assert acc_owner.open_item(item)["status"] == "settled"


def test_void_receipt_after_original_reversed(acc_owner: AccUser, prod_engine: Engine):
    """Task 4 R-M2：應收 10,500 收了 4,000，之後原傳票沖回；再作廢收款單時，重新打開的 4,000
    與沖回留下的 4,000 貸項再配對，不會留下互相抵銷的兩筆，也沒有「重新打開」的事件。"""
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    sale = acc_owner.post_entry(
        "2026-11-01",
        [
            {"role": "ar", "debit": 10500, "party": customer},
            {"role": "sales_revenue", "credit": 10500},
        ],
    )
    item = acc_owner.voucher_item(sale)
    receipt = _receipt(acc_owner, customer, 4000, [{"open_item_id": item, "amount": 4000}])
    _post(acc_owner, RECEIPTS, receipt)
    version = acc_owner.voucher(sale)["row_version"]
    res = acc_owner.post(
        f"{VOUCHERS}/{sale}/reverse", {"reason": "出貨取消"}, record_version=version
    )
    assert res.status_code == 200, res.text
    query = f"side=receivable&party_kind=customer&party_id={customer}"
    assert acc_owner.open_item(item)["status"] == "settled"

    res = acc_owner.verb(RECEIPTS, receipt, "void", {"reason": "收錯客戶"})
    assert res.status_code == 200, res.text
    assert acc_owner.open_item(item)["status"] == "settled"
    with prod_engine.connect() as conn:
        still_open = conn.execute(
            text("SELECT count(*) FROM acc_open_item WHERE party_id = :p AND status = 'open'"),
            {"p": customer},
        ).scalar_one()
    assert still_open == 0
    assert acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}?{query}&status=open"))["items"] == []
    assert _events(prod_engine, "arap.open_item_reopened", item) == []
    balance = acc_owner.ok(
        acc_owner.get(f"{PARTY_BALANCE}?party_kind=customer&party_id={customer}")
    )
    assert balance == {"receivable": 0, "payable": 0, "advance": 0, "prepaid": 0, "overdue": 0}


def test_cross_company_items_hidden(erp_app: TestClient, prod_engine: Engine):
    app = erp_app
    other = AccUser(app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    other.set_opening("2026-10-01")
    foreign_customer = other.create_customer("別家的客戶")
    foreign_item = other.receivable(foreign_customer, 5000)
    foreign_bank = other.bank_account()

    owner = AccUser(app.app, prod_engine, "owner@example.com")
    owner.books()
    customer = owner.create_customer("好客商行")
    base = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-12",
        "method": "cash",
        "amount": 5000,
        "fee": 0,
        "allocations": [],
    }
    res = owner.post(
        RECEIPTS, {**base, "allocations": [{"open_item_id": foreign_item, "amount": 1}]}
    )
    assert error(res) == (404, "record_missing")
    assert "別家" not in res.text
    res = owner.post(RECEIPTS, {**base, "method": "bank", "bank_account_id": foreign_bank})
    assert error(res) == (404, "record_missing")
    assert "台北富邦" not in res.text
    res = owner.post(RECEIPTS, {**base, "party_id": foreign_customer})
    assert error(res) == (404, "record_missing")
    res = owner.get(
        f"{OPEN_ITEMS}/suggest?side=receivable&party_kind=customer"
        f"&party_id={foreign_customer}&amount=100&fee=0"
    )
    assert res.json()["items"] == []


def test_draft_edit_bank_line_and_supplier_visibility(erp_app: TestClient, prod_engine: Engine):
    app = erp_app
    owner = AccUser(app.app, prod_engine, "owner@example.com")
    company = owner.books()
    bank = owner.bank_account()
    customer = owner.create_customer("好客商行")
    item = owner.receivable(customer, 3000)
    statement = owner.import_statement([["2026-11-12", "匯入", "", "3000", "103000"]], bank)
    line_id = owner.statement_line(statement, "2026-11-12", 3000)["id"]
    receipt = _receipt(
        owner,
        customer,
        3000,
        [{"open_item_id": item, "amount": 3000}],
        method="bank",
        bank_account_id=bank,
        bank_line_id=line_id,
    )
    draft = owner.doc(RECEIPTS, receipt)
    assert draft["bank_line_id"] == line_id
    body = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-13",
        "method": "bank",
        "bank_account_id": bank,
        "amount": 3500,
        "fee": 0,
        "allocations": [{"open_item_id": item, "amount": 3000}],
        "notes": "改金額",
    }
    res = owner.patch(f"{RECEIPTS}/{receipt}", body, record_version=draft["row_version"])
    assert res.status_code == 200, res.text
    edited = owner.doc(RECEIPTS, receipt)
    assert (edited["amount"], edited["doc_date"], edited["bank_line_id"]) == (
        3500,
        "2026-11-13",
        line_id,
    )
    assert edited["excess_label"] == "多收的 500 元記為預收，下次出貨時可以抵"
    res = owner.patch(
        f"{RECEIPTS}/{receipt}",
        {**body, "bank_line_id": line_id},
        record_version=edited["row_version"],
    )
    assert error(res) == (422, "payload_invalid")

    supplier = owner.supplier("大同茶行")
    pay_item = owner.payable(supplier, 2000)
    payment = owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-12",
            "method": "cash",
            "amount": 2000,
            "fee": 0,
            "allocations": [{"open_item_id": pay_item, "amount": 2000}],
        },
    )

    # 業務：看得到收款單與帳戶選單，看不到付款單、應付項目與供應商的往來餘額，也沒有寫入動作
    sales = AccUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    seen = sales.doc(RECEIPTS, receipt)
    assert seen["next_action"] is None and seen["secondary_actions"] == []
    assert seen["void"]["allowed"] is False
    assert sales.ok(sales.get(RECEIPTS))["create_actions"] == []
    picker = sales.ok(sales.get(BANK_ACCOUNTS))["items"]
    assert picker == [{"id": bank, "display_name": "台北富邦活存", "bank_code": "012"}]
    assert error(sales.get(PAYMENTS)) == (403, "permission_denied")
    assert error(sales.get(f"{PAYMENTS}/{payment}")) == (403, "permission_denied")
    assert error(
        sales.get(f"{OPEN_ITEMS}?side=payable&party_kind=supplier&party_id={supplier}")
    ) == (403, "permission_denied")
    assert error(sales.get(f"{PARTY_BALANCE}?party_kind=supplier&party_id={supplier}")) == (
        403,
        "permission_denied",
    )
    assert error(sales.post(RECEIPTS, body)) == (403, "permission_denied")
    warehouse = AccUser(app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, warehouse, company, "warehouse")
    assert warehouse.get(BANK_ACCOUNTS).status_code == 200
    assert error(warehouse.get(RECEIPTS)) == (403, "permission_denied")


def test_payment_to_other(acc_owner: AccUser):
    """付給「其他」：只能沖沒有往來對象的其他應付款，金額要等於勾選的合計。"""
    acc_owner.books()
    bank = acc_owner.bank_account()
    item = acc_owner.payable(None, 800)
    listed = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}?side=payable&party_kind=none&status=open"))
    assert [i["id"] for i in listed["items"]] == [item]
    suggested = acc_owner.ok(
        acc_owner.get(f"{OPEN_ITEMS}/suggest?side=payable&party_kind=none&amount=1000&fee=30")
    )
    assert suggested == {
        "items": [{"open_item_id": item, "amount": 800}],
        "usable": 1000,
        "excess_label": None,
    }
    body = {
        "party_kind": None,
        "party_id": None,
        "doc_date": "2026-11-12",
        "method": "bank",
        "bank_account_id": bank,
        "amount": 1000,
        "fee": 30,
        "allocations": [{"open_item_id": item, "amount": 800}],
    }
    assert error(acc_owner.post(PAYMENTS, body)) == (422, "payload_invalid")
    payment = acc_owner.create_doc(PAYMENTS, {**body, "amount": 800})
    _post(acc_owner, PAYMENTS, payment)
    assert acc_owner.doc_voucher_lines(PAYMENTS, payment) == {
        (acc_owner.acc_account_id("other_payable"), "debit"): 800,
        (acc_owner.acc_account_id("bank_fee"), "debit"): 30,
        (acc_owner.bank_sub_account(bank), "credit"): 830,
    }
    out = acc_owner.doc(PAYMENTS, payment)
    assert out["party_name"] is None and out["excess_label"] is None
    assert acc_owner.open_item(item)["status"] == "settled"


def test_adjust_matched_voucher_refused(acc_owner: AccUser):
    """收款單的傳票已經沖了應收：調整會沖回再重開，原本的沖帳不會跟過去，所以 409
    `adjust_has_matches`，也不會多出沒人沖的項目；傳票頁不提供「調整」。"""
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    item = acc_owner.receivable(customer, 10500)
    receipt = _receipt(acc_owner, customer, 4000, [{"open_item_id": item, "amount": 4000}])
    _post(acc_owner, RECEIPTS, receipt)
    voucher_id = acc_owner.doc(RECEIPTS, receipt)["vouchers"][0]["id"]
    voucher = acc_owner.voucher(voucher_id)
    assert all(a["verb"] != "adjust" for a in voucher["secondary_actions"])
    # 不提供調整時，傳票頁的提醒說明原因與替代做法
    [warning] = [w for w in voucher["warnings"] if w["code"] == "adjust_has_matches"]
    assert "另開一張傳票" in warning["label"] and "作廢後重開" in warning["label"]
    lines = [
        {"account_id": line["account"]["id"], "debit": line["debit"], "credit": line["credit"]}
        | (
            {"party_kind": line["party"]["kind"], "party_id": line["party"]["id"]}
            if line["party"]
            else {}
        )
        for line in voucher["lines"]
    ]
    res = acc_owner.post(
        f"{VOUCHERS}/{voucher_id}/adjust",
        {"reason": "改科目", "lines": lines},
        record_version=voucher["row_version"],
    )
    assert error(res) == (409, "adjust_has_matches")
    body = res.json()["error"]
    assert body["message"] == warning["label"]
    assert body["detail"]["alternative"]["verb"] == "void"
    assert body["detail"]["alternative"]["label"].startswith("改客戶（供應商）或金額：作廢")
    query = f"side=receivable&party_kind=customer&party_id={customer}&status=open"
    items = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}?{query}"))["items"]
    assert [(i["id"], i["open_amount"]) for i in items] == [(item, 6500)]
    # 沒有沖帳的手動傳票照樣可以調整
    sale = acc_owner.voucher(
        acc_owner.post_entry(
            "2026-11-02",
            [{"role": "cash", "debit": 50}, {"role": "sales_revenue", "credit": 50}],
        )
    )
    assert any(a["verb"] == "adjust" for a in sale["secondary_actions"])
    assert all(w["code"] != "adjust_has_matches" for w in sale["warnings"])


def test_suggest_ignores_fee_for_cash(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    acc_owner.receivable(customer, 3000)
    query = f"side=receivable&party_kind=customer&party_id={customer}&amount=3000&fee=50"
    assert acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}"))["usable"] == 3050
    cash = acc_owner.ok(acc_owner.get(f"{OPEN_ITEMS}/suggest?{query}&method=cash"))
    assert (cash["usable"], cash["excess_label"]) == (3000, None)
