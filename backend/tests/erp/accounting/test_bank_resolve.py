"""銀行明細的人工處理、`bank_line_id` 的檢查、銀行調節表與月結第 3 步（Task 15）。"""

from typing import Any

import pytest
from sqlalchemy import Engine

from src.modules.erp.accounting.recon import reconciliation
from tests.erp.accounting.closing_helpers import (
    CLOSING,
    NOV,
    lock,
    month,
    pin_clock,
    setup_books,
    step,
)
from tests.erp.accounting.helpers import (
    BANK_LINES,
    BANK_STATEMENTS,
    EXPENSES,
    PAYMENTS,
    RECEIPTS,
    AccUser,
    consume_all,
)
from tests.erp.helpers import erp_ctx
from tests.prod_helpers import error

ACC = "/api/v1/accounting"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _resolve(owner: AccUser, line: str, action: str, **extra: Any) -> Any:
    return owner.post(f"{BANK_LINES}/{line}/resolve", {"action": action, **extra})


def _voucher_lines(owner: AccUser, voucher_id: str) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for line in owner.voucher(voucher_id)["lines"]:
        side = "debit" if line["debit"] else "credit"
        out[(line["account"]["id"], side)] = line["debit"] or line["credit"]
    return out


def test_quick_options_and_transfer(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    first = owner.bank_account()
    second = owner.bank_account("808", "9876-543-210", display_name="玉山活存")
    assert owner.bank_account_code(second) == "1113-02"
    statement = owner.import_statement(
        [
            ["2026-11-05", "跨行手續費", "30", "", "99970"],
            ["2026-11-06", "利息", "", "12", "99982"],
            ["2026-11-10", "營業稅", "11500", "", "88482"],
            ["2026-11-12", "轉帳", "50000", "", "38482"],
        ],
        first,
    )
    fee = owner.statement_line(statement, "2026-11-05", -30)
    labels = [(a["verb"], a["label"]) for a in fee["actions"]]
    assert labels == [
        ("payment", "這是付給供應商"),
        ("expense", "這是費用"),
        ("bank_fee", "銀行手續費"),
        ("vat_payment", "繳營業稅"),
        ("transfer", "轉到自己的另一個帳戶"),
        ("ignore", "忽略"),
    ]
    interest = owner.statement_line(statement, "2026-11-06", 12)
    assert [a["verb"] for a in interest["actions"]] == ["receipt", "interest_income", "ignore"]
    # 方向不對
    assert error(_resolve(owner, fee["id"], "interest_income")) == (409, "bank_line_mismatch")
    assert error(_resolve(owner, interest["id"], "bank_fee")) == (409, "bank_line_mismatch")

    bank_sub = owner.bank_sub_account(first)
    expected = {
        (fee["id"], "bank_fee"): {
            (owner.acc_account_id("bank_fee"), "debit"): 30,
            (bank_sub, "credit"): 30,
        },
        (interest["id"], "interest_income"): {
            (bank_sub, "debit"): 12,
            (owner.acc_account_id("interest_income"), "credit"): 12,
        },
    }
    vat = owner.statement_line(statement, "2026-11-10", -11500)
    expected[(vat["id"], "vat_payment")] = {
        (owner.acc_account_id("vat_payable"), "debit"): 11500,
        (bank_sub, "credit"): 11500,
    }
    for (line_id, action), lines in expected.items():
        res = _resolve(owner, line_id, action)
        assert res.status_code == 200, res.text
        [done] = [x for x in owner.statement(statement)["lines"] if x["id"] == line_id]
        assert done["status"] == "matched" and done["matched"]["kind"] == "acc_voucher"
        assert _voucher_lines(owner, done["matched"]["id"]) == lines
    # 已經處理過的明細不能再處理
    assert error(_resolve(owner, fee["id"], "bank_fee")) == (409, "bank_line_taken")

    transfer = owner.statement_line(statement, "2026-11-12", -50000)
    assert error(_resolve(owner, transfer["id"], "transfer")) == (422, "payload_invalid")
    res = _resolve(owner, transfer["id"], "transfer", to_bank_account_id=second)
    assert res.status_code == 200, res.text
    voucher = owner.statement_line(statement, "2026-11-12", -50000)["matched"]["id"]
    assert _voucher_lines(owner, voucher) == {
        (owner.bank_sub_account(second), "debit"): 50000,
        (bank_sub, "credit"): 50000,
    }
    # 另一個帳戶之後匯入的相反明細（相差 1 天）自動對上同一張傳票
    other = owner.import_statement([["2026-11-13", "轉入", "", "50000", "50000"]], second)
    paired = owner.statement_line(other, "2026-11-13", 50000)
    assert paired["status"] == "matched" and paired["matched"]["id"] == voucher
    assert paired["note"] == "從 台北富邦活存 轉入"

    # 忽略：原因必填
    extra = owner.import_statement([["2026-11-20", "沖正", "1", "", "38481"]], first)
    line = owner.statement_line(extra, "2026-11-20", -1)
    res = owner.post(f"{BANK_LINES}/{line['id']}/ignore", {"reason": "  "})
    assert error(res) == (422, "reason_required")
    res = owner.post(f"{BANK_LINES}/{line['id']}/ignore", {"reason": "沖正交易，和隔天那筆成對"})
    assert res.status_code == 200, res.text
    ignored = owner.statement_line(extra, "2026-11-20", -1)
    assert (ignored["status"], ignored["status_label"]) == ("ignored", "已忽略")
    assert ignored["note"] == "沖正交易，和隔天那筆成對"
    assert [a["verb"] for a in ignored["actions"]] == ["unresolve"]
    listed = owner.ok(owner.get(f"{BANK_LINES}?status=unmatched"))["items"]
    assert listed == []


def test_bank_line_id_validation(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    other_bank = owner.bank_account("808", "9876-543-210", display_name="玉山活存")
    customer = owner.create_customer("好客商行")
    item = owner.receivable(customer, 3000)
    supplier = owner.supplier("大同茶行")
    pay_item = owner.payable(supplier, 15000)
    statement = owner.import_statement(
        [
            ["2026-11-05", "匯入", "", "3000", "103000"],
            ["2026-11-06", "匯出", "15030", "", "87970"],
        ],
        bank,
    )
    deposit = owner.statement_line(statement, "2026-11-05", 3000)
    withdrawal = owner.statement_line(statement, "2026-11-06", -15030)

    def receipt(**fields: Any) -> Any:
        body = {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-05",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 3000,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 3000}],
            "bank_line_id": deposit["id"],
            **fields,
        }
        return owner.post(RECEIPTS, body)

    def payment(**fields: Any) -> Any:
        body = {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-06",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 15000,
            "fee": 30,
            "allocations": [{"open_item_id": pay_item, "amount": 15000}],
            "bank_line_id": withdrawal["id"],
            **fields,
        }
        return owner.post(PAYMENTS, body)

    assert error(receipt(amount=2900, allocations=[])) == (409, "bank_line_mismatch")
    assert error(receipt(bank_account_id=other_bank)) == (409, "bank_line_mismatch")
    assert error(receipt(method="cash", bank_account_id=None)) == (409, "bank_line_mismatch")
    assert error(receipt(bank_line_id=withdrawal["id"])) == (409, "bank_line_mismatch")
    missing = receipt(bank_line_id="6f1f0c4e-0000-4000-8000-000000000000")
    assert error(missing) == (404, "record_missing")
    res = payment(amount=15030, allocations=[{"open_item_id": pay_item, "amount": 15000}])
    assert error(res) == (409, "bank_line_mismatch")
    assert "請把付款金額減掉匯費" in res.json()["error"]["message"]
    expense = owner.expense_body(
        "6115", 15030, pay_from="bank", bank_account_id=bank, bank_line_id=deposit["id"]
    )
    assert error(owner.post(EXPENSES, expense)) == (409, "bank_line_mismatch")

    draft = owner.ok(receipt())["result"]
    # 草稿占用明細：第二張單據、處理、忽略、確認建議都 409；明細只剩「開啟草稿」
    assert error(receipt()) == (409, "bank_line_taken")
    line = owner.statement_line(statement, "2026-11-05", 3000)
    assert line["actions"] == [
        {"verb": "open_draft", "label": "開啟草稿", "to": f"/erp/money/receipts/{draft}"}
    ]
    assert line["suggestions"] == [] and line["status"] == "unmatched"
    assert error(_resolve(owner, deposit["id"], "interest_income")) == (409, "bank_line_taken")
    res = owner.post(f"{BANK_LINES}/{deposit['id']}/ignore", {"reason": "x"})
    assert error(res) == (409, "bank_line_taken")
    assert owner.verb(RECEIPTS, draft, "post").status_code == 200
    line = owner.statement_line(statement, "2026-11-05", 3000)
    assert line["status"] == "matched"
    assert line["matched"]["kind"] == "acc_receipt" and line["matched"]["id"] == draft
    # 對上之後再開單據：409
    assert error(receipt(allocations=[])) == (409, "bank_line_taken")
    # 作廢已確認的收款單：明細回到還沒對上
    assert owner.verb(RECEIPTS, draft, "void", {"reason": "重複"}).status_code == 200
    assert owner.statement_line(statement, "2026-11-05", 3000)["status"] == "unmatched"

    # 付款金額加匯費等於支出：可以；作廢草稿就放開明細
    pm = owner.ok(payment())["result"]
    assert owner.verb(PAYMENTS, pm, "void", {"reason": "改用費用登錄"}).status_code == 200
    expense = owner.expense_body(
        "6115", 15030, pay_from="bank", bank_account_id=bank, bank_line_id=withdrawal["id"]
    )
    spent = owner.create_doc(EXPENSES, expense)
    assert owner.verb(EXPENSES, spent, "post").status_code == 200
    line = owner.statement_line(statement, "2026-11-06", -15030)
    assert line["matched"]["kind"] == "acc_expense" and line["matched"]["id"] == spent


def test_reconciliation_and_close_step(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    owner = acc_owner
    company = setup_books(owner)
    bank = owner.bank_account()
    customer = owner.create_customer("好客商行")
    item = owner.receivable(customer, 100000, "2026-11-01")
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-05",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 100000,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 100000}],
        },
    )
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    supplier = owner.supplier("大同茶行")
    pay_item = owner.payable(supplier, 15750, "2026-11-20")
    payment = owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-28",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 15750,
            "fee": 0,
            "allocations": [{"open_item_id": pay_item, "amount": 15750}],
        },
    )
    assert owner.verb(PAYMENTS, payment, "post").status_code == 200
    statement = owner.import_statement(
        [
            ["2026-11-05", "匯入", "", "100000", "100000"],
            ["2026-11-30", "跨行手續費", "30", "", "99970"],
        ]
    )
    [clear] = owner.statement_line(statement, "2026-11-05", 100000)["suggestions"]
    assert clear["kind"] == "clear_payment" and clear["label"].startswith("對上收款單 ")
    res = owner.post(
        f"{BANK_STATEMENTS}/{statement}/confirm-matches", {"suggestion_ids": [clear["id"]]}
    )
    assert res.status_code == 200, res.text

    out = owner.ok(owner.get(f"{ACC}/bank-accounts/{bank}/reconciliation?period={NOV}"))
    assert out["period_label"] == "2026 年 11 月" and out["difference"] == 0
    rows = {r["key"]: r for r in out["rows"]}
    assert rows["book"]["amount"] == 84250 and rows["statement"]["amount"] == 99970
    assert out["rows"][-1] == {"key": "difference", "label": "差額", "amount": 0, "kind": "total"}
    [outstanding] = [r for r in out["rows"] if r["kind"] == "detail" and r["amount"] == -15750]
    assert outstanding["link"] == f"/erp/money/payments/{payment}"
    assert outstanding["date"] == "2026-11-28"
    [fee] = [r for r in out["rows"] if r["kind"] == "detail" and r["amount"] == -30]
    assert fee["label"] == "跨行手續費" and fee["link"] == f"/erp/accounting/bank/{statement}"
    words = " ".join(r["label"] for r in out["rows"])
    assert not any(w in words for w in ("借方", "貸方", "借貸", "分錄", "科目代碼"))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        r = reconciliation.reconcile(ctx.db, ctx.require_workspace().id, bank, NOV)
        assert [e.amount for e in r.outstanding_payments] == [-15750]
        assert [e.amount for e in r.unrecorded_lines] == [-30]
        assert r.deposits_in_transit == [] and r.difference == 0

    # 月結第 3 步：還有一筆沒對上的明細（必須處理）
    bank_step = step(month(owner, NOV), "bank")
    assert bank_step["order"] == 3 and bank_step["status"] == "blocked"
    assert bank_step["reasons"] == [
        {"text": "「台北富邦活存」還有 1 筆銀行明細沒對上", "link": "/erp/accounting/bank"}
    ]
    fee_line = owner.statement_line(statement, "2026-11-30", -30)
    assert _resolve(owner, fee_line["id"], "bank_fee").status_code == 200
    bank_step = step(month(owner, NOV), "bank")
    assert bank_step["status"] == "done" and bank_step["ack"] is None

    # 對帳單期初以前的分錄沒有出現在對帳單上：調節表有差額，第 3 步擋下
    owner.post_entry(
        "2026-11-01",
        [
            {"role": owner.bank_account_code(bank), "debit": 500},
            {"role": "interest_income", "credit": 500},
        ],
    )
    out = owner.ok(owner.get(f"{ACC}/bank-accounts/{bank}/reconciliation?period={NOV}"))
    assert out["difference"] == -500
    data = month(owner, NOV)
    bank_step = step(data, "bank")
    label = "「台北富邦活存」的銀行調節表差額 -500 元，已確認原因，日後處理"
    assert bank_step["status"] == "blocked"
    assert bank_step["ack"] == {"label": label, "acknowledged": False, "allowed": True}
    assert "銀行調節表差額" in data["actions"][0]["hint"]
    assert owner.post(f"{CLOSING}/{NOV}/ack", {"step": "bank"}).status_code == 200
    data = month(owner, NOV)
    bank_step = step(data, "bank")
    assert bank_step["status"] == "warn" and bank_step["ack"]["acknowledged"] is True
    assert owner.close_month(NOV).status_code == 200  # 成本結算（沒有庫存異動）
    consume_all(prod_engine, prod_settings)
    res = lock(owner, NOV)
    assert res.status_code == 200, res.text
