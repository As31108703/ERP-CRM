"""傳票核心（Task 4）：過帳、單號、餘額表、未沖項目、錢的流向、不可改、確認狀態、跨公司、權限，
以及給前端的輸出（狀態名稱、動作、製單者）與科目表的掛鉤。"""

import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.modules.erp.accounting.voucher import service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from tests.erp.accounting.helpers import ACCOUNTS, BANK_ACCOUNTS, VOUCHERS, AccUser
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import TAX_IDS, error
from tests.test_firm import create_firm, engage_by_company

NOV = "2026-11-05"


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _message(res) -> str:
    return res.json()["error"]["message"]


def _sale(owner: AccUser, customer: str | None = None) -> list:
    ar = ("ar", 10500, 0, customer) if customer else ("cash", 10500, 0)
    return [ar, ("sales_revenue", 0, 10000), ("output_vat", 0, 500)]


def test_post_balanced_updates_balance_and_number(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    assert acc_owner.acc_settings()["fiscal_year_locked"] is False
    lines = [("cash", 1050, 0), ("sales_revenue", 0, 1000), ("output_vat", 0, 50)]
    first = acc_owner.post_voucher(NOV, lines, summary="門市現金銷貨")
    doc = acc_owner.voucher(first)
    assert doc["doc_no"] == "JV-202611-0001"
    assert (doc["display_type"], doc["status"], doc["status_label"]) == ("收入", "posted", "已過帳")
    assert (doc["kind"], doc["kind_label"], doc["total"], doc["period"]) == (
        "manual",
        "手動傳票",
        1050,
        "202611",
    )
    [totals] = _rows(
        prod_engine, "SELECT SUM(debit_total) AS d, SUM(credit_total) AS c FROM acc_balance"
    )
    assert (totals["d"], totals["c"]) == (1050, 1050)
    cash = _rows(
        prod_engine,
        "SELECT b.debit_total, b.credit_total, b.period FROM acc_balance b WHERE b.account_id = :a",
        a=acc_owner.acc_account_id("cash"),
    )
    assert cash == [{"debit_total": 1050, "credit_total": 0, "period": "202611"}]
    second = acc_owner.post_voucher(NOV, lines)
    assert acc_owner.voucher(second)["doc_no"] == "JV-202611-0002"
    # 科目表的餘額來自傳票（依正常餘額方向）
    assert acc_owner.role_account("cash")["balance"] == 2100
    assert acc_owner.role_account("sales_revenue")["balance"] == 2000
    # 已有過帳傳票：會計年度開始月份與開帳日都不能再改（還沒有任何子專案 2 的單據）
    assert acc_owner.acc_settings()["fiscal_year_locked"] is True
    erp = acc_owner.settings()
    assert erp["opening_date_locked"] is True
    res = acc_owner.patch(
        "/api/v1/erp/settings", {"opening_date": "2026-11-01"}, record_version=erp["row_version"]
    )
    assert error(res) == (409, "opening_date_locked")
    assert "傳票" in _message(res) and "作廢" not in _message(res)
    # 支出：貸方是現金
    out = acc_owner.post_voucher(NOV, [("6112", 300, 0), ("cash", 0, 300)])
    assert acc_owner.voucher(out)["display_type"] == "支出"
    # 清單：狀態名稱、總額、提醒；新增傳票的按鈕來自後端
    listing = acc_owner.ok(acc_owner.get(f"{VOUCHERS}?limit=2"))
    assert [i["doc_no"] for i in listing["items"]] == ["JV-202611-0003", "JV-202611-0002"]
    assert listing["items"][0]["total"] == 300 and listing["items"][0]["warnings"] == []
    assert listing["create_actions"] == [
        {"verb": "create", "label": "新增傳票", "to": "/erp/accounting/vouchers/new"}
    ]
    more = acc_owner.ok(acc_owner.get(f"{VOUCHERS}?limit=2&cursor={listing['next_cursor']}"))
    assert [i["doc_no"] for i in more["items"]] == ["JV-202611-0001"]
    assert more["next_cursor"] is None
    found = acc_owner.ok(acc_owner.get(f"{VOUCHERS}?q=門市"))["items"]
    assert [i["id"] for i in found] == [first]
    by_account = acc_owner.ok(
        acc_owner.get(f"{VOUCHERS}?account_id={acc_owner.acc_account_id('6112')}")
    )
    assert [i["id"] for i in by_account["items"]] == [out]
    assert error(acc_owner.get(f"{VOUCHERS}?status=nope")) == (422, "query_invalid")
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))
    assert {"value": "posted", "label": "已過帳"} in options["voucher_statuses"]
    assert {"value": "reversal", "label": "沖回傳票"} in options["voucher_kinds"]


def test_unbalanced_and_not_postable_messages(acc_owner: AccUser):
    acc_owner.books()
    res = acc_owner.try_post_voucher(NOV, [("cash", 10500, 0), ("sales_revenue", 0, 10000)])
    assert error(res) == (422, "voucher_unbalanced")
    assert _message(res) == (
        "借方 10,500、貸方 10,000，差 500 元。通常是漏了一列稅額；"
        "檢查發票上的稅額有沒有記到『銷項稅額』"
    )
    # 官方表的「現金及約當現金」代碼是 111（三級項目），底下還有細項
    res = acc_owner.try_post_voucher(NOV, [("111", 100, 0), ("sales_revenue", 0, 100)])
    assert error(res) == (422, "account_not_postable")
    assert _message(res).startswith("『111 現金及約當現金』底下還有細項，請改選")
    cash = acc_owner.role_account("cash")
    assert f"『{cash['code']} {cash['name']}』" in _message(res)
    assert "或『1112 零用金／週轉金』" in _message(res)
    res = acc_owner.try_post_voucher(NOV, [("ar", 100, 0), ("sales_revenue", 0, 100)])
    assert error(res) == (422, "party_required")
    assert _message(res) == "『應收帳款』要選是哪一位客戶或供應商"
    # 至少兩列、每列只能一邊有金額、金額要是整數
    res = acc_owner.try_post_voucher(NOV, [("cash", 100, 0)])
    assert error(res) == (422, "payload_invalid")
    body = acc_owner.voucher_body(NOV, [("cash", 100, 100), ("sales_revenue", 0, 100)])
    assert error(acc_owner.post(VOUCHERS, body)) == (422, "payload_invalid")
    body = acc_owner.voucher_body(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])
    body["lines"][0]["debit"] = 100.5
    assert error(acc_owner.post(VOUCHERS, body)) == (422, "amount_not_integer")
    body["lines"][0]["debit"] = 100
    body["summary"] = "  "
    assert error(acc_owner.post(VOUCHERS, body)) == (422, "payload_invalid")


def test_posted_voucher_immutable(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    voucher_id = acc_owner.post_voucher(NOV, [("cash", 500, 0), ("sales_revenue", 0, 500)])
    for sql in (
        "UPDATE acc_voucher_line SET debit = debit + 1 WHERE voucher_id = :v AND debit > 0",
        "UPDATE acc_voucher SET voucher_date = '2026-11-06' WHERE id = :v",
        "UPDATE acc_voucher SET status = 'draft' WHERE id = :v",
        "DELETE FROM acc_voucher_line WHERE voucher_id = :v",
        "DELETE FROM acc_voucher WHERE id = :v",
    ):
        with pytest.raises(DBAPIError, match="insufficient_privilege|不能"):
            with prod_engine.begin() as conn:
                conn.execute(text(sql), {"v": voucher_id})
    # 不能在已過帳的傳票加明細，也不能把草稿的明細搬到已過帳的傳票上
    draft_id = acc_owner.draft_voucher(NOV, [("cash", 1, 0), ("sales_revenue", 0, 1)])
    cash_id = acc_owner.acc_account_id("cash")
    for sql in (
        "INSERT INTO acc_voucher_line (company_id, id, voucher_id, seq, account_id, debit)"
        " SELECT company_id, gen_random_uuid(), id, 9, CAST(:a AS uuid), 5000"
        " FROM acc_voucher WHERE id = :v",
        "UPDATE acc_voucher_line SET voucher_id = :v, seq = seq + 10 WHERE voucher_id = :d",
    ):
        with pytest.raises(DBAPIError, match="insufficient_privilege|不能"):
            with prod_engine.begin() as conn:
                conn.execute(text(sql), {"v": voucher_id, "a": cash_id, "d": draft_id})
    # 白名單欄位（確認狀態、提醒）可以改
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_voucher SET review_status = 'question' WHERE id = :v"),
            {"v": voucher_id},
        )
    doc = acc_owner.voucher(voucher_id)
    body = acc_owner.voucher_body(NOV, [("cash", 600, 0), ("sales_revenue", 0, 600)])
    res = acc_owner.patch(f"{VOUCHERS}/{voucher_id}", body, record_version=doc["row_version"])
    assert error(res) == (409, "doc_status")
    assert _message(res) == "這張傳票目前是『已過帳』，不能修改"
    # 已過帳的傳票沒有修改、過帳、作廢的動作
    assert doc["next_action"] is None
    # 手動傳票可以設成定期傳票（Task 21）：最後一個是連到定期傳票頁的「建立定期傳票」
    assert [a["verb"] for a in doc["secondary_actions"]] == ["reverse", "adjust", "recurring"]
    assert all(a["hint"] for a in doc["secondary_actions"][:2])

    # 草稿的明細可以整份取代
    draft = acc_owner.draft_voucher(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])
    doc = acc_owner.voucher(draft)
    assert (doc["doc_no"], doc["status_label"], doc["review_status_label"]) == (None, "草稿", None)
    assert doc["next_action"] == {"verb": "post", "label": "過帳", "hint": None}
    assert [a["verb"] for a in doc["secondary_actions"]] == ["update", "void"]
    body = acc_owner.voucher_body(
        "2026-11-07",
        [("cash", 300, 0), ("sales_revenue", 0, 200), ("output_vat", 0, 100)],
        "改過的草稿",
    )
    res = acc_owner.patch(f"{VOUCHERS}/{draft}", body)
    assert error(res) == (428, "record_version_required")
    res = acc_owner.patch(f"{VOUCHERS}/{draft}", body, record_version=doc["row_version"])
    assert res.status_code == 200, res.text
    doc = acc_owner.voucher(draft)
    assert [line["credit"] for line in doc["lines"]] == [0, 200, 100]
    assert (doc["voucher_date"], doc["summary"], doc["total"]) == ("2026-11-07", "改過的草稿", 300)
    # 作廢草稿：原因必填，作廢後不能過帳
    res = acc_owner.post(f"{VOUCHERS}/{draft}/void", {"reason": " "}, record_version=2)
    assert error(res) == (422, "reason_required")
    res = acc_owner.post(f"{VOUCHERS}/{draft}/void", {"reason": "重複"}, record_version=2)
    assert res.status_code == 200, res.text
    doc = acc_owner.voucher(draft)
    assert (doc["status"], doc["reason"], doc["next_action"]) == ("voided", "重複", None)
    assert error(acc_owner.post(f"{VOUCHERS}/{draft}/post", {})) == (409, "doc_status")
    with pytest.raises(DBAPIError):
        with prod_engine.begin() as conn:
            conn.execute(text("DELETE FROM acc_voucher WHERE id = :v"), {"v": draft})


def test_ar_line_creates_open_item_and_flow(acc_owner: AccUser, prod_engine: Engine):
    acc_owner.books()
    customer = acc_owner.create_customer("好客商行")
    voucher_id = acc_owner.post_voucher(NOV, _sale(acc_owner, customer))
    items = _rows(prod_engine, "SELECT * FROM acc_open_item")
    assert len(items) == 1
    [item] = items
    assert (item["side"], item["dc"], item["amount"], item["status"]) == (
        "receivable",
        "debit",
        10500,
        "open",
    )
    assert (str(item["party_id"]), item["party_kind"], item["doc_kind"]) == (
        customer,
        "customer",
        "acc_voucher",
    )
    doc = acc_owner.voucher(voucher_id)
    assert item["doc_no"] == doc["doc_no"] and item["doc_date"] == date(2026, 11, 5)
    [line] = _rows(prod_engine, "SELECT open_item_id FROM acc_voucher_line WHERE seq = 1")
    assert line["open_item_id"] == item["id"]
    assert doc["money_flow"] == {
        "effect": "好客商行欠我們 10,500 元",
        "because": ["賣了貨 10,000 元", "代收營業稅 500 元"],
    }
    assert doc["display_type"] == "轉帳"
    assert doc["lines"][0]["party"] == {"kind": "customer", "id": customer, "name": "好客商行"}
    assert doc["lines"][0]["account"]["id"] == acc_owner.acc_account_id("ar")


@pytest.fixture
def firm_boss(erp_app: TestClient, prod_engine: Engine) -> AccUser:
    return AccUser(erp_app.app, prod_engine, "boss@firm.example.com")


def test_review_status_by_poster(
    acc_owner: AccUser, firm_boss: AccUser, prod_engine: Engine, outbox: list
):
    company = acc_owner.books()
    lines = [("cash", 100, 0), ("sales_revenue", 0, 100)]
    mine = acc_owner.post_voucher(NOV, lines)
    doc = acc_owner.voucher(mine)
    assert (doc["review_status"], doc["review_status_label"]) == ("pending", "待確認")
    assert doc["reviewed_by_name"] is None and doc["reviewed_at"] is None
    # 記帳士（事務所委任）過帳：直接標為已確認，記下事務所
    firm_id = create_firm(firm_boss)
    engage_by_company(acc_owner, firm_boss, firm_id)
    firm_boss.company_id = company
    theirs = firm_boss.post_voucher(NOV, lines)
    doc = firm_boss.voucher(theirs)
    assert (doc["review_status"], doc["review_status_label"]) == ("reviewed", "已確認")
    assert doc["reviewed_by_name"] and doc["reviewed_at"] and doc["posted_at"]
    [row] = _rows(prod_engine, "SELECT reviewer_firm_id FROM acc_voucher WHERE id = :v", v=theirs)
    assert str(row["reviewer_firm_id"]) == firm_id
    [audit] = _rows(
        prod_engine,
        "SELECT firm_id, account_id FROM audit_log WHERE event = 'voucher.post' AND target_id = :v",
        v=theirs,
    )
    assert str(audit["firm_id"]) == firm_id and audit["account_id"] == firm_boss.account_id
    # 依確認狀態篩選
    pending = acc_owner.ok(acc_owner.get(f"{VOUCHERS}?review_status=pending"))["items"]
    assert [i["id"] for i in pending] == [mine]


def test_cross_company_ids_hidden(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司機密商行")
    other.set_opening("2026-10-01")
    their_cash = other.acc_account_id("cash")
    their_customer = other.create_customer("乙的客戶")
    their_voucher = other.post_voucher(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])

    acc_owner.books()
    body = acc_owner.voucher_body(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])
    body["lines"][0]["account_id"] = their_cash
    res = acc_owner.post(VOUCHERS, body)
    assert error(res) == (404, "record_missing") and "乙公司" not in res.text
    body = acc_owner.voucher_body(NOV, [("ar", 100, 0), ("sales_revenue", 0, 100)])
    body["lines"][0].update({"party_kind": "customer", "party_id": their_customer})
    res = acc_owner.post(VOUCHERS, body)
    assert error(res) == (404, "record_missing") and "乙" not in res.text
    assert error(acc_owner.get(f"{VOUCHERS}/{their_voucher}")) == (404, "doc_missing")
    res = acc_owner.post(f"{VOUCHERS}/{their_voucher}/post", {})
    assert error(res) == (404, "doc_missing")
    assert acc_owner.ok(acc_owner.get(VOUCHERS))["items"] == []


def test_permissions(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine):
    company = acc_owner.books()
    for email, role in (("sales@example.com", "sales"), ("wh@example.com", "warehouse")):
        user = AccUser(erp_app.app, prod_engine, email)
        add_member(prod_engine, user, company, role)
        assert error(user.get(VOUCHERS)) == (403, "permission_denied")
        body = acc_owner.voucher_body(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])
        assert error(user.post(VOUCHERS, body)) == (403, "permission_denied")
    accountant = AccUser(erp_app.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    voucher_id = accountant.post_voucher(NOV, [("cash", 100, 0), ("sales_revenue", 0, 100)])
    doc = accountant.voucher(voucher_id)
    assert doc["status"] == "posted" and doc["review_status"] == "pending"
    assert doc["prepared_by"]["kind"] == "account" and doc["prepared_by"]["name"]


def test_system_prepared_by(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    cash = uuid.UUID(acc_owner.acc_account_id("cash"))
    revenue = uuid.UUID(acc_owner.acc_account_id("sales_revenue"))
    lines = [LineIn(account_id=cash, debit=100), LineIn(account_id=revenue, credit=100)]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = acc_owner.account_id
        behalf = service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=date(2026, 11, 5),
                summary="系統入帳",
                lines=lines,
                kind="auto",
                source_kind="business_event",
                source_id="1",
            ),
        )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        left = service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=date(2026, 11, 5),
                summary="系統入帳",
                lines=lines,
                kind="auto",
                source_kind="business_event",
                source_id="2",
                original_actor_account_id=acc_owner.account_id,
            ),
        )
    [me] = _rows(
        prod_engine, "SELECT display_name FROM account WHERE id = :a", a=acc_owner.account_id
    )
    name = me["display_name"]
    doc = acc_owner.voucher(str(behalf))
    assert doc["prepared_by"] == {
        "kind": "system",
        "name": f"系統（代表 {name}）",
        "on_behalf_of_name": name,
        "original_actor_name": name,
    }
    assert doc["posted_by_name"] == name and doc["review_status"] == "pending"
    doc = acc_owner.voucher(str(left))
    assert doc["prepared_by"] == {
        "kind": "system",
        "name": f"系統（原操作人 {name}，已不在公司）",
        "on_behalf_of_name": None,
        "original_actor_name": name,
    }
    # 同一個來源不能入帳兩次（唯一約束）
    with pytest.raises(DBAPIError):
        with erp_ctx(prod_engine, prod_settings, company) as ctx:
            ctx.actor_kind = "system"
            service.create_and_post(
                ctx,
                VoucherIn(
                    voucher_date=date(2026, 11, 5),
                    summary="重複",
                    lines=lines,
                    kind="auto",
                    source_kind="business_event",
                    source_id="1",
                ),
            )


def test_ledger_hooks_with_real_vouchers(acc_owner: AccUser):
    acc_owner.books()
    acc_owner.post_voucher(NOV, [("6112", 2000, 0), ("cash", 0, 2000)])
    rent = acc_owner.account("6112")
    assert rent["balance"] == 2000 and rent["normal_side_editable"] is False
    # 已有傳票的科目不能封存、不能再分細項
    res = acc_owner.post(f"{ACCOUNTS}/{rent['id']}/archive", {}, record_version=rent["row_version"])
    assert error(res) == (409, "account_has_balance")
    res = acc_owner.post(ACCOUNTS, {"parent_id": rent["id"], "name": "倉庫租金"})
    assert error(res) == (409, "account_has_balance")
    # 加入的標準科目記過帳後，正常餘額方向不能再改
    acc_owner.ok(acc_owner.post(ACCOUNTS, {"template_code": "7232"}))
    assert acc_owner.account("7232")["normal_side_editable"] is True
    acc_owner.post_voucher(NOV, [("cash", 50, 0), ("7232", 0, 50)])
    added = acc_owner.account("7232")
    assert added["normal_side_editable"] is False
    res = acc_owner.patch(
        f"{ACCOUNTS}/{added['id']}", {"normal_side": "credit"}, record_version=added["row_version"]
    )
    assert error(res) == (409, "account_has_balance")
    # 銀行帳戶：有過傳票但餘額已是 0 可以封存；有餘額不行
    bank_id = acc_owner.bank_account()
    bank = acc_owner.bank_account_code(bank_id)
    acc_owner.post_voucher(NOV, [(bank, 500, 0), ("cash", 0, 500)])
    res = acc_owner.post(f"{BANK_ACCOUNTS}/{bank_id}/archive", {}, record_version=1)
    assert error(res) == (409, "account_has_balance")
    acc_owner.post_voucher(NOV, [("cash", 500, 0), (bank, 0, 500)])
    assert acc_owner.account(bank)["balance"] == 0
    res = acc_owner.post(f"{BANK_ACCOUNTS}/{bank_id}/archive", {}, record_version=1)
    assert res.status_code == 200, res.text
    # 封存後不能再記帳
    res = acc_owner.try_post_voucher(NOV, [(bank, 1, 0), ("cash", 0, 1)])
    assert error(res) == (422, "account_not_postable")
    assert "已經封存" in _message(res)


def test_source_doc_filter(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.books()
    doc_id = uuid.uuid4()
    cash = uuid.UUID(acc_owner.acc_account_id("cash"))
    revenue = uuid.UUID(acc_owner.acc_account_id("sales_revenue"))
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        voucher_id = service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=date(2026, 11, 5),
                summary="出貨入帳",
                lines=[LineIn(account_id=cash, debit=80), LineIn(account_id=revenue, credit=80)],
                kind="auto",
                source_kind="business_event",
                source_id="9",
                source_doc_kind="sal_shipment",
                source_doc_id=doc_id,
                source_doc_no="SH-202611-0001",
            ),
        )
    acc_owner.post_voucher(NOV, [("cash", 1, 0), ("sales_revenue", 0, 1)])
    items = acc_owner.ok(
        acc_owner.get(f"{VOUCHERS}?source_doc_kind=sal_shipment&source_doc_id={doc_id}")
    )["items"]
    assert [i["id"] for i in items] == [str(voucher_id)]
    assert items[0]["source_doc_no"] == "SH-202611-0001"
    doc = acc_owner.voucher(str(voucher_id))
    assert doc["source_link"] == {
        "kind": "sal_shipment",
        "id": str(doc_id),
        "doc_no": "SH-202611-0001",
    }
    assert error(acc_owner.get(f"{VOUCHERS}?source_doc_id=nope")) == (422, "query_invalid")
