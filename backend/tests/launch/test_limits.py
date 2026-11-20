"""限制介面、唯讀、方案檢查與背景工作的唯讀暫停（子專案 6 Task 1）。"""

import dataclasses
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform import commands, events, jobs, limits, limits_counted, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext
from tests.erp.developer.helpers import DevUser
from tests.erp.helpers import BOMS, ITEMS, WORK_ORDERS, add_member
from tests.erp.system_helpers import emit_handler
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser, set_limits
from tests.prod_helpers import CLOUD_MAIL, COMPANY, CUSTOMERS, SITE, TAX_IDS, error

TRIAL_MESSAGE = "試用已結束，目前只能查詢與匯出。請老闆到『方案與帳單』選擇方案"
SEATS_MESSAGE = "成員已達方案上限 2 人（記帳士不佔名額），請老闆到『方案與帳單』加購人數"
_TOKEN_RE = re.compile(r"/accept-invite#token=([0-9a-f]{64})")

# 唯讀時放行的測試命令：HTTP（`/api/v1/_test/module/inventory` → `inventory.test`）與系統身分
ALLOWED_HTTP = "inventory.test"
EMIT_ALLOWED = "test_launch.emit"
TOUCH = "test_launch.touch"
JOB_KIND = "test_launch.job"
CONSUMER = "test_launch.consumer"


@pytest.fixture(autouse=True)
def _launch_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """測試命令只在這個模組的測試期間登記（測試後還原命令表，不影響其他測試）。"""
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    commands.register_production(
        "inventory",
        Command(
            ALLOWED_HTTP,
            "inventory:write",
            "update",
            label="測試：唯讀放行",
            allowed_when_read_only=True,
        ),
        Command(
            EMIT_ALLOWED,
            "inventory:write",
            "system",
            allow_system=True,
            allowed_when_read_only=True,
            label="測試：唯讀時寫入事件",
        ),
        Command(TOUCH, "inventory:write", "system", allow_system=True, label="測試：唯讀時被擋"),
    )


def _noop(_ctx: CommandContext, _payload: dict[str, Any]) -> str | None:
    return None


def _company(user: LaunchUser) -> uuid.UUID:
    assert user.company_id is not None
    return uuid.UUID(user.company_id)


def _run(
    engine: Engine,
    settings: Settings,
    company_id: uuid.UUID,
    action: str,
    handler: Callable[[CommandContext, dict[str, Any]], str | None] = _noop,
    payload: dict[str, Any] | None = None,
) -> pipeline.SystemResult:
    return pipeline.run_system(
        engine,
        settings,
        company_id=company_id,
        action=action,
        handler=handler,
        payload=payload or {},
        key=uuid.uuid4().hex,
    )


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


# --- 預設值 ----------------------------------------------------------------------------


def test_defaults_without_source(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    app = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, record_limit=2)
    owner = LaunchUser(app.app, prod_engine, "owner@example.com")
    company = owner.ready()
    settings: Settings = app.app.state.settings
    with Session(prod_engine) as db:
        found = limits.for_company_db(db, settings, uuid.UUID(company), clock.utcnow())
        assert found == limits.defaults(settings)
        assert found.record_limit == 2
        assert not limits.has_source(db, settings, uuid.UUID(company), clock.utcnow())
    owner.create_customer("客戶一")
    owner.create_customer("客戶二")
    res = owner.post(CUSTOMERS, {"name": "客戶三"})
    assert error(res) == (422, "record_limit")
    # 沒有來源時不計公司寫入速率
    assert _scalar(prod_engine, "SELECT count(*) FROM company_write_rate") == 0


# --- 唯讀 ------------------------------------------------------------------------------


def test_read_only_allows_declared_commands_only(
    owner: LaunchUser, prod_engine: Engine, prod_settings: Settings
) -> None:
    owner.ready()
    owner.create_customer("唯讀前的客戶")
    owner.set_limits(write_allowed=False, read_only_reason="trial_expired")

    res = owner.post(CUSTOMERS, {"name": "客戶乙"})
    assert error(res) == (403, "read_only")
    body = res.json()["error"]
    assert body["message"] == TRIAL_MESSAGE
    assert body["detail"] == {"reason": "trial_expired"}

    listing = owner.get(CUSTOMERS)
    assert listing.status_code == 200, listing.text
    # 宣告 allowed_when_read_only 的命令照常執行
    res = owner.post("/api/v1/_test/module/inventory")
    assert res.status_code == 200, res.text
    # 系統身分：發票回填放行，未宣告的系統命令被擋
    out = _run(prod_engine, prod_settings, _company(owner), "sales.invoice_issued")
    assert out.replayed is False
    with pytest.raises(Exception) as caught:
        _run(prod_engine, prod_settings, _company(owner), TOUCH)
    assert jobs.is_read_only(caught.value)

    # 每種原因都有訊息
    for reason, message in limits.READ_ONLY_MESSAGES.items():
        owner.set_limits(write_allowed=False, read_only_reason=reason)
        res = owner.post(CUSTOMERS, {"name": "客戶丙"})
        assert error(res) == (403, "read_only")
        assert res.json()["error"]["message"] == message
        assert res.json()["error"]["detail"] == {"reason": reason}

    owner.clear_limits()
    owner.create_customer("恢復後的客戶")


def test_read_only_required_startup_check(prod_settings: Settings) -> None:
    commands.validate_all(prod_settings)
    assert limits.validate_read_only(commands.all_commands()) == []
    module, cmd = commands._COMMANDS["posting.post_event"]
    commands._COMMANDS["posting.post_event"] = (
        module,
        dataclasses.replace(cmd, allowed_when_read_only=False),
    )
    try:
        with pytest.raises(ValueError, match=r"posting\.post_event"):
            commands.validate_all(prod_settings)
    finally:
        commands._COMMANDS["posting.post_event"] = (module, cmd)
    commands.validate_all(prod_settings)
    # 樣式比對：萬用字元與完整名稱
    assert limits.required_read_only("einvoice.job.issue")
    assert limits.required_read_only("import.store_sale.recheck")
    assert not limits.required_read_only("import.store_sale.confirm")
    assert not limits.required_read_only("posting.post_events")


# --- 方案模組 --------------------------------------------------------------------------


def test_plan_module_message(owner: LaunchUser, erp_app: TestClient) -> None:
    owner.ready("manufacturing")
    modules = set(limits.defaults(erp_app.app.state.settings).modules) - {"manufacturing"}
    owner.set_limits(modules=modules)

    res = owner.post(BOMS, {"item_id": str(uuid.uuid4()), "base_qty": "1", "lines": []})
    assert error(res) == (403, "plan_module")
    assert res.json()["error"]["message"] == limits.PLAN_MODULE_GENERIC

    limits.register_plan_lookup(
        lambda _db, module: "進階方案" if module == "manufacturing" else None
    )
    res = owner.post(BOMS, {"item_id": str(uuid.uuid4()), "base_qty": "1", "lines": []})
    assert error(res) == (403, "plan_module")
    assert res.json()["error"]["message"] == "製造模組包含在進階方案"
    assert res.json()["error"]["detail"] == {"module": "manufacturing"}

    # 降級後仍可讀取；其他模組照常寫入
    assert owner.get(WORK_ORDERS).status_code == 200
    assert owner.get(BOMS).status_code == 200
    owner.item("降級後的商品")


# --- 筆數上限 --------------------------------------------------------------------------


def test_plan_record_limit_counts_only_inserted_collection(owner: LaunchUser) -> None:
    owner.ready()
    # 零售範本建立公司時已有一項商品（第 1 項）
    existing = owner.ok(owner.get(ITEMS))["items"]
    assert len(existing) == 1
    first = existing[0]["id"]
    owner.set_limits(record_limit=2)
    owner.item("商品二")
    res = owner.post(ITEMS, {"name": "商品三"})
    assert error(res) == (403, "plan_record_limit")
    assert "商品已達方案上限 2 筆" in res.json()["error"]["message"]
    assert len(owner.ok(owner.get(ITEMS))["items"]) == 2

    # 另一個集合不受影響；修改既有商品不受影響
    owner.create_customer("客戶甲")
    res = owner.update_doc(ITEMS, first, {"name": "商品一改"})
    assert res.status_code == 200, res.text

    # 客戶也到上限後才擋客戶
    owner.create_customer("客戶乙")
    res = owner.post(CUSTOMERS, {"name": "客戶丙"})
    assert error(res) == (403, "plan_record_limit")
    assert "客戶已達方案上限 2 筆" in res.json()["error"]["message"]


def test_counted_collections_and_usage(owner: LaunchUser, prod_engine: Engine) -> None:
    names = {c.name for c in limits_counted.counted_collections()}
    assert {"inv_item", "inv_warehouse", "rtl_member", "crm_record.customers"} <= names
    # 單據表由 docs 的登錄推得
    assert {"sal_order", "pur_order", "sal_shipment"} <= names
    owner.ready()
    owner.item("商品一")
    owner.create_customer("客戶甲")
    with Session(prod_engine) as db:
        used = limits_counted.usage(db, _company(owner))
    assert used["inv_item"] == 2
    assert used["crm_record.customers"] == 1
    assert used["inv_warehouse"] >= 1


# --- 公司寫入速率 ----------------------------------------------------------------------


def test_company_write_rate(owner: LaunchUser, erp_app: TestClient, prod_engine: Engine) -> None:
    owner.ready()
    other = LaunchUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    owner.set_limits(rate_limit_per_minute=3)
    other.set_limits(rate_limit_per_minute=3)
    for i in range(3):
        owner.create_customer(f"客戶{i}")
    res = owner.post(CUSTOMERS, {"name": "第四位"})
    assert error(res) == (429, "rate_limit")
    assert res.json()["error"]["retry_after_ms"] > 0
    # 另一家公司不受影響
    other.create_customer("乙公司的客戶")
    # 被擋下的命令不計數
    assert (
        _scalar(
            prod_engine,
            "SELECT count FROM company_write_rate WHERE company_id = :c",
            c=owner.company_id,
        )
        == 3
    )
    # 視窗過了之後重新計數
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE company_write_rate SET window_start = window_start - interval '61 s'")
        )
    owner.create_customer("新視窗的客戶")
    # 系統身分不計數
    owner.clear_limits()
    owner.set_limits(rate_limit_per_minute=1)
    for _ in range(3):
        _run(prod_engine, erp_app.app.state.settings, _company(owner), TOUCH)


# --- 成員數 ----------------------------------------------------------------------------


def _engage_bookkeeper(engine: Engine, company: str, keeper: LaunchUser) -> None:
    with engine.begin() as conn:
        firm = conn.execute(
            text("INSERT INTO firm (name, created_by) VALUES ('事務所', :a) RETURNING id"),
            {"a": keeper.account_id},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO firm_member (firm_id, account_id, role, status, joined_at) "
                "VALUES (:f, :a, 'firm_owner', 'active', now())"
            ),
            {"f": firm, "a": keeper.account_id},
        )
        engagement = conn.execute(
            text(
                "INSERT INTO engagement (company_id, firm_id, status, initiated_by, activated_at)"
                " VALUES (:c, :f, 'active', 'company', now()) RETURNING id"
            ),
            {"c": company, "f": firm},
        ).scalar_one()
        conn.execute(
            text("INSERT INTO engagement_assignment (engagement_id, account_id) VALUES (:e, :a)"),
            {"e": engagement, "a": keeper.account_id},
        )
    keeper.company_id = company


def _token(outbox: list[dict[str, str]]) -> str:
    found = _TOKEN_RE.search(outbox[-1]["body"])
    assert found is not None
    return found.group(1)


def test_seats_exclude_bookkeeper(
    owner: LaunchUser, erp_app: TestClient, prod_engine: Engine, outbox: list[dict[str, str]]
) -> None:
    company = owner.ready()
    accountant = LaunchUser(erp_app.app, prod_engine, "accountant@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    keeper = LaunchUser(erp_app.app, prod_engine, "keeper@example.com")
    _engage_bookkeeper(prod_engine, company, keeper)

    # 名額 3：可以邀請；接受之前名額降為 2 → 接受時 403，邀請不會被用掉
    owner.set_limits(seats=3)
    res = owner.post(f"{COMPANY}/members/invite", {"email": "new@example.com", "roles": ["sales"]})
    assert res.status_code == 200, res.text
    token = _token(outbox)
    owner.set_limits(seats=2)
    newcomer = LaunchUser(erp_app.app, prod_engine, "new@example.com")
    res = newcomer.post(f"{COMPANY}/invitations/accept", {"token": token}, company=None)
    assert error(res) == (403, "plan_seats")
    assert res.json()["error"]["message"] == SEATS_MESSAGE

    res = owner.post(f"{COMPANY}/members/invite", {"email": "x@example.com", "roles": ["sales"]})
    assert error(res) == (403, "plan_seats")
    assert res.json()["error"]["message"] == SEATS_MESSAGE
    # 委任記帳士不佔名額，照常使用
    assert keeper.get(COMPANY).status_code == 200

    owner.set_limits(seats=3)
    res = newcomer.post(f"{COMPANY}/invitations/accept", {"token": token}, company=None)
    assert res.status_code == 200, res.text


def test_seats_self_hosted_direct_bookkeeper(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, outbox: list[dict[str, str]]
) -> None:
    app = make_prod_client()
    owner = LaunchUser(app.app, prod_engine, "owner@example.com")
    company = owner.ready()
    keeper = LaunchUser(app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "bookkeeper")
    owner.set_limits(seats=2)
    with Session(prod_engine) as db:
        assert limits.seats_used(db, uuid.UUID(company)) == 1
    # 直接指派的記帳士不佔名額：還能邀請一位會計，也能再邀請記帳士
    res = owner.post(
        f"{COMPANY}/members/invite", {"email": "a@example.com", "roles": ["accountant"]}
    )
    assert res.status_code == 200, res.text
    res = owner.post(
        f"{COMPANY}/members/invite", {"email": "b@example.com", "roles": ["bookkeeper"]}
    )
    assert res.status_code == 200, res.text
    add_member(prod_engine, LaunchUser(app.app, prod_engine, "c@example.com"), company, "sales")
    res = owner.post(f"{COMPANY}/members/invite", {"email": "d@example.com", "roles": ["sales"]})
    assert error(res) == (403, "plan_seats")
    # 記帳士改成佔名額的角色也受上限限制
    res = owner.patch(f"{COMPANY}/members/{keeper.account_id}", {"roles": ["accountant"]})
    assert error(res) == (403, "plan_seats")


# --- 背景工作與事件讀取方 --------------------------------------------------------------


def test_job_deferred_while_read_only(
    owner: LaunchUser, prod_engine: Engine, prod_settings: Settings
) -> None:
    company = uuid.UUID(owner.ready())
    seen: list[str] = []

    def handler(ctx: jobs.JobContext) -> None:
        try:
            ctx.run_system(
                company_id=company,
                action=TOUCH,
                handler=_noop,
                payload={},
                key=f"launch-job:{ctx.job.id}",
            )
        except Exception:  # 吞掉 Exception 的 handler 也擋不住 Deferred（preflight R-4）
            seen.append("swallowed")
            raise
        seen.append("ran")

    jobs.register_kind(JOB_KIND, handler, max_attempts=2)
    try:
        with Session(prod_engine) as db:
            job_id = jobs.insert_job(db, JOB_KIND, {}, company_id=company)
            db.commit()
        owner.set_limits(write_allowed=False, read_only_reason="past_due")
        before = clock.utcnow()
        assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 1
        with prod_engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT status, attempts, run_after, locked_by, last_error, finished_at "
                    "FROM bg_job WHERE id = :id"
                ),
                {"id": job_id},
            ).one()
        assert row.status == "queued"
        assert row.attempts == 0
        assert row.locked_by is None and row.last_error is None and row.finished_at is None
        assert row.run_after >= before + timedelta(minutes=59)
        assert seen == []
        # 延後的工作在時間到之前不會執行；一再延後也不會用完次數
        assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 0
        for _ in range(3):
            with prod_engine.begin() as conn:
                conn.execute(
                    text("UPDATE bg_job SET run_after = now() - interval '1 s' WHERE id = :id"),
                    {"id": job_id},
                )
            assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 1
        assert _scalar(prod_engine, "SELECT attempts FROM bg_job WHERE id = :id", id=job_id) == 0

        owner.clear_limits()
        with prod_engine.begin() as conn:
            conn.execute(
                text("UPDATE bg_job SET run_after = now() - interval '1 s' WHERE id = :id"),
                {"id": job_id},
            )
        assert run_due_once(prod_engine, prod_settings, kind=JOB_KIND) == 1
        assert _scalar(prod_engine, "SELECT status FROM bg_job WHERE id = :id", id=job_id) == "done"
        assert seen == ["ran"]
    finally:
        jobs.unregister_kind(JOB_KIND)


def test_consumer_pauses_while_read_only(
    owner: LaunchUser, erp_app: TestClient, prod_engine: Engine, prod_settings: Settings
) -> None:
    owner.ready()
    company = _company(owner)
    other = LaunchUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    processed: list[tuple[uuid.UUID, int]] = []

    def touch(event_payload: dict[str, Any]) -> Callable[[CommandContext, dict[str, Any]], None]:
        def handler(ctx: CommandContext, _payload: dict[str, Any]) -> None:
            assert ctx.workspace is not None
            processed.append((ctx.workspace.id, int(event_payload["i"])))
            return None

        return handler

    def consumer(_db: Session, event: events.BusinessEventRow, settings: Settings) -> None:
        events.run_system(
            prod_engine,
            settings,
            event,
            action=TOUCH,
            handler=touch(event.payload),
            payload={"event": event.id},
            key=f"launch:{event.id}",
        )

    events.register_consumer(
        CONSUMER, consumer, event_types=frozenset({"test.happened"}), with_settings=True
    )
    try:
        owner.set_limits(write_allowed=False, read_only_reason="trial_expired")
        # 唯讀期間以放行的系統命令寫入 3 筆事件；另一家公司照常
        _run(prod_engine, prod_settings, company, EMIT_ALLOWED, emit_handler, {"n": 3})
        _run(prod_engine, prod_settings, _company(other), EMIT_ALLOWED, emit_handler, {"n": 1})

        assert events.consume(prod_engine, CONSUMER, settings=prod_settings) == 1
        assert processed == [(_company(other), 0)]
        cursor = _scalar(
            prod_engine,
            "SELECT last_seq FROM evt_consumer_cursor WHERE consumer = :n AND company_id = :c",
            n=CONSUMER,
            c=company,
        )
        assert cursor == 0
        failures = _scalar(
            prod_engine, "SELECT count(*) FROM evt_consumer_failure WHERE consumer = :n", n=CONSUMER
        )
        assert failures == 0
        # 再跑一輪也一樣停住
        assert events.consume(prod_engine, CONSUMER, settings=prod_settings) == 0

        owner.clear_limits()
        assert events.consume(prod_engine, CONSUMER, settings=prod_settings) == 3
        assert processed[1:] == [(company, 0), (company, 1), (company, 2)]
        assert (
            _scalar(
                prod_engine,
                "SELECT last_seq FROM evt_consumer_cursor WHERE consumer = :n AND company_id = :c",
                n=CONSUMER,
                c=company,
            )
            == 3
        )
    finally:
        events.unregister_consumer(CONSUMER)


# --- API 金鑰 --------------------------------------------------------------------------


def test_api_keys_limit_hook(erp_app: TestClient, prod_engine: Engine) -> None:
    dev = DevUser(erp_app.app, prod_engine, "dev@example.com")
    dev.ready()
    site = dev.website()
    LaunchUser.set_limits(dev, api_keys=1)  # type: ignore[arg-type]
    assert dev.create_key({"channel_account_id": site}).status_code == 200
    res = dev.create_key({"channel_account_id": site})
    assert error(res) == (409, "api_key_limit")
    # 沒有來源時沿用子專案 5 的預設（不限制）
    LaunchUser.clear_limits(dev)  # type: ignore[arg-type]
    assert dev.create_key({"channel_account_id": site}).status_code == 200


# --- 模組閘只對業務模組 ----------------------------------------------------------------


def test_module_gate_only_for_business_modules(owner: LaunchUser) -> None:
    """平台功能（沒有 ModuleSpec，例如匯入的 `migration`）不在 `workspace.modules`，
    不經過模組閘（preflight R-1）；業務模組照舊 403 module_disabled。"""
    owner.ready("retail")
    with pytest.raises(Exception) as caught:
        pipeline.module_gate(_workspace(owner), "manufacturing")
    assert getattr(caught.value, "code", None) == "module_disabled"
    pipeline.module_gate(_workspace(owner), "migration")
    pipeline.module_gate(_workspace(owner), None)


def _workspace(user: LaunchUser) -> Any:
    from src.platform.context import WorkspaceRow

    with Session(user.engine, expire_on_commit=False) as db:
        found = db.get(WorkspaceRow, _company(user))
        assert found is not None
        return found


# --- 修正第 1 輪 -----------------------------------------------------------------------


def test_offboarding_and_export_allowed_while_read_only(
    owner: LaunchUser, erp_app: TestClient, prod_engine: Engine, outbox: list[dict[str, str]]
) -> None:
    """移除成員、作廢邀請（只減少存取權）與會計封存包匯出（取回資料）在唯讀時放行；
    新的邀請照樣被擋。"""
    company = owner.ready()
    leaver = LaunchUser(erp_app.app, prod_engine, "leaver@example.com")
    add_member(prod_engine, leaver, company, "sales")
    res = owner.post(f"{COMPANY}/members/invite", {"email": "p@example.com", "roles": ["sales"]})
    assert res.status_code == 200, res.text
    invitation = res.json()["result"]

    owner.set_limits(write_allowed=False, read_only_reason="cancelled")
    res = owner.post(f"{COMPANY}/members/invite", {"email": "q@example.com", "roles": ["sales"]})
    assert error(res) == (403, "read_only")
    res = owner.send("DELETE", f"{COMPANY}/invitations/{invitation}")
    assert res.status_code == 200, res.text
    res = owner.send("DELETE", f"{COMPANY}/members/{leaver.account_id}")
    assert res.status_code == 200, res.text
    assert leaver.get(COMPANY).status_code == 404

    for action in ("archive.export_all", "company.member_remove", "company.invitation_revoke"):
        assert commands.get(action).allowed_when_read_only, action
        assert limits.required_read_only(action), action


def test_unmatched_patterns_listed_not_fatal(prod_settings: Settings) -> None:
    unmatched = limits.unmatched_patterns(commands.all_commands())
    # 之後的子專案才登記的命令：只列出，不擋啟動
    assert "privacy.*" not in unmatched  # Task 20 已登記
    assert "legal.accept" not in unmatched  # Task 21 已登記
    assert "diagnostics.generate" not in unmatched  # Task 18 已登記
    assert "license.upload" not in unmatched  # Task 15 已登記
    assert "billing.choose_plan" not in unmatched  # Task 8 已登記
    assert "posting.post_event" not in unmatched
    commands.validate_all(prod_settings)


def test_platform_job_skips_read_only_company(
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台層工作（`company_id` 為空）逐公司處理：唯讀的公司照樣拋 403、由工作略過，後面的
    公司照常產生；工作完成（done），不會延後也不會堆積（修正第 1 輪 C-1）。"""
    from src.modules.erp import jobs as erp_jobs
    from tests.erp.accounting.helpers import AccUser
    from tests.erp.accounting.year_helpers import RECURRING, pin

    nov20 = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
    dec5 = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)  # 台北 12/05 07:00
    pin(monkeypatch, nov20)
    companies: list[str] = []
    for index, email in enumerate(("a@example.com", "b@example.com")):
        user = AccUser(erp_app.app, prod_engine, email)
        companies.append(user.ready_books(tax_id=TAX_IDS[index]))
        user.set_opening("2026-10-01")
        source = user.post_voucher(
            "2026-11-05", [("depreciation", 1000, 0), ("1432", 0, 1000)], "每月提列折舊"
        )
        body = {"from_voucher_id": source, "name": "每月折舊", "day_of_month": 5}
        user.ok(user.post(RECURRING, body))
    # 到期清單依公司 id 排序：讓排在前面的那家唯讀
    first, second = sorted(companies)
    set_limits(first, write_allowed=False, read_only_reason="cancelled")

    pin(monkeypatch, dec5)

    def drafts(company: str) -> int:
        return int(
            _scalar(
                prod_engine,
                "SELECT count(*) FROM acc_voucher"
                " WHERE company_id = :c AND source_kind = 'recurring'",
                c=company,
            )
        )

    for _ in range(2):
        with Session(prod_engine) as db:
            jobs.insert_job(db, erp_jobs.RECURRING_KIND, {}, company_id=None)
            db.commit()
        assert jobs.run_once(prod_engine, prod_settings, kind=erp_jobs.RECURRING_KIND) == 1
    assert drafts(first) == 0
    assert drafts(second) == 1
    failure = _scalar(
        prod_engine, "SELECT last_failure FROM acc_recurring WHERE company_id = :c", c=first
    )
    assert "read_only" in failure
    statuses = _scalar(
        prod_engine,
        "SELECT array_agg(status ORDER BY id) FROM bg_job WHERE kind = :k",
        k=erp_jobs.RECURRING_KIND,
    )
    assert statuses == ["done", "done"]


def test_migration_commands_follow_plan_checks(owner: LaunchUser) -> None:
    """搬遷（平台功能 `migration`，沒有 ModuleSpec）的寫入：唯讀時一律 403 read_only（略過、
    取消略過、開帳日都會寫入，不在放行清單）；不受方案模組限制；讀取照常（Task 3 合併）。"""
    owner.ready()
    status = "/api/v1/migration/status"
    for action in ("migration.skip_step", "migration.unskip_step", "migration.set_opening_date"):
        assert not commands.get(action).allowed_when_read_only, action
        assert not limits.required_read_only(action), action
        assert not limits.is_business_module(commands.module_of(action))

    # 方案不含任何業務模組：搬遷照樣可以操作（平台功能不受方案模組限制）
    owner.set_limits(modules=[])
    res = owner.post("/api/v1/migration/skip", {"kind": "migration.warehouse"})
    assert res.status_code == 200, res.text

    owner.set_limits(write_allowed=False, read_only_reason="license_expired")
    for path in ("/api/v1/migration/skip", "/api/v1/migration/unskip"):
        res = owner.post(path, {"kind": "migration.warehouse"})
        assert error(res) == (403, "read_only")
        assert res.json()["error"]["detail"] == {"reason": "license_expired"}
    res = owner.post("/api/v1/migration/opening-date", {"opening_date": "2026-01-01"})
    assert error(res) == (403, "read_only")
    assert owner.get(status).status_code == 200

    owner.clear_limits()
    res = owner.post("/api/v1/migration/unskip", {"kind": "migration.warehouse"})
    assert res.status_code == 200, res.text
