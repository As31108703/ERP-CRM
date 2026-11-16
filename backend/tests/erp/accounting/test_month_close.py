"""月結、鎖定與重新開啟（Task 13，細部設計 §5.9）。"""

import uuid
from collections.abc import Callable
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.accounting import api as acc_api
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.closing import preconditions
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.costing import hooks as costing_hooks
from tests.erp.accounting.closing_helpers import (
    CLOSING,
    DEC,
    JAN,
    NOV,
    drop_module,
    listing,
    lock,
    locked_day,
    month,
    pin_clock,
    rename,
    reopen,
    setup_books,
    step,
)
from tests.erp.accounting.helpers import (
    ACC_SETTINGS,
    POSTING,
    AccUser,
    consume_all,
    emit_test_event,
    posting_logs,
)
from tests.erp.helpers import SHIPMENTS, add_member
from tests.prod_helpers import error

NOV5 = date(2026, 11, 5)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)


RECEIPT_EVENT = "purchasing.receipt_posted"


def _receipt_payload(supplier: str) -> dict:
    return {
        "supplier_id": supplier,
        "payment_terms": {"kind": "cash", "terms_days": 0},
        "net_by_tax": {"taxable": 1000, "zero_rated": 0, "exempt": 0},
        "tax": 50,
        "total": 1050,
        "supplier_invoice_no": None,
        "lines": [{"item_type": "goods", "net": 1000}],
    }


def _emit_receipt(engine: Engine, settings: Settings, company: str, supplier: str, no: str) -> int:
    return emit_test_event(
        engine,
        settings,
        company,
        RECEIPT_EVENT,
        _receipt_payload(supplier),
        doc=("pur_receipt", str(uuid.uuid4()), no),
        occurred_on=NOV5,
    )


def _period_row(engine: Engine, company: str, period: str) -> AccPeriodRow:
    with Session(engine) as db:
        row = db.get(AccPeriodRow, {"company_id": uuid.UUID(company), "period": period})
        assert row is not None
        return row


def _close_cost(owner: AccUser, engine: Engine, settings: Settings, period: str = NOV) -> None:
    res = owner.close_month(period, acknowledge_drafts=True)
    assert res.status_code == 200, res.text
    consume_all(engine, settings)


def test_full_close_and_messages(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    """情境第 6 步：有 2 筆入帳失敗、成本還沒結算 → 不能結帳；處理後可以結帳。"""
    owner = acc_owner
    company = setup_books(owner)
    supplier = owner.supplier("大同茶行")
    with prod_engine.begin() as conn:
        goods = conn.exec_driver_sql(
            "DELETE FROM acc_account_role WHERE company_id = %(c)s AND role = 'inventory_goods'"
            " RETURNING account_id",
            {"c": company},
        ).scalar_one()
    events = [
        _emit_receipt(prod_engine, prod_settings, company, supplier, f"GR-202611-000{n}")
        for n in (1, 2)
    ]
    consume_all(prod_engine, prod_settings)
    assert [posting_logs(prod_engine, e)[0]["status"] for e in events] == ["failed", "failed"]

    data = month(owner, NOV)
    assert data["period"] == NOV and data["period_label"] == "2026 年 11 月"
    assert (data["status"], data["status_label"]) == ("open", "還沒結帳")
    assert data["ready"] is False
    assert [s["key"] for s in data["steps"]] == ["documents", "cost", "numbers", "close"]
    documents = step(data, "documents")
    assert documents["status"] == "blocked" and documents["status_label"]
    assert documents["reasons"] == [
        {"text": "還有 2 筆入帳失敗", "link": "/erp/accounting/posting-pending"}
    ]
    assert documents["fix"] == {"label": "去入帳待處理", "to": "/erp/accounting/posting-pending"}
    assert step(data, "cost")["status"] == "blocked"
    [action] = data["actions"]
    assert action["verb"] == "lock" and action["label"] == "結帳"
    assert action["hint"] == "還不能結帳：還有 2 筆入帳失敗、成本還沒結算"

    res = lock(owner, NOV)
    assert error(res) == (409, "close_not_ready")
    body = res.json()["error"]
    assert body["message"] == "11 月還不能結帳：還有 2 筆入帳失敗、成本還沒結算。"
    reasons = body["detail"]["reasons"]
    assert len(reasons) == 2 and all(r["link"] for r in reasons)
    assert reasons[1] == {"text": "成本還沒結算", "link": "/erp/costing/close"}

    # 補回科目、重新入帳，結算成本
    with prod_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO acc_account_role (company_id, role, account_id, updated_at)"
            " VALUES (%(c)s, 'inventory_goods', %(a)s, now())",
            {"c": company, "a": goods},
        )
    for event in events:
        res = owner.post(f"{POSTING}/retry", {"event_id": event, "post_to": "original"})
        assert res.status_code == 200, res.text
    _close_cost(owner, prod_engine, prod_settings)
    data = month(owner, NOV)
    assert data["ready"] is True
    assert "hint" not in data["actions"][0]
    assert step(data, "close")["summary"].startswith("本月營收 0 元")

    res = lock(owner, NOV)
    assert res.status_code == 200, res.text
    assert res.json()["result"] == NOV
    row = _period_row(prod_engine, company, NOV)
    assert row.status == "locked" and row.locked_by_role == "owner"
    assert row.locked_by_label is not None and row.locked_by_label.startswith("老闆 ")
    data = month(owner, NOV)
    assert (data["status"], data["status_label"]) == ("locked", "已結帳")
    assert data["locked_by_label"] == row.locked_by_label
    assert data["locked_at"].endswith("Z") and data["ready"] is False
    assert step(data, "close")["status"] == "done"
    # 已結帳：沒有結帳按鈕；老闆可以重新開啟最近一個已結帳的月份；不能再勾選
    assert data["actions"] == [{"verb": "reopen", "label": "重新開啟"}]
    assert error(lock(owner, NOV)) == (409, "period_locked")


def test_locked_month_blocks_sp2_and_event_goes_pending(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, prod_settings: Settings
):
    """Review Focus 2：記帳士結了 11 月之後，作廢 11 月出貨單 409；11 月的事件進待處理，
    改記在第一個未結帳的月份。"""
    app = make_prod_client()
    owner = AccUser(app.app, prod_engine, "owner@example.com")
    company = owner.books("2026-10-01")
    bookkeeper = AccUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")
    rename(prod_engine, bookkeeper, "王小明")
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("好客商行")
    owner.stock(item, owner.main_warehouse(), "10")
    assert owner.save_opening([("cash", 1000, 0), ("3111", 0, 1000)]).status_code == 200
    assert owner.post_opening().status_code == 200
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "2"}])
    shipment = owner.create_doc(
        SHIPMENTS, {"source_kind": "sal_order", "source_id": so, "doc_date": "2026-11-05"}
    )
    assert owner.verb(SHIPMENTS, shipment, "post").status_code == 200
    consume_all(prod_engine, prod_settings)
    for period in ("202610", NOV):
        _close_cost(owner, prod_engine, prod_settings, period)
        res = lock(bookkeeper, period)
        assert res.status_code == 200, res.text
    assert _period_row(prod_engine, company, NOV).locked_by_label == "記帳士 王小明"
    [row] = [r for r in listing(owner) if r["period"] == NOV]
    assert row["locked_by_label"] == "記帳士 王小明" and row["status_label"] == "已結帳"

    res = owner.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert error(res) == (409, "period_locked")
    assert res.json()["error"]["message"] == (
        f"11 月已經結帳（記帳士 王小明，{locked_day(owner, NOV)}）。"
        "要補 11 月的單據，請聯絡記帳士重新開啟 11 月"
    )
    supplier = owner.supplier("大同茶行")
    event = _emit_receipt(prod_engine, prod_settings, company, supplier, "GR-202611-0009")
    consume_all(prod_engine, prod_settings)
    [log] = posting_logs(prod_engine, event)
    assert (log["status"], log["code"]) == ("failed", "period_locked")
    res = owner.post(f"{POSTING}/retry", {"event_id": event, "post_to": "first_open"})
    assert res.status_code == 200, res.text
    voucher = owner.voucher(res.json()["result"])
    assert voucher["voucher_date"] == "2026-12-01"
    assert "原日期 11/" in voucher["summary"]


def test_order_and_reopen_rules(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, prod_settings: Settings
):
    app = make_prod_client()
    owner = AccUser(app.app, prod_engine, "owner@example.com")
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    accountant = AccUser(app.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    bookkeeper = AccUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")

    # 不認得的月份
    assert error(owner.get(f"{CLOSING}/202610")) == (404, "record_missing")
    assert error(owner.get(f"{CLOSING}/2026-1")) == (404, "record_missing")
    # 12 月要等 11 月結帳
    data = month(owner, DEC)
    close = step(data, "close")
    assert close["status"] == "blocked"
    assert close["reasons"] == [
        {"text": "11 月還沒結帳，要先結 11 月", "link": "/erp/accounting/closing/202611"}
    ]
    res = lock(owner, DEC)
    assert error(res) == (409, "close_not_ready")
    assert res.json()["error"]["message"] == "12 月還不能結帳：11 月還沒結帳，要先結 11 月。"
    assert lock(accountant, NOV).status_code == 200
    assert _period_row(prod_engine, company, NOV).locked_by_role == "accountant"
    assert lock(owner, DEC).status_code == 200
    assert [r["period"] for r in listing(owner)][:3] == [JAN, DEC, NOV]
    # 1 月還沒結束（現在是 2027-01-10）、2 月更不行
    jan = month(owner, JAN)
    assert jan["ready"] is False
    # 本月還沒結束是正常的等待：第 8 步顯示「還沒做」不是紅色的錯誤，但原因照列、仍擋下結帳
    # （T13 R1-m1）
    jan_close = step(jan, "close")
    assert jan_close["status"] == "todo"
    assert [r["text"] for r in jan_close["reasons"]] == ["1 月還沒結束，2 月 1 日起才能結帳"]
    assert jan["actions"][0]["hint"] == "還不能結帳：1 月還沒結束，2 月 1 日起才能結帳"
    res = lock(owner, JAN)
    assert error(res) == (409, "close_not_ready")
    assert res.json()["error"]["message"] == "1 月還不能結帳：1 月還沒結束，2 月 1 日起才能結帳。"
    res = lock(owner, "202702")
    assert error(res) == (409, "close_not_ready")
    assert "2 月還沒結束" in res.json()["error"]["message"]

    # 只能重開最近一個已結帳的月份
    assert "actions" in month(owner, NOV) and month(owner, NOV)["actions"] == []
    res = reopen(bookkeeper, NOV)
    assert error(res) == (409, "reopen_not_latest")
    # 會計不能重開
    assert month(accountant, DEC)["actions"] == []
    assert error(reopen(accountant, DEC)) == (403, "permission_denied")
    assert error(reopen(bookkeeper, DEC, "   ")) == (422, "reason_required")

    prompt = "我知道 401 已經申報，重開後的變動可能需要更正申報"

    def filed(_db: Session, _company: uuid.UUID, period: str) -> str | None:
        return prompt if period == DEC else None

    closing_month.register_reopen_check(filed)
    try:
        assert month(bookkeeper, DEC)["actions"] == [{"verb": "reopen", "label": "重新開啟"}]
        res = reopen(bookkeeper, DEC)
        assert error(res) == (409, "vat_filed_ack_required")
        assert res.json()["error"]["message"] == prompt
        assert reopen(bookkeeper, DEC, ack=True).status_code == 200
    finally:
        closing_month.unregister_reopen_check(filed)
    row = _period_row(prod_engine, company, DEC)
    assert (row.status, row.reopen_count, row.locked_by_label) == ("open", 1, None)
    # 重開 12 月之後，11 月成為最近一個已結帳的月份
    assert reopen(bookkeeper, NOV).status_code == 200
    assert _period_row(prod_engine, company, NOV).status == "open"


def test_preconditions_hook(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    assert month(owner, NOV)["ready"] is True

    def opening_done(_db: Session, _company: uuid.UUID, _period: str) -> list[str]:
        return ["開帳月尚未完成開帳"]

    preconditions.register("test", opening_done)
    try:
        documents = step(month(owner, NOV), "documents")
        assert documents["status"] == "blocked"
        assert documents["reasons"] == [{"text": "開帳月尚未完成開帳", "link": None}]
        res = lock(owner, NOV)
        assert error(res) == (409, "close_not_ready")
        assert res.json()["error"]["detail"]["reasons"] == [
            {"text": "開帳月尚未完成開帳", "link": None}
        ]
    finally:
        preconditions.unregister("test")
    assert lock(owner, NOV).status_code == 200


def test_cost_reopen_blocked_when_locked(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    setup_books(owner)
    _close_cost(owner, prod_engine, prod_settings)
    assert lock(owner, NOV).status_code == 200
    # 成本重新開啟以共享鎖讀總帳期間（與月結互斥），訊息說要找誰重開
    assert costing_hooks._period_locked is acc_api.period_locked_for_command
    res = owner.reopen_month(NOV)
    assert error(res) == (409, "period_locked")
    assert res.json()["error"]["message"].endswith("要重新開啟，請先請老闆重新開啟 11 月的帳")


def test_cost_reopen_hook_skips_companies_without_accounting(
    acc_owner: AccUser, prod_engine: Engine
):
    """成本重開的掛鉤：沒有啟用會計的公司直接回 False，不建立期間列（T13 R1-m2）。"""
    company = setup_books(acc_owner)
    drop_module(prod_engine, company, "accounting")
    cid = uuid.UUID(company)
    with Session(prod_engine) as db:
        assert acc_api.period_locked_for_command(db, cid, "202605") is False
        db.commit()
    with Session(prod_engine) as db:
        assert db.get(AccPeriodRow, {"company_id": cid, "period": "202605"}) is None


def test_opening_month_needs_opening(acc_owner: AccUser, prod_engine: Engine):
    """Task 5：開帳月的期初餘額還沒過帳（也沒選「沒有期初餘額」）時不能結帳。"""
    owner = acc_owner
    company = owner.books("2026-11-01")
    drop_module(prod_engine, company, "inventory")
    documents = step(month(owner, NOV), "documents")
    assert documents["status"] == "blocked"
    assert documents["fix"] == {"label": "去期初餘額", "to": "/erp/accounting/opening"}
    assert error(lock(owner, NOV)) == (409, "close_not_ready")


def test_adjustment_period_is_year_close(acc_owner: AccUser, prod_engine: Engine):
    """決算調整期由年結鎖定：月結頁讀得到狀態，但沒有步驟與按鈕；命令 409。"""
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    data = month(owner, "202613")
    assert (data["period_label"], data["steps"], data["actions"], data["ready"]) == (
        "2026 年決算調整期",
        [],
        [],
        False,
    )
    assert error(lock(owner, "202613")) == (409, "adjustment_period")
    assert error(owner.get(f"{CLOSING}/202513")) == (404, "record_missing")


def test_fiscal_year_from_july_orders_adjustment_period(acc_owner: AccUser, prod_engine: Engine):
    """會計年度 7 月制：2027 年度的決算調整期 202713 排在 202706 之後、202707 之前（不是字串
    順序）。清單依期間順序排列；最近一個已結帳的期間是 202707，所以只有它能重新開啟。"""
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    version = owner.acc_settings()["row_version"]
    res = owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=version)
    assert res.status_code == 200, res.text
    for period in ("202706", "202713", "202707"):
        owner.lock_period(period, label="老闆 陳大文", role="owner")
    periods_listed = [r["period"] for r in listing(owner)]
    assert periods_listed[:3] == ["202707", "202713", "202706"]
    with Session(prod_engine) as db:
        assert closing_month.latest_locked(db, uuid.UUID(company)) == "202707"
    assert month(owner, "202707")["actions"] == [{"verb": "reopen", "label": "重新開啟"}]
    assert month(owner, "202706")["actions"] == []
    assert error(reopen(owner, "202706")) == (409, "reopen_not_latest")


def test_lock_audit_keeps_close_note(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    owner.post_voucher("2026-11-04", [("purchase_expense", 300, 0), ("cash", 0, 300)])
    assert lock(owner, NOV).status_code == 200
    with prod_engine.connect() as conn:
        changes = conn.execute(
            text(
                "SELECT changes FROM audit_log WHERE target_kind = 'acc_period'"
                " AND target_id = :p ORDER BY id DESC LIMIT 1"
            ),
            {"p": NOV},
        ).scalar_one()
    assert "貸方餘額 300 元" in changes["close_note"]["to"]
    # 已結帳的月份：步驟都顯示完成，結帳那一步附上結帳時的提醒
    data = month(owner, NOV)
    assert all(s["status"] == "done" and s["reasons"] == [] for s in data["steps"])
    assert "結帳時仍有的提醒：" in step(data, "close")["summary"]
