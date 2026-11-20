"""新手引導的會計設定步驟（Task 23）：`acc_bank`（新增第一個銀行帳戶）與 `acc_opening`
（完成期初餘額），只在啟用會計時出現，接在進銷存的設定步驟之後。"""

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.erp.accounting.helpers import BANK_ACCOUNTS, OPENING, AccUser
from tests.prod_helpers import COMPANY, TAX_IDS

GUIDE = "/api/v1/guide"


def _guide(owner: AccUser) -> dict[str, Any]:
    return owner.ok(owner.get(GUIDE))


def _setup_ids(guide: dict[str, Any]) -> list[str]:
    return [s["id"] for s in guide["steps"] if s["stage"] == "setup"]


def _step(guide: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in guide["steps"] if s["id"] == step_id)


def _retail_setup(owner: AccUser) -> None:
    """完成零售範本進銷存的五個設定步驟。"""
    assert owner.patch(COMPANY, {"name": "好日子商行"}).status_code == 200
    res = owner.post(f"{COMPANY}/members/invite", {"email": "s@example.com", "roles": ["sales"]})
    assert res.status_code == 200, res.text
    owner.create_customer("好客商行")
    owner.item("茉莉綠茶", barcode="4710000000017", sale_price_minor=5000)
    owner.supplier("大同茶行")


def test_setup_steps_with_accounting(acc_owner: AccUser):
    acc_owner.books("2026-11-01")
    guide = _guide(acc_owner)
    assert _setup_ids(guide) == [
        "workspace",
        "company-profile",
        "migration",
        "invite",
        "customer",
        "item",
        "supplier",
        "acc_bank",
        "acc_opening",
    ]
    bank_step = _step(guide, "acc_bank")
    assert (bank_step["module"], bank_step["kind"], bank_step["title"]) == (
        "accounting",
        "erp-acc-bank-accounts",
        "新增第一個銀行帳戶",
    )
    opening_step = _step(guide, "acc_opening")
    assert (opening_step["module"], opening_step["kind"], opening_step["title"]) == (
        "accounting",
        "erp-acc-opening",
        "完成期初餘額",
    )
    for step in (bank_step, opening_step):
        for word in ("借方", "貸方", "借貸", "分錄", "科目代碼"):
            assert word not in step["title"] + step["body"]

    _retail_setup(acc_owner)
    guide = _guide(acc_owner)
    assert (guide["stage"], guide["current"]) == ("setup", "acc_bank")

    # 封存的銀行帳戶不算
    bank = acc_owner.bank_account()
    assert _guide(acc_owner)["current"] == "acc_opening"
    version = next(b for b in acc_owner.bank_accounts() if b["id"] == bank)["row_version"]
    res = acc_owner.post(f"{BANK_ACCOUNTS}/{bank}/archive", {}, record_version=version)
    assert res.status_code == 200, res.text
    assert _guide(acc_owner)["current"] == "acc_bank"
    acc_owner.bank_account(account_no="2222-3333-4444", display_name="第二個活存")
    assert _guide(acc_owner)["current"] == "acc_opening"

    # 期初餘額過帳：完成；沖回後又回到這一步
    lines = [("cash", 50000, 0), ("3111", 0, 50000)]
    assert acc_owner.save_opening(lines).status_code == 200
    assert _guide(acc_owner)["current"] == "acc_opening"
    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    guide = _guide(acc_owner)
    assert guide["stage"] == "choose"
    assert (guide["setup_done"], guide["setup_total"]) == (9, 9)
    res = acc_owner.post(f"{OPENING}/reverse", {"reason": "金額填錯"})
    assert res.status_code == 200, res.text
    assert _guide(acc_owner)["current"] == "acc_opening"


def test_no_opening_balance_counts_as_done(acc_owner: AccUser):
    acc_owner.books("2026-11-01")
    _retail_setup(acc_owner)
    acc_owner.bank_account()
    assert _guide(acc_owner)["current"] == "acc_opening"
    # 選「從今天開始，沒有期初餘額」也算完成
    res = acc_owner.post(f"{OPENING}/skip", {})
    assert res.status_code == 200, res.text
    guide = _guide(acc_owner)
    assert guide["stage"] == "choose"
    assert _step(guide, "acc_opening")["done"] is True


def test_restart_keeps_accounting_setup_done(acc_owner: AccUser):
    """銀行帳戶與期初餘額是一次性的設定：重新開始引導後只要重做進銷存的設定步驟，
    不必再建銀行帳戶，也不必沖回已過帳的開帳傳票。"""
    acc_owner.books("2026-11-01")
    _retail_setup(acc_owner)
    acc_owner.bank_account()
    assert acc_owner.save_opening([("cash", 50000, 0), ("3111", 0, 50000)]).status_code == 200
    res = acc_owner.post_opening()
    assert res.status_code == 200, res.text
    assert _guide(acc_owner)["stage"] == "choose"

    res = acc_owner.post(f"{GUIDE}/restart", {})
    assert res.status_code == 200, res.text
    guide = _guide(acc_owner)
    assert (guide["stage"], guide["current"]) == ("setup", "company-profile")
    # 重做進銷存的設定（新的客戶、商品、供應商與邀請），會計兩步直接算完成
    assert acc_owner.patch(COMPANY, {"name": "好日子商行（重來）"}).status_code == 200
    res = acc_owner.post(
        f"{COMPANY}/members/invite", {"email": "s2@example.com", "roles": ["sales"]}
    )
    assert res.status_code == 200, res.text
    acc_owner.create_customer("好客商行二店")
    acc_owner.item("烏龍茶", barcode="4710000000024", sale_price_minor=6000)
    acc_owner.supplier("大同茶行二廠")
    guide = _guide(acc_owner)
    assert guide["stage"] == "choose"
    assert _step(guide, "acc_bank")["done"] is True
    assert _step(guide, "acc_opening")["done"] is True
    assert len(acc_owner.bank_accounts()) == 1


def test_company_without_accounting_has_no_accounting_steps(
    erp_app: TestClient, prod_engine: Engine
):
    owner = AccUser(erp_app.app, prod_engine, "plain@example.com")
    company = owner.ready_books(tax_id=TAX_IDS[1])
    # 模組清單不含 accounting 的公司（例如之後停用會計）：沒有這兩步
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    guide = _guide(owner)
    assert "accounting" not in owner.view()["modules"]
    ids = _setup_ids(guide)
    assert "acc_bank" not in ids and "acc_opening" not in ids
    assert ids[-1] == "supplier"
