"""月結各步驟（Task 13）：業務草稿要勾選「日後處理」、傳票確認的顯示條件、數字檢查的提醒、
沒有庫存模組時沒有成本結算這一步；以及帶進來的 Task 7 項目（工費 ±1 元、通用摘要句、手動
完成少了人工那組分錄時由數字檢查標出）。"""

import uuid
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.posting import conversion, cost_rules
from tests.erp.accounting.closing_helpers import (
    CLOSING,
    NOV,
    drop_module,
    lock,
    month,
    pin_clock,
    setup_books,
    step,
)
from tests.erp.accounting.helpers import ACC_SETTINGS, AccUser, consume_all, emit_test_event
from tests.erp.accounting.helpers import posting_logs as logs
from tests.erp.accounting.test_cost_voucher import COST, NOV30, by_type, cost_payload, run
from tests.erp.helpers import RECEIPTS as PUR_RECEIPTS
from tests.prod_helpers import error


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


def _numbers(owner: AccUser) -> list[str]:
    return [r["text"] for r in step(month(owner, NOV), "numbers")["reasons"]]


def _cost_closed(engine: Engine, settings: Settings, company: str, payload: dict[str, Any]) -> None:
    """寫入 11 月的成本結算事件並入帳，把成本月份記為已結算（指向這個事件）。"""
    event = emit_test_event(engine, settings, company, COST, payload, occurred_on=NOV30)
    consume_all(engine, settings)
    [log] = logs(engine, event)
    assert log["status"] == "posted", log
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cst_period (workspace_id, yyyymm, status, closed_at, close_event_id,"
                " updated_at) VALUES (:c, :m, 'closed', now(), :e, now())"
            ),
            {"c": company, "m": NOV, "e": event},
        )


def test_drafts_need_ack(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    owner = acc_owner
    setup_books(owner)
    supplier = owner.supplier("大同茶行")
    item = owner.item("茉莉綠茶")
    owner.create_doc(
        PUR_RECEIPTS,
        {
            "supplier_id": supplier,
            "doc_date": "2026-11-10",
            "price_includes_tax": False,
            "lines": [{"item_id": item, "qty": "1", "unit_price_minor": 10000}],
        },
    )
    assert owner.close_month(NOV, acknowledge_drafts=True).status_code == 200
    consume_all(prod_engine, prod_settings)

    data = month(owner, NOV)
    documents = step(data, "documents")
    assert documents["status"] == "warn" and documents["required"] is True
    # 業務草稿帶單據種類，前端連到進貨單清單
    assert documents["reasons"] == [{"text": "1 張進貨單草稿", "link": None, "kind": "pur_receipt"}]
    label = "本月還有 1 張進貨單草稿，日後再處理"
    assert documents["ack"] == {"label": label, "acknowledged": False, "allowed": True}
    assert data["ready"] is False
    assert data["actions"][0]["hint"] == "勾選「日後處理」之後才能結帳"
    res = lock(owner, NOV)
    assert error(res) == (409, "close_not_ready")
    assert res.json()["error"]["detail"]["reasons"] == [
        {"text": "業務單據草稿還沒勾選「日後處理」", "link": None}
    ]
    # 不需要勾選的步驟
    assert error(owner.post(f"{CLOSING}/{NOV}/ack", {"step": "numbers"})) == (
        409,
        "ack_not_needed",
    )
    assert owner.post(f"{CLOSING}/{NOV}/ack", {"step": "documents"}).status_code == 200
    data = month(owner, NOV)
    assert step(data, "documents")["ack"]["acknowledged"] is True and data["ready"] is True
    assert lock(owner, NOV).status_code == 200
    data = month(owner, NOV)
    # 已結帳：步驟顯示結帳時的結果，不能再勾選；結帳時的提醒附在結帳那一步
    assert step(data, "documents")["ack"] is None
    assert step(data, "documents")["status"] == "done"
    assert step(data, "close")["summary"].endswith("結帳時仍有的提醒：1 張進貨單草稿")
    assert error(owner.post(f"{CLOSING}/{NOV}/ack", {"step": "documents"})) == (
        409,
        "period_locked",
    )


def test_drafts_ack_resets_when_reminder_changes(acc_owner: AccUser):
    """勾選後又多了一張草稿：提醒內容變了，要重新勾選。"""
    owner = acc_owner
    setup_books(owner)
    supplier = owner.supplier("大同茶行")
    item = owner.item("茉莉綠茶")
    body = {
        "supplier_id": supplier,
        "doc_date": "2026-11-10",
        "price_includes_tax": False,
        "lines": [{"item_id": item, "qty": "1", "unit_price_minor": 10000}],
    }
    owner.create_doc(PUR_RECEIPTS, body)
    assert owner.post(f"{CLOSING}/{NOV}/ack", {"step": "documents"}).status_code == 200
    owner.create_doc(PUR_RECEIPTS, body)
    ack = step(month(owner, NOV), "documents")["ack"]
    assert ack == {
        "label": "本月還有 2 張進貨單草稿，日後再處理",
        "acknowledged": False,
        "allowed": True,
    }
    # 畫面還停在舊的勾選：acknowledge_drafts 不能代替重新勾選
    res = lock(owner, NOV, drafts=True)
    assert error(res) == (409, "close_not_ready")
    assert "內容有變動，請重新勾選「日後處理」" in res.json()["error"]["message"]


def test_review_step_visibility(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    owner.post_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    assert "review" not in [s["key"] for s in month(owner, NOV)["steps"]]
    with prod_engine.begin() as conn:
        firm = conn.execute(
            text("INSERT INTO firm (name) VALUES ('大明記帳事務所') RETURNING id")
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO engagement (company_id, firm_id, status, initiated_by, activated_at)"
                " VALUES (:c, :f, 'active', 'company', now())"
            ),
            {"c": company, "f": firm},
        )
    data = month(owner, NOV)
    assert [s["key"] for s in data["steps"]] == ["documents", "review", "numbers", "close"]
    review = step(data, "review")
    assert (review["status"], review["required"]) == ("warn", False)
    assert review["reasons"] == [
        {"text": "還有 1 張傳票等記帳士確認", "link": "/erp/accounting/review"}
    ]
    assert data["ready"] is True
    version = owner.acc_settings()["row_version"]
    res = owner.patch(ACC_SETTINGS, {"require_review_before_close": True}, record_version=version)
    assert res.status_code == 200, res.text
    data = month(owner, NOV)
    review = step(data, "review")
    assert (review["status"], review["required"]) == ("blocked", True)
    assert review["fix"] == {"label": "去確認傳票", "to": "/erp/accounting/review"}
    res = lock(owner, NOV)
    assert error(res) == (409, "close_not_ready")
    assert "還有 1 張傳票等記帳士確認" in res.json()["error"]["message"]


def test_numbers_step_reminders(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    """應收貸方餘額、尾差 150 元、製造費用未分攤 5,000、存貨差 12 元；另外手動完成的成本傳票
    少了直接人工那組分錄（Task 7 M3）時，工費未分攤的檢查會標出來。"""
    owner = acc_owner
    company = setup_books(owner, industry="manufacturing")
    customer = owner.create_customer("好客商行")
    owner.post_voucher("2026-11-02", [("cash", 200000, 0), ("3111", 0, 200000)])
    owner.post_voucher("2026-11-03", [("cash", 2000, 0), ("ar", 0, 2000, customer)])
    owner.post_voucher("2026-11-04", [("rounding", 150, 0), ("cash", 0, 150)])
    owner.post_voucher("2026-11-05", [("5151", 85000, 0), ("cash", 0, 85000)])
    owner.post_voucher("2026-11-06", [("5141", 800, 0), ("cash", 0, 800)])
    ending = {t: {"store": 0, "warehouse": 0} for t in ("finished", "goods", "material", "semi")}
    ending["finished"]["warehouse"] = 8001200
    payload = cost_payload(
        overhead_minor=8000000,
        fg_receipt_by_type=by_type(finished=8000000),
        fg_receipt_minor=8000000,
        ending_inventory=ending,
    )
    _cost_closed(prod_engine, prod_settings, company, payload)

    finished = owner.role_account("inventory_finished")["name"]
    rounding = owner.role_account("rounding")["name"]
    assert _numbers(owner) == [
        "客戶 好客商行 溢付 2,000 元，可轉為預收或退款",
        f"{finished}帳上 80,000 元，成本結算的期末存貨是 80,012 元，差 12 元",
        "本月直接人工記帳 800 元，成本結算只分攤 0 元，差 800 元留在費用中",
        "本月製造費用記帳 85,000 元，成本結算只分攤 80,000 元，差 5,000 元留在費用中",
        f"{rounding}本月累積 150 元，超過 100 元，可能有單據的金額算錯",
    ]
    data = month(owner, NOV)
    numbers = step(data, "numbers")
    assert numbers["status"] == "warn" and numbers["summary"] == "有 5 項提醒，請看看是否需要處理"
    assert step(data, "cost")["status"] == "done"
    assert data["ready"] is True
    assert step(data, "close")["summary"] == "本月營收 0 元、毛利 -5,800 元、淨利 -5,950 元"
    assert lock(owner, NOV).status_code == 200
    with prod_engine.connect() as conn:
        note = conn.execute(
            text("SELECT close_note FROM acc_period WHERE company_id = :c AND period = :p"),
            {"c": company, "p": NOV},
        ).scalar_one()
    assert note.startswith("客戶 好客商行 溢付 2,000 元") and "差 12 元" in note


def test_cash_credit_balance_and_suspense(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    owner.post_voucher("2026-11-04", [("purchase_expense", 300, 0), ("cash", 0, 300)])
    owner.post_voucher("2026-11-06", [("purchase_expense", 50, 0), ("opening_suspense", 0, 50)])
    cash = owner.role_account("cash")["name"]
    suspense = owner.role_account("opening_suspense")["name"]
    assert _numbers(owner) == [
        f"{cash}月底是貸方餘額 300 元（帳上的錢是負的），可能漏記了收款或多記了付款",
        f"{suspense}還有 50 元餘額，請查明後轉到正確的科目",
    ]


def test_labor_only_month_tolerates_one_dollar(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """Task 7 R-M1：只有人工的月份，尾差 1 元可能併入人工科目（未分攤 −1 元），不提醒。"""
    owner = acc_owner
    company = setup_books(owner, industry="manufacturing")
    owner.post_voucher("2026-11-02", [("cash", 1000, 0), ("3111", 0, 1000)])
    owner.post_voucher("2026-11-06", [("5141", 101, 0), ("cash", 0, 101)])
    ending = {t: {"store": 0, "warehouse": 0} for t in ("finished", "goods", "material", "semi")}
    ending["semi"]["warehouse"] = 5050
    ending["finished"]["warehouse"] = 5050
    payload = cost_payload(
        labor_minor=10100,
        fg_receipt_by_type=by_type(semi=5050, finished=5050),
        fg_receipt_minor=10100,
        ending_inventory=ending,
    )
    _cost_closed(prod_engine, prod_settings, company, payload)
    with Session(prod_engine) as db:
        assert conversion.unallocated(db, company, NOV)["labor"] == -1
    assert _numbers(owner) == []


def test_retail_without_inventory_skips_cost_step(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    assert "cost" in [s["key"] for s in month(owner, NOV)["steps"]]
    drop_module(prod_engine, company, "inventory")
    data = month(owner, NOV)
    assert [s["key"] for s in data["steps"]] == ["documents", "numbers", "close"]
    assert all(s["status_label"] for s in data["steps"])
    assert lock(owner, NOV).status_code == 200


def test_close_progress(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    owner.draft_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    with Session(prod_engine) as db:
        assert closing_month.close_progress(db, uuid.UUID(company)) == {
            "last_locked": None,
            "next": NOV,
            "step": 1,
            "steps_total": 3,
        }


def test_generic_cost_summary_when_parts_net_zero():
    """Task 7 R-M2：出貨的商品成本與銷貨退回的原料成本互相抵銷時，摘要用通用的句子。"""
    zeros = by_type()
    out = run(
        cost_payload(
            cogs={"shipment": by_type(goods=1000), "store_sale": zeros},
            sales_returns=by_type(material=1000),
        )
    )
    assert out.lines
    assert out.summary == f"11 月成本結算：{cost_rules.GENERIC_SUMMARY}"
