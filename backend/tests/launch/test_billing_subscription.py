"""方案、30 天試用、訂閱狀態機、每日排程與提醒信（子專案 6 Task 8）。

雲端版測試設定營運公司（`APP__BILLING__OPERATOR_COMPANY_ID`，preflight R-6），並重新登記
`billing` 的限制來源與種子方案（R-23）。每日排程以指定的 `now` 執行（`tick.run`），不必改系統時鐘：
HTTP 請求照常使用目前時間。
"""

import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.billing import limits_source, plans, subscription, tick
from src.modules.billing.entity import SubscriptionRow
from src.modules.company import service as company_service
from src.platform import commands, events, jobs, limits, registry
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.permissions import ROLE_HINTS, ROLE_PERMISSIONS
from tests.erp.helpers import BOMS, ITEMS, add_member
from tests.erp.system_helpers import emit_handler
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser, seed_plans
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, error

OPERATOR = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
TRIAL_MESSAGE = "試用已結束，目前只能查詢與匯出。請老闆到『方案與帳單』選擇方案"
PAST_DUE_MESSAGE = "帳單逾期未付，目前只能查詢與匯出。請老闆到『方案與帳單』查看帳單"
LIMITS = "/api/v1/limits"
BILLING = "/api/v1/billing"
CHOOSE = "/api/v1/billing/choose-plan"


@pytest.fixture
def cloud(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(
        deployment="cloud",
        mail=CLOUD_MAIL,
        public_url=SITE,
        billing={"operator_company_id": str(OPERATOR)},
    )


@pytest.fixture(autouse=True)
def _billing(prod_engine: Engine) -> Iterator[None]:
    """`billing` 的限制來源、方案查詢與說明（conftest 先換成測試來源），以及種子方案。"""
    saved = list(subscription._PAID_CHECK)
    limits_source.install()
    seed_plans(prod_engine)
    yield
    # 測試登記的查詢換回模組登記的（Task 9 的 `bills.paid_for`）
    subscription._PAID_CHECK[:] = saved


@pytest.fixture
def boss(cloud: TestClient, prod_engine: Engine) -> LaunchUser:
    return LaunchUser(cloud.app, prod_engine, "boss@example.com")


def _settings(client: TestClient) -> Settings:
    return client.app.state.settings  # type: ignore[attr-defined]


def _sub(engine: Engine, company: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT * FROM billing_subscription WHERE company_id = :c"), {"c": company}
        ).one_or_none()


def _set(engine: Engine, company: str, **fields: Any) -> None:
    """測試用：直接改訂閱欄位（例如模擬付款後轉為付費中）。"""
    assignments = ", ".join(f"{k} = :{k}" for k in fields)
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE billing_subscription SET {assignments} WHERE company_id = :c"),
            {"c": company, **fields},
        )


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _tick(client: TestClient, engine: Engine, now: datetime) -> int:
    settings = _settings(client)
    job = jobs.JobContext(
        engine=engine,
        settings=settings,
        job=jobs.JobRow(
            id=0,
            kind=tick.TICK_KIND,
            company_id=None,
            payload={},
            run_after=now,
            created_at=now,
        ),
        now=now,
    )
    return tick.run(job, now)


def _billed_terms(db: Session, company_id: uuid.UUID, start: datetime) -> subscription.PaidTerms:
    """測試用的「已付帳單」：照開帳單當下（`pending_*` 與計費日）算出的條件，與 Task 9
    開帳單相同。"""
    row = db.get(SubscriptionRow, company_id)
    assert row is not None
    day = subscription.taipei_date(start)
    plan_code, cycle, seats, end = subscription.bill_terms(row, day)
    return subscription.PaidTerms(day, end, plan_code, cycle, seats)


def _trial_end(engine: Engine, company: str) -> datetime:
    return _sub(engine, company).trial_ends_at


# --- 試用 ------------------------------------------------------------------------------


def test_new_company_starts_trial(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    before = clock.utcnow()
    company = boss.ready()
    row = _sub(prod_engine, company)
    assert row.status == "trialing" and row.plan_code == "trial"
    assert str(row.created_by) == str(boss.account_id)
    assert before + timedelta(days=30) <= row.trial_ends_at <= clock.utcnow() + timedelta(days=30)

    body = boss.ok(boss.get(LIMITS))
    assert body["write_allowed"] is True and body["read_only_reason"] is None
    assert body["days_left"] == 30
    assert body["plan_name"] == "試用"
    assert body["message"].startswith("試用期還有 30 天")
    assert body["seats"] == {"used": 1, "limit": 5}
    assert body["warnings"] == []

    with Session(prod_engine) as db:
        found = limits.for_company_db(db, _settings(cloud), uuid.UUID(company), clock.utcnow())
    assert found.seats == 5 and found.rate_limit_per_minute == 600
    assert found.record_limit is None and found.api_keys is None
    assert found.modules == frozenset(registry.PRODUCTION_MODULES) - {"manufacturing"}


def test_self_hosted_has_no_subscription(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    client = make_prod_client(billing={"operator_company_id": str(OPERATOR)})
    owner = LaunchUser(client.app, prod_engine, "self@example.com")
    company = owner.ready()
    assert _sub(prod_engine, company) is None
    settings = _settings(client)
    with Session(prod_engine) as db:
        found = limits.for_company_db(db, settings, uuid.UUID(company), clock.utcnow())
    assert found == limits.defaults(settings)
    # 自架版沒有方案與帳單（路由不存在）；限制照樣可以查詢
    assert owner.get(BILLING).status_code == 404
    assert owner.ok(owner.get(LIMITS))["write_allowed"] is True


def test_billing_inactive_without_operator(owner: LaunchUser, prod_engine: Engine) -> None:
    """沒有設定營運公司時不啟用（preflight R-6）：沒有訂閱列、沒有方案限制。"""
    company = owner.ready()
    assert _sub(prod_engine, company) is None
    assert owner.ok(owner.get(LIMITS))["seats"]["limit"] is None
    # 方案與帳單的路由也不掛上
    assert owner.get(BILLING).status_code == 404
    assert owner.get("/api/v1/billing/choose-plan").status_code in (404, 405)
    # 選單也不出現「方案與帳單」
    assert "billing" not in owner.ok(owner.get("/api/v1/workspace/view"))["nav_features"]


def test_blank_operator_setting_means_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """`.env` 留空或 compose 的 `${X:-}` 給空字串時視同沒有設定（不讓後端啟動失敗）。"""
    monkeypatch.setenv("APP__BILLING__OPERATOR_COMPANY_ID", "  ")
    assert Settings(_env_file=None).app.billing.operator_company_id is None
    company = uuid.uuid4()
    monkeypatch.setenv("APP__BILLING__OPERATOR_COMPANY_ID", f" {company} ")
    assert Settings(_env_file=None).app.billing.operator_company_id == company


def test_tick_backfills_companies_created_while_inactive(
    owner: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """訂閱未啟用時建立的公司：啟用後第一次排程補上與 migration 回填相同的訂閱，不會變成試用。"""
    company = owner.ready()
    assert _sub(prod_engine, company) is None
    now = datetime(2027, 5, 10, 18, 0, tzinfo=UTC)  # 台北 5/11 02:00
    _tick(cloud, prod_engine, now)
    row = _sub(prod_engine, company)
    assert (row.plan_code, row.cycle, row.status) == ("standard", "yearly", "active")
    assert row.trial_ends_at is None and row.created_by is None
    assert row.current_period_start == now
    assert row.current_period_end == datetime(2028, 5, 10, 18, 0, tzinfo=UTC)
    audit = "SELECT detail FROM platform_audit_log WHERE action = 'billing.subscription_backfilled'"
    assert _scalar(prod_engine, audit) == {"plan_code": "standard", "cycle": "yearly"}
    # 已有訂閱列時不再補
    _tick(cloud, prod_engine, now + timedelta(days=1))
    count = (
        "SELECT count(*) FROM platform_audit_log WHERE action = 'billing.subscription_backfilled'"
    )
    assert _scalar(prod_engine, count) == 1


def test_operator_company_never_limited(boss: LaunchUser, cloud: TestClient) -> None:
    settings = _settings(cloud)
    with Session(boss.engine) as db:
        assert subscription.limits_for(db, settings, OPERATOR, clock.utcnow()) is None
    company = uuid.UUID(boss.ready())
    operator_settings = settings.model_copy(
        update={
            "app": settings.app.model_copy(
                update={
                    "billing": settings.app.billing.model_copy(
                        update={"operator_company_id": company}
                    )
                }
            )
        }
    )
    with Session(boss.engine) as db:
        assert subscription.limits_for(db, operator_settings, company, clock.utcnow()) is None
        assert subscription.limits_for(db, settings, company, clock.utcnow()) is not None


def test_trial_limit_three(boss: LaunchUser, prod_engine: Engine) -> None:
    companies = [boss.create_company(tax_id) for tax_id in TAX_IDS[:3]]
    res = boss.post(
        "/api/v1/company",
        {"tax_id": TAX_IDS[3], "name": "丁公司", "industry": "retail"},
        company=None,
    )
    assert error(res) == (409, "trial_limit")
    assert res.json()["error"]["message"] == (
        "每個帳號同時最多 3 家試用中的公司。請先為其中一家選擇方案，或停止不用的試用"
    )
    taken = "SELECT count(*) FROM workspace WHERE tax_id = :t"
    assert _scalar(prod_engine, taken, t=TAX_IDS[3]) == 0

    _set(prod_engine, companies[0], status="active")
    boss.create_company(TAX_IDS[3])
    assert _sub(prod_engine, boss.company_id).status == "trialing"


def test_trial_plan_excludes_manufacturing(boss: LaunchUser, prod_engine: Engine) -> None:
    boss.ready("manufacturing")
    res = boss.post(BOMS, {"item_id": str(uuid.uuid4()), "base_qty": "1", "lines": []})
    assert error(res) == (403, "plan_module")
    assert res.json()["error"]["message"] == "製造模組包含在進階方案"
    with Session(prod_engine) as db:
        assert plans.plan_for_module(db, "manufacturing") == "進階方案"
        assert plans.plan_for_module(db, "inventory") == "標準方案"
        assert plans.plan_for_module(db, "no_such_module") is None


def test_seed_plans_match_registry(prod_engine: Engine) -> None:
    everything = set(registry.PRODUCTION_MODULES)
    with Session(prod_engine) as db:
        found = [plans.get(db, c) for c in ("trial", "standard", "advanced")]
        rows = {p.code: p for p in found if p is not None}
    assert set(rows) == {"trial", "standard", "advanced"}
    assert set(rows["trial"].modules) == everything - {"manufacturing"}
    assert set(rows["standard"].modules) == everything - {"manufacturing"}
    assert set(rows["advanced"].modules) == everything
    assert (rows["trial"].seats, rows["standard"].seats, rows["advanced"].seats) == (5, 5, 10)
    for row in rows.values():
        assert row.monthly_price == row.yearly_price == 0
        assert row.rate_limit_per_minute == 600
        assert row.record_limit is None and row.api_keys is None


# --- 狀態轉換 --------------------------------------------------------------------------

TAIPEI = clock.TAIPEI


def test_taipei_calendar_days(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    """下午 3 點（台北）建立的公司：提醒信與到期都依台北日期，配合每天 02:00 的排程。"""
    company = boss.ready()
    created = datetime(2027, 4, 1, 15, 0, tzinfo=TAIPEI)
    ends = created + timedelta(days=30)  # 5/1 15:00
    _set(prod_engine, company, trial_ends_at=ends)

    def at_two(day: int) -> datetime:
        return datetime(2027, 4, 1, 2, 0, tzinfo=TAIPEI) + timedelta(days=day)

    def kinds() -> list[str]:
        with prod_engine.connect() as conn:
            return sorted(conn.execute(text("SELECT kind FROM billing_reminder_log")).scalars())

    _tick(cloud, prod_engine, at_two(22))
    assert kinds() == []
    _tick(cloud, prod_engine, at_two(23))  # 4/24：還有 7 天
    assert kinds() == ["trial_7d"]
    _tick(cloud, prod_engine, at_two(28))
    assert kinds() == ["trial_7d"]
    _tick(cloud, prod_engine, at_two(29))  # 4/30：前一天
    assert kinds() == ["trial_1d", "trial_7d"]
    assert _sub(prod_engine, company).status == "trialing"
    assert _tick(cloud, prod_engine, at_two(30)) == 1  # 5/1 02:00：到期日當天的排程
    row = _sub(prod_engine, company)
    assert (row.status, row.read_only_reason) == ("read_only", "trial_expired")


def test_missed_reminder_catches_up(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine, outbox: list[dict[str, str]]
) -> None:
    """排程漏跑提醒的那一天（例如工作程序當機）：之後的排程補寄一次，主旨是實際剩下的天數。"""
    company = boss.ready()
    ends = datetime(2027, 5, 1, 15, 0, tzinfo=TAIPEI)
    _set(prod_engine, company, trial_ends_at=ends)
    outbox.clear()

    def at_two(days_left: int) -> datetime:
        return datetime(2027, 5, 1, 2, 0, tzinfo=TAIPEI) - timedelta(days=days_left)

    # 剩 7 天那天沒有排程，剩 5 天才跑
    _tick(cloud, prod_engine, at_two(5))
    assert [m["subject"] for m in outbox] == ["【星軌 ERP】試用還有 5 天到期"]
    _tick(cloud, prod_engine, at_two(5) + timedelta(hours=3))
    _tick(cloud, prod_engine, at_two(4))
    assert len(outbox) == 1
    # 剩 1 天的提醒照常寄出
    _tick(cloud, prod_engine, at_two(1))
    assert [m["subject"] for m in outbox][1:] == ["【星軌 ERP】試用還有 1 天到期"]

    # 逾期與刪除前的提醒同樣補寄
    end = datetime(2027, 8, 1, 2, 0, tzinfo=TAIPEI)
    _set(
        prod_engine,
        company,
        status="past_due",
        read_only_reason=None,
        grace_ends_at=end,
    )
    outbox.clear()
    _tick(cloud, prod_engine, end - timedelta(days=3))
    _tick(cloud, prod_engine, end - timedelta(days=2))
    assert [m["subject"] for m in outbox] == ["【星軌 ERP】帳單逾期，3 天後轉為唯讀"]
    _set(
        prod_engine,
        company,
        status="cancelled",
        read_only_reason="cancelled",
        current_period_end=end,
        purge_after=end + timedelta(days=90),
    )
    outbox.clear()
    _tick(cloud, prod_engine, end + timedelta(days=88))
    _tick(cloud, prod_engine, end + timedelta(days=89))
    purge = [m["subject"] for m in outbox if "刪除" in m["subject"]]
    assert purge == ["【星軌 ERP】公司資料將在 2 天後刪除"]


def test_add_cycle_taipei_and_anchor() -> None:
    start = datetime(2026, 3, 1, 7, 0, tzinfo=TAIPEI).astimezone(UTC)  # UTC 2/28 23:00
    end = subscription.add_cycle(start, "monthly")
    assert end.astimezone(TAIPEI) == datetime(2026, 4, 1, 7, 0, tzinfo=TAIPEI)
    assert end.tzinfo == UTC
    jan31 = datetime(2027, 1, 31, 9, 0, tzinfo=TAIPEI).astimezone(UTC)
    feb = subscription.add_cycle(jan31, "monthly")
    assert feb.astimezone(TAIPEI) == datetime(2027, 2, 28, 9, 0, tzinfo=TAIPEI)
    mar = subscription.add_cycle(feb, "monthly", subscription.anchor_day(jan31, feb))
    assert mar.astimezone(TAIPEI) == datetime(2027, 3, 31, 9, 0, tzinfo=TAIPEI)
    apr = subscription.add_cycle(mar, "monthly", subscription.anchor_day(feb, mar))
    assert apr.astimezone(TAIPEI) == datetime(2027, 4, 30, 9, 0, tzinfo=TAIPEI)
    yearly = subscription.add_cycle(start, "yearly")
    assert yearly.astimezone(TAIPEI) == datetime(2027, 3, 1, 7, 0, tzinfo=TAIPEI)


def test_renewal_keeps_anchor_day(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    company = boss.ready()
    jan31 = datetime(2027, 1, 31, 9, 0, tzinfo=TAIPEI).astimezone(UTC)
    feb28 = datetime(2027, 2, 28, 9, 0, tzinfo=TAIPEI).astimezone(UTC)
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        cycle="monthly",
        current_period_start=jan31,
        current_period_end=feb28,
    )
    subscription.register_paid_check(_billed_terms)
    assert _tick(cloud, prod_engine, feb28) == 1
    row = _sub(prod_engine, company)
    # 帳單的期間從台北午夜開始（Task 9 m-11），計費日 31 保留：02-28 → 03-31
    assert row.current_period_start == datetime(2027, 2, 28, tzinfo=TAIPEI)
    assert row.current_period_end.astimezone(TAIPEI) == datetime(2027, 3, 31, tzinfo=TAIPEI)


def test_trial_expiry_to_read_only_and_back(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    boss.item("試用中的商品")
    day30 = _trial_end(prod_engine, company) + timedelta(minutes=1)
    assert _tick(cloud, prod_engine, day30) == 1
    row = _sub(prod_engine, company)
    assert (row.status, row.read_only_reason) == ("read_only", "trial_expired")
    assert row.purge_after == row.trial_ends_at + timedelta(days=90)

    res = boss.post(ITEMS, {"name": "唯讀時的商品"})
    assert error(res) == (403, "read_only")
    assert res.json()["error"]["message"] == TRIAL_MESSAGE
    assert boss.get(ITEMS).status_code == 200
    body = boss.ok(boss.get(LIMITS))
    assert body["write_allowed"] is False and body["read_only_reason"] == "trial_expired"
    assert body["message"] == TRIAL_MESSAGE
    # 唯讀時仍可選擇方案；完整資料匯出（Task 10）的命令在唯讀放行清單
    boss.ok(boss.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": 0}))
    assert limits.required_read_only("company_export.request")
    for action in (subscription.CANCEL, subscription.RESUME, subscription.STATUS_CHANGE):
        assert commands.get(action).allowed_when_read_only

    _set(prod_engine, company, status="active", read_only_reason=None)
    boss.item("付費後的商品")


def test_past_due_grace_then_read_only(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    end = datetime(2027, 1, 1, tzinfo=UTC)
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        current_period_start=end - timedelta(days=31),
        current_period_end=end,
    )
    # 本期帳單未付（沒有登記付款查詢）→ 期滿轉逾期，仍可寫入
    assert _tick(cloud, prod_engine, end - timedelta(days=1)) == 0
    assert _tick(cloud, prod_engine, end + timedelta(hours=1)) == 1
    row = _sub(prod_engine, company)
    assert row.status == "past_due" and row.grace_ends_at == end + timedelta(days=14, hours=1)
    boss.item("寬限期的商品")
    assert boss.ok(boss.get(LIMITS))["days_left"] is not None

    assert _tick(cloud, prod_engine, end + timedelta(days=13)) == 0
    assert _tick(cloud, prod_engine, end + timedelta(days=14, hours=1)) == 1
    row = _sub(prod_engine, company)
    assert (row.status, row.read_only_reason) == ("read_only", "past_due")
    res = boss.post(ITEMS, {"name": "逾期的商品"})
    assert error(res) == (403, "read_only")
    assert res.json()["error"]["message"] == PAST_DUE_MESSAGE


def test_grace_starts_at_transition_when_period_ended_long_ago(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """T11 m-11：本期早就結束才轉逾期（例如暫停跨過本期結束、解除後的第一次排程），寬限期從
    轉換的時刻算起，不是從本期結束，客戶照樣有完整的寬限期。"""
    company = boss.ready()
    end = datetime(2027, 1, 1, tzinfo=UTC)
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        current_period_start=end - timedelta(days=31),
        current_period_end=end,
    )
    later = end + timedelta(days=30)
    assert _tick(cloud, prod_engine, later) == 1
    row = _sub(prod_engine, company)
    assert row.status == "past_due" and row.grace_ends_at == later + timedelta(days=14)
    assert _tick(cloud, prod_engine, later + timedelta(days=1)) == 0
    assert _sub(prod_engine, company).status == "past_due"


def test_paid_renewal_applies_pending_plan(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    end = datetime(2027, 1, 31, tzinfo=UTC)
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        cycle="monthly",
        current_period_start=end - timedelta(days=31),
        current_period_end=end,
    )
    boss.ok(boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "yearly", "extra_seats": 2}))
    paid: list[tuple[uuid.UUID, datetime]] = []

    def check(db: Session, company_id: uuid.UUID, start: datetime) -> subscription.PaidTerms | None:
        paid.append((company_id, start))
        return _billed_terms(db, company_id, start) if start == end else None

    subscription.register_paid_check(check)
    assert _tick(cloud, prod_engine, end + timedelta(hours=1)) == 1
    row = _sub(prod_engine, company)
    assert row.status == "active"
    assert (row.plan_code, row.cycle, row.extra_seats) == ("advanced", "yearly", 2)
    assert row.pending_plan_code is None and row.pending_cycle is None
    # 換期照已付帳單（開帳單時的 pending_*），期間從台北午夜開始
    assert row.current_period_start == datetime(2027, 1, 31, tzinfo=TAIPEI)
    assert row.current_period_end == datetime(2028, 1, 31, tzinfo=TAIPEI)
    assert (uuid.UUID(company), end) in paid
    detail = _scalar(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = 'billing.period_renewed'",
    )
    assert detail == {"plan_code": "advanced", "cycle": "yearly"}
    with Session(prod_engine) as db:
        found = limits.for_company_db(db, _settings(cloud), uuid.UUID(company), clock.utcnow())
    assert found.seats == 12 and "manufacturing" in found.modules
    # 月底換期：1/31 加一個月是 2/28
    assert subscription.add_cycle(end, "monthly") == datetime(2027, 2, 28, tzinfo=UTC)


def test_cancel_requested_becomes_cancelled_then_purge_enqueued(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    end = datetime(2027, 3, 1, tzinfo=UTC)
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        current_period_end=end,
        cancel_requested_at=end - timedelta(days=3),
    )
    assert _tick(cloud, prod_engine, end + timedelta(hours=1)) == 1
    row = _sub(prod_engine, company)
    assert row.status == "cancelled"
    assert row.read_only_until == row.purge_after == end + timedelta(days=90)
    assert error(boss.post(ITEMS, {"name": "停用後"})) == (403, "read_only")

    purge_sql = "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge' AND company_id IS NULL"
    _tick(cloud, prod_engine, end + timedelta(days=89))
    assert _scalar(prod_engine, purge_sql) == 0
    _tick(cloud, prod_engine, end + timedelta(days=90, hours=1))
    _tick(cloud, prod_engine, end + timedelta(days=91, hours=1))
    assert _scalar(prod_engine, purge_sql) == 1
    payload = _scalar(prod_engine, "SELECT payload FROM bg_job WHERE kind = 'billing.purge'")
    assert payload == {"company_id": company}


def test_tick_idempotent_and_audited(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    day30 = _trial_end(prod_engine, company) + timedelta(hours=1)
    assert _tick(cloud, prod_engine, day30) == 1
    assert _tick(cloud, prod_engine, day30 + timedelta(minutes=5)) == 0

    with prod_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT actor_kind, action, company_id, detail FROM platform_audit_log")
        ).all()
        audits = conn.execute(
            text("SELECT event, account_id FROM audit_log WHERE event = :e"),
            {"e": subscription.STATUS_CHANGE},
        ).all()
    assert [(r.actor_kind, r.action, str(r.company_id), r.detail) for r in rows] == [
        ("system", "billing.status_changed", company, {"from": "trialing", "to": "read_only"})
    ]
    assert len(audits) == 1 and audits[0].account_id is None
    assert commands.get(subscription.STATUS_CHANGE).label == "方案狀態變更"
    entries = boss.ok(boss.get("/api/v1/company/audit"))["items"]
    assert any(e["event_label"] == "方案狀態變更" for e in entries)

    # 平台稽核只能新增
    for sql in (
        "UPDATE platform_audit_log SET action = 'x'",
        "DELETE FROM platform_audit_log",
        "TRUNCATE platform_audit_log",
    ):
        with pytest.raises(DBAPIError), prod_engine.begin() as conn:
            conn.execute(text(sql))
    assert _scalar(prod_engine, "SELECT count(*) FROM platform_audit_log") == 1


def test_tick_job_scheduled_daily(cloud: TestClient, prod_engine: Engine) -> None:
    assert tick.TICK_KIND in jobs.scheduled_kinds()
    assert jobs._SCHEDULES[tick.TICK_KIND].daily_at == time(2, 0)
    with Session(prod_engine) as db:
        jobs.insert_job(db, tick.TICK_KIND, {}, company_id=None)
        db.commit()
    assert run_due_once(prod_engine, _settings(cloud), kind=tick.TICK_KIND) == 1
    status = _scalar(prod_engine, "SELECT status FROM bg_job WHERE kind = :k", k=tick.TICK_KIND)
    assert status == "done"


# --- 提醒信 ----------------------------------------------------------------------------


def test_reminders_once(
    boss: LaunchUser,
    cloud: TestClient,
    prod_engine: Engine,
    outbox: list[dict[str, str]],
) -> None:
    company = boss.ready()
    partner = LaunchUser(cloud.app, prod_engine, "partner@example.com")
    add_member(prod_engine, partner, company, "owner")
    clerk = LaunchUser(cloud.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, company, "accountant")
    # 已停用帳號的 owner 不收信
    gone = LaunchUser(cloud.app, prod_engine, "gone@example.com")
    add_member(prod_engine, gone, company, "owner")
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET disabled_at = now() WHERE id = :a"), {"a": gone.account_id}
        )
    outbox.clear()
    ends = _trial_end(prod_engine, company)

    def sent(subject: str) -> list[str]:
        return sorted(m["to"] for m in outbox if m["subject"] == subject)

    owners = ["boss@example.com", "partner@example.com"]
    _tick(cloud, prod_engine, ends - timedelta(days=7))  # 第 23 天
    assert sent("【星軌 ERP】試用還有 7 天到期") == owners
    assert "甲公司" in outbox[0]["body"]
    _tick(cloud, prod_engine, ends - timedelta(days=6))
    assert len(outbox) == 2
    _tick(cloud, prod_engine, ends - timedelta(days=1))  # 第 29 天
    assert sent("【星軌 ERP】試用還有 1 天到期") == owners
    assert len(outbox) == 4
    _tick(cloud, prod_engine, ends + timedelta(hours=1))
    assert sent("【星軌 ERP】公司已轉為唯讀") == owners
    _tick(cloud, prod_engine, ends + timedelta(days=1))
    assert len(outbox) == 6
    # 停用後每 30 天、刪除前 7 天
    _tick(cloud, prod_engine, ends + timedelta(days=30, hours=1))
    assert sent("【星軌 ERP】公司資料保留中，請記得下載完整資料") == owners
    _tick(cloud, prod_engine, ends + timedelta(days=83))
    assert sent("【星軌 ERP】公司資料將在 7 天後刪除") == owners
    assert {m["to"] for m in outbox} == set(owners)
    assert _scalar(prod_engine, "SELECT count(*) FROM billing_reminder_log") == 5


# --- 選擇方案 --------------------------------------------------------------------------


def test_choose_plan_from_trial_enqueues_bill(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    boss.ok(boss.post(CHOOSE, {"plan_code": "standard", "cycle": "yearly", "extra_seats": 0}))
    with prod_engine.connect() as conn:
        bills = conn.execute(
            text("SELECT company_id, payload FROM bg_job WHERE kind = 'billing.issue_bill'")
        ).all()
    assert [(b.company_id, b.payload["company_id"]) for b in bills] == [(None, company)]
    row = _sub(prod_engine, company)
    assert row.status == "trialing"
    assert (row.pending_plan_code, row.pending_cycle, row.pending_extra_seats) == (
        "standard",
        "yearly",
        0,
    )

    _set(prod_engine, company, status="active", plan_code="standard")
    boss.ok(boss.post(CHOOSE, {"plan_code": "advanced", "cycle": "monthly", "extra_seats": 3}))
    row = _sub(prod_engine, company)
    assert (row.plan_code, row.pending_plan_code, row.pending_extra_seats) == (
        "standard",
        "advanced",
        3,
    )
    count = "SELECT count(*) FROM bg_job WHERE kind = 'billing.issue_bill'"
    assert _scalar(prod_engine, count) == 1

    # 成員數超過方案人數（加上加購）的方案不能選
    for i in range(5):
        member = LaunchUser(boss.client.app, prod_engine, f"m{i}@example.com")
        add_member(prod_engine, member, company, "sales")
    res = boss.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": 0})
    assert error(res) == (409, "plan_seats_below_usage")
    assert res.json()["error"]["message"] == (
        "目前有 6 位成員（記帳士不佔名額），標準方案加上加購最多 5 人。請先移除成員，或增加加購人數"
    )
    boss.ok(boss.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": 1}))

    bad = boss.post(CHOOSE, {"plan_code": "trial", "cycle": "monthly", "extra_seats": 0})
    assert error(bad) == (422, "payload_invalid")
    bad = boss.post(CHOOSE, {"plan_code": "standard", "cycle": "weekly", "extra_seats": 0})
    assert error(bad) == (422, "payload_invalid")
    bad = boss.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": -1})
    assert error(bad) == (422, "payload_invalid")
    _set(prod_engine, company, status="suspended")
    res = boss.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": 0})
    assert error(res) == (409, "subscription_status")
    # 開帳單（Task 9）執行時公司已暫停：這筆工作不再適用，結束且不開帳單
    assert run_due_once(prod_engine, _settings(cloud), kind="billing.issue_bill") == 1
    status = _scalar(prod_engine, "SELECT status FROM bg_job WHERE kind = 'billing.issue_bill'")
    assert status == "done"
    assert _scalar(prod_engine, "SELECT count(*) FROM billing_bill") == 0


# --- 用量與權限 ------------------------------------------------------------------------


def test_limits_warnings_80_percent(boss: LaunchUser, prod_engine: Engine) -> None:
    company = boss.ready()
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE billing_plan SET record_limit = 10 WHERE code = 'trial'"))
    items = "SELECT count(*) FROM inv_item WHERE workspace_id = :c"
    existing = _scalar(prod_engine, items, c=company)
    for i in range(8 - existing):
        boss.item(f"商品 {i}")
    warnings = boss.ok(boss.get(LIMITS))["warnings"]
    assert {"collection": "inv_item", "label": "商品", "count": 8, "limit": 10} in warnings
    assert all(w["count"] * 100 >= 80 * 10 for w in warnings)
    usage = boss.ok(boss.get(BILLING))["usage"]
    assert {"collection": "inv_item", "label": "商品", "count": 8, "limit": 10} in usage


def test_billing_owner_only(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    company = boss.ready()
    clerk = LaunchUser(cloud.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, company, "accountant")
    assert error(clerk.get(BILLING)) == (403, "permission_denied")
    assert clerk.get(LIMITS).status_code == 200
    res = clerk.post(CHOOSE, {"plan_code": "standard", "cycle": "monthly", "extra_seats": 0})
    assert error(res) == (403, "permission_denied")

    body = boss.ok(boss.get(BILLING))
    assert body["subscription"]["status"] == "trialing"
    assert body["plan"]["code"] == "trial"
    assert [p["code"] for p in body["plans"]] == ["standard", "advanced"]
    # 畫面照登的名稱（Task 13）：狀態、週期、模組與停止訂閱的說明都由後端給
    assert body["subscription"]["status_label"] == "試用中"
    assert body["cycles"] == [
        {"value": "monthly", "label": "月繳"},
        {"value": "yearly", "label": "年繳"},
    ]
    advanced = body["plans"][1]
    assert len(advanced["module_labels"]) == len(advanced["modules"])
    assert "製造" in advanced["module_labels"]
    assert "90 天" in body["cancel_explain"] and "立即" in body["cancel_explain"]
    assert body["subscription"]["cycle_label"] in {"月繳", "年繳"}
    # 訂閱啟用時選單出現「方案與帳單」（view 的 nav_features，Task 13 修正 M-9）
    assert "billing" in boss.ok(boss.get("/api/v1/workspace/view"))["nav_features"]
    assert body["seats"] == {"used": 2, "limit": 5}

    for permission in ("billing:manage", "company:export", "support:grant"):
        assert {r for r, perms in ROLE_PERMISSIONS.items() if permission in perms} == {"owner"}
    for phrase in ("方案與帳單", "完整資料匯出", "支援授權"):
        assert phrase in ROLE_HINTS["owner"]
        assert all(phrase not in ROLE_HINTS[r] for r in ROLE_HINTS if r != "owner")


# --- 降級後的背景工作與事件讀取方 ------------------------------------------------------

TOUCH = "test_billing.touch"
EMIT = "test_billing.emit"
JOB_KIND = "test_billing.job"
CONSUMER = "test_billing.consumer"


@pytest.fixture
def _test_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    commands.register_production(
        "inventory",
        Command(TOUCH, "inventory:write", "system", allow_system=True, label="測試：寫入庫存"),
        Command(EMIT, "inventory:write", "system", allow_system=True, label="測試：寫入事件"),
    )


def _noop(_ctx: CommandContext, _payload: dict[str, Any]) -> str | None:
    return None


@pytest.mark.usefixtures("_test_commands")
def test_downgrade_pauses_jobs_and_consumers(
    owner: LaunchUser, prod_engine: Engine, prod_settings: Settings
) -> None:
    """降級後方案不含命令的模組（403 plan_module）：公司的背景工作延後、不計次數（不會 dead），
    事件讀取方停在該事件、不推進游標、不記失敗；升級後接續（Task 1 的 carry）。"""
    company = uuid.UUID(owner.ready())
    from src.platform import pipeline

    pipeline.run_system(
        prod_engine,
        prod_settings,
        company_id=company,
        action=EMIT,
        handler=emit_handler,
        payload={"n": 2},
        key="billing-emit-1",
    )
    processed: list[int] = []

    def consumer(_db: Session, event: events.BusinessEventRow, settings: Settings) -> None:
        def handler(_ctx: CommandContext, _payload: dict[str, Any]) -> None:
            processed.append(int(event.payload["i"]))

        events.run_system(
            prod_engine,
            settings,
            event,
            action=TOUCH,
            handler=handler,
            payload={"event": event.id},
            key=f"billing-test:{event.id}",
        )

    def job_handler(ctx: jobs.JobContext) -> None:
        ctx.run_system(
            company_id=company, action=TOUCH, handler=_noop, payload={}, key=f"bj:{ctx.job.id}"
        )

    events.register_consumer(
        CONSUMER, consumer, event_types=frozenset({"test.happened"}), with_settings=True
    )
    jobs.register_kind(JOB_KIND, job_handler, max_attempts=1)
    try:
        with Session(prod_engine) as db:
            job_id = jobs.insert_job(db, JOB_KIND, {}, company_id=company)
            db.commit()
        modules = set(registry.PRODUCTION_MODULES) - {"inventory"}
        owner.set_limits(modules=modules)

        assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 1
        state = "SELECT status || ':' || attempts FROM bg_job WHERE id = :i"
        job = _scalar(prod_engine, state, i=job_id)
        assert job == "queued:0"
        assert events.consume(prod_engine, CONSUMER, settings=prod_settings) == 0
        assert processed == []
        cursor = "SELECT COALESCE(max(last_seq), 0) FROM evt_consumer_cursor WHERE consumer = :n"
        assert _scalar(prod_engine, cursor, n=CONSUMER) == 0
        failures = "SELECT count(*) FROM evt_consumer_failure WHERE consumer = :n"
        assert _scalar(prod_engine, failures, n=CONSUMER) == 0

        owner.clear_limits()
        assert events.consume(prod_engine, CONSUMER, settings=prod_settings) == 2
        assert processed == [0, 1]
        with prod_engine.begin() as conn:
            conn.execute(
                text("UPDATE bg_job SET run_after = now() - interval '1 s' WHERE id = :i"),
                {"i": job_id},
            )
        assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 1
        assert _scalar(prod_engine, "SELECT status FROM bg_job WHERE id = :i", i=job_id) == "done"
    finally:
        events.unregister_consumer(CONSUMER)
        jobs.unregister_kind(JOB_KIND)


@pytest.mark.usefixtures("_test_commands")
def test_platform_job_gets_plan_module_403(
    owner: LaunchUser, prod_engine: Engine, prod_settings: Settings
) -> None:
    """平台工作（`company_id` 為空）遇到 plan_module 照樣拿到 403，由自己的逐公司處理略過
    （Task 1 C-1 的規則不變）；只有公司的工作延後。"""
    company = uuid.UUID(owner.ready())
    owner.set_limits(modules=set(registry.PRODUCTION_MODULES) - {"inventory"})
    now = clock.utcnow()
    job = jobs.JobContext(
        engine=prod_engine,
        settings=prod_settings,
        job=jobs.JobRow(
            id=0, kind=JOB_KIND, company_id=None, payload={}, run_after=now, created_at=now
        ),
        now=now,
    )
    with pytest.raises(Problem) as caught:
        job.run_system(company_id=company, action=TOUCH, handler=_noop, payload={}, key="pj-1")
    assert (caught.value.status, caught.value.code) == (403, "plan_module")


def test_trial_quota_concurrent(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    """同一個帳號同時建立兩家公司（已有 2 家試用中）：只有一家成功。"""
    boss.create_company(TAX_IDS[0])
    boss.create_company(TAX_IDS[1])
    settings = _settings(cloud)
    account = uuid.UUID(str(boss.account_id))
    first_done = threading.Event()
    results: dict[str, str] = {}

    def create(tax_id: str, name: str) -> None:
        with Session(prod_engine) as db:
            try:
                company_service.create_company(
                    db,
                    settings,
                    account,
                    tax_id=tax_id,
                    name=name,
                    industry="retail",
                    now=clock.utcnow(),
                )
                if name == "甲":
                    # 先拿到鎖的一方等第二個交易開始等鎖後才提交
                    first_done.wait(timeout=2)
                db.commit()
                results[name] = "ok"
            except Problem as exc:
                db.rollback()
                results[name] = exc.code

    with Session(prod_engine) as db:
        first = threading.Thread(target=create, args=(TAX_IDS[2], "甲"))
        first.start()
        # 等第一個交易拿到帳號的鎖（pg_locks 看得到 advisory lock）
        for _ in range(100):
            held = db.execute(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted")
            ).scalar()
            if held:
                break
            threading.Event().wait(0.05)
        second = threading.Thread(target=create, args=(TAX_IDS[3], "乙"))
        second.start()
        threading.Event().wait(0.3)
        first_done.set()
        first.join(timeout=10)
        second.join(timeout=10)
    assert results == {"甲": "ok", "乙": "trial_limit"}
    trials = "SELECT count(*) FROM billing_subscription WHERE status = 'trialing'"
    assert _scalar(prod_engine, trials) == 3
