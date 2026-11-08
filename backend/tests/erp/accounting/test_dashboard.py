"""老闆看板（Task 12）：每個數字一句白話，沒有權限看的數字不出現。

看板以今天（台北時間）的月份計算，所以資料用相對於今天的日期。"""

from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.erp.accounting.ledger import dashboard
from src.modules.erp.costing import api as costing_api
from tests.erp.accounting.helpers import AccUser
from tests.erp.accounting.ledger_helpers import DASHBOARD
from tests.erp.helpers import add_member


def _months() -> tuple[date, date, str]:
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    this_month = today.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    return last_month, this_month, this_month.strftime("%Y%m")


def test_dashboard_sentences_and_roles(
    erp_app: TestClient, prod_engine: Engine, acc_owner: AccUser, monkeypatch
):
    last_month, this_month, yyyymm = _months()
    company = acc_owner.books(opening=last_month.isoformat())
    customer = acc_owner.create_customer("好客商行")
    supplier = acc_owner.supplier("大同茶行")
    first = this_month.isoformat()
    acc_owner.post_voucher(
        last_month.isoformat(), [("cash", 200000, 0), ("3111", 0, 200000)], "股東投入"
    )
    acc_owner.post_voucher(first, [("cash", 50000, 0), ("sales_revenue", 0, 50000)], "門市銷貨")
    acc_owner.post_voucher(first, [("cogs", 30000, 0), ("cash", 0, 30000)], "銷貨成本")
    # 應收：上個月的 5,000 已過約定付款日；本月的 118,000 還沒到
    acc_owner.receivable(
        customer,
        5000,
        date=last_month.isoformat(),
        due=(last_month + timedelta(days=9)).isoformat(),
    )
    acc_owner.receivable(customer, 118000, date=first, due="2099-12-31")
    acc_owner.payable(supplier, 8000, date=first, due=first)
    acc_owner.payable(supplier, 2000, date=first, due="2099-12-31")

    data = acc_owner.ok(acc_owner.get(DASHBOARD))
    assert set(data) == {
        "revenue_month",
        "gross_margin",
        "cash_and_bank",
        "receivable",
        "payable",
        "sentences",
        "labels",
    }
    assert data["revenue_month"] == 50000 + 118000
    # 毛利＝營收減營業成本（銷貨成本 30,000，應付帶入的進貨費用 10,000）
    assert data["gross_margin"] == {"amount": 50000 + 118000 - 30000 - 10000, "final": False}
    assert data["cash_and_bank"] == 200000 + 50000 - 30000
    assert data["receivable"] == {"total": 123000, "overdue": 5000}
    assert data["payable"] == {"total": 10000, "due_30": 8000}
    assert set(data["sentences"]) == set(dashboard.KEYS) == set(data["labels"])
    assert data["sentences"]["receivable"] == (
        "客戶還欠我們 123,000 元，其中 5,000 元已經過了約定付款日"
    )
    assert data["sentences"]["gross_margin"] == "成本還沒結算，毛利是暫估"
    assert "220,000" in data["sentences"]["cash_and_bank"]
    assert data["labels"]["revenue_month"] == "本月營收"

    # 本月成本結算後毛利不是暫估（成本結算狀態取自 costing.api.period_status）
    asked: list[str] = []

    def closed(_db: object, _company: object, month: str) -> str:
        asked.append(month)
        return costing_api.CLOSED

    monkeypatch.setattr(costing_api, "period_status", closed)
    data = acc_owner.ok(acc_owner.get(DASHBOARD))
    assert asked == [yyyymm]
    assert data["gross_margin"]["final"] is True
    assert data["sentences"]["gross_margin"] == "這個月扣掉賣出的貨的成本，賺了 128,000 元毛利"

    # 業務（arap:read，沒有 accounting:read、purchasing:read）只有應收
    sales = AccUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    data = sales.ok(sales.get(DASHBOARD))
    assert set(data) == {"receivable", "sentences", "labels"}
    assert set(data["sentences"]) == set(data["labels"]) == {"receivable"}
    # 倉管沒有 arap:read
    warehouse = AccUser(erp_app.app, prod_engine, "warehouse@example.com")
    add_member(prod_engine, warehouse, company, "warehouse")
    assert warehouse.get(DASHBOARD).status_code == 403
    # 業務也不能讀帳簿與報表（accounting:read）
    assert (
        sales.get(f"{DASHBOARD.rsplit('/', 1)[0]}/reports/balance-sheet?as_of=202611").status_code
        == 403
    )
