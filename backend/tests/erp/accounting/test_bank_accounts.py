"""銀行帳戶（子專案 3 Task 2）：自動建立 `bank` 角色母科目的子科目。"""

import uuid

import pytest
from sqlalchemy import Engine, text

from src.modules.erp import routers as _routers  # noqa: F401
from src.modules.erp.accounting.coa import service
from tests.erp.accounting.helpers import ACCOUNTS, BANK_ACCOUNTS, AccUser
from tests.erp.helpers import add_member
from tests.prod_helpers import error


def test_create_bank_account_creates_sub_account(acc_owner: AccUser):
    acc_owner.ready_books()
    bank_id = acc_owner.bank_account("012", "1234-5678-9012", branch_code="0118")
    [row] = acc_owner.bank_accounts()
    assert row["id"] == bank_id
    assert row["account_no"] == "123456789012" and row["bank_code"] == "012"
    assert row["branch_code"] == "0118" and row["opening_date"] is None
    assert row["account_code"] == "1113-01" and row["row_version"] == 1
    account = acc_owner.account("1113-01")
    assert account["id"] == row["account_id"]
    assert account["name"] == "台北富邦活存" and account["postable"] is True
    assert account["category"] == "asset" and account["system_roles"] == []
    parent = acc_owner.account("1113")
    assert parent["postable"] is False and parent["system_roles"] == ["bank"]

    second = acc_owner.bank_account(
        "822", "0000 1111 2222", display_name="中國信託支存", opening_date="2026-11-01"
    )
    rows = {r["id"]: r for r in acc_owner.bank_accounts()}
    assert rows[second]["account_code"] == "1113-02"
    assert rows[second]["opening_date"] == "2026-11-01"
    assert acc_owner.account("1113-02")["name"] == "中國信託支存"

    # 同一個帳號（正規化後）不能重複；格式不對 422
    res = acc_owner.post(
        BANK_ACCOUNTS,
        {"bank_code": "012", "account_no": "123456789012", "display_name": "重複"},
    )
    assert error(res) == (409, "bank_account_taken")
    for body in (
        {"bank_code": "012", "account_no": "12-34", "display_name": "太短"},
        {"bank_code": "12", "account_no": "123456789", "display_name": "銀行代號"},
        {"bank_code": "012", "account_no": "12345678901234567", "display_name": "太長"},
        {"bank_code": "012", "account_no": 123456789, "display_name": "不是字串"},
        {"bank_code": "012", "account_no": "123456789", "display_name": "分行", "branch_code": "x"},
    ):
        assert error(acc_owner.post(BANK_ACCOUNTS, body)) == (422, "bank_account_invalid"), body
    for body in (
        {"bank_code": "012", "account_no": "123456789"},
        {"bank_code": "012", "account_no": "123456789", "display_name": "x", "note": "y"},
        {"bank_code": "012", "account_no": "123456789", "display_name": "x", "opening_date": "1"},
    ):
        assert error(acc_owner.post(BANK_ACCOUNTS, body)) == (422, "payload_invalid"), body
    assert len(acc_owner.bank_accounts()) == 2


def test_update_and_archive_bank_account(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    acc_owner.ready_books()
    bank_id = acc_owner.bank_account()
    url = f"{BANK_ACCOUNTS}/{bank_id}"
    # 只能改顯示名稱與分行代號
    res = acc_owner.patch(url, {"account_no": "999999999"}, record_version=1)
    assert error(res) == (422, "payload_invalid")
    assert error(acc_owner.patch(url, {"display_name": "x"})) == (428, "record_version_required")
    res = acc_owner.patch(url, {"display_name": "富邦薪轉", "branch_code": None}, record_version=1)
    assert res.status_code == 200, res.text
    [row] = acc_owner.bank_accounts()
    assert (row["display_name"], row["branch_code"], row["row_version"]) == ("富邦薪轉", None, 2)
    assert acc_owner.account("1113-01")["name"] == "富邦薪轉"
    # 銀行帳戶的科目不能在科目表改名稱或封存
    account = acc_owner.account("1113-01")
    res = acc_owner.patch(
        f"{ACCOUNTS}/{account['id']}", {"name": "x"}, record_version=account["row_version"]
    )
    assert error(res) == (422, "payload_invalid")
    res = acc_owner.post(
        f"{ACCOUNTS}/{account['id']}/archive", {}, record_version=account["row_version"]
    )
    assert error(res) == (422, "payload_invalid")

    # 銀行帳戶的科目不能分細項（否則收付款記不進去）；科目表也不顯示「新增細項」
    assert account["allows_children"] is False
    res = acc_owner.post(ACCOUNTS, {"parent_id": account["id"], "name": "定存"})
    assert error(res) == (409, "account_linked")
    assert "銀行帳戶" in res.json()["error"]["message"]
    assert acc_owner.account("1113")["allows_children"] is True

    # 只有餘額不為 0 時不能封存
    account_id = uuid.UUID(account["id"])
    monkeypatch.setitem(service._ledger, "balances", lambda _db, _c: {account_id: 1200})
    assert error(acc_owner.post(f"{url}/archive", {}, record_version=2)) == (
        409,
        "account_has_balance",
    )
    # 有過往傳票但已結清（餘額 0）可以封存
    monkeypatch.setitem(service._ledger, "balances", lambda _db, _c: {account_id: 0})
    monkeypatch.setitem(service._ledger, "has_entries", lambda _db, _c, a: a == account_id)
    res = acc_owner.post(f"{url}/archive", {}, record_version=2)
    assert res.status_code == 200, res.text
    [row] = acc_owner.bank_accounts()
    assert row["archived_at"] is not None and row["row_version"] == 3
    assert acc_owner.account("1113-01")["archived"] is True
    assert acc_owner.ok(acc_owner.get(BANK_ACCOUNTS))["items"] == []
    assert error(acc_owner.patch(url, {"display_name": "y"}, record_version=3)) == (
        409,
        "record_archived",
    )
    # 封存的帳號也算已登記
    res = acc_owner.post(
        BANK_ACCOUNTS,
        {"bank_code": "012", "account_no": "1234-5678-9012", "display_name": "重新開"},
    )
    assert error(res) == (409, "bank_account_taken")
    items = acc_owner.ok(acc_owner.get("/api/v1/company/audit?event=bank_account.update"))["items"]
    assert items[0]["event_label"] == "修改銀行帳戶"
    assert items[0]["changes"]["display_name"] == {"from": "台北富邦活存", "to": "富邦薪轉"}


def test_bank_role_missing(acc_owner: AccUser):
    """bank 角色所在的科目被封存（例如移走角色後）時新增銀行帳戶回 409。"""
    acc_owner.ready_books()
    targets = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/role-targets?role=bank"))
    assert "1112" in [t["code"] for t in targets]
    res = acc_owner.post(
        f"{ACCOUNTS}/roles/bank/move", {"to_account_id": acc_owner.account("1112")["id"]}
    )
    assert res.status_code == 200, res.text
    acc_owner.bank_account()
    assert acc_owner.bank_accounts()[0]["account_code"] == "1112-01"
    old = acc_owner.account("1113")
    res = acc_owner.post(f"{ACCOUNTS}/{old['id']}/archive", {}, record_version=old["row_version"])
    assert res.status_code == 200, res.text
    petty = acc_owner.account("1112")
    with acc_owner.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_account SET archived_at = now() WHERE id = :i"), {"i": petty["id"]}
        )
    res = acc_owner.post(
        BANK_ACCOUNTS, {"bank_code": "700", "account_no": "0001234567", "display_name": "郵局"}
    )
    assert error(res) == (409, "account_role_missing")
    assert res.json()["error"]["message"] == (
        "系統找不到『銀行存款』要記在哪個科目。請到科目表把『銀行存款』角色放到一個科目上"
    )


def test_permissions(make_prod_client, prod_engine: Engine):
    """業務不能新增銀行帳戶（但能讀清單）；記帳士可以（自架版直接指派的記帳士角色）。"""
    app = make_prod_client()
    owner = AccUser(app.app, prod_engine, "owner@example.com")
    company = owner.ready_books()
    sales = AccUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    body = {"bank_code": "012", "account_no": "123456789", "display_name": "活存"}
    assert error(sales.post(BANK_ACCOUNTS, body)) == (403, "permission_denied")
    # 清單是唯讀的帳戶選單（收付款與費用用），有 arap:read 或 expense:write 就能讀
    assert sales.get(BANK_ACCOUNTS).status_code == 200
    bookkeeper = AccUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")
    res = bookkeeper.post(BANK_ACCOUNTS, body)
    assert res.status_code == 200, res.text
    assert [r["account_code"] for r in bookkeeper.bank_accounts()] == ["1113-01"]
    items = owner.ok(owner.get("/api/v1/company/audit?event=bank_account.create"))["items"]
    assert items[0]["event_label"] == "新增銀行帳戶"
