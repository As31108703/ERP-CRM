"""訂閱費帳單、營運公司的出貨與電子發票、收款沖銷（子專案 6 Task 9）。

營運公司是一家真的正式公司（先在沒有設定營運公司的雲端 app 建立，啟用電子發票的模擬加值中心），
之後的雲端 app 才以它的 id 設定 `APP__BILLING__OPERATOR_COMPANY_ID`（preflight R-6）。電子發票
一律走模擬加值中心（`tests.erp.einvoice.conftest` 的 fixture），不連外。
"""

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.billing import (
    bills,
    cancel,
    issue,
    limits_source,
    platform_api,
    settlement,
    subscription,
    tick,
)
from src.modules.erp.accounting.voucher import open_items
from src.platform import events, jobs
from tests.erp.accounting.helpers import consume_all
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import ITEMS, erp_ctx
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser, seed_plans
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, error

TAIPEI = clock.TAIPEI
CUSTOMER_TAX_ID = "12345675"
OPERATOR_TAX_ID = TAX_IDS[1]
BANK = "台灣銀行 營業部 000-123-456789（戶名：星軌科技股份有限公司）"
CHOOSE = "/api/v1/billing/choose-plan"
BILLS = "/api/v1/billing/bills"
STANDARD_YEARLY = {"plan_code": "standard", "cycle": "yearly", "extra_seats": 0}


@pytest.fixture(autouse=True)
def _billing(prod_engine: Engine) -> Iterator[None]:
    """`billing` 的限制來源、換期的「已付」查詢與種子方案（標準方案年費 12,000 元）。"""
    saved = list(subscription._PAID_CHECK)
    limits_source.install()
    bills.install()
    seed_plans(prod_engine)
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE billing_plan SET yearly_price = 12000, monthly_price = 1000, "
                "extra_seat_yearly_price = 1200, extra_seat_monthly_price = 100 "
                "WHERE code IN ('standard', 'advanced')"
            )
        )
    yield
    subscription._PAID_CHECK[:] = saved


@pytest.fixture
def operator(make_prod_client: Callable[..., TestClient], prod_engine: Engine) -> EinvUser:
    """營運公司：建立時還沒有設定營運公司（不進入試用），電子發票以模擬加值中心啟用。"""
    client = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    user = EinvUser(client.app, prod_engine, "ops@example.com")
    user.ready_einvoice(tax_id=OPERATOR_TAX_ID)
    return user


@pytest.fixture
def cloud(make_prod_client: Callable[..., TestClient], operator: EinvUser) -> TestClient:
    return make_prod_client(
        deployment="cloud",
        mail=CLOUD_MAIL,
        public_url=SITE,
        billing={"operator_company_id": operator.company_id, "bank_instructions": BANK},
    )


@pytest.fixture
def boss(cloud: TestClient, prod_engine: Engine) -> LaunchUser:
    return LaunchUser(cloud.app, prod_engine, "boss@example.com")


class platform_session:  # noqa: N801  （與 `with Session(...)` 同樣的用法）
    """平台後台的交易：結束時提交（例外時回滾）。"""

    def __init__(self, engine: Engine) -> None:
        self._session = Session(engine)

    def __enter__(self) -> Any:
        return self._session

    def __exit__(self, exc_type: object, *_: object) -> None:
        if exc_type is None:
            self._session.commit()
        else:
            self._session.rollback()
        self._session.close()


def _settings(client: TestClient) -> Settings:
    return client.app.state.settings  # type: ignore[attr-defined]


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _set_sub(engine: Engine, company: str, **fields: Any) -> None:
    assignments = ", ".join(f"{k} = :{k}" for k in fields)
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE billing_subscription SET {assignments} WHERE company_id = :c"),
            {"c": company, **fields},
        )


def _sub(engine: Engine, company: str) -> dict[str, Any]:
    [row] = _rows(engine, "SELECT * FROM billing_subscription WHERE company_id = :c", c=company)
    return row


def _bills(engine: Engine, company: str) -> list[dict[str, Any]]:
    return _rows(
        engine, "SELECT * FROM billing_bill WHERE company_id = :c ORDER BY issued_at", c=company
    )


def _customer_company(boss: LaunchUser, tax_id: str = CUSTOMER_TAX_ID) -> str:
    return boss.create_company(tax_id, name="好客商行")


def _issue(cloud: TestClient, engine: Engine) -> int:
    return run_due_once(engine, _settings(cloud), kind=subscription.ISSUE_BILL)


def _today() -> date:
    return clock.utcnow().astimezone(TAIPEI).date()


def _one_year(day: date) -> date:
    return day.replace(year=day.year + 1)


def _settle(operator: EinvUser, engine: Engine, settings: Settings, bill: dict[str, Any]) -> int:
    """營運公司以子專案 3 收款沖銷出貨單的應收（入帳後收款傳票，再沖帳），回傳配對 id。"""
    consume_all(engine, settings)
    [ar] = _rows(
        engine,
        "SELECT * FROM acc_open_item WHERE company_id = :c AND doc_id = :d",
        c=operator.company_id,
        d=bill["operator_sales_doc_id"],
    )
    assert (ar["side"], ar["dc"], ar["amount"]) == ("receivable", "debit", bill["total"])
    receipt = operator.post_voucher(
        _today().isoformat(),
        [("cash", bill["total"], 0), ("ar", 0, bill["total"], str(ar["party_id"]))],
    )
    [credit] = _rows(
        engine,
        "SELECT i.* FROM acc_open_item i JOIN acc_voucher_line l "
        "ON l.company_id = i.company_id AND l.id = i.origin_voucher_line_id "
        "WHERE l.voucher_id = :v",
        v=receipt,
    )
    assert operator.company_id is not None
    with erp_ctx(engine, settings, operator.company_id) as ctx:
        return open_items.match(
            ctx, ar["id"], credit["id"], bill["total"], source_kind="test", source_id=receipt
        )


def _tick_at(cloud: TestClient, engine: Engine, now: datetime) -> None:
    job = jobs.JobContext(
        engine=engine,
        settings=_settings(cloud),
        job=jobs.JobRow(
            id=0, kind=tick.TICK_KIND, company_id=None, payload={}, run_after=now, created_at=now
        ),
        now=now,
    )
    tick.run(job, now)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), TAIPEI)


def _active_until(engine: Engine, company: str, end_day: date, **fields: Any) -> datetime:
    """付費中、本期到 `end_day`（台北午夜）的訂閱，回傳本期結束的時刻。"""
    end = _midnight(end_day).astimezone(UTC)
    fields = {"plan_code": "standard", "cycle": "monthly", **fields}
    _set_sub(
        engine,
        company,
        status="active",
        current_period_start=None,
        current_period_end=end,
        **fields,
    )
    return end


def _watch(cloud: TestClient, engine: Engine) -> int:
    """沖帳讀取方處理完所有事件，再執行排入的 `billing.mark_paid`，回傳執行的工作數。"""
    settings = _settings(cloud)
    while events.consume(engine, settlement.CONSUMER, settings=settings) > 0:
        pass
    done = 0
    while run_due_once(engine, settings, kind=settlement.MARK_PAID):
        done += 1
    return done


# --- 開立 ------------------------------------------------------------------------------


def test_issue_bill_creates_operator_order_shipment_and_invoice_request(
    boss: LaunchUser,
    operator: EinvUser,
    cloud: TestClient,
    prod_engine: Engine,
    outbox: list[dict[str, str]],
) -> None:
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    op = operator.company_id

    # 營運公司的 crm 客戶：統一編號相同、名稱與發票抬頭＝客戶公司名稱
    [customer] = _rows(
        prod_engine,
        "SELECT r.id, r.name, p.tax_id, p.invoice_title FROM crm_record r "
        "JOIN party_trade_profile p ON p.company_id = r.workspace_id AND p.party_id = r.id "
        "WHERE r.workspace_id = :c AND r.collection = 'customers'",
        c=op,
    )
    assert (customer["name"], customer["tax_id"], customer["invoice_title"]) == (
        "好客商行",
        CUSTOMER_TAX_ID,
        "好客商行",
    )
    [item] = _rows(
        prod_engine,
        "SELECT code, name, item_type, tax_type FROM inv_item "
        "WHERE workspace_id = :c AND code LIKE 'PLAN-%'",
        c=op,
    )
    assert item == {
        "code": "PLAN-standard-yearly",
        "name": "星軌 ERP 標準方案（年繳）",
        "item_type": "service",
        "tax_type": "taxable",
    }
    [order] = _rows(prod_engine, "SELECT * FROM sal_order WHERE workspace_id = :c", c=op)
    assert order["customer_id"] == customer["id"] and order["status"] != "draft"
    assert order["price_includes_tax"] is False
    [shipment] = _rows(prod_engine, "SELECT * FROM sal_shipment WHERE workspace_id = :c", c=op)
    assert shipment["status"] == "posted" and shipment["order_id"] == order["id"]
    [request] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE company_id = :c", c=op)
    assert (request["kind"], request["source_kind"], request["source_id"]) == (
        "sale",
        "shipment",
        shipment["id"],
    )
    content = request["content"]
    assert (content["buyer_tax_id"], content["buyer_name"]) == (CUSTOMER_TAX_ID, "好客商行")
    assert content["buyer_email"] == "boss@example.com"
    assert (request["content"]["net"], request["content"]["tax"]) == (12000, 600)

    [bill] = _bills(prod_engine, company)
    today = _today()
    assert (bill["amount_net"], bill["tax"], bill["total"]) == (12000, 600, 12600)
    assert (bill["status"], bill["plan_code"], bill["cycle"]) == ("open", "standard", "yearly")
    assert (bill["period_start"], bill["due_date"]) == (today, today)
    assert bill["period_end"] == _one_year(today)
    assert bill["lines"] == [
        {"label": "星軌 ERP 標準方案（年繳）", "qty": 1, "unit_price": 12000, "amount": 12000}
    ]
    assert (bill["operator_order_id"], bill["operator_sales_doc_id"]) == (
        order["id"],
        shipment["id"],
    )
    # 帳單金額與出貨單相同
    sums = _rows(
        prod_engine,
        "SELECT sum(net_amount) AS net, sum(tax_amount) AS tax FROM sal_shipment_line "
        "WHERE workspace_id = :c AND doc_id = :d",
        c=op,
        d=shipment["id"],
    )[0]
    assert (sums["net"], sums["tax"]) == (bill["amount_net"], bill["tax"])
    audit = "SELECT detail FROM platform_audit_log WHERE action = 'billing.bill_issued'"
    assert _scalar(prod_engine, audit)["total"] == 12600

    # 客戶公司的 owner 收到帳單信（金額、繳費方式、到期日）
    [mail] = [m for m in outbox if "帳單已開立" in m["subject"]]
    assert mail["to"] == "boss@example.com"
    assert mail["subject"] == "【星軌 ERP】帳單已開立：標準方案（年繳）12,600 元"
    assert "合計 12,600 元" in mail["body"] and BANK in mail["body"]
    assert f"繳費期限：{today:%Y/%m/%d}" in mail["body"]

    # 試用中付款之前仍是試用；有待付款的帳單時不能再選方案（I-1）
    assert _sub(prod_engine, company)["status"] == "trialing"
    res = boss.post(CHOOSE, STANDARD_YEARLY)
    assert error(res) == (409, "bill_open")
    assert res.json()["error"]["message"] == subscription.BILL_OPEN_MESSAGE
    assert _issue(cloud, prod_engine) == 0
    assert len(_bills(prod_engine, company)) == 1


def test_no_duplicate_invoice_source(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    _customer_company(boss)
    boss.ok(boss.post(CHOOSE, {"plan_code": "standard", "cycle": "yearly", "extra_seats": 2}))
    assert _issue(cloud, prod_engine) == 1
    # 整個流程（含電子發票的背景工作與入帳）只有出貨單的 sale 請求
    operator.run_jobs()
    consume_all(prod_engine, _settings(cloud))
    requests = _rows(
        prod_engine,
        "SELECT kind, source_kind FROM evt_invoice_request WHERE company_id = :c",
        c=operator.company_id,
    )
    assert requests == [{"kind": "sale", "source_kind": "shipment"}]
    [invoice] = _rows(
        prod_engine,
        "SELECT kind, buyer_tax_id, total_amount FROM einvoice WHERE company_id = :c",
        c=operator.company_id,
    )
    # 加購 2 人 × 1,200：未稅 14,400，稅 720
    assert invoice == {"kind": "b2b", "buyer_tax_id": CUSTOMER_TAX_ID, "total_amount": 15120}


def test_second_bill_reuses_customer_by_tax_id(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [first] = _bills(prod_engine, company)
    # 改名後作廢重開：仍以統一編號找到同一位客戶，不以名稱比對
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET company_name = '好客商行（改名）' WHERE id = :c"),
            {"c": company},
        )
    with platform_session(prod_engine) as db:
        platform_api.void_bill(db, first["id"], "金額開錯", uuid.uuid4())
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 0  # 同一天的工作已排過（去重）
    with platform_session(prod_engine) as db:
        platform_api.request_issue(db, uuid.UUID(company), uuid.uuid4())
    assert _issue(cloud, prod_engine) == 1
    bills_ = _bills(prod_engine, company)
    assert [b["status"] for b in bills_] == ["void", "open"]
    customers = (
        "SELECT count(*) FROM crm_record WHERE workspace_id = :c AND collection = 'customers'"
    )
    assert _scalar(prod_engine, customers, c=operator.company_id) == 1
    items = "SELECT count(*) FROM inv_item WHERE workspace_id = :c AND code LIKE 'PLAN-%'"
    assert _scalar(prod_engine, items, c=operator.company_id) == 1
    orders = "SELECT count(*) FROM sal_order WHERE workspace_id = :c"
    assert _scalar(prod_engine, orders, c=operator.company_id) == 2


def test_price_zero_refused(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE billing_plan SET yearly_price = 0 WHERE code = 'standard'"))
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    assert _bills(prod_engine, company) == []
    for table in ("sal_order", "sal_shipment"):
        count = f"SELECT count(*) FROM {table} WHERE workspace_id = :c"
        assert _scalar(prod_engine, count, c=operator.company_id) == 0
    plan_items = "SELECT count(*) FROM inv_item WHERE workspace_id = :c AND code LIKE 'PLAN-%'"
    assert _scalar(prod_engine, plan_items, c=operator.company_id) == 0
    [audit] = _rows(
        prod_engine,
        "SELECT company_id, detail FROM platform_audit_log "
        "WHERE action = 'billing.plan_price_missing'",
    )
    assert str(audit["company_id"]) == company
    assert audit["detail"] == {
        "plan_code": "standard",
        "cycle": "yearly",
        "period_start": _today().isoformat(),
    }
    # 工作結束、不重試；同一期再排入（例如每日續期重排）也只記一次（M-4）
    status = "SELECT status FROM bg_job WHERE kind = 'billing.issue_bill'"
    assert _scalar(prod_engine, status) == "done"
    with Session(prod_engine) as db:
        subscription.enqueue_bill(db, uuid.UUID(company), _today(), clock.utcnow(), dedup=False)
        db.commit()
    assert _issue(cloud, prod_engine) == 1
    missing = "SELECT count(*) FROM platform_audit_log WHERE action = 'billing.plan_price_missing'"
    assert _scalar(prod_engine, missing) == 1
    # 營運人員設定價格後重新開立
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE billing_plan SET yearly_price = 12000 WHERE code = 'standard'"))
    with platform_session(prod_engine) as db:
        platform_api.request_issue(db, uuid.UUID(company), uuid.uuid4())
    assert _issue(cloud, prod_engine) == 1
    assert [b["total"] for b in _bills(prod_engine, company)] == [12600]


def test_operator_missing_fails_job(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    """沒有設定營運公司：工作結束（不重試到 dead 佔住去重鍵），平台稽核記
    `billing.issue_failed {code: operator_company_missing}`（M-3）。"""
    client = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    owner = LaunchUser(client.app, prod_engine, "nobody@example.com")
    company = owner.ready()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO billing_subscription (company_id, plan_code, cycle, status, "
                "updated_at) VALUES (:c, 'standard', 'yearly', 'read_only', now())"
            ),
            {"c": company},
        )
    with Session(prod_engine) as db:
        subscription.enqueue_bill(db, uuid.UUID(company), _today(), clock.utcnow())
        db.commit()
    assert run_due_once(prod_engine, _settings(client), kind=subscription.ISSUE_BILL) == 1
    status = "SELECT status FROM bg_job WHERE kind = :k"
    assert _scalar(prod_engine, status, k=subscription.ISSUE_BILL) == "done"
    [audit] = _rows(
        prod_engine,
        "SELECT company_id, detail FROM platform_audit_log WHERE action = 'billing.issue_failed'",
    )
    assert str(audit["company_id"]) == company
    assert audit["detail"] == {
        "code": "operator_company_missing",
        "period_start": _today().isoformat(),
    }
    assert _scalar(prod_engine, "SELECT count(*) FROM billing_bill") == 0


def test_deterministic_failures_end_done_with_audit(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """營運公司裡同統編的客戶已封存：工作結束並記平台稽核（同一期只記一次），解除後可重新開立
    （去重鍵沒有被 dead 的工作永遠佔住，M-3）。"""
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    with platform_session(prod_engine) as db:
        platform_api.void_bill(db, bill["id"], "重開", uuid.uuid4())
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE crm_record SET archived_at = now() "
                "WHERE workspace_id = :c AND collection = 'customers'"
            ),
            {"c": operator.company_id},
        )
    for _ in range(2):
        with Session(prod_engine) as db:
            subscription.enqueue_bill(db, uuid.UUID(company), _today(), clock.utcnow(), dedup=False)
            db.commit()
        assert _issue(cloud, prod_engine) == 1
    failed = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.issue_failed'",
    )
    assert [f["detail"]["code"] for f in failed] == ["operator_customer_archived"]
    statuses = _rows(
        prod_engine, "SELECT status FROM bg_job WHERE kind = :k", k=subscription.ISSUE_BILL
    )
    assert {r["status"] for r in statuses} == {"done"}
    assert [b["status"] for b in _bills(prod_engine, company)] == ["void"]


# --- 收款沖銷 --------------------------------------------------------------------------


def test_settlement_marks_paid_and_reactivates(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    settings = _settings(cloud)
    _set_sub(
        prod_engine,
        company,
        status="read_only",
        read_only_reason="trial_expired",
        purge_after=clock.utcnow() + timedelta(days=80),
    )
    assert error(boss.post(ITEMS, {"name": "唯讀中的商品"})) == (403, "read_only")
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)

    match_id = _settle(operator, prod_engine, settings, bill)
    # 收款傳票的那一筆貸方項目也結清了，但它不是帳單的出貨單：只排入一筆
    assert _watch(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    assert bill["status"] == "paid" and bill["paid_at"] is not None
    sub = _sub(prod_engine, company)
    today = _today()
    assert (sub["status"], sub["plan_code"], sub["cycle"]) == ("active", "standard", "yearly")
    assert sub["read_only_reason"] is None and sub["purge_after"] is None
    assert sub["pending_plan_code"] is None
    # 期間從台北午夜開始（以日期比較的狀態轉換不會少算已付的時間）
    assert sub["current_period_start"] == datetime.combine(today, datetime.min.time(), TAIPEI)
    assert sub["current_period_end"] == datetime.combine(
        _one_year(today), datetime.min.time(), TAIPEI
    )
    boss.ok(boss.post(ITEMS, {"name": "恢復後的商品"}))
    # 客戶公司的稽核有一筆「登記訂閱費收款」（系統身分）；平台稽核記下收款與狀態轉換
    labels = _rows(
        prod_engine,
        "SELECT actor_kind, account_id FROM audit_log WHERE company_id = :c AND event = :e",
        c=company,
        e=settlement.MARK_PAID,
    )
    assert labels == [{"actor_kind": "system", "account_id": None}]
    entries = boss.ok(boss.get("/api/v1/company/audit"))["items"]
    assert any(e["event_label"] == "登記訂閱費收款" for e in entries)
    moves = _rows(
        prod_engine,
        "SELECT action, detail FROM platform_audit_log WHERE company_id = :c "
        "AND action IN ('billing.bill_paid', 'billing.status_changed') ORDER BY id",
        c=company,
    )
    assert [m["action"] for m in moves] == ["billing.bill_paid", "billing.status_changed"]
    assert moves[1]["detail"] == {"from": "read_only", "to": "active"}
    # 重送同一個事件不會重複處理
    assert _watch(cloud, prod_engine) == 0

    # 取消沖帳 → 帳單改回 open（訂閱由下一次排程判斷）
    with erp_ctx(prod_engine, settings, operator.company_id) as ctx:  # type: ignore[arg-type]
        open_items.unmatch(ctx, match_id)
    assert _watch(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    assert (bill["status"], bill["paid_at"], bill["payment_ref"]) == ("open", None, None)
    assert _sub(prod_engine, company)["status"] == "active"


def test_settlement_ignores_other_companies(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """營運公司以外的沖帳事件（例如客戶公司自己的收款）不處理。"""
    company = _customer_company(boss)
    _set_sub(prod_engine, company, status="active")
    settings = _settings(cloud)
    acc = EinvUser(cloud.app, prod_engine, "acc@example.com")
    acc.ready_books(tax_id=TAX_IDS[3])
    customer = acc.create_customer("散客")
    sale = acc.post_voucher(
        _today().isoformat(), [("ar", 500, 0, customer), ("sales_revenue", 0, 500)]
    )
    receipt = acc.post_voucher(_today().isoformat(), [("cash", 500, 0), ("ar", 0, 500, customer)])
    items = {
        r["source_voucher_id"]: r["id"]
        for r in _rows(
            prod_engine,
            "SELECT i.id, l.voucher_id AS source_voucher_id FROM acc_open_item i "
            "JOIN acc_voucher_line l ON l.company_id = i.company_id "
            "AND l.id = i.origin_voucher_line_id WHERE i.company_id = :c",
            c=acc.company_id,
        )
    }
    with erp_ctx(prod_engine, settings, acc.company_id) as ctx:  # type: ignore[arg-type]
        open_items.match(
            ctx,
            items[uuid.UUID(sale)],
            items[uuid.UUID(receipt)],
            500,
            source_kind="t",
            source_id="1",
        )
    assert _watch(cloud, prod_engine) == 0


def test_manual_mark_paid_and_void(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    _set_sub(prod_engine, company, status="read_only", read_only_reason="trial_expired")
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    staff = uuid.uuid4()

    with platform_session(prod_engine) as db:
        with pytest.raises(Problem) as bad:
            platform_api.mark_paid_manual(db, bill["id"], "  ", staff)
    assert bad.value.code == "payload_invalid"
    with platform_session(prod_engine) as db:
        platform_api.mark_paid_manual(db, bill["id"], "匯款後五碼 12345", staff)
    [bill] = _bills(prod_engine, company)
    assert (bill["status"], bill["payment_ref"]) == ("paid", "匯款後五碼 12345")
    assert _sub(prod_engine, company)["status"] == "active"
    boss.ok(boss.post(ITEMS, {"name": "付款後的商品"}))
    [paid] = _rows(
        prod_engine,
        "SELECT actor_kind, operator_id, detail FROM platform_audit_log "
        "WHERE action = 'billing.bill_paid'",
    )
    assert (paid["actor_kind"], paid["operator_id"]) == ("platform_operator", staff)
    assert paid["detail"]["source"] == "manual"

    # 已付不能再登記、也不能作廢（409 bill_status）
    for call in (
        lambda db: platform_api.mark_paid_manual(db, bill["id"], "再一次", staff),
        lambda db: platform_api.void_bill(db, bill["id"], "開錯了", staff),
    ):
        with platform_session(prod_engine) as db:
            with pytest.raises(Problem) as exc:
                call(db)
        assert (exc.value.status, exc.value.code) == (409, "bill_status")

    with platform_session(prod_engine) as db:
        with pytest.raises(Problem) as missing:
            platform_api.void_bill(db, uuid.uuid4(), "沒有這張", staff)
    assert (missing.value.status, missing.value.code) == (404, "bill_missing")

    listed = None
    with platform_session(prod_engine) as db:
        listed = platform_api.list_bills(db, company_id=uuid.UUID(company))
        assert platform_api.list_bills(db, status="void") == []
    assert [(b["status"], b["plan_name"], b["total"]) for b in listed] == [
        ("paid", "標準方案", 12600)
    ]


def test_void_open_bill_then_reissue(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    staff = uuid.uuid4()
    with platform_session(prod_engine) as db:
        with pytest.raises(Problem) as exists:
            platform_api.request_issue(db, uuid.UUID(company), staff)
    assert exists.value.code == "bill_exists"
    with platform_session(prod_engine) as db:
        platform_api.void_bill(db, bill["id"], "方案選錯", staff)
    [bill] = _bills(prod_engine, company)
    assert (bill["status"], bill["voided_reason"]) == ("void", "方案選錯")
    with platform_session(prod_engine) as db:
        platform_api.request_issue(db, uuid.UUID(company), staff)
    assert _issue(cloud, prod_engine) == 1
    assert [b["status"] for b in _bills(prod_engine, company)] == ["void", "open"]
    issued = _rows(
        prod_engine,
        "SELECT operator_id FROM platform_audit_log WHERE action = 'billing.bill_issued' "
        "ORDER BY id",
    )
    assert [r["operator_id"] for r in issued] == [None, staff]


# --- 續期 ------------------------------------------------------------------------------


def test_renewal_bill_7_days_before_and_paid_renewal(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """付費中：本期結束前 7 天由每日排程開下一期的帳單；付款後本期結束時換期（Task 8 的換期
    以帳單判斷「下一期已付」），沒付就逾期。"""
    company = _customer_company(boss)
    end_day = _today() + timedelta(days=7)
    end = datetime.combine(end_day, datetime.min.time(), TAIPEI).astimezone(UTC)
    _set_sub(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        cycle="monthly",
        current_period_start=None,
        current_period_end=end,
        pending_plan_code="advanced",
        pending_cycle="yearly",
    )
    _tick_at(cloud, prod_engine, end - timedelta(days=8))
    assert (
        _scalar(
            prod_engine, "SELECT count(*) FROM bg_job WHERE kind = :k", k=subscription.ISSUE_BILL
        )
        == 0
    )
    _tick_at(cloud, prod_engine, end - timedelta(days=7))
    _tick_at(cloud, prod_engine, end - timedelta(days=6))
    jobs_ = _rows(
        prod_engine,
        "SELECT dedup_key, payload FROM bg_job WHERE kind = :k",
        k=subscription.ISSUE_BILL,
    )
    assert [j["dedup_key"] for j in jobs_] == [f"bill:{company}:{end_day.isoformat()}"]
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    # 下一期依 pending_*（進階方案年繳）、從本期結束日開始
    assert (bill["plan_code"], bill["cycle"], bill["period_start"]) == (
        "advanced",
        "yearly",
        end_day,
    )
    assert bill["period_end"] == _one_year(end_day) and bill["due_date"] == end_day

    # 提早付款：訂閱不變，本期結束時排程換期
    with platform_session(prod_engine) as db:
        platform_api.mark_paid_manual(db, bill["id"], "匯款", uuid.uuid4())
    sub = _sub(prod_engine, company)
    assert (sub["plan_code"], sub["current_period_end"]) == ("standard", end)
    _tick_at(cloud, prod_engine, end + timedelta(hours=2))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["plan_code"], sub["cycle"]) == ("active", "advanced", "yearly")
    assert sub["current_period_start"] == end
    assert sub["current_period_end"].astimezone(TAIPEI).date() == bill["period_end"]
    assert sub["pending_plan_code"] is None


def test_choose_plan_clicks_dedup(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """同一天重複點選擇方案只排一筆開帳單（Task 8 m-5）；工作執行時開最後的選擇。"""
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    boss.ok(boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "monthly", "extra_seats": 1}))
    count = "SELECT count(*) FROM bg_job WHERE kind = :k"
    assert _scalar(prod_engine, count, k=subscription.ISSUE_BILL) == 1
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    assert (bill["plan_code"], bill["cycle"], bill["extra_seats"]) == ("advanced", "monthly", 1)
    assert (bill["amount_net"], bill["tax"], bill["total"]) == (1100, 55, 1155)


def test_paid_renewal_keeps_billed_terms_after_plan_change(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """C-1：付了標準月繳的續期帳單後才改選進階年繳 → 換期照已付帳單（標準月繳、到帳單的結束日），
    進階年繳留在 pending_*，下一張帳單才用它。"""
    company = _customer_company(boss)
    end_day = _today() + timedelta(days=7)
    end = _active_until(prod_engine, company, end_day)
    _tick_at(cloud, prod_engine, end - timedelta(days=7))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    assert (bill["plan_code"], bill["cycle"], bill["total"]) == ("standard", "monthly", 1050)
    with platform_session(prod_engine) as db:
        platform_api.mark_paid_manual(db, bill["id"], "匯款", uuid.uuid4())

    boss.ok(boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "yearly", "extra_seats": 0}))
    _tick_at(cloud, prod_engine, end + timedelta(hours=2))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["plan_code"], sub["cycle"]) == ("active", "standard", "monthly")
    assert sub["current_period_start"] == _midnight(end_day)
    assert sub["current_period_end"] == _midnight(bill["period_end"])
    assert (sub["pending_plan_code"], sub["pending_cycle"]) == ("advanced", "yearly")
    renewed = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.period_renewed'",
    )
    assert [r["detail"] for r in renewed] == [{"plan_code": "standard", "cycle": "monthly"}]

    # 下一張帳單用 pending_*（進階年繳），從已付帳單的結束日開始
    next_end = sub["current_period_end"]
    _tick_at(cloud, prod_engine, next_end - timedelta(days=7))
    # 排程以未來的時刻排入（run_after = 那次排程的時刻）：測試改成現在就執行
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET run_after = now() WHERE status = 'queued'"))
    assert _issue(cloud, prod_engine) == 1
    second = _bills(prod_engine, company)[-1]
    assert (second["plan_code"], second["cycle"]) == ("advanced", "yearly")
    assert second["period_start"] == bill["period_end"]
    assert second["period_end"] == _one_year(bill["period_end"])


def test_choose_plan_refused_while_bill_open_on_next_day(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """I-1：試用中第一天選方案開出帳單，第二天再選 → 409 bill_open；已排入的隔天工作
    也不開第二張。"""
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    res = boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "yearly", "extra_seats": 0})
    assert error(res) == (409, "bill_open")
    # 隔天的工作（例如前一天排入、隔天才執行）：不開第二張待付款帳單
    tomorrow = _today() + timedelta(days=1)
    with Session(prod_engine) as db:
        subscription.enqueue_bill(db, uuid.UUID(company), tomorrow, clock.utcnow())
        db.commit()
    assert _issue(cloud, prod_engine) == 1
    assert [b["id"] for b in _bills(prod_engine, company)] == [bill["id"]]
    orders = "SELECT count(*) FROM sal_order WHERE workspace_id = :c"
    assert _scalar(prod_engine, orders, c=operator.company_id) == 1
    detail = _scalar(
        prod_engine, "SELECT detail FROM platform_audit_log WHERE action = 'billing.issue_failed'"
    )
    assert detail == {
        "code": "bill_open",
        "bill_id": str(bill["id"]),
        "period_start": tomorrow.isoformat(),
    }
    # 付款後就可以改方案
    with platform_session(prod_engine) as db:
        platform_api.mark_paid_manual(db, bill["id"], "匯款", uuid.uuid4())
    boss.ok(boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "yearly", "extra_seats": 0}))


def test_read_only_company_with_open_renewal_bill_cannot_choose(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """I-1：逾期轉唯讀的公司已有待付款的續期帳單 → 選方案 409 bill_open（不重複開立）。"""
    company = _customer_company(boss)
    end = _active_until(prod_engine, company, _today() + timedelta(days=7))
    _tick_at(cloud, prod_engine, end - timedelta(days=7))
    assert _issue(cloud, prod_engine) == 1
    _set_sub(prod_engine, company, status="read_only", read_only_reason="past_due")
    res = boss.post(CHOOSE, STANDARD_YEARLY)
    assert error(res) == (409, "bill_open")
    count = "SELECT count(*) FROM bg_job WHERE kind = :k AND status = 'queued'"
    assert _scalar(prod_engine, count, k=subscription.ISSUE_BILL) == 0
    assert len(_bills(prod_engine, company)) == 1


# --- 公司端 ----------------------------------------------------------------------------


def test_company_sees_only_own_bills(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, company)
    path = f"{BILLS}/{bill['id']}/invoice.pdf"
    # 發票還沒開立
    assert error(boss.get(path)) == (409, "invoice_status")
    [listed] = boss.ok(boss.get(BILLS))
    assert listed["einvoice_no"] is None

    operator.run_jobs()
    number = _scalar(
        prod_engine,
        "SELECT invoice_no FROM sal_shipment WHERE id = :i",
        i=bill["operator_sales_doc_id"],
    )
    assert number is not None
    [listed] = boss.ok(boss.get(BILLS))
    today = _today()
    assert listed == {
        "id": str(bill["id"]),
        "period_start": today.isoformat(),
        "period_end": _one_year(today).isoformat(),
        "plan_name": "標準方案",
        "total": 12600,
        "status": "open",
        "status_label": "待付款",
        "due_date": today.isoformat(),
        "einvoice_no": number,
        "paid_at": None,
    }
    res = boss.get(path)
    assert res.status_code == 200 and res.content.startswith(b"%PDF")
    assert number in res.headers["content-disposition"]

    other = LaunchUser(cloud.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[2], name="別家公司")
    assert error(other.get(path)) == (404, "bill_missing")
    assert other.ok(other.get(BILLS)) == []
    assert error(other.get(f"{BILLS}/not-a-uuid/invoice.pdf")) == (404, "bill_missing")


# --- 停止訂閱與恢復訂閱（Task 10 修正回合 1 I-2、m-7） ------------------------------------

CANCEL = "/api/v1/billing/cancel"
RESUME = "/api/v1/billing/resume"


def _reverse(cloud: TestClient, engine: Engine) -> int:
    done = 0
    while run_due_once(engine, _settings(cloud), kind=bills.REVERSE_OPERATOR_DOC):
        done += 1
    return done


def test_cancel_after_renewal_bill_voids_it_and_resume_issues_fresh(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """I-2：續期帳單（與電子發票）開出後才申請停止訂閱：本期結束轉為停用時，系統作廢這張還沒
    開始的帳單，營運公司開銷貨退回單、電子發票依一般流程作廢；兩個月後恢復訂閱，開的是今天
    開始的新帳單，不沿用舊的。"""
    company = _customer_company(boss)
    op = operator.company_id
    end_day = _today() - timedelta(days=60)
    end = _active_until(prod_engine, company, end_day)
    _tick_at(cloud, prod_engine, end - timedelta(days=7))
    assert _issue(cloud, prod_engine) == 1
    operator.run_jobs()
    [renewal] = _bills(prod_engine, company)
    assert (renewal["status"], renewal["period_start"]) == ("open", end_day)
    shipment = renewal["operator_sales_doc_id"]
    number = _scalar(prod_engine, "SELECT invoice_no FROM sal_shipment WHERE id = :i", i=shipment)
    assert number is not None

    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    assert _bills(prod_engine, company)[0]["status"] == "open"
    _tick_at(cloud, prod_engine, end + timedelta(hours=2))
    assert _sub(prod_engine, company)["status"] == "cancelled"
    [renewal] = _bills(prod_engine, company)
    assert renewal["status"] == "void"
    assert renewal["voided_reason"] == "停止訂閱：作廢尚未開始的期間的帳單"
    [voided] = _rows(
        prod_engine,
        "SELECT actor_kind, operator_id FROM platform_audit_log "
        "WHERE action = 'billing.bill_voided'",
    )
    assert (voided["actor_kind"], voided["operator_id"]) == ("system", None)

    # 營運公司：已開發票的出貨單開銷貨退回單，發票依一般流程作廢
    assert _reverse(cloud, prod_engine) == 1
    [ret] = _rows(
        prod_engine,
        "SELECT status FROM sal_return WHERE workspace_id = :c AND shipment_id = :s",
        c=op,
        s=shipment,
    )
    assert ret["status"] == "posted"
    [reversed_] = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.operator_doc_reversed'",
    )
    assert reversed_["detail"] == {"bill_id": str(renewal["id"]), "result": "returned"}
    operator.run_jobs()
    status = _scalar(
        prod_engine,
        "SELECT status FROM einvoice WHERE company_id = :c AND number = :n",
        c=op,
        n=number,
    )
    assert status == "voided"
    assert _reverse(cloud, prod_engine) == 0

    # 兩個月後恢復訂閱：沒有沿用作廢的帳單，開今天開始的新帳單
    boss.ok(boss.post(RESUME, {}))
    assert _issue(cloud, prod_engine) == 1
    bills_ = _bills(prod_engine, company)
    assert [(b["status"], b["period_start"]) for b in bills_] == [
        ("void", end_day),
        ("open", _today()),
    ]


def test_cancel_while_past_due_then_resume_voids_stale_bill(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """I-2：逾期時停止訂閱（立即停用），逾期的帳單期間已開始、留著；之後恢復訂閱時這張帳單
    已過期，系統作廢（還沒開發票：營運公司作廢出貨單與訂單、撤回發票請求），開今天開始的新
    帳單。"""
    company = _customer_company(boss)
    op = operator.company_id
    # 繳費期限（期間開始日）已過 `RESUME_GRACE_DAYS` 天以上才算過期（T10 n-1）
    end_day = _today() - timedelta(days=cancel.RESUME_GRACE_DAYS + 1)
    end = _active_until(prod_engine, company, end_day)
    _tick_at(cloud, prod_engine, end - timedelta(days=7))
    assert _issue(cloud, prod_engine) == 1
    _tick_at(cloud, prod_engine, end + timedelta(hours=2))
    assert _sub(prod_engine, company)["status"] == "past_due"

    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    assert _sub(prod_engine, company)["status"] == "cancelled"
    [stale] = _bills(prod_engine, company)
    assert (stale["status"], stale["period_start"]) == ("open", end_day)
    assert _reverse(cloud, prod_engine) == 0

    boss.ok(boss.post(RESUME, {}))
    [stale] = [b for b in _bills(prod_engine, company) if b["id"] == stale["id"]]
    assert (stale["status"], stale["voided_reason"]) == (
        "void",
        "恢復訂閱：帳單的期間已過，改開新的帳單",
    )
    [resumed] = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.resume_requested'",
    )
    assert resumed["detail"] == {"voided_bills": [str(stale["id"])]}
    assert _reverse(cloud, prod_engine) == 1
    shipment = _rows(
        prod_engine, "SELECT * FROM sal_shipment WHERE id = :i", i=stale["operator_sales_doc_id"]
    )[0]
    assert shipment["status"] == "voided"
    order = _scalar(
        prod_engine, "SELECT status FROM sal_order WHERE id = :i", i=stale["operator_order_id"]
    )
    assert order == "voided"
    request = _scalar(
        prod_engine,
        "SELECT status FROM evt_invoice_request "
        "WHERE company_id = :c AND source_id = :s AND kind = 'sale'",
        c=op,
        s=shipment["id"],
    )
    assert request == "withdrawn"
    [done] = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.operator_doc_reversed'",
    )
    assert done["detail"]["result"] == "voided"

    assert _issue(cloud, prod_engine) == 1
    fresh = [b for b in _bills(prod_engine, company) if b["status"] == "open"]
    assert [b["period_start"] for b in fresh] == [_today()]
    # 沒付款、幾天後又按一次恢復：繳費期限還沒過 RESUME_GRACE_DAYS 天，沿用同一張帳單（T10 n-1）
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE billing_bill SET period_start = :d, due_date = :d, "
                "period_end = period_end - :n WHERE id = :i"
            ),
            {
                "d": _today() - timedelta(days=cancel.RESUME_GRACE_DAYS),
                "n": cancel.RESUME_GRACE_DAYS,
                "i": fresh[0]["id"],
            },
        )
    boss.ok(boss.post(RESUME, {}))
    assert [b["status"] for b in _bills(prod_engine, company) if b["id"] == fresh[0]["id"]] == [
        "open"
    ]
    assert _issue(cloud, prod_engine) == 0 and _reverse(cloud, prod_engine) == 0
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE billing_bill SET period_start = :d, due_date = :d, "
                "period_end = period_end + :n WHERE id = :i"
            ),
            {"d": _today(), "n": cancel.RESUME_GRACE_DAYS, "i": fresh[0]["id"]},
        )
    # 新帳單付款後恢復為付費中，期間從今天開始
    with platform_session(prod_engine) as db:
        platform_api.mark_paid_manual(db, fresh[0]["id"], "匯款", uuid.uuid4())
    sub = _sub(prod_engine, company)
    assert sub["status"] == "active"
    assert sub["current_period_start"].astimezone(TAIPEI).date() == _today()


def test_reregistered_tax_id_gets_new_operator_customer(
    boss: LaunchUser, operator: EinvUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """m-7：統一編號被刪除的公司釋出後由新公司註冊：開帳單時不沿用舊公司在營運公司的客戶
    （即使已封存），建立新的客戶（編號由新公司 id 推得、名稱與發票抬頭是新公司的），舊客戶不再
    帶這個統一編號。"""
    old = _customer_company(boss)
    boss.ok(boss.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    op = operator.company_id
    customers = (
        "SELECT r.id, r.name, r.archived_at, p.code, p.tax_id, p.invoice_title FROM crm_record r "
        "JOIN party_trade_profile p ON p.company_id = r.workspace_id AND p.party_id = r.id "
        "WHERE r.workspace_id = :c AND r.collection = 'customers' ORDER BY r.created_at"
    )
    [first] = _rows(prod_engine, customers, c=op)
    assert first["code"] == issue.customer_code(uuid.UUID(old))
    # 舊公司刪除、統一編號釋出；營運公司的會計封存了舊客戶
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET archived_at = now(), tax_id_released_at = now() WHERE id = :c"
            ),
            {"c": old},
        )
        conn.execute(
            text("UPDATE crm_record SET archived_at = now() WHERE id = :i"), {"i": first["id"]}
        )
    newcomer = LaunchUser(cloud.app, prod_engine, "new@example.com")
    new = newcomer.create_company(CUSTOMER_TAX_ID, name="新來的商行")
    newcomer.ok(newcomer.post(CHOOSE, STANDARD_YEARLY))
    assert _issue(cloud, prod_engine) == 1
    [bill] = _bills(prod_engine, new)
    old_row, new_row = _rows(prod_engine, customers, c=op)
    assert old_row["id"] == first["id"] and old_row["tax_id"] is None
    assert (new_row["code"], new_row["tax_id"], new_row["name"], new_row["invoice_title"]) == (
        issue.customer_code(uuid.UUID(new)),
        CUSTOMER_TAX_ID,
        "新來的商行",
        "新來的商行",
    )
    order_customer = _scalar(
        prod_engine, "SELECT customer_id FROM sal_order WHERE id = :i", i=bill["operator_order_id"]
    )
    assert order_customer == new_row["id"]
    detached = "SELECT detail FROM platform_audit_log WHERE action = :a"
    assert _rows(prod_engine, detached, a=issue.CUSTOMER_DETACHED)[0]["detail"] == {
        "party_id": str(first["id"])
    }
    # 營運公司的稽核也看得到舊客戶為什麼沒有統一編號了（經客戶交易資料的服務，T10 n-2）
    [noted] = _rows(
        prod_engine,
        "SELECT target_kind, target_id, changes FROM audit_log "
        "WHERE company_id = :c AND event = 'customer_profile.tax_id_detached'",
        c=op,
    )
    assert (noted["target_kind"], noted["target_id"]) == ("customer_profile", str(first["id"]))
    assert noted["changes"] == {
        "tax_id": {"from": CUSTOMER_TAX_ID, "to": None},
        "reason": issue.DETACH_REASON,
    }
    [profile] = _rows(
        prod_engine,
        "SELECT row_version FROM party_trade_profile WHERE company_id = :c AND party_id = :p",
        c=op,
        p=first["id"],
    )
    assert profile["row_version"] >= 2
    # 下一張帳單以編號找到新客戶，不再建立
    with platform_session(prod_engine) as db:
        platform_api.void_bill(db, bill["id"], "重開", uuid.uuid4())
        platform_api.request_issue(db, uuid.UUID(new), uuid.uuid4())
    assert _issue(cloud, prod_engine) == 1
    assert len(_rows(prod_engine, customers, c=op)) == 2


# --- 匯入關係 --------------------------------------------------------------------------


def _imported_names(source: str) -> set[str]:
    """原始碼匯入的模組：`from 套件 import 名稱` 同時列入套件與「套件.名稱」（M-2：
    `from src.modules.billing import settlement`、`from src.modules import erp` 也抓得到）。"""
    import ast

    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    return names


def test_issue_module_is_the_only_sp2_import() -> None:
    """計畫裁定 23：`billing` 只有 `issue.py` import 子專案 2；平台後台介面不 import 業務模組。"""
    import pathlib

    root = pathlib.Path(issue.__file__).parent
    for path in root.glob("*.py"):
        names = _imported_names(path.read_text(encoding="utf-8"))
        erp = {n for n in names if n.startswith("src.modules.erp")}
        if path.name == "issue.py":
            assert erp
        else:
            assert not erp, path.name
        if path.name == "platform_api.py":
            assert not {
                n
                for n in names
                if n.startswith("src.modules.") and not n.startswith("src.modules.billing")
            }
            assert not {"src.modules.billing.settlement", "src.modules.billing.issue"} & names


def test_import_check_sees_from_imports() -> None:
    """M-2：AST 檢查要抓到 `from 套件 import 模組` 的寫法。"""
    source = "from src.modules.billing import settlement\nfrom src.modules import erp\n"
    names = _imported_names(source)
    assert {"src.modules.billing.settlement", "src.modules.erp"} <= names
