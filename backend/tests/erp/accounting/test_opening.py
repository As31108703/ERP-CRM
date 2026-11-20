"""期初餘額與開帳傳票（Task 5）。情境：開帳日 2026-11-01；庫存期初開帳單的存貨
`{"goods": 12000000}`（120,000 元）。"""

import uuid
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.accounting import consistency
from tests.erp.accounting.helpers import OPENING, OPENING_ITEMS, RECEIPTS, VOUCHERS, AccUser
from tests.erp.helpers import ERP_SETTINGS, OPENINGS, add_member
from tests.prod_helpers import TAX_IDS

OPENING_DAY = "2026-11-01"
UNBALANCED = (
    "期初餘額借方 509,900、貸方 415,750，差 94,150 元。常見原因是漏填股本或累積盈虧；"
    "不確定時可以先把差額記到『期初待確認』，之後請記帳士調整。"
)
DIFFERENT = (
    "存貨期初金額 118,000 元與庫存期初開帳單的 120,000 元不同，差 2,000 元；"
    "開帳傳票會用庫存的 120,000 元"
)
MATCH = "存貨期初金額 120,000 元與庫存期初開帳單的 120,000 元相符"


def _error(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def _message(res: Any) -> str:
    return res.json()["error"]["message"]


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _books(owner: AccUser, *, stock: bool = True) -> str:
    company = owner.books(OPENING_DAY)
    if stock:
        owner.stock_opening(12000000)
    return company


def _control(status: dict[str, Any], role: str) -> dict[str, Any]:
    [row] = [c for c in status["control"] if c["role"] == role]
    return row


def _items(owner: AccUser) -> tuple[str, str]:
    """期初應收好客商行 3 筆、應付大同茶行 1 筆，回傳（客戶 id, 供應商 id）。"""
    customer = owner.create_customer("好客商行")
    supplier = owner.supplier("大同茶行")
    for no, amount in (("SO-0901", 10500), ("SO-0915", 21000), ("SO-1003", 8400)):
        res = owner.add_opening_item("receivable", customer, amount, doc_no=no)
        assert res.status_code == 200, res.text
    res = owner.add_opening_item(
        "payable", supplier, 15750, doc_no="PI-1010", original_amount=20000, due_date="2026-11-30"
    )
    assert res.status_code == 200, res.text
    return customer, supplier


def test_unbalanced_message_then_post(acc_owner: AccUser, prod_engine: Engine):
    _books(acc_owner)
    bank = acc_owner.bank_account()
    bank_code = acc_owner.bank_account_code(bank)
    customer, supplier = _items(acc_owner)
    lines = [("cash", 50000, 0), (bank_code, 300000, 0), ("3111", 0, 400000)]
    assert acc_owner.save_opening(lines).status_code == 200

    status = acc_owner.opening()
    assert status["state"] == "draft" and status["voucher_id"] is None
    assert (status["debit_total"], status["credit_total"]) == (509900, 415750)
    assert [s["key"] for s in status["steps"]] == ["chart", "bank_accounts", "balances", "done"]
    assert all(s["status_label"] for s in status["steps"])
    assert [a["verb"] for a in status["actions"]] == ["save", "post", "skip"]
    ar = _control(status, "ar")
    assert (ar["amount"], ar["user_amount"], ar["diff"]) == (39900, None, 0)
    assert _control(status, "ap")["amount"] == 15750
    assert _control(status, "inventory_goods")["amount"] == 120000

    res = acc_owner.post_opening()
    assert _error(res) == (422, "opening_unbalanced")
    assert _message(res) == UNBALANCED

    assert acc_owner.save_opening([*lines, ("retained_earnings", 0, 94150)]).status_code == 200
    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    voucher_id = res.json()["result"]
    voucher = acc_owner.voucher(voucher_id)
    assert (voucher["kind"], voucher["status"], voucher["voucher_date"]) == (
        "opening",
        "posted",
        OPENING_DAY,
    )
    by_account = {}
    for line in voucher["lines"]:
        by_account.setdefault(line["account"]["id"], []).append(line)
    [ar_line] = by_account[acc_owner.acc_account_id("ar")]
    assert (ar_line["debit"], ar_line["party"]["id"]) == (39900, customer)
    assert ar_line["party"]["name"] == "好客商行"
    [inventory] = by_account[acc_owner.acc_account_id("inventory_goods")]
    assert inventory["debit"] == 120000
    [ap_line] = by_account[acc_owner.acc_account_id("ap")]
    assert (ap_line["credit"], ap_line["party"]["id"]) == (15750, supplier)
    assert voucher["total"] == 509900

    # 未沖項目仍是期初的 4 筆（3 筆應收），傳票沒有多出項目
    items = _rows(prod_engine, "SELECT * FROM acc_open_item ORDER BY doc_no")
    assert len(items) == 4
    assert all(i["origin_voucher_line_id"] is None for i in items)
    receivables = [i for i in items if i["side"] == "receivable"]
    assert sorted(i["amount"] for i in receivables) == [8400, 10500, 21000]
    listed = acc_owner.ok(acc_owner.get(OPENING_ITEMS))["items"]
    payable = next(i for i in listed if i["side"] == "payable")
    assert (payable["original_amount"], payable["amount"], payable["party_name"]) == (
        20000,
        15750,
        "大同茶行",
    )

    status = acc_owner.opening()
    assert (status["state"], status["voucher_id"]) == ("posted", voucher_id)
    assert [a["verb"] for a in status["actions"]] == ["reverse"]
    assert all(s["status"] == "done" for s in status["steps"] if s["required"])
    # 已過帳：不能再改、不能再過帳、不能改成沒有期初餘額
    assert _error(acc_owner.save_opening(lines)) == (409, "opening_posted")
    assert _error(acc_owner.post_opening()) == (409, "opening_posted")
    assert _error(acc_owner.post(f"{OPENING}/skip", {})) == (409, "opening_posted")
    # 開帳傳票不能用一般的「調整」，沖回時日期只能是開帳日
    detail = acc_owner.voucher(voucher_id)
    assert [a["verb"] for a in detail["secondary_actions"]] == ["reverse"]
    cash = acc_owner.acc_account_id("cash")
    capital = acc_owner.acc_account_id("3111")
    adjust_lines = [
        {"account_id": cash, "debit": 1, "credit": 0},
        {"account_id": capital, "debit": 0, "credit": 1},
    ]
    res = acc_owner.verb(VOUCHERS, voucher_id, "adjust", {"reason": "改", "lines": adjust_lines})
    assert _error(res) == (409, "opening_adjust_blocked")
    res = acc_owner.verb(
        VOUCHERS, voucher_id, "reverse", {"reason": "改", "voucher_date": "2026-11-05"}
    )
    assert _error(res) == (422, "payload_invalid")


def test_inventory_control_message(acc_owner: AccUser):
    _books(acc_owner)
    lines = [("cash", 50000, 0), ("inventory_goods", 118000, 0), ("3111", 0, 170000)]
    assert acc_owner.save_opening(lines).status_code == 200
    status = acc_owner.opening()
    goods = _control(status, "inventory_goods")
    assert (goods["amount"], goods["user_amount"], goods["diff"]) == (120000, 118000, -2000)
    assert goods["message"] == DIFFERENT
    # 統制科目不在一般的列裡
    shown = [line["account"]["id"] for line in status["lines"]]
    assert shown == [acc_owner.acc_account_id("cash"), acc_owner.acc_account_id("3111")]
    assert (status["debit_total"], status["credit_total"]) == (170000, 170000)
    # 只送一般科目時保留統制科目填的數字；送 0 清掉
    assert acc_owner.save_opening([("cash", 50000, 0), ("3111", 0, 170000)]).status_code == 200
    assert _control(acc_owner.opening(), "inventory_goods")["user_amount"] == 118000
    matched = [lines[0], ("inventory_goods", 120000, 0), lines[2]]
    assert acc_owner.save_opening(matched).status_code == 200
    assert _control(acc_owner.opening(), "inventory_goods")["message"] == MATCH
    assert acc_owner.save_opening(lines).status_code == 200

    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    voucher = acc_owner.voucher(res.json()["result"])
    goods_id = acc_owner.acc_account_id("inventory_goods")
    [goods_line] = [x for x in voucher["lines"] if x["account"]["id"] == goods_id]
    assert goods_line["debit"] == 120000


def test_suspense_option(acc_owner: AccUser):
    _books(acc_owner)
    assert acc_owner.save_opening([("cash", 30000, 0), ("3111", 0, 100000)]).status_code == 200
    res = acc_owner.post_opening(suspense=False)
    assert _error(res) == (422, "opening_unbalanced")
    assert "差 50,000 元" in _message(res)
    res = acc_owner.post_opening(suspense=True)
    assert res.status_code == 200, res.text
    voucher = acc_owner.voucher(res.json()["result"])
    suspense = acc_owner.acc_account_id("opening_suspense")
    [line] = [x for x in voucher["lines"] if x["account"]["id"] == suspense]
    assert (line["debit"], line["credit"]) == (0, 50000)
    assert "期初待確認" in voucher["summary"]


def test_consistency_checks_opening_control(acc_owner: AccUser, prod_engine: Engine):
    """不變式：開帳傳票過帳後，期初未沖項目的合計要等於開帳傳票的統制科目列。"""
    company = _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    assert acc_owner.add_opening_item("receivable", customer, 5000).status_code == 200
    assert acc_owner.save_opening([("3111", 0, 5000)]).status_code == 200
    assert acc_owner.post_opening().status_code == 200
    ar = acc_owner.acc_account_id("ar")
    with Session(prod_engine) as db:
        assert consistency.check(db, uuid.UUID(company)) == []
        db.execute(
            text(
                "INSERT INTO acc_open_item (company_id, id, account_id, side, dc, party_kind,"
                " party_id, doc_kind, doc_no, doc_date, amount, original_amount)"
                " VALUES (:c, gen_random_uuid(), :a, 'receivable', 'debit', 'customer', :p,"
                " 'acc_opening', 'X', '2026-10-01', 100, 100)"
            ),
            {"c": company, "a": ar, "p": customer},
        )
        [problem] = consistency.check(db, uuid.UUID(company))
        assert "開帳傳票的統制科目" in problem
        db.rollback()


def test_add_open_item_after_post_and_reverse(acc_owner: AccUser, prod_engine: Engine):
    _books(acc_owner)
    customer = acc_owner.create_customer("好客商行")
    assert acc_owner.save_opening([("cash", 30000, 0), ("3111", 0, 150000)]).status_code == 200
    first = acc_owner.post_opening()
    assert first.status_code == 200, first.text

    res = acc_owner.add_opening_item("receivable", customer, 5000)
    assert _error(res) == (409, "opening_posted")
    assert "請先沖回開帳傳票" in _message(res)

    res = acc_owner.post(f"{OPENING}/reverse", {"reason": "漏了應收"})
    assert res.status_code == 200, res.text
    reversal = acc_owner.voucher(res.json()["result"])
    assert (reversal["kind"], reversal["voucher_date"]) == ("reversal", OPENING_DAY)
    status = acc_owner.opening()
    assert status["state"] == "draft" and status["voucher_id"] is None
    assert [a["verb"] for a in status["actions"]] == ["save", "post", "skip"]

    res = acc_owner.add_opening_item("receivable", customer, 5000, doc_no="SO-0920")
    assert res.status_code == 200, res.text
    assert _error(acc_owner.post_opening()) == (422, "opening_unbalanced")
    assert acc_owner.save_opening([("cash", 35000, 0), ("3111", 0, 160000)]).status_code == 200
    second = acc_owner.post_opening()
    assert second.status_code == 200, second.text
    assert acc_owner.opening()["voucher_id"] == second.json()["result"]
    rows = _rows(
        prod_engine,
        "SELECT source_seq, kind FROM acc_voucher WHERE source_kind = 'opening' ORDER BY seq",
    )
    assert [(r["source_seq"], r["kind"]) for r in rows] == [
        (1, "opening"),
        (2, "reversal"),
        (3, "opening"),
    ]

    acc_owner.lock_period("202611")
    res = acc_owner.post(f"{OPENING}/reverse", {"reason": "再改"})
    assert _error(res) == (409, "period_locked")
    assert "開帳日 2026/11/01" in _message(res)


def test_opening_date_after_reverse(acc_owner: AccUser):
    """開帳傳票過帳後開帳日鎖住；沖回後（沒有其他過帳的單據或傳票）又可以改。"""
    _books(acc_owner, stock=False)
    assert acc_owner.save_opening([("cash", 30000, 0), ("3111", 0, 30000)]).status_code == 200
    assert acc_owner.post_opening().status_code == 200
    settings = acc_owner.settings()
    assert settings["opening_date_locked"] is True
    res = acc_owner.patch(
        ERP_SETTINGS, {"opening_date": "2026-12-01"}, record_version=settings["row_version"]
    )
    assert _error(res) == (409, "opening_date_locked")
    assert acc_owner.post(f"{OPENING}/reverse", {"reason": "開帳日選錯"}).status_code == 200
    assert acc_owner.settings()["opening_date_locked"] is False
    acc_owner.set_opening("2026-12-01")
    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    assert acc_owner.voucher(res.json()["result"])["voucher_date"] == "2026-12-01"


def test_skip_rules(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    _books(acc_owner)
    res = acc_owner.post(f"{OPENING}/skip", {})
    assert _error(res) == (409, "opening_required")
    assert _message(res) == "庫存期初開帳單有 120,000 元的存貨，要先輸入期初餘額，帳才平衡"

    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    other.set_opening(OPENING_DAY)
    customer = other.create_customer("好客商行")
    assert other.add_opening_item("receivable", customer, 1000).status_code == 200
    assert _error(other.post(f"{OPENING}/skip", {})) == (409, "opening_required")

    third = AccUser(erp_app.app, prod_engine, "third@example.com")
    third.ready_books(tax_id=TAX_IDS[2])
    third.set_opening(OPENING_DAY)
    assert third.post(f"{OPENING}/skip", {}).status_code == 200
    status = third.opening()
    assert status["state"] == "skipped" and status["state_label"]
    assert [a["verb"] for a in status["actions"]] == ["save", "post"]
    assert third.acc_settings()["opening_skipped"] is True


def test_permissions(make_prod_client, prod_engine: Engine):
    """業務不能看也不能改；記帳士（自架版直接指派的角色）可以。"""
    app = make_prod_client()
    owner = AccUser(app.app, prod_engine, "owner@example.com")
    company = _books(owner, stock=False)
    sales = AccUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert _error(sales.get(OPENING)) == (403, "permission_denied")
    assert _error(sales.post(f"{OPENING}/skip", {})) == (403, "permission_denied")
    bookkeeper = AccUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")
    assert [a["verb"] for a in bookkeeper.opening()["actions"]] == ["save", "post", "skip"]
    assert bookkeeper.save_opening([("cash", 1000, 0), ("3111", 0, 1000)]).status_code == 200
    res = bookkeeper.post_opening()
    assert res.status_code == 200, res.text
    assert bookkeeper.voucher(res.json()["result"])["review_status"] == "reviewed"


def test_save_validation(acc_owner: AccUser):
    _books(acc_owner, stock=False)
    version = acc_owner.opening()["row_version"]
    cash = acc_owner.acc_account_id("cash")
    res = acc_owner.patch(OPENING, {"lines": [{"account_id": cash, "debit": 1, "credit": 0}]})
    assert _error(res) == (428, "record_version_required")
    bad = {"lines": [{"account_id": cash, "debit": 1, "credit": 1}]}
    assert _error(acc_owner.patch(OPENING, bad, record_version=version)) == (
        422,
        "payload_invalid",
    )
    twice = {"lines": [{"account_id": cash, "debit": 1, "credit": 0}] * 2}
    assert _error(acc_owner.patch(OPENING, twice, record_version=version)) == (
        422,
        "payload_invalid",
    )
    ok = {"lines": [{"account_id": cash, "debit": 1, "credit": 0}]}
    assert acc_owner.patch(OPENING, ok, record_version=version).status_code == 200
    assert _error(acc_owner.patch(OPENING, ok, record_version=version)) == (409, "record_stale")
    assert _error(acc_owner.save_opening([("notes_receivable", 100, 0)])) == (
        422,
        "party_required",
    )
    assert acc_owner.save_opening([]).status_code == 200
    assert _error(acc_owner.post_opening()) == (422, "opening_empty")


def test_inventory_opening_guarded(acc_owner: AccUser, prod_engine: Engine):
    """開帳傳票已過帳時庫存期初開帳單不能作廢；沖回後可以。"""
    company = acc_owner.books(OPENING_DAY)
    ob = acc_owner.stock_opening(12000000)
    assert acc_owner.save_opening([("3111", 0, 120000)]).status_code == 200
    assert acc_owner.post_opening().status_code == 200
    res = acc_owner.verb(OPENINGS, ob, "void", {"reason": "數量打錯"})
    assert _error(res) == (409, "opening_posted")
    assert "請先到『期初餘額』沖回開帳傳票" in _message(res)
    # 不變式：存貨科目要等於庫存期初開帳單（直接改庫存異動模擬脫鉤，之後回滾）
    with Session(prod_engine) as db:
        assert consistency.check(db, uuid.UUID(company)) == []
        # 庫存異動有 trigger 擋修改；只在這個（會回滾的）交易內略過
        db.execute(text("SET LOCAL session_replication_role = replica"))
        db.execute(
            text(
                "UPDATE inv_move SET inflow_value_minor = 11800000"
                " WHERE workspace_id = :c AND move_kind = 'opening'"
            ),
            {"c": company},
        )
        [problem] = consistency.check(db, uuid.UUID(company))
        assert "開帳傳票的存貨科目" in problem
        db.rollback()
    assert acc_owner.post(f"{OPENING}/reverse", {"reason": "期初存貨要改"}).status_code == 200
    res = acc_owner.verb(OPENINGS, ob, "void", {"reason": "數量打錯"})
    assert res.status_code == 200, res.text
    assert _control(acc_owner.opening(), "inventory_goods")["amount"] == 0


def test_inventory_opening_after_skip(acc_owner: AccUser):
    """選了「沒有期初餘額」後過帳庫存期初開帳單 409；儲存期初餘額取消後可以過帳。"""
    acc_owner.books(OPENING_DAY)
    assert acc_owner.post(f"{OPENING}/skip", {}).status_code == 200
    item = acc_owner.item("期初goods", item_type="goods")
    body = {
        "lines": [
            {
                "item_id": item,
                "warehouse_id": acc_owner.main_warehouse(),
                "qty": "1",
                "unit_cost_minor": 500000,
            }
        ]
    }
    ob = acc_owner.create_doc(OPENINGS, body)
    res = acc_owner.verb(OPENINGS, ob, "post")
    assert _error(res) == (409, "opening_skipped")
    assert "取消「沒有期初餘額」" in _message(res)
    # 空白存檔（含借貸都 0 的列）不取消「沒有期初餘額」
    assert acc_owner.save_opening([]).status_code == 200
    assert acc_owner.save_opening([("cash", 0, 0)]).status_code == 200
    assert acc_owner.opening()["state"] == "skipped"
    assert acc_owner.save_opening([("3111", 0, 5000)]).status_code == 200
    assert acc_owner.opening()["state"] == "draft"
    assert acc_owner.verb(OPENINGS, ob, "post").status_code == 200


def test_prepaid_and_advance_receipts_items(acc_owner: AccUser):
    """預付貨款（供應商）與預收貨款（客戶）也可以是期初未沖項目，開帳傳票依往來對象各一列。"""
    acc_owner.books(OPENING_DAY)
    customer = acc_owner.create_customer("好客商行")
    supplier = acc_owner.supplier("大同茶行")
    res = acc_owner.add_opening_item("receivable", supplier, 8000, role="prepaid_purchase")
    assert res.status_code == 200, res.text
    res = acc_owner.add_opening_item("payable", customer, 30000, role="advance_receipts")
    assert res.status_code == 200, res.text
    # 方向要與角色相符；往來對象種類由紀錄本身決定
    wrong = acc_owner.add_opening_item("payable", supplier, 1, role="prepaid_purchase")
    assert _error(wrong) == (422, "payload_invalid")
    mismatch = acc_owner.add_opening_item(
        "payable", customer, 1, role="advance_receipts", party_kind="supplier"
    )
    assert _error(mismatch) == (422, "payload_invalid")
    status = acc_owner.opening()
    assert _control(status, "prepaid_purchase")["amount"] == 8000
    assert _control(status, "advance_receipts")["amount"] == 30000
    assert acc_owner.save_opening([("cash", 22000, 0)]).status_code == 200
    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    voucher = acc_owner.voucher(res.json()["result"])
    lines = {x["account"]["id"]: x for x in voucher["lines"]}
    prepaid = lines[acc_owner.acc_account_id("prepaid_purchase")]
    assert (prepaid["debit"], prepaid["party"]["id"]) == (8000, supplier)
    advance = lines[acc_owner.acc_account_id("advance_receipts")]
    assert (advance["credit"], advance["party"]["id"]) == (30000, customer)
    listed = acc_owner.ok(acc_owner.get(OPENING_ITEMS))["items"]
    assert {(i["role"], i["party_kind"]) for i in listed} == {
        ("prepaid_purchase", "supplier"),
        ("advance_receipts", "customer"),
    }


def test_notes_receivable_message(acc_owner: AccUser):
    acc_owner.books(OPENING_DAY)
    res = acc_owner.save_opening([("notes_receivable", 100, 0)])
    assert _error(res) == (422, "party_required")
    assert "期初待確認" in _message(res) and "一般傳票" in _message(res)


def test_opening_date_stays_locked_with_other_vouchers(acc_owner: AccUser):
    """沖回開帳傳票後，還有其他過帳傳票時開帳日仍鎖住。"""
    _books(acc_owner, stock=False)
    assert acc_owner.save_opening([("cash", 30000, 0), ("3111", 0, 30000)]).status_code == 200
    assert acc_owner.post_opening().status_code == 200
    acc_owner.post_voucher("2026-11-05", [("cash", 100, 0), ("3111", 0, 100)])
    assert acc_owner.post(f"{OPENING}/reverse", {"reason": "改"}).status_code == 200
    assert acc_owner.settings()["opening_date_locked"] is True


def _listing(owner: AccUser) -> dict[str, Any]:
    return owner.ok(owner.get(OPENING_ITEMS))


def _item_body(side: str, party: str | None, amount: int, **over: Any) -> dict[str, Any]:
    return {
        "side": side,
        "party_id": party,
        "doc_no": "SO-0901",
        "doc_date": "2026-10-20",
        "original_amount": amount,
        "open_amount": amount,
        **over,
    }


def test_open_item_edit_and_delete(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    """Task 23a（T5-frontend-gaps）：期初未沖項目可以修改、刪除；動作由後端依狀態與權限給；
    開帳傳票過帳後不能改；不是這家公司的項目 404。"""
    _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    status = acc_owner.opening()
    roles_ = {r["role"]: r for r in status["open_item_roles"]}
    assert roles_["ar"]["side"] == "receivable" and roles_["ar"]["requires_party"] is True
    assert roles_["ap"]["side"] == "payable"
    assert roles_["other_payable"]["requires_party"] is False
    assert all(r["label"] for r in roles_.values())
    listing = _listing(acc_owner)
    assert listing["create_actions"] == [{"verb": "add_open_item", "label": "新增期初未沖項目"}]

    res = acc_owner.add_opening_item("receivable", customer, 10500, doc_no="SO-0901")
    item_id = res.json()["result"]
    [item] = _listing(acc_owner)["items"]
    assert [a["verb"] for a in item["actions"]] == ["update_open_item", "delete_open_item"]
    assert item["matched"] is False

    path = f"{OPENING_ITEMS}/{item_id}"
    body = _item_body("receivable", customer, 12000, doc_no="SO-0902", due_date="2026-11-30")
    assert acc_owner.patch(path, body).status_code == 200
    [item] = _listing(acc_owner)["items"]
    assert (item["doc_no"], item["open_amount"], item["due_date"]) == (
        "SO-0902",
        12000,
        "2026-11-30",
    )
    # 日期不能晚於開帳日（後端訊息）
    late = acc_owner.patch(path, {**body, "doc_date": "2026-11-02"})
    assert _error(late) == (422, "payload_invalid")
    assert "開帳日（2026/11/01）或之前" in _message(late)
    # 其他公司的人看不到這筆
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    other.set_opening(OPENING_DAY)
    assert _error(other.patch(path, body)) == (404, "record_missing")
    assert _error(other.send("DELETE", path)) == (404, "record_missing")
    assert _error(acc_owner.patch(f"{OPENING_ITEMS}/not-a-uuid", body)) == (404, "record_missing")

    # 過帳後不能修改、刪除，也沒有動作
    assert acc_owner.save_opening([("3111", 0, 12000)]).status_code == 200
    assert acc_owner.post_opening().status_code == 200
    listing = _listing(acc_owner)
    assert listing["create_actions"] == []
    assert listing["items"][0]["actions"] == []
    assert _error(acc_owner.patch(path, body)) == (409, "opening_posted")
    assert _error(acc_owner.send("DELETE", path)) == (409, "opening_posted")

    # 沖回後可以刪除
    assert acc_owner.post(f"{OPENING}/reverse", {"reason": "重來"}).status_code == 200
    assert acc_owner.send("DELETE", path).status_code == 200
    assert _listing(acc_owner)["items"] == []


def _opening_audit(engine: Engine, item_id: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT changes FROM audit_log WHERE target_kind = 'acc_opening'"
                " AND target_id = :i ORDER BY id"
            ),
            {"i": item_id},
        ).all()
    return [r.changes for r in rows]


def test_open_item_edit_and_remove_are_audited(acc_owner: AccUser, prod_engine: Engine):
    """Fix round 1 M-1／M-5：修改期初未沖項目記下改了哪些欄位的前後值；移除記下移除前的內容。"""
    _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    item_id = acc_owner.add_opening_item("receivable", customer, 10500, doc_no="SO-0901")
    item_id = item_id.json()["result"]
    path = f"{OPENING_ITEMS}/{item_id}"
    body = _item_body("receivable", customer, 1050, doc_no="SO-0901")
    assert acc_owner.patch(path, body).status_code == 200
    # 新增那一筆是命令本身的紀錄（沒有欄位變更），修改是最後一筆
    edited = _opening_audit(prod_engine, item_id)[-1]
    # 只記有變的欄位
    assert edited == {
        "amount": {"from": 10500, "to": 1050},
        "original_amount": {"from": 10500, "to": 1050},
    }
    assert acc_owner.send("DELETE", path).status_code == 200
    removed = _opening_audit(prod_engine, item_id)[-1]
    assert removed["open_item"]["to"] is None
    assert removed["open_item"]["from"]["doc_no"] == "SO-0901"
    assert removed["open_item"]["from"]["amount"] == 1050
    assert removed["open_item"]["from"]["party_id"] == customer


def test_open_item_used_by_voided_receipt_cannot_be_removed(acc_owner: AccUser):
    """Fix round 1 M-5：已作廢的收款單草稿仍連到這筆期初項目（外鍵）：移除回 409
    opening_item_in_use，交易沒有被弄壞（之後的修改照常成功）。"""
    _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    item_id = acc_owner.add_opening_item("receivable", customer, 10500).json()["result"]
    receipt = acc_owner.create_doc(
        RECEIPTS,
        {
            "party_kind": "customer",
            "party_id": customer,
            "doc_date": "2026-11-12",
            "method": "cash",
            "amount": 10500,
            "fee": 0,
            "allocations": [{"open_item_id": item_id, "amount": 10500}],
        },
    )
    res = acc_owner.verb(RECEIPTS, receipt, "void", {"reason": "開錯了"})
    assert res.status_code == 200, res.text
    path = f"{OPENING_ITEMS}/{item_id}"
    res = acc_owner.send("DELETE", path)
    assert _error(res) == (409, "opening_item_in_use")
    assert "已經被收款單" in _message(res)
    [item] = _listing(acc_owner)["items"]
    assert item["id"] == item_id
    body = _item_body("receivable", customer, 9000)
    assert acc_owner.patch(path, body).status_code == 200
    assert _listing(acc_owner)["items"][0]["open_amount"] == 9000


def test_open_item_matched_cannot_change(acc_owner: AccUser, prod_engine: Engine):
    """已經被收款沖過的期初項目不能修改或刪除（409 opening_item_matched）。"""
    _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    item_id = acc_owner.add_opening_item("receivable", customer, 10500).json()["result"]
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_open_item SET settled_amount = 500 WHERE id = :i"), {"i": item_id}
        )
    [item] = _listing(acc_owner)["items"]
    assert item["matched"] is True and item["actions"] == []
    path = f"{OPENING_ITEMS}/{item_id}"
    body = _item_body("receivable", customer, 10500)
    assert _error(acc_owner.patch(path, body)) == (409, "opening_item_matched")
    assert _error(acc_owner.send("DELETE", path)) == (409, "opening_item_matched")
    # 還原（模擬的沖帳沒有沖帳紀錄，一致性檢查會報）
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_open_item SET settled_amount = 0 WHERE id = :i"), {"i": item_id}
        )


def test_post_checks_item_dates_against_opening_date(acc_owner: AccUser):
    """Task 5 M3：開帳日改到比期初項目早之後，過帳 409 並說明要改哪些項目。"""
    _books(acc_owner, stock=False)
    customer = acc_owner.create_customer("好客商行")
    item = acc_owner.add_opening_item("receivable", customer, 1000, doc_no="SO-1020").json()
    acc_owner.set_opening("2026-10-01")
    assert acc_owner.save_opening([("3111", 0, 1000)]).status_code == 200
    res = acc_owner.post_opening()
    assert _error(res) == (409, "opening_item_after_opening")
    assert "SO-1020" in _message(res) and "2026/10/01" in _message(res)
    fixed = _item_body("receivable", customer, 1000, doc_no="SO-1020", doc_date="2026-09-30")
    assert acc_owner.patch(f"{OPENING_ITEMS}/{item['result']}", fixed).status_code == 200
    assert acc_owner.post_opening().status_code == 200


def test_control_user_amount_and_reverse_fixed_date(acc_owner: AccUser):
    """統制科目帶科目 id 與正常方向，前端填「使用者的數字」照這兩個送；開帳傳票的沖回動作帶
    `fixed_date`（只能在開帳日）。"""
    _books(acc_owner)
    status = acc_owner.opening()
    control = _control(status, "inventory_goods")
    assert control["account_id"] == acc_owner.acc_account_id("inventory_goods")
    assert control["normal_side"] == "debit"
    body = {"lines": [{"account_id": control["account_id"], "debit": 120000, "credit": 0}]}
    res = acc_owner.patch(OPENING, body, record_version=status["row_version"])
    assert res.status_code == 200, res.text
    assert _control(acc_owner.opening(), "inventory_goods")["message"] == MATCH
    assert acc_owner.save_opening([("3111", 0, 120000)]).status_code == 200
    voucher_id = acc_owner.post_opening().json()["result"]
    [reverse] = [
        a for a in acc_owner.voucher(voucher_id)["secondary_actions"] if a["verb"] == "reverse"
    ]
    assert reverse["fixed_date"] == OPENING_DAY
