"""建立公司之後啟用模組（SP6 使用者決定 (c)）。

- 清單、名稱與說明來自 ModuleSpec，相依來自 `PRODUCTION_MODULE_DEPENDENCIES`，方案來自 `limits`；
- 只有 `company:manage`（老闆）能啟用，經過命令管線並寫稽核；
- 啟用會計：補上會計設定與科目表；開帳日以來、會計還沒啟用時發生的事件由同一個入帳讀取方補上
  傳票（記在單據當天）；下一步連到期初餘額（還沒完成搬遷時到搬遷精靈）。
"""

import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.catalog import templates
from src.modules.company import service as company_service
from src.modules.erp.accounting.posting import consumer as posting_consumer
from src.platform import limits
from tests.erp.accounting.helpers import AccUser, consume_all, emit_test_event, posting_logs
from tests.erp.helpers import add_member
from tests.job_helpers import run_due_once
from tests.launch.helpers import set_limits
from tests.prod_helpers import error

MODULES = "/api/v1/company/modules"
ENABLE = f"{MODULES}/enable"
WITHOUT = ("accounting", "einvoice", "settlement_inbox")


@pytest.fixture
def without_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    """建立的公司不含會計（與依賴會計的模組）、電子發票：模擬會計上線前建立的公司。"""
    original = templates.resolve_modules

    def resolve(industry: str, modules: list[str] | None, *, production: bool = False):
        return [m for m in original(industry, modules, production=production) if m not in WITHOUT]

    monkeypatch.setattr(company_service, "resolve_modules", resolve)


@pytest.fixture
def boss(erp_app: TestClient, prod_engine: Engine, without_accounting: None) -> AccUser:
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready("retail")
    return user


def _items(user: AccUser) -> dict[str, dict]:
    return {i["key"]: i for i in user.ok(user.get(MODULES))["items"]}


def _enable(user: AccUser, module: str):
    return user.post(ENABLE, {"module": module})


def _rows(engine: Engine, sql: str, **params: object) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def test_catalog_from_module_specs(boss: AccUser, erp_app: TestClient):
    items = _items(boss)
    # 清單是正式版開放的模組，順序與名稱、說明都來自登錄
    from src.platform import registry

    assert list(items) == registry.production_ready_modules()
    for key, item in items.items():
        spec = registry.get_spec(key, registry.PRODUCTION)
        assert spec is not None
        assert (item["label"], item["description"]) == (spec.label, spec.description)
        assert item["description"]
    accounting = items["accounting"]
    assert (accounting["enabled"], accounting["can_enable"], accounting["reason"]) == (
        False,
        True,
        None,
    )
    assert "開帳日" in accounting["notice"] and "補上傳票" in accounting["notice"]
    assert accounting["confirm"] == "啟用後不能關閉，確定要啟用嗎？"
    assert items["settlement_inbox"]["confirm"] is None
    assert accounting["next"] is None
    # 相依：撥款報表要先有會計；電子發票只要銷售（已啟用）
    assert items["settlement_inbox"]["can_enable"] is False
    assert items["settlement_inbox"]["reason"] == "要先啟用會計模組"
    assert items["einvoice"]["can_enable"] is True
    assert items["sales"]["enabled"] is True and items["sales"]["reason"] is None
    res = _enable(boss, "settlement_inbox")
    assert error(res) == (409, "module_dependency")
    assert res.json()["error"]["detail"] == {"missing": ["accounting"]}


def test_enable_accounting_backfills_events_since_opening(boss: AccUser, erp_app: TestClient):
    settings = erp_app.app.state.settings
    boss.set_opening("2026-10-01")
    customer = boss.create_customer("好客商行")
    order = str(uuid.uuid4())
    # 會計還沒啟用時發生的事件：讀取方讀過去、不入帳
    event_id = emit_test_event(
        boss.engine,
        settings,
        boss.company_id,
        "sales.deposit_invoiced",
        {
            "order_id": order,
            "customer_id": customer,
            "request_id": 1,
            "invoice_no": "AB12345678",
            "invoice_date": "2026-10-15",
            "net": 1000,
            "tax": 50,
            "total": 1050,
        },
        doc=("sal_order", order, "SO-202610-0001"),
        occurred_on=date(2026, 10, 15),
    )
    # 開帳日之前的事件（例如不受單據日期檢查的資料）：補傳票時記為不需要入帳
    early = emit_test_event(
        boss.engine,
        settings,
        boss.company_id,
        "sales.deposit_invoiced",
        {
            "order_id": order,
            "customer_id": customer,
            "request_id": 2,
            "invoice_no": "AB12345670",
            "invoice_date": "2026-09-20",
            "net": 100,
            "tax": 5,
            "total": 105,
        },
        doc=("sal_order", order, "SO-202610-0001"),
        occurred_on=date(2026, 9, 20),
    )
    consume_all(boss.engine, settings)
    assert posting_logs(boss.engine) == []
    assert _rows(boss.engine, "SELECT * FROM acc_company_setting") == []

    res = _enable(boss, "accounting")
    assert res.status_code == 200, res.text
    assert res.json()["result"] == "accounting"
    view = boss.view()
    assert "accounting" in view["modules"]
    # 會計設定與範本科目表（與建立公司相同）
    [setting] = _rows(boss.engine, "SELECT * FROM acc_company_setting")
    assert setting["company_id"] == uuid.UUID(boss.company_id)
    assert boss.acc_account_id("ar")
    # 稽核：目標是模組，變動是啟用前後的模組
    [audit] = _rows(boss.engine, "SELECT * FROM audit_log WHERE event = 'company.module_enable'")
    assert (audit["target_kind"], audit["target_id"]) == ("company_module", "accounting")
    assert "accounting" in audit["changes"]["modules"]["to"]
    assert "accounting" not in audit["changes"]["modules"]["from"]

    # 補傳票：背景工作把游標退回，讀取方從頭再讀，記在單據當天
    # 補傳票的工作執行前，讀取方對這家公司暫停（不會先處理啟用之後的新事件）
    consume_all(boss.engine, settings)
    assert posting_logs(boss.engine) == []
    assert run_due_once(boss.engine, settings, kind=posting_consumer.BACKFILL) == 1
    consume_all(boss.engine, settings)
    [log] = posting_logs(boss.engine, event_id)
    assert log["status"] == "posted", log
    [skipped] = posting_logs(boss.engine, early)
    assert (skipped["status"], skipped["voucher_id"]) == ("skipped", None)
    assert skipped["message"] == "開帳日之前的交易由期初餘額涵蓋，不需要入帳"
    voucher = boss.voucher(str(log["voucher_id"]))
    assert voucher["voucher_date"] == "2026-10-15"
    # 再處理一次不會重複入帳
    assert run_due_once(boss.engine, settings, kind=posting_consumer.BACKFILL) == 0
    with boss.engine.begin() as conn:
        conn.execute(
            text("UPDATE evt_consumer_cursor SET last_seq = 0 WHERE consumer = :n"),
            {"n": posting_consumer.NAME},
        )
    consume_all(boss.engine, settings)
    assert (
        len(_rows(boss.engine, "SELECT id FROM acc_voucher WHERE source_kind = 'business_event'"))
        == 1
    )

    # 下一步：期初餘額（還沒完成搬遷：到搬遷精靈；已完成：到期初餘額頁）
    items = _items(boss)
    accounting = items["accounting"]
    assert (accounting["enabled"], accounting["can_enable"], accounting["notice"]) == (
        True,
        False,
        None,
    )
    assert accounting["next"]["to"] == "/erp/migration"
    with boss.engine.begin() as conn:
        conn.execute(
            text("UPDATE mig_settings SET opening_status = 'completed' WHERE company_id = :c"),
            {"c": boss.company_id},
        )
    assert _items(boss)["accounting"]["next"]["to"] == "/erp/accounting/opening"
    # 選「沒有期初餘額」後沒有下一步
    assert boss.post("/api/v1/accounting/opening/skip", {}).status_code == 200
    assert _items(boss)["accounting"]["next"] is None
    # 已啟用
    assert error(_enable(boss, "accounting")) == (409, "module_enabled")
    # 撥款報表的相依已滿足
    assert _items(boss)["settlement_inbox"]["can_enable"] is True


def test_enable_einvoice_creates_setting(boss: AccUser):
    assert _rows(boss.engine, "SELECT * FROM einvoice_setting") == []
    assert _enable(boss, "einvoice").status_code == 200
    [setting] = _rows(boss.engine, "SELECT * FROM einvoice_setting")
    assert setting["status"] == "not_configured"
    item = _items(boss)["einvoice"]
    assert item["enabled"] is True
    assert item["next"]["to"] == "/erp/einvoice/setup"


def test_enable_rules_permission_and_plan(boss: AccUser, erp_app: TestClient, prod_engine: Engine):
    settings = erp_app.app.state.settings
    assert error(boss.post(ENABLE, {"module": "wallets"})) == (422, "module_invalid")
    assert error(boss.post(ENABLE, {"module": "accounting", "x": 1})) == (422, "payload_invalid")
    assert error(boss.post(ENABLE, {})) == (422, "payload_invalid")

    # 方案不含會計：清單說明原因、啟用 403（訊息與管線相同）
    set_limits(boss.company_id, modules=set(limits.defaults(settings).modules) - {"accounting"})
    item = _items(boss)["accounting"]
    assert (item["can_enable"], item["reason"]) == (False, limits.PLAN_MODULE_GENERIC)
    res = _enable(boss, "accounting")
    assert error(res) == (403, "plan_module")
    assert res.json()["error"]["message"] == limits.PLAN_MODULE_GENERIC

    # 會計人員看得到清單，但不能啟用
    set_limits(boss.company_id, modules=set(limits.defaults(settings).modules))
    clerk = AccUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, boss.company_id, "accountant")
    item = _items(clerk)["accounting"]
    assert (item["can_enable"], item["reason"]) == (False, "只有老闆可以啟用模組")
    assert error(_enable(clerk, "accounting")) == (403, "permission_denied")
    assert "accounting" not in boss.view()["modules"]


def test_dead_backfill_is_visible_and_can_be_retried(boss: AccUser, erp_app: TestClient):
    """補傳票的工作放棄（dead）：讀取方繼續暫停，入帳待處理與月結顯示問題，按「重新補傳票」再排一次。"""
    from sqlmodel import Session

    from src.modules.erp.accounting.closing import checks

    settings = erp_app.app.state.settings
    boss.set_opening("2026-10-01")
    customer = boss.create_customer("好客商行")
    order = str(uuid.uuid4())
    event_id = emit_test_event(
        boss.engine,
        settings,
        boss.company_id,
        "sales.deposit_invoiced",
        {
            "order_id": order,
            "customer_id": customer,
            "request_id": 1,
            "invoice_no": "AB12345678",
            "invoice_date": "2026-10-15",
            "net": 1000,
            "tax": 50,
            "total": 1050,
        },
        doc=("sal_order", order, "SO-202610-0001"),
        occurred_on=date(2026, 10, 15),
    )
    consume_all(boss.engine, settings)
    assert _enable(boss, "accounting").status_code == 200
    with boss.engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET status = 'dead', attempts = max_attempts WHERE kind = :k"),
            {"k": posting_consumer.BACKFILL},
        )
    consume_all(boss.engine, settings)
    assert posting_logs(boss.engine) == []
    pending = boss.ok(boss.get("/api/v1/accounting/posting/pending"))
    [notice] = pending["notices"]
    assert notice["code"] == "backfill_dead"
    assert notice["actions"] == [{"verb": "backfill_retry", "label": "重新補傳票"}]
    with Session(boss.engine) as db:
        found = checks.documents(db, boss.company_id, "202610")
    assert any(r.required and "補上傳票" in r.text for r in found.required)

    res = boss.post("/api/v1/accounting/posting/backfill-retry", {})
    assert res.status_code == 200, res.text
    assert error(boss.post("/api/v1/accounting/posting/backfill-retry", {})) == (
        409,
        "backfill_not_failed",
    )
    assert run_due_once(boss.engine, settings, kind=posting_consumer.BACKFILL) == 1
    consume_all(boss.engine, settings)
    [log] = posting_logs(boss.engine, event_id)
    assert log["status"] == "posted"
    assert boss.ok(boss.get("/api/v1/accounting/posting/pending"))["notices"] == []
