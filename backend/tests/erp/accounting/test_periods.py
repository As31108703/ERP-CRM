"""總帳期間鎖定（Task 4）：鎖定的月份擋傳票與子專案 2 的單據、訊息、成本結算的掛鉤，以及傳票
不受成本結算（period_closed）影響、受開帳日限制。"""

import uuid
from datetime import date

from sqlalchemy import Engine
from sqlmodel import Session

from src.modules.erp.accounting import api
from src.modules.erp.accounting.recon import fees
from src.modules.erp.accounting.voucher import messages, periods
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.costing import hooks as costing_hooks
from tests.erp.accounting.helpers import ACC_SETTINGS, VOUCHERS, AccUser
from tests.erp.helpers import TRANSFERS
from tests.prod_helpers import error

LINES = [("cash", 100, 0), ("sales_revenue", 0, 100)]


def test_lock_blocks_and_messages(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    acc_owner.lock_period("202611")
    res = acc_owner.try_post_voucher("2026-11-05", LINES)
    assert error(res) == (409, "period_locked")
    assert res.json()["error"]["message"] == (
        "11 月已經結帳（記帳士 王小明，12/05）。要補記 11 月的傳票，請先請他重新開啟 11 月；"
        "或把這張傳票的日期改到 12 月"
    )
    cid = uuid.UUID(company)
    with Session(prod_engine) as db:
        assert api.period_locked(db, cid, "202611") is True
        assert api.period_locked(db, cid, "202612") is False
        assert api.locked_message(db, cid, "202611") == (
            "11 月已經結帳（記帳士 王小明，12/05）。要補 11 月的單據，請聯絡記帳士重新開啟 11 月"
        )
        assert costing_hooks.period_locked(db, cid, "202611") is True
        assert periods.first_open_period(db, cid) == "202610"
    # 12 月可以
    acc_owner.post_voucher("2026-12-01", LINES)
    # 鎖定者不是記帳士：請使用者聯絡老闆；跨年的月份帶年份
    acc_owner.lock_period("202612", label="老闆 陳大華", role="owner")
    with Session(prod_engine) as db:
        assert api.locked_message(db, cid, "202612").endswith("請聯絡老闆重新開啟 12 月")
        row = db.get(AccPeriodRow, {"company_id": cid, "period": "202612"})
        assert row is not None
        assert messages.voucher_locked(row, "202701").endswith("改到 2027 年 1 月")


def test_sp2_doc_blocked_by_date_guard(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.books()
    main = acc_owner.main_warehouse()
    store = acc_owner.warehouse("中山店", kind="store")
    item = acc_owner.item("茉莉綠茶")
    acc_owner.lock_period("202611")
    body = {
        "doc_date": "2026-11-20",
        "from_warehouse_id": main,
        "to_warehouse_id": store,
        "lines": [{"item_id": item, "qty": "1"}],
    }
    res = acc_owner.post(TRANSFERS, body)
    assert error(res) == (409, "period_locked")
    with Session(prod_engine) as db:
        expected = api.locked_message(db, uuid.UUID(company), "202611")
    assert res.json()["error"]["message"] == expected
    res = acc_owner.post(TRANSFERS, {**body, "doc_date": "2026-12-01"})
    assert res.status_code == 200, res.text


def test_voucher_ignores_cost_closed_month(acc_owner: AccUser):
    acc_owner.books()
    for month in ("202610", "202611"):
        res = acc_owner.close_month(month)
        assert res.status_code == 200, res.text
    # 成本已結算的月份仍可以記傳票（月底的成本傳票也落在這個月）
    acc_owner.post_voucher("2026-11-05", LINES)
    # 開帳日之前不行
    body = acc_owner.voucher_body("2026-09-30", LINES)
    assert error(acc_owner.post(VOUCHERS, body)) == (409, "before_opening")
    # 總帳鎖定的月份不能重新開啟成本
    acc_owner.lock_period("202611")
    assert error(acc_owner.reopen_month("202611")) == (409, "period_locked")


def test_period_helpers():
    assert periods.period_of(date(2026, 11, 30)) == "202611"
    assert periods.next_period("202612") == "202701"
    assert periods.next_period("202613") == "202701"
    assert messages.month_label("202613") == "2026 年決算調整期"


def test_first_open_after_adjustment_period_follows_fiscal_year(
    acc_owner: AccUser, prod_engine: Engine
):
    """7 月制：2026 年度的決算調整期 202613 之後是 202607，不是 202701（final review I-1）。"""
    company = acc_owner.books(opening="2025-08-01")
    version = acc_owner.acc_settings()["row_version"]
    res = acc_owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=version)
    assert res.status_code == 200, res.text
    acc_owner.post_voucher("2026-06-30", LINES, "年底調整", period="202613")
    cid = uuid.UUID(company)
    cash = uuid.UUID(acc_owner.acc_account_id("cash"))
    with Session(prod_engine) as db:
        # 撥款月結的「月底餘額」（含之前的決算調整期）
        assert fees.balance(db, cid, cash, "202609") == 100
        assert fees.balance(db, cid, cash, "202606") == 0
        assert fees.balance(db, cid, cash) == 100
    for period in ("202606", "202613"):
        acc_owner.lock_period(period)
    body = {**acc_owner.voucher_body("2026-06-30", LINES), "period": "202613"}
    voucher_id = acc_owner.create_doc(VOUCHERS, body)
    res = acc_owner.post(f"{VOUCHERS}/{voucher_id}/post", {})
    assert error(res) == (409, "period_locked")
    assert res.json()["error"]["detail"]["first_open_period"] == "202607"
    with Session(prod_engine) as db:
        assert periods.first_open_period(db, cid, after="202613") == "202607"
        assert periods.month_after(db, cid, "202613") == "202607"
        assert periods.month_after(db, cid, "202606") == "202607"
        # 202607 也鎖定時往後找
        acc_owner.lock_period("202607")
        assert periods.first_open_period(db, cid, after="202613") == "202608"
