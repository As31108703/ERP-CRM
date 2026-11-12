"""銀行對帳修正波次 1：取消處理、重新比對按鈕、建議互撞時只預設勾一筆、過時建議重算、
同一張單據不能對上兩筆明細（Task 15）。"""

from typing import Any

import pytest
import sqlalchemy.exc
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.accounting.recon import bank_router, reconciliation
from tests.erp.accounting.closing_helpers import pin_clock
from tests.erp.accounting.helpers import BANK_LINES, BANK_STATEMENTS, PAYMENTS, RECEIPTS, AccUser
from tests.erp.helpers import erp_ctx
from tests.prod_helpers import error

CUSTOMERS = "/api/v1/crm/customers"


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _resolve(owner: AccUser, line: str, action: str, **extra: Any) -> Any:
    return owner.post(f"{BANK_LINES}/{line}/resolve", {"action": action, **extra})


def _unresolve(owner: AccUser, line: str, reason: str = "處理錯了") -> Any:
    return owner.post(f"{BANK_LINES}/{line}/unresolve", {"reason": reason})


def _confirm(owner: AccUser, statement: str, ids: list[str]) -> Any:
    return owner.post(f"{BANK_STATEMENTS}/{statement}/confirm-matches", {"suggestion_ids": ids})


def _verbs(line: dict[str, Any]) -> list[str]:
    return [a["verb"] for a in line["actions"]]


def _set_bank(owner: AccUser, customer: str, account_no: str) -> None:
    profile = owner.ok(owner.get(f"{CUSTOMERS}/{customer}/profile"))
    res = owner.patch(
        f"{CUSTOMERS}/{customer}/profile",
        {"bank_accounts": [{"bank_code": "004", "account_no": account_no}]},
        record_version=profile["row_version"],
    )
    assert res.status_code == 200, res.text


def _posted_payment(owner: AccUser, bank: str, amount: int) -> str:
    supplier = owner.supplier("大同茶行")
    item = owner.payable(supplier, amount, "2026-11-01")
    payment = owner.create_doc(
        PAYMENTS,
        {
            "party_kind": "supplier",
            "party_id": supplier,
            "doc_date": "2026-11-03",
            "method": "bank",
            "bank_account_id": bank,
            "amount": amount,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": amount}],
        },
    )
    assert owner.verb(PAYMENTS, payment, "post").status_code == 200
    return payment


def _bank_step_texts(engine: Engine, settings: Settings, owner: AccUser) -> list[str]:
    with erp_ctx(engine, settings, owner.company_id or "") as ctx:
        view = reconciliation._step(ctx.db, ctx.require_workspace().id, "202611")
    assert view is not None
    return [r["text"] for r in view.blocking]


def test_unresolve_voucher_ignored_and_locked(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    statement = owner.import_statement(
        [
            ["2026-11-05", "跨行手續費", "30", "", "99970"],
            ["2026-11-06", "沖正", "1", "", "99969"],
        ],
        bank,
    )
    fee = owner.statement_line(statement, "2026-11-05", -30)
    assert "bank_fee" in _verbs(fee)
    assert _resolve(owner, fee["id"], "bank_fee").status_code == 200
    done = owner.statement_line(statement, "2026-11-05", -30)
    voucher = owner.voucher(done["matched"]["id"])
    [undo] = done["actions"]
    assert (undo["verb"], undo["label"]) == ("unresolve", "取消處理")
    assert undo["hint"] == f"會沖回當時產生的傳票 {voucher['doc_no']}，這筆明細回到還沒對上"
    # 原因必填
    assert error(_unresolve(owner, fee["id"], "  ")) == (422, "reason_required")
    res = _unresolve(owner, fee["id"], "其實是付給供應商的")
    assert res.status_code == 200, res.text
    back = owner.statement_line(statement, "2026-11-05", -30)
    assert back["status"] == "unmatched" and back["matched"] is None
    assert "bank_fee" in _verbs(back)
    assert owner.voucher(voucher["id"])["reversed_by"] is not None
    # 還沒處理的明細不用取消
    assert error(_unresolve(owner, fee["id"])) == (409, "bank_line_unresolve")
    # 可以再處理一次（沖回的傳票不會擋下第二張）
    assert _resolve(owner, fee["id"], "bank_fee").status_code == 200

    # 忽略的明細：取消後回到還沒對上
    small = owner.statement_line(statement, "2026-11-06", -1)
    assert owner.post(f"{BANK_LINES}/{small['id']}/ignore", {"reason": "沖正"}).status_code == 200
    ignored = owner.statement_line(statement, "2026-11-06", -1)
    # 月結第 3 步：忽略的錢合計不是零，要有人確認
    assert "「台北富邦活存」這個月忽略了 1 筆銀行明細，合計 -1 元沒有入帳" in _bank_step_texts(
        prod_engine, prod_settings, owner
    )
    assert [(a["verb"], a["hint"]) for a in ignored["actions"]] == [
        ("unresolve", "這筆明細回到還沒對上，再決定要怎麼處理")
    ]
    assert _unresolve(owner, small["id"]).status_code == 200
    back = owner.statement_line(statement, "2026-11-06", -1)
    assert back["status"] == "unmatched" and back["note"] is None
    assert "ignore" in _verbs(back)

    # 傳票所在月份已結帳：沒有取消按鈕，硬送 409
    owner.lock_period("202611")
    locked = owner.statement_line(statement, "2026-11-05", -30)
    assert locked["status"] == "matched" and locked["actions"] == []
    assert error(_unresolve(owner, fee["id"])) == (409, "period_locked")


def test_unresolve_transfer_releases_both_lines(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    first = owner.bank_account()
    second = owner.bank_account("808", "9876-543-210", display_name="玉山活存")
    out = owner.import_statement([["2026-11-12", "轉帳", "50000", "", "50000"]], first)
    line = owner.statement_line(out, "2026-11-12", -50000)
    assert _resolve(owner, line["id"], "transfer", to_bank_account_id=second).status_code == 200
    into = owner.import_statement([["2026-11-13", "轉入", "", "50000", "50000"]], second)
    paired = owner.statement_line(into, "2026-11-13", 50000)
    assert paired["status"] == "matched"
    [undo] = paired["actions"]
    assert undo["hint"].endswith("（轉帳另一個帳戶的那一筆也一起回到還沒對上）")
    voucher = paired["matched"]["id"]
    res = _unresolve(owner, paired["id"])
    assert res.status_code == 200, res.text
    for statement, date, amount in ((out, "2026-11-12", -50000), (into, "2026-11-13", 50000)):
        back = owner.statement_line(statement, date, amount)
        assert back["status"] == "unmatched" and back["note"] is None
    assert owner.voucher(voucher)["reversed_by"] is not None


def test_unresolve_clear_match_and_doc_owned_line(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    payment = _posted_payment(owner, bank, 15750)
    doc_no = owner.doc(PAYMENTS, payment)["doc_no"]
    statement = owner.import_statement([["2026-11-05", "轉帳", "15750", "", "84250"]], bank)
    line = owner.statement_line(statement, "2026-11-05", -15750)
    [clear] = line["suggestions"]
    assert clear["kind"] == "clear_payment"
    assert _confirm(owner, statement, [clear["id"]]).status_code == 200
    head = owner.statement(statement)
    assert head["actions"] == []  # 沒有還沒對上的明細：不顯示重新比對
    done = owner.statement_line(statement, "2026-11-05", -15750)
    assert [(a["verb"], a["hint"]) for a in done["actions"]] == [
        ("unresolve", f"只取消對上 {doc_no}，那張單據本身不變")
    ]
    assert _unresolve(owner, line["id"]).status_code == 200
    back = owner.statement_line(statement, "2026-11-05", -15750)
    assert back["status"] == "unmatched"
    [again] = back["suggestions"]
    assert again["kind"] == "clear_payment" and again["preselected"] is True
    assert owner.doc(PAYMENTS, payment)["status"] == "posted"
    [rematch] = owner.statement(statement)["actions"]
    assert (rematch["verb"], rematch["label"]) == ("rematch", "重新比對")

    # 單據自己帶著明細對上的：要作廢單據，不能從明細取消
    customer = owner.create_customer("好客商行")
    item = owner.receivable(customer, 3000)
    other = owner.import_statement([["2026-11-06", "匯入", "", "3000", "87250"]], bank)
    deposit = owner.statement_line(other, "2026-11-06", 3000)
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-06",
            "method": "bank",
            "bank_account_id": bank,
            "amount": 3000,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 3000}],
            "bank_line_id": deposit["id"],
        },
    )
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    owned = owner.statement_line(other, "2026-11-06", 3000)
    assert owned["status"] == "matched" and owned["actions"] == []
    res = _unresolve(owner, deposit["id"])
    assert error(res) == (409, "bank_line_unresolve")
    assert "請作廢那張收款單" in res.json()["error"]["message"]


def test_two_lines_paying_one_invoice(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    owner.bank_account()
    customer = owner.create_customer("好客商行")
    _set_bank(owner, customer, "1234567890")
    item = owner.receivable(customer, 10500)
    statement = owner.import_statement(
        [
            ["2026-11-05", "跨行匯入", "", "10500", "110500", "", "1234-567-890"],
            ["2026-11-06", "跨行匯入", "", "10500", "121000", "", "1234-567-890"],
        ]
    )
    first = owner.statement_line(statement, "2026-11-05", 10500)
    second = owner.statement_line(statement, "2026-11-06", 10500)
    [a] = first["suggestions"]
    [b] = second["suggestions"]
    assert a["confidence"] == b["confidence"] == "exact"
    # 兩筆都指到同一筆應收：只有較早的那筆預設勾選
    assert (a["preselected"], b["preselected"]) == (True, False)
    # 兩筆一起送：422，不會只成功一半
    res = _confirm(owner, statement, [a["id"], b["id"]])
    assert error(res) == (422, "payload_invalid")
    assert owner.open_item(item)["status"] == "open"
    # 照預設勾選整批確認：成功；另一筆的建議重新比對（應收已經沖掉）
    assert _confirm(owner, statement, [a["id"]]).status_code == 200
    assert owner.open_item(item)["status"] == "settled"
    second = owner.statement_line(statement, "2026-11-06", 10500)
    assert second["status"] == "unmatched" and second["suggestions"] == []
    # 拿舊的建議再確認：過時，訊息指向重新整理後的建議與「重新比對」
    res = _confirm(owner, statement, [b["id"]])
    assert error(res) == (409, "suggestion_stale")
    assert "重新比對" in res.json()["error"]["message"]


def test_stale_suggestion_is_refreshed(acc_owner: AccUser):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    customer = owner.create_customer("好客商行")
    _set_bank(owner, customer, "1234567890")
    item = owner.receivable(customer, 10500)
    statement = owner.import_statement(
        [["2026-11-05", "跨行匯入", "", "10500", "110500", "", "1234-567-890"]], bank
    )
    [old] = owner.statement_line(statement, "2026-11-05", 10500)["suggestions"]
    # 應收在別處沖掉（收現金），建議還留著
    receipt = owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-04",
            "method": "cash",
            "amount": 10500,
            "fee": 0,
            "allocations": [{"open_item_id": item, "amount": 10500}],
        },
    )
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    res = _confirm(owner, statement, [old["id"]])
    assert error(res) == (409, "suggestion_stale")
    assert "系統已經重新比對" in res.json()["error"]["message"]
    # 409 之前已經另外重算並存好：重新載入就看不到舊建議
    line = owner.statement_line(statement, "2026-11-05", 10500)
    assert old["id"] not in [s["id"] for s in line["suggestions"]]
    assert line["status"] == "unmatched"


def test_one_payment_cannot_match_two_lines(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    owner.books()
    bank = owner.bank_account()
    payment = _posted_payment(owner, bank, 15750)
    statement = owner.import_statement(
        [
            ["2026-11-05", "轉帳", "15750", "", "84250"],
            ["2026-11-06", "轉帳", "15750", "", "68500"],
        ],
        bank,
    )
    first = owner.statement_line(statement, "2026-11-05", -15750)
    second = owner.statement_line(statement, "2026-11-06", -15750)
    [a] = first["suggestions"]
    [b] = [s for s in second["suggestions"] if s["kind"] == "clear_payment"]
    assert (a["preselected"], b["preselected"]) == (True, False)
    assert error(_confirm(owner, statement, [a["id"], b["id"]])) == (422, "payload_invalid")
    assert _confirm(owner, statement, [a["id"]]).status_code == 200
    # 第二筆再確認同一張付款單：拒絕
    assert error(_confirm(owner, statement, [b["id"]])) == (409, "suggestion_stale")
    second = owner.statement_line(statement, "2026-11-06", -15750)
    assert second["status"] == "unmatched"
    assert payment not in [s.get("id") for s in second["suggestions"]]

    # 資料庫的最後一道防線：同一張單據只能有一筆已對上的明細
    with pytest.raises(sqlalchemy.exc.IntegrityError), prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE acc_bank_line SET status = 'matched', matched_kind = 'acc_payment',"
                " matched_id = :p WHERE id = :l"
            ),
            {"p": payment, "l": second["id"]},
        )


def test_failed_refresh_keeps_the_stale_409(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    """重算失敗只記日誌，使用者照樣拿到原本的 409（不是 500）。"""
    owner = acc_owner
    owner.books()
    owner.bank_account()
    customer = owner.create_customer("好客商行")
    owner.receivable(customer, 8400, "2026-11-01")
    statement = owner.import_statement([["2026-11-08", "匯款", "", "8400", "108400"]])
    [old] = owner.statement_line(statement, "2026-11-08", 8400)["suggestions"]

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("重算失敗")

    monkeypatch.setattr(bank_router, "pipeline_run_system", boom)
    ghost = "6f1f0c4e-0000-4000-8000-000000000000"
    assert error(_confirm(owner, statement, [old["id"], ghost])) == (409, "suggestion_stale")
    # 沒有重算：舊的建議還在，照樣可以確認
    assert _confirm(owner, statement, [old["id"]]).status_code == 200
