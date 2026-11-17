"""沖帳單與沖銷呆帳（Task 9）。"""

from tests.erp.accounting.helpers import ACC_SETTINGS, BAD_DEBTS, RECEIPTS, SETTLEMENTS, AccUser
from tests.prod_helpers import error


def _advance(owner: AccUser, customer: str, amount: int) -> str:
    """客戶先付的錢（沒有勾選任何應收的收款單），回傳預收項目 id。"""
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-03",
            "method": "cash",
            "amount": amount,
            "fee": 0,
            "allocations": [],
        },
    )
    res = owner.verb(RECEIPTS, receipt, "post")
    assert res.status_code == 200, res.text
    voucher = owner.doc(RECEIPTS, receipt)["vouchers"][0]["id"]
    return owner.voucher_item(voucher, "advance_receipts")


def test_advance_against_receivable_creates_transfer(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    advance = _advance(acc_owner, customer, 2000)
    receivable = acc_owner.receivable(customer, 10500)
    body = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-15",
        "debit_items": [{"open_item_id": receivable, "amount": 2000}],
        "credit_items": [{"open_item_id": advance, "amount": 2000}],
    }
    settlement = acc_owner.create_doc(SETTLEMENTS, body)
    out = acc_owner.doc(SETTLEMENTS, settlement)
    assert out["status"] == "posted" and out["status_label"] == "已沖帳"
    assert out["doc_no"].startswith("ST-202611-")
    assert len(out["vouchers"]) == 1
    assert acc_owner.doc_voucher_lines(SETTLEMENTS, settlement) == {
        (acc_owner.acc_account_id("advance_receipts"), "debit"): 2000,
        (acc_owner.acc_account_id("ar"), "credit"): 2000,
    }
    assert acc_owner.open_item(advance)["status"] == "settled"
    item = acc_owner.open_item(receivable)
    assert (item["status"], item["amount"] - item["settled_amount"]) == ("open", 8500)
    # 預收已被抵用：原收款單不能作廢
    [receipt] = acc_owner.ok(acc_owner.get(RECEIPTS))["items"]
    assert acc_owner.doc(RECEIPTS, receipt["id"])["void"]["allowed"] is False


def test_difference_requires_reason(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    receivable = acc_owner.receivable(customer, 10500)
    credit_voucher = acc_owner.post_entry(
        "2026-11-05",
        [
            {"role": "cash", "debit": 10450},
            {"role": "ar", "credit": 10450, "party": customer},
        ],
    )
    credit = acc_owner.voucher_item(credit_voucher)
    body = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-15",
        "debit_items": [{"open_item_id": receivable, "amount": 10500}],
        "credit_items": [{"open_item_id": credit, "amount": 10450}],
    }
    res = acc_owner.post(SETTLEMENTS, body)
    assert error(res) == (422, "payload_invalid")
    assert "50" in res.json()["error"]["message"]
    settlement = acc_owner.create_doc(SETTLEMENTS, {**body, "difference_reason": "bank_fee"})
    assert acc_owner.doc_voucher_lines(SETTLEMENTS, settlement) == {
        (acc_owner.acc_account_id("bank_fee"), "debit"): 50,
        (acc_owner.acc_account_id("ar"), "credit"): 50,
    }
    out = acc_owner.doc(SETTLEMENTS, settlement)
    assert out["difference_reason_label"] == "匯費"
    # 供應商的差額不能記為銷貨折扣或呆帳
    supplier = acc_owner.supplier("大同茶行")
    payable = acc_owner.payable(supplier, 1000)
    paid = acc_owner.voucher_item(
        acc_owner.post_entry(
            "2026-11-05",
            [{"role": "ap", "debit": 990, "party": supplier}, {"role": "cash", "credit": 990}],
        )
    )
    supplier_body = {
        "party_kind": "supplier",
        "party_id": supplier,
        "doc_date": "2026-11-15",
        "debit_items": [{"open_item_id": paid, "amount": 990}],
        "credit_items": [{"open_item_id": payable, "amount": 1000}],
    }
    for reason in ("sales_discount", "bad_debt"):
        res = acc_owner.post(SETTLEMENTS, {**supplier_body, "difference_reason": reason})
        assert error(res) == (422, "payload_invalid")
    acc_owner.create_doc(SETTLEMENTS, {**supplier_body, "difference_reason": "rounding"})
    assert [acc_owner.open_item(i)["status"] for i in (receivable, credit)] == [
        "settled",
        "settled",
    ]


def test_bad_debt_write_off_uses_allowance_first(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("倒閉商行")
    acc_owner.post_entry(
        "2026-10-31",
        [{"role": "bad_debt_expense", "debit": 3000}, {"role": "ar_allowance", "credit": 3000}],
    )
    first = acc_owner.receivable(customer, 3500)
    second = acc_owner.receivable(customer, 1500)
    res = acc_owner.post(
        BAD_DEBTS,
        {"open_item_ids": [first, second], "doc_date": "2026-11-20", "reason": "客戶倒閉"},
    )
    assert res.status_code == 200, res.text
    settlement = res.json()["result"]
    assert acc_owner.doc_voucher_lines(SETTLEMENTS, settlement) == {
        (acc_owner.acc_account_id("ar_allowance"), "debit"): 3000,
        (acc_owner.acc_account_id("bad_debt_expense"), "debit"): 2000,
        (acc_owner.acc_account_id("ar"), "credit"): 5000,
    }
    out = acc_owner.doc(SETTLEMENTS, settlement)
    assert (out["settlement_kind"], out["reason"]) == ("bad_debt", "客戶倒閉")
    assert [acc_owner.open_item(i)["status"] for i in (first, second)] == ["settled", "settled"]
    # 只能沖銷應收帳款（預付貨款這類借方項目不行）
    supplier = acc_owner.supplier("大同茶行")
    prepaid = acc_owner.voucher_item(
        acc_owner.post_entry(
            "2026-11-05",
            [
                {"role": "prepaid_purchase", "debit": 700, "party": supplier},
                {"role": "cash", "credit": 700},
            ],
        )
    )
    res = acc_owner.post(
        BAD_DEBTS, {"open_item_ids": [prepaid], "doc_date": "2026-11-20", "reason": "x"}
    )
    assert error(res) == (422, "payload_invalid")
    # 原因必填
    third = acc_owner.receivable(customer, 100)
    res = acc_owner.post(BAD_DEBTS, {"open_item_ids": [third], "doc_date": "2026-11-20"})
    assert error(res) == (422, "payload_invalid")


def test_void_settlement_locked_period(acc_owner: AccUser):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    advance = _advance(acc_owner, customer, 2000)
    receivable = acc_owner.receivable(customer, 10500)
    body = {
        "party_kind": "customer",
        "party_id": customer,
        "doc_date": "2026-11-15",
        "debit_items": [{"open_item_id": receivable, "amount": 2000}],
        "credit_items": [{"open_item_id": advance, "amount": 2000}],
    }
    first = acc_owner.create_doc(SETTLEMENTS, body)
    res = acc_owner.verb(SETTLEMENTS, first, "void", {"reason": "沖錯了"})
    assert res.status_code == 200, res.text
    out = acc_owner.doc(SETTLEMENTS, first)
    assert out["status"] == "voided" and out["status_label"] == "已取消"
    assert len(out["vouchers"]) == 2
    assert acc_owner.open_item(advance)["status"] == "open"
    assert acc_owner.open_item(receivable)["settled_amount"] == 0

    second = acc_owner.create_doc(SETTLEMENTS, body)
    acc_owner.lock_period("202611")
    res = acc_owner.verb(SETTLEMENTS, second, "void", {"reason": "沖錯了"})
    assert error(res) == (409, "period_locked")
    assert acc_owner.doc(SETTLEMENTS, second)["status"] == "posted"
    assert acc_owner.open_item(advance)["status"] == "settled"


def test_bad_debt_uses_prior_adjustment_allowance_july_fiscal_year(acc_owner: AccUser):
    """7 月制：上一年度決算調整期（202613）提列的備抵呆帳，在 202609 沖銷時要先用掉
    （期間不能用字串比大小，final review I-1）。"""
    acc_owner.books(opening="2025-08-01")
    version = acc_owner.acc_settings()["row_version"]
    res = acc_owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=version)
    assert res.status_code == 200, res.text
    customer = acc_owner.create_customer("倒閉商行")
    acc_owner.post_voucher(
        "2026-06-30",
        [("bad_debt_expense", 3000, 0), ("ar_allowance", 0, 3000)],
        "年底提列備抵呆帳",
        period="202613",
    )
    item = acc_owner.receivable(customer, 5000, date="2026-08-01")
    res = acc_owner.post(
        BAD_DEBTS,
        {"open_item_ids": [item], "doc_date": "2026-09-20", "reason": "客戶倒閉"},
    )
    assert res.status_code == 200, res.text
    assert acc_owner.doc_voucher_lines(SETTLEMENTS, res.json()["result"]) == {
        (acc_owner.acc_account_id("ar_allowance"), "debit"): 3000,
        (acc_owner.acc_account_id("bad_debt_expense"), "debit"): 2000,
        (acc_owner.acc_account_id("ar"), "credit"): 5000,
    }
