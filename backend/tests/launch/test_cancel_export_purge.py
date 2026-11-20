"""停止訂閱、完整資料匯出包、停用期滿刪除與統一編號釋出（子專案 6 Task 10）。

雲端版測試設定營運公司（preflight R-6），重新登記 `billing` 的限制來源與種子方案（R-23）。
存放空間（`APP__STORAGE_DIR`）指到每個測試自己的暫存資料夾，附件、封存包與匯出包都寫在那裡。
電子發票一律走模擬加值中心（`tests.erp.einvoice.conftest` 的 fixture），不連外。
"""

import hashlib
import inspect
import io
import json
import re
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session
from starlette.routing import Mount

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.billing import bills, cancel, limits_source, purge, subscription, tick
from src.platform import commands, company_data, events, jobs, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext
from tests.erp import system_helpers
from tests.erp.accounting.helpers import consume_all
from tests.erp.developer.helpers import DEV
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import ITEMS, add_member, erp_ctx
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser, seed_plans
from tests.launch.test_platform_imports import closure
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, User, error

OPERATOR = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
LIMITS = "/api/v1/limits"
CANCEL = "/api/v1/billing/cancel"
RESUME = "/api/v1/billing/resume"
EXPORT = "/api/v1/company/export"
EXPORTS = "/api/v1/company/exports"
JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x01" * 64


@pytest.fixture
def cloud(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    return make_prod_client(
        deployment="cloud",
        mail=CLOUD_MAIL,
        public_url=SITE,
        storage_dir=str(tmp_path),
        billing={"operator_company_id": str(OPERATOR)},
    )


@pytest.fixture(autouse=True)
def _billing(prod_engine: Engine) -> Iterator[None]:
    saved = list(subscription._PAID_CHECK)
    limits_source.install()
    bills.install()
    seed_plans(prod_engine)
    yield
    subscription._PAID_CHECK[:] = saved


@pytest.fixture
def boss(cloud: TestClient, prod_engine: Engine) -> LaunchUser:
    return LaunchUser(cloud.app, prod_engine, "boss@example.com")


class RichUser(EinvUser):
    """子專案 2–5 的資料：商品、客戶、庫存、訂單、出貨、電子發票（含明細）、傳票、原始憑證附件、
    API 金鑰與稽核紀錄。"""

    def build(self, tax_id: str) -> str:
        company = self.ready_einvoice(tax_id=tax_id)
        self.sell()
        self.run_jobs()
        consume_all(self.engine, self.app_settings)
        today = clock.utcnow().astimezone(clock.TAIPEI).date().isoformat()
        bank = self.bank_account()
        code = self.bank_account_code(bank)
        self.post_voucher(today, [(code, 50000, 0), ("3111", 0, 50000)], "股東投入資本")
        assert self.ok(self.upload(JPG + tax_id.encode()))["result"]
        res = self.put_keys("test", "MERCHANT1", "HK_TEST_9876543210ab", "IV_TEST_1234567890cd")
        assert res.status_code == 200, res.text
        self.channel("官網")
        res = self.post(f"{DEV}/keys", {"name": "官網"})
        assert res.status_code == 200, res.text
        return company


def _settings(client: TestClient) -> Settings:
    return client.app.state.settings  # type: ignore[attr-defined]


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _set(engine: Engine, company: str, **fields: Any) -> None:
    assignments = ", ".join(f"{k} = :{k}" for k in fields)
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE billing_subscription SET {assignments} WHERE company_id = :c"),
            {"c": company, **fields},
        )


def _sub(engine: Engine, company: str) -> dict[str, Any]:
    [row] = _rows(engine, "SELECT * FROM billing_subscription WHERE company_id = :c", c=company)
    return row


def _tick(client: TestClient, engine: Engine, now: datetime) -> int:
    job = jobs.JobContext(
        engine=engine,
        settings=_settings(client),
        job=jobs.JobRow(
            id=0, kind=tick.TICK_KIND, company_id=None, payload={}, run_after=now, created_at=now
        ),
        now=now,
    )
    return tick.run(job, now)


@contextmanager
def _at(monkeypatch: pytest.MonkeyPatch, when: datetime) -> Iterator[None]:
    """背景工作以 `when` 為現在執行（`run_once` 取工作與 handler 的 `job.now`）。"""
    with monkeypatch.context() as patch:
        patch.setattr(clock, "utcnow", lambda: when)
        yield


def _run_kind(client: TestClient, engine: Engine, kind: str) -> int:
    total = 0
    while run_due_once(engine, _settings(client), kind=kind):
        total += 1
        assert total < 20
    return total


def _counts(engine: Engine, company: str) -> dict[str, int]:
    """每一張公司表與明細表中這家公司的列數（由資料庫結構推得）。"""
    with Session(engine) as db:
        schema = company_data.discover(db)
        return {
            table: int(
                db.execute(
                    text(
                        f"SELECT count(*) FROM {company_data.quote(table)} "
                        f"WHERE {schema.condition(table)}"
                    ),
                    {"company": company},
                ).scalar_one()
            )
            for table in sorted(schema.tables)
        }


def _taipei_midnight_today() -> datetime:
    return subscription.taipei_midnight(subscription.taipei_date(clock.utcnow()))


# --- 停止訂閱 ---------------------------------------------------------------------------


def test_cancel_requires_download_confirmation(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    company = boss.ready()
    end = _taipei_midnight_today()
    _set(
        prod_engine,
        company,
        status="active",
        plan_code="standard",
        current_period_start=end - timedelta(days=365),
        current_period_end=end,
        trial_ends_at=None,
    )
    res = boss.post(CANCEL, {})
    assert error(res) == (422, "download_confirm_required")
    assert res.json()["error"]["message"] == (
        "請先下載完整資料匯出包並勾選『我已下載並保存完整資料』"
    )
    assert error(boss.post(CANCEL, {"confirm_downloaded": False})) == (
        422,
        "download_confirm_required",
    )
    assert error(boss.post(CANCEL, {"confirm_downloaded": "true"})) == (
        422,
        "download_confirm_required",
    )
    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    row = _sub(prod_engine, company)
    assert row["status"] == "active" and row["cancel_requested_at"] is not None
    assert error(boss.post(CANCEL, {"confirm_downloaded": True})) == (409, "cancel_requested")
    # 本期還沒結束：照常使用
    boss.ok(boss.post(ITEMS, {"name": "停用前"}))

    # 本期結束：每日排程轉為停用，唯讀 90 天
    assert _tick(cloud, prod_engine, clock.utcnow()) == 1
    row = _sub(prod_engine, company)
    assert row["status"] == "cancelled" and row["read_only_reason"] == "cancelled"
    assert row["purge_after"] == end + timedelta(days=90)
    body = boss.ok(boss.get(LIMITS))
    assert body["write_allowed"] is False and body["read_only_reason"] == "cancelled"
    assert body["days_left"] == 90
    assert error(boss.post(ITEMS, {"name": "停用後"})) == (403, "read_only")
    # 唯讀時照樣可以申請完整資料匯出包
    export_id = boss.ok(boss.post(EXPORT, {}))["result"]
    assert _scalar(prod_engine, "SELECT status FROM company_export WHERE id = :i", i=export_id)
    # 停用中恢復訂閱：排入新帳單（付款後恢復）
    boss.ok(boss.post(RESUME, {}))
    jobs_sql = "SELECT payload FROM bg_job WHERE kind = 'billing.issue_bill'"
    [payload] = [r["payload"] for r in _rows(prod_engine, jobs_sql)]
    assert payload["company_id"] == company


def test_cancel_withdrawn_and_trial_cancel(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """尚未生效的停止可以取消；試用中停止時，試用結束轉為停用（不是試用到期唯讀）。"""
    company = boss.ready()
    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    boss.ok(boss.post(RESUME, {}))
    assert _sub(prod_engine, company)["cancel_requested_at"] is None
    assert error(boss.post(RESUME, {})) == (409, "subscription_status")
    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    trial_end = _sub(prod_engine, company)["trial_ends_at"]
    _tick(cloud, prod_engine, trial_end + timedelta(hours=1))
    row = _sub(prod_engine, company)
    assert (row["status"], row["read_only_reason"]) == ("cancelled", "cancelled")
    assert row["purge_after"] == trial_end + timedelta(days=90)
    # 逾期時停止：立即停用
    other = LaunchUser(cloud.app, prod_engine, "late@example.com")
    late = other.ready(tax_id=TAX_IDS[1])
    _set(prod_engine, late, status="past_due", plan_code="standard")
    other.ok(other.post(CANCEL, {"confirm_downloaded": True}))
    row = _sub(prod_engine, late)
    assert row["status"] == "cancelled" and row["purge_after"] is not None
    assert error(other.post(CANCEL, {"confirm_downloaded": True})) == (409, "subscription_status")


def test_billing_flags_follow_cancel_and_resume_rules(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """final wave B5：`GET /billing` 的 `subscription` 帶可以停止、恢復訂閱與到期日（畫面照用，
    不自己依狀態推導）；與停止、恢復命令實際接受的狀態一致。"""
    company = boss.ready()

    def flags() -> tuple[bool, bool, dict[str, str] | None]:
        sub = boss.ok(boss.get("/api/v1/billing"))["subscription"]
        return sub["can_cancel"], sub["can_resume"], sub["until"]

    trial_end = _sub(prod_engine, company)["trial_ends_at"]
    assert flags() == (True, False, {"label": "試用到", "value": clock.iso(trial_end)})
    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    assert flags()[:2] == (False, True)
    boss.ok(boss.post(RESUME, {}))

    end = _taipei_midnight_today() + timedelta(days=20)
    _set(prod_engine, company, status="active", plan_code="standard", current_period_end=end)
    assert flags() == (True, False, {"label": "這一期到", "value": clock.iso(end)})
    _set(prod_engine, company, status="past_due", grace_ends_at=end)
    assert flags()[:2] == (True, False)
    purge_at = end + timedelta(days=90)
    _set(
        prod_engine, company, status="read_only", read_only_reason="past_due", purge_after=purge_at
    )
    assert flags() == (True, False, {"label": "資料保留到", "value": clock.iso(purge_at)})
    boss.ok(boss.post(CANCEL, {"confirm_downloaded": True}))
    sub = _sub(prod_engine, company)
    assert sub["status"] == "cancelled"
    assert flags() == (
        False,
        True,
        {"label": "資料保留到", "value": clock.iso(sub["purge_after"])},
    )
    # 暫停（平台停權）：兩個都不行，命令也一樣回 409
    _set(prod_engine, company, status="suspended", read_only_reason=None)
    assert flags()[:2] == (False, False)
    assert error(boss.post(CANCEL, {"confirm_downloaded": True})) == (409, "subscription_status")
    assert error(boss.post(RESUME, {})) == (409, "subscription_status")


def _open_bill(engine: Engine, company: str, start: date) -> uuid.UUID:
    bill_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO billing_bill (id, company_id, period_start, period_end, plan_code, "
                "cycle, lines, amount_net, tax, total, status, due_date, operator_company_id, "
                "issued_at, updated_at) VALUES (:id, :c, :s, :e, 'standard', 'monthly', '[]', "
                "1000, 50, 1050, 'open', :s, :op, now(), now())"
            ),
            {
                "id": bill_id,
                "c": company,
                "s": start,
                "e": start + timedelta(days=30),
                "op": OPERATOR,
            },
        )
    return bill_id


def _wait_for_lock_waiter(engine: Engine) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND cardinality(pg_blocking_pids(pid)) > 0"
                )
            ).scalar_one():
                return
        time.sleep(0.05)
    raise AssertionError("另一個交易應該在等帳單的鎖")


@pytest.mark.parametrize("action", ["cancel", "resume", "tick"])
def test_bill_lock_before_subscription_like_pay(
    action: str, boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """最終審查 m-1：停止、恢復訂閱與每日排程的狀態轉換和收款一樣先鎖帳單再鎖訂閱。收款先鎖住
    帳單時，另一方等帳單的鎖、不先拿訂閱的鎖；收款接著鎖訂閱不會死結，帳單付款、訂閱恢復。"""
    company = boss.ready()
    now = clock.utcnow()
    end = _taipei_midnight_today()
    _set(
        prod_engine,
        company,
        status={"cancel": "past_due", "resume": "cancelled", "tick": "active"}[action],
        plan_code="standard",
        cycle="monthly",
        current_period_start=end - timedelta(days=31),
        # 每日排程：本期昨天結束、未付 → 逾期
        current_period_end=end - timedelta(days=1) if action == "tick" else end,
        trial_ends_at=None,
        purge_after=now + timedelta(days=60) if action == "resume" else None,
    )
    bill_id = _open_bill(prod_engine, company, subscription.taipei_date(now) - timedelta(days=1))
    settings = _settings(cloud)
    out: dict[str, Any] = {}

    def other() -> None:
        try:
            if action == "tick":
                out["result"] = _tick(cloud, prod_engine, now)
                return
            with erp_ctx(prod_engine, settings, company) as ctx:
                if action == "resume":
                    out["result"] = cancel.resume(ctx)
                else:
                    out["result"] = cancel.cancel(ctx, confirm_downloaded=True)
        except Exception as exc:  # noqa: BLE001  （死結也要記下來給斷言）
            out["result"] = exc

    with Session(prod_engine) as pay_db:
        bill = bills.lock(pay_db, bill_id)
        assert bill is not None
        thread = threading.Thread(target=other)
        thread.start()
        _wait_for_lock_waiter(prod_engine)
        assert bills.pay(pay_db, bill, payment_ref=None, now=now, source="test")
        pay_db.commit()
    thread.join(60)
    result = out["result"]
    # 恢復訂閱：付款已恢復為付費中，沒有可以恢復的停止訂閱（不是死結）
    if action == "resume":
        assert isinstance(result, Problem) and result.code == "subscription_status", result
    else:
        assert not isinstance(result, Exception), result
    [paid] = _rows(prod_engine, "SELECT status FROM billing_bill WHERE id = :i", i=bill_id)
    assert paid["status"] == "paid"
    assert _sub(prod_engine, company)["status"] == "active"


# --- 完整資料匯出包 ---------------------------------------------------------------------


def _zip(res: Any) -> zipfile.ZipFile:
    assert res.status_code == 200, res.text
    return zipfile.ZipFile(io.BytesIO(res.content))


def test_export_package_contents(
    cloud: TestClient,
    prod_engine: Engine,
    tmp_path: Path,
    outbox: list[dict[str, str]],
) -> None:
    a = RichUser(cloud.app, prod_engine, "a@example.com")
    company_a = a.build(TAX_IDS[0])
    b = RichUser(cloud.app, prod_engine, "b@example.com")
    company_b = b.build(TAX_IDS[1])
    item_sql = "SELECT name FROM inv_item WHERE workspace_id = :c"
    a_items = {r["name"] for r in _rows(prod_engine, item_sql, c=company_a)}
    # 只屬於乙公司的商品（建立公司時兩家都有的「運費」除外）
    b_items = {r["name"] for r in _rows(prod_engine, item_sql, c=company_b)} - a_items
    assert b_items

    export_id = a.ok(a.post(EXPORT, {}))["result"]
    # 同一天再申請：回傳同一個
    assert a.ok(a.post(EXPORT, {}))["result"] == export_id
    assert error(a.get(f"{EXPORT}/{export_id}")) == (409, "export_pending")
    assert _run_kind(cloud, prod_engine, "company_export.build") == 1
    exports = a.ok(a.get(EXPORTS))
    assert "72 小時" in exports["explain"]
    [listed] = exports["items"]
    assert listed["id"] == export_id and listed["status"] == "ready"
    assert listed["status_label"] == "可以下載"
    [mail] = [m for m in outbox if m["subject"] == "【星軌 ERP】完整資料匯出包已完成"]
    assert mail["to"] == "a@example.com"
    assert "72 小時" in mail["body"] and "請妥善保存此檔" in mail["body"]

    pkg = _zip(a.get(f"{EXPORT}/{export_id}"))
    names = pkg.namelist()
    assert {"README.pdf", "data.json", "audit_log.csv"} <= set(names)
    assert any(n.startswith("excel/") and n.endswith(".xlsx") for n in names)
    assert "excel/商品.xlsx" in names and "excel/傳票.xlsx" in names
    assert "excel/電子發票.xlsx" in names
    assert any(n.startswith("pdf/") and n.endswith("日記簿.pdf") for n in names)
    assert pkg.read("README.pdf").startswith(b"%PDF")
    raw = pkg.read("data.json").decode("utf-8")
    data = json.loads(raw)
    assert data["schema_version"] == 1
    assert data["company"]["id"] == company_a and data["company"]["tax_id"] == TAX_IDS[0]
    tables = data["tables"]
    assert tables["inv_item"] and all(r["workspace_id"] == company_a for r in tables["inv_item"])
    assert tables["einvoice"] and tables["einvoice_line"] and tables["acc_voucher"]
    assert tables["sal_shipment"] and tables["audit_log"]
    # 排除的表與密鑰類欄位
    for skipped in ("imp_row", "receipt", "bg_job", "api_key", "integration_credential"):
        assert skipped not in tables
    with Session(prod_engine) as db:
        schema = company_data.discover(db)
    assert "carrier_id_enc" in schema.tables["einvoice"].secret
    for table, rows in tables.items():
        for row in rows:
            assert not set(row) & schema.tables[table].secret, table
    # 成員的名稱、email 與角色（m-8）
    [member] = data["company"]["members"]
    assert member["email"] == "a@example.com" and "owner" in member["roles"]
    # 另一家公司的資料不在其中
    assert company_b not in raw
    assert not any(name in raw for name in b_items)
    audit_csv = pkg.read("audit_log.csv").decode("utf-8-sig")
    assert audit_csv.splitlines()[0].startswith("時間,")
    # 下載寫稽核
    audit = _rows(
        prod_engine,
        "SELECT changes FROM audit_log WHERE company_id = :c "
        "AND event = 'company_export.downloaded'",
        c=company_a,
    )
    assert len(audit) == 1 and audit[0]["changes"]["rows"] > 0
    # 檔案的雜湊與資料列相符
    stored = _rows(prod_engine, "SELECT * FROM company_export WHERE id = :i", i=export_id)[0]
    content = (tmp_path / stored["file_path"]).read_bytes()
    assert hashlib.sha256(content).hexdigest() == stored["sha256"]

    # 只有 owner：會計 403；別家公司的老闆 404
    accountant = RichUser(cloud.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, company_a, "accountant")
    accountant.company_id = company_a
    assert error(accountant.get(f"{EXPORT}/{export_id}"))[0] == 403
    assert error(accountant.post(EXPORT, {}))[0] == 403
    assert error(b.get(f"{EXPORT}/{export_id}")) == (404, "export_missing")

    # 73 小時後：410，檔案刪除
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE company_export SET expires_at = :t WHERE id = :i"),
            {"t": clock.utcnow() - timedelta(hours=1), "i": export_id},
        )
    assert error(a.get(f"{EXPORT}/{export_id}")) == (410, "export_expired")
    assert not (tmp_path / stored["file_path"]).exists()
    assert _scalar(prod_engine, "SELECT status FROM company_export WHERE id = :i", i=export_id) == (
        "expired"
    )


def test_export_too_large_fails(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.modules.company_export import builder

    boss.ready()
    monkeypatch.setattr(builder, "MAX_BYTES", 10)
    export_id = boss.ok(boss.post(EXPORT, {}))["result"]
    _run_kind(cloud, prod_engine, "company_export.build")
    row = _rows(prod_engine, "SELECT * FROM company_export WHERE id = :i", i=export_id)[0]
    assert (row["status"], row["error_code"]) == ("failed", "export_too_large")
    assert error(boss.get(f"{EXPORT}/{export_id}")) == (409, "export_failed")
    # 失敗後同一天可以再申請
    assert boss.ok(boss.post(EXPORT, {}))["result"] != export_id


# --- 期滿刪除 ---------------------------------------------------------------------------


def _purge_due(engine: Engine, company: str) -> None:
    """設定為停用、刪除日期已過（現在的前一天）。"""
    past = clock.utcnow() - timedelta(days=1)
    _set(
        engine,
        company,
        status="cancelled",
        read_only_reason="cancelled",
        read_only_until=past,
        purge_after=past,
    )


def test_purge_only_target_company(
    cloud: TestClient, prod_engine: Engine, tmp_path: Path, outbox: list[dict[str, str]]
) -> None:
    a = RichUser(cloud.app, prod_engine, "a@example.com")
    company_a = a.build(TAX_IDS[0])
    b = RichUser(cloud.app, prod_engine, "b@example.com")
    company_b = b.build(TAX_IDS[1])
    b.ok(b.post(EXPORT, {}))
    _run_kind(cloud, prod_engine, "company_export.build")
    a.ok(a.post(EXPORT, {}))
    _run_kind(cloud, prod_engine, "company_export.build")
    assert (tmp_path / "attachments" / company_a).is_dir()
    assert (tmp_path / "company-exports" / company_a).is_dir()
    before_a = _counts(prod_engine, company_a)
    before_b = _counts(prod_engine, company_b)
    # 兩家都有各種子專案的資料（含只能新增的表）
    for table in (
        "audit_log",
        "inv_move",
        "einvoice",
        "einvoice_line",
        "acc_voucher",
        "evt_business_event",
        "api_key",
        "integration_credential",
        "sal_shipment",
    ):
        assert before_a[table] > 0 and before_b[table] > 0, table

    _purge_due(prod_engine, company_a)
    _tick(cloud, prod_engine, clock.utcnow())
    [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE kind = 'billing.purge'")
    assert job["company_id"] is None and job["payload"] == {"company_id": company_a}
    purge_day = subscription.taipei_date(_sub(prod_engine, company_a)["purge_after"])
    assert job["dedup_key"] == f"billing.purge:{company_a}:{purge_day.isoformat()}"
    assert _run_kind(cloud, prod_engine, purge.KIND) == 1

    after_a = _counts(prod_engine, company_a)
    after_b = _counts(prod_engine, company_b)
    for table, count in after_a.items():
        if table in purge.KEEP:
            continue
        assert count == 0, table
    assert after_b == before_b
    assert after_a["billing_subscription"] == 1
    assert _sub(prod_engine, company_a)["status"] == "closed"
    # 上傳檔與匯出檔刪除，另一家的留著
    assert not (tmp_path / "attachments" / company_a).exists()
    assert not (tmp_path / "company-exports" / company_a).exists()
    assert (tmp_path / "attachments" / company_b).is_dir()
    assert (tmp_path / "company-exports" / company_b).is_dir()

    audit = _rows(
        prod_engine,
        "SELECT action, detail FROM platform_audit_log WHERE company_id = :c "
        "AND action LIKE 'purge.%' ORDER BY id",
        c=company_a,
    )
    assert [r["action"] for r in audit] == ["purge.started", "purge.finished"]
    counts = audit[1]["detail"]["counts"]
    assert counts["audit_log"] == before_a["audit_log"]
    assert counts["einvoice_line"] == before_a["einvoice_line"]
    assert audit[1]["detail"]["rows"] == sum(counts.values())
    [record] = _rows(
        prod_engine, "SELECT * FROM billing_company_record WHERE company_id = :c", c=company_a
    )
    assert record["company_name"] == "甲公司" and record["tax_id"] == TAX_IDS[0]
    assert record["purged_counts"] == counts
    company = _rows(prod_engine, "SELECT * FROM workspace WHERE id = :c", c=company_a)[0]
    assert company["archived_at"] is not None and company["tax_id_released_at"] is not None
    assert company["modules"] == [] and company["tax_id"] == TAX_IDS[0]
    # 被刪公司的登入者：公司清單不再列出，讀取 404
    me = a.ok(a.get("/api/v1/auth/me", company=None))
    assert me["companies"] == [] and me["active_company_id"] is None
    assert error(a.get(LIMITS))[1] == "company_missing"
    # 已刪除的公司不再排入刪除；工作重跑不做事
    _tick(cloud, prod_engine, clock.utcnow() + timedelta(days=1))
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'") == 1


def test_purge_releases_tax_id(boss: LaunchUser, cloud: TestClient, prod_engine: Engine) -> None:
    company = boss.ready()
    newcomer = User(cloud.app, prod_engine, "new@example.com")
    body = {"tax_id": TAX_IDS[0], "name": "新公司", "industry": "retail"}
    assert error(newcomer.post("/api/v1/company", body, company=None)) == (409, "tax_id_taken")
    _purge_due(prod_engine, company)
    purge.purge_company(prod_engine, uuid.UUID(company), clock.utcnow())
    res = newcomer.post("/api/v1/company", body, company=None)
    assert res.status_code == 200, res.text
    assert res.json()["company"]["id"] != company
    # 統一編號只釋出給一家：再建一次照樣 409
    third = User(cloud.app, prod_engine, "third@example.com")
    assert error(third.post("/api/v1/company", body, company=None)) == (409, "tax_id_taken")


def _route_endpoints(routes: list[Any]) -> Iterator[Callable[..., Any]]:
    """所有路由的 endpoint（含 include_router 後的路由與開放 API 子應用）。"""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route.endpoint
        elif hasattr(route, "original_router"):
            yield from _route_endpoints(route.original_router.routes)
        elif isinstance(route, Mount) and hasattr(route.app, "routes"):
            yield from _route_endpoints(route.app.routes)


def test_purge_not_reachable_from_api(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    endpoints = list(_route_endpoints(cloud.app.routes))
    assert len(endpoints) > 100
    modules = sorted({e.__module__ for e in endpoints if e.__module__.startswith("src.")})
    reachable = closure(modules)
    assert purge.__name__ not in reachable
    assert tick.__name__ not in reachable
    for endpoint in endpoints:
        try:
            source = inspect.getsource(endpoint)
        except (OSError, TypeError):
            continue
        assert "purge_company" not in source
    # 刪除日期還沒到：拋 RuntimeError
    company = boss.ready()
    with pytest.raises(RuntimeError):
        purge.purge_company(prod_engine, uuid.UUID(company), clock.utcnow())
    _set(prod_engine, company, status="cancelled", purge_after=clock.utcnow() + timedelta(days=2))
    with pytest.raises(RuntimeError):
        purge.purge_company(prod_engine, uuid.UUID(company), clock.utcnow())
    assert _sub(prod_engine, company)["status"] == "cancelled"


def test_purge_flag_scoped(cloud: TestClient, prod_engine: Engine) -> None:
    a = LaunchUser(cloud.app, prod_engine, "a@example.com")
    company_a = a.ready(tax_id=TAX_IDS[0])
    a.ok(a.post(ITEMS, {"name": "甲的商品"}))
    b = LaunchUser(cloud.app, prod_engine, "b@example.com")
    company_b = b.ready(tax_id=TAX_IDS[1])
    b.ok(b.post(ITEMS, {"name": "乙的商品"}))
    delete = "DELETE FROM audit_log WHERE company_id = :c"
    # m-1：旗標符合、但公司還在使用中（訂閱不是可刪除的狀態）：照樣拒絕
    with prod_engine.connect() as conn:
        conn.execute(text(f"SET LOCAL erpcrm.purge_company = '{company_a}'"))
        with pytest.raises(DBAPIError, match="稽核紀錄只能新增"):
            conn.execute(text(delete), {"c": company_a})
        conn.rollback()
    _purge_due(prod_engine, company_a)
    _purge_due(prod_engine, company_b)
    with prod_engine.connect() as conn:
        conn.execute(text(f"SET LOCAL erpcrm.purge_company = '{company_a}'"))
        with pytest.raises(DBAPIError, match="稽核紀錄只能新增"):
            conn.execute(text(delete), {"c": company_b})
        conn.rollback()
    with prod_engine.connect() as conn:
        with pytest.raises(DBAPIError, match="稽核紀錄只能新增"):
            conn.execute(text(delete), {"c": company_a})
        conn.rollback()
    with prod_engine.connect() as conn:
        conn.execute(text(f"SET LOCAL erpcrm.purge_company = '{company_a}'"))
        assert conn.execute(text(delete), {"c": company_a}).rowcount > 0
        # 旗標不放行 TRUNCATE
        with pytest.raises(DBAPIError):
            conn.execute(text("TRUNCATE audit_log"))
        conn.rollback()
    # 交易結束後旗標失效
    with prod_engine.connect() as conn:
        with pytest.raises(DBAPIError):
            conn.execute(text(delete), {"c": company_a})
        conn.rollback()
    assert _scalar(prod_engine, "SELECT count(*) FROM audit_log WHERE company_id = :c", c=company_a)


def test_only_purge_module_sets_purge_flag() -> None:
    """m-1：整個 src 只有 `billing/purge.py` 提到刪除旗標 `erpcrm.purge_company`（唯一設定它的
    地方）。"""
    src = Path(purge.__file__).parents[2]
    assert src.name == "src"
    found = sorted(
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "erpcrm.purge_company" in path.read_text(encoding="utf-8")
    )
    assert found == ["modules/billing/purge.py"]


_ROW_TRIGGERS = text(
    "SELECT c.relname AS table_name, t.tgname, p.proname, p.prosrc, "
    "(t.tgtype & 8) = 8 AS on_delete "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE NOT t.tgisinternal AND n.nspname = 'public' AND (t.tgtype & 1) = 1 "
    "ORDER BY c.relname, t.tgname"
)


def _probe(conn: Any, table: str) -> None:
    """在 `purge_probe` schema 建一張與 `table` 同名、同欄位的表（全部可為空，沒有外鍵與
    trigger）。"""
    probe = f"purge_probe.{company_data.quote(table)}"
    conn.execute(
        text(
            f"CREATE TABLE IF NOT EXISTS {probe} "
            f"(LIKE public.{company_data.quote(table)} INCLUDING DEFAULTS INCLUDING IDENTITY)"
        )
    )
    columns = conn.execute(
        text(
            "SELECT attname FROM pg_attribute WHERE attrelid = CAST(:t AS regclass) "
            "AND attnum > 0 AND NOT attisdropped AND attnotnull AND attidentity = ''"
        ),
        {"t": f"purge_probe.{table}"},
    ).scalars()
    for column in columns:
        conn.execute(
            text(f"ALTER TABLE {probe} ALTER COLUMN {company_data.quote(column)} DROP NOT NULL")
        )


def _probe_row(conn: Any, schema: company_data.CompanySchema, table: str, company: str) -> None:
    """在 probe 表新增一列屬於 `company` 的資料：有公司欄位時直接填；明細表先在上層的 probe
    表新增一列，再以外鍵指向它。"""
    info = schema.tables[table]
    probe = f"purge_probe.{company_data.quote(table)}"
    if info.company_column is not None:
        conn.execute(
            text(f"INSERT INTO {probe} ({company_data.quote(info.company_column)}) VALUES (:c)"),
            {"c": company},
        )
        return
    fk = info.via[0]
    _probe(conn, fk.parent)
    parent = schema.tables[fk.parent]
    assert parent.company_column is not None
    ref = fk.refs[0]
    # 被參照的欄位（上層表的 uuid 主鍵）由程式產生、沒有預設值：自己給一個
    value = conn.execute(
        text(
            f"INSERT INTO purge_probe.{company_data.quote(fk.parent)} "
            f"({company_data.quote(parent.company_column)}, {company_data.quote(ref)}) "
            f"VALUES (:c, gen_random_uuid()) RETURNING {company_data.quote(ref)}"
        ),
        {"c": company},
    ).scalar_one()
    conn.execute(
        text(f"INSERT INTO {probe} ({company_data.quote(fk.cols[0])}) VALUES (:v)"), {"v": value}
    )


def test_every_append_only_trigger_supports_purge(
    cloud: TestClient, prod_engine: Engine, tmp_path: Path
) -> None:
    """所有使用者的列層級 trigger（`pg_trigger`）：會擋下修改或刪除的（函式裡有 RAISE）一律先呼叫
    `erpcrm_purge_row_allowed`；對每張有公司欄位（或掛在下面）的表各插一列，在刪除旗標下刪除，
    沒有任何 trigger 擋下。之後新增的只能新增表沒有支援放行時，這個測試會失敗。"""
    a = RichUser(cloud.app, prod_engine, "a@example.com")
    company = a.build(TAX_IDS[0])
    # 旗標只放行可以刪除的公司（m-1）
    _purge_due(prod_engine, company)
    with Session(prod_engine) as db:
        schema = company_data.discover(db)
        triggers = [dict(r._mapping) for r in db.execute(_ROW_TRIGGERS)]
    in_scope = [t for t in triggers if t["table_name"] in schema.tables]
    guarded = [t for t in in_scope if "RAISE" in t["prosrc"].upper()]
    # platform_audit_log 是保留的表（不刪），它的 trigger 不放行
    missing = sorted(
        {
            t["proname"]
            for t in guarded
            if t["table_name"] not in purge.KEEP and "erpcrm_purge_row_allowed" not in t["prosrc"]
        }
    )
    assert missing == []
    assert any(t["proname"] == "platform_audit_log_immutable" for t in guarded)
    deleting = [t for t in in_scope if t["on_delete"] and t["table_name"] not in purge.KEEP]
    assert {t["table_name"] for t in deleting} >= {
        "audit_log",
        "inv_move",
        "evt_business_event",
        "evt_invoice_request",
        "einvoice",
        "einvoice_line",
        "acc_voucher",
        "acc_voucher_line",
        "integration_credential",
    }
    with prod_engine.connect() as conn:
        conn.execute(text("CREATE SCHEMA purge_probe"))
        for trig in deleting:
            table = trig["table_name"]
            _probe(conn, table)
            conn.execute(
                text(
                    f"CREATE TRIGGER probe_guard BEFORE DELETE ON purge_probe."
                    f"{company_data.quote(table)} FOR EACH ROW EXECUTE FUNCTION "
                    f"public.{company_data.quote(trig['proname'])}()"
                )
            )
            _probe_row(conn, schema, table, company)
            conn.execute(text("SAVEPOINT probe"))
            conn.execute(text(f"SET LOCAL erpcrm.purge_company = '{company}'"))
            deleted = conn.execute(
                text(f"DELETE FROM purge_probe.{company_data.quote(table)}")
            ).rowcount
            assert deleted == 1, (table, trig["proname"])
            conn.execute(text("ROLLBACK TO SAVEPOINT probe"))
            conn.execute(
                text(f"DROP TRIGGER probe_guard ON purge_probe.{company_data.quote(table)}")
            )
            conn.execute(text(f"DELETE FROM purge_probe.{company_data.quote(table)}"))
        conn.rollback()
    # 實際刪除這家公司：每一張只能新增的表都有資料，沒有任何 trigger 擋下
    _purge_due(prod_engine, company)
    counts = purge.purge_company(
        prod_engine, uuid.UUID(company), clock.utcnow(), storage_dir=str(tmp_path)
    )
    for table in (
        "audit_log",
        "inv_move",
        "evt_business_event",
        "einvoice",
        "einvoice_line",
        "acc_voucher",
        "acc_voucher_line",
        "integration_credential",
    ):
        assert counts.get(table, 0) > 0, table
    assert all(v == 0 for k, v in _counts(prod_engine, company).items() if k not in purge.KEEP)


def test_trial_expired_unpaid_purged_after_90_days(
    boss: LaunchUser,
    cloud: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """試用到期未付費（計畫裁定 17a）：唯讀 90 天後與停用一樣刪除並釋出統一編號。"""
    company = boss.ready()
    trial_end = _sub(prod_engine, company)["trial_ends_at"]
    _tick(cloud, prod_engine, trial_end + timedelta(hours=1))
    row = _sub(prod_engine, company)
    assert (row["status"], row["read_only_reason"]) == ("read_only", "trial_expired")
    assert row["purge_after"] == trial_end + timedelta(days=90)
    purge_jobs = "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'"
    _tick(cloud, prod_engine, trial_end + timedelta(days=89))
    assert _scalar(prod_engine, purge_jobs) == 0
    due = trial_end + timedelta(days=90, hours=1)
    _tick(cloud, prod_engine, due)
    _tick(cloud, prod_engine, due + timedelta(hours=1))
    assert _scalar(prod_engine, purge_jobs) == 1
    with _at(monkeypatch, due + timedelta(hours=2)):
        assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert _sub(prod_engine, company)["status"] == "closed"
    assert _counts(prod_engine, company)["inv_warehouse"] == 0
    newcomer = User(cloud.app, prod_engine, "new@example.com")
    body = {"tax_id": TAX_IDS[0], "name": "新公司", "industry": "retail"}
    assert newcomer.post("/api/v1/company", body, company=None).status_code == 200


def test_purge_skipped_when_resumed_and_requeued_on_new_date(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """Task 8 m-4：刪除日期不同時可以再排入；排入後恢復付費的公司，工作不刪、只記稽核。"""
    company = boss.ready()
    _purge_due(prod_engine, company)
    _tick(cloud, prod_engine, clock.utcnow())
    _set(prod_engine, company, status="active", purge_after=None, read_only_reason=None)
    assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert _sub(prod_engine, company)["status"] == "active"
    skipped = "SELECT count(*) FROM platform_audit_log WHERE action = 'purge.skipped'"
    assert _scalar(prod_engine, skipped) == 1
    # 之後再停用、新的刪除日期：可以再排入（不帶日期時一家公司只能排一次）
    past = clock.utcnow() - timedelta(days=3)
    _set(prod_engine, company, status="cancelled", read_only_reason="cancelled", purge_after=past)
    _tick(cloud, prod_engine, clock.utcnow())
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'") == 2


TOUCH = "test_t10.touch"
JOB_KIND = "test_t10.job"
CONSUMER = "test_t10.consumer"


@pytest.fixture
def _touch_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    commands.register_production(
        "inventory",
        Command(TOUCH, "inventory:write", "system", allow_system=True, label="測試：寫入庫存"),
    )


def _noop(_ctx: CommandContext, _payload: dict[str, Any]) -> str | None:
    return None


@pytest.mark.usefixtures("_touch_command")
def test_jobs_and_consumers_stop_for_cancelled_and_purged(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """Task 1／8 轉交：停用的公司，背景工作 6 小時後才再試、事件讀取方暫停 6 小時（不每小時、
    每 5 秒重試）；恢復付費時解除。公司刪除（封存）後，讀取方不再處理它，公司的工作結束為完成、
    不再重試到 dead。"""
    settings = _settings(cloud)
    company = uuid.UUID(boss.ready())
    pipeline.run_system(
        prod_engine,
        settings,
        company_id=company,
        action=system_helpers.EMIT,
        handler=system_helpers.emit_handler,
        payload={"n": 1},
        key="t10-emit-1",
    )
    processed: list[int] = []

    def consumer(_db: Session, event: events.BusinessEventRow, s: Settings) -> None:
        def handler(_ctx: CommandContext, _payload: dict[str, Any]) -> None:
            processed.append(event.id)

        events.run_system(
            prod_engine, s, event, action=TOUCH, handler=handler, payload={}, key=f"t10:{event.id}"
        )

    def job_handler(ctx: jobs.JobContext) -> None:
        ctx.run_system(
            company_id=company, action=TOUCH, handler=_noop, payload={}, key=f"t10j:{ctx.job.id}"
        )

    events.register_consumer(
        CONSUMER, consumer, event_types=frozenset({"test.happened"}), with_settings=True
    )
    jobs.register_kind(JOB_KIND, job_handler, max_attempts=1)
    try:
        _purge_due(prod_engine, str(company))
        with Session(prod_engine) as db:
            job_id = jobs.insert_job(db, JOB_KIND, {}, company_id=company)
            db.commit()
        assert _run_kind(cloud, prod_engine, JOB_KIND) == 1
        [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE id = :i", i=job_id)
        assert (job["status"], job["attempts"]) == ("queued", 0)
        assert job["run_after"] >= clock.utcnow() + timedelta(hours=5)
        assert job["deferred_at"] is not None
        # 本來就排在以後的工作（不是延後的）：恢復時不動（m-6）
        later = clock.utcnow() + timedelta(days=2)
        with Session(prod_engine) as db:
            scheduled = jobs.insert_job(db, JOB_KIND, {}, company_id=company, run_after=later)
            db.commit()

        assert events.consume(prod_engine, CONSUMER, settings=settings) == 0
        paused = "SELECT paused_until FROM evt_consumer_cursor WHERE consumer = :n"
        until = _scalar(prod_engine, paused, n=CONSUMER)
        assert until is not None and until >= clock.utcnow() + timedelta(hours=5)
        # 暫停期間不再嘗試（`events.run_system` 不會被呼叫）
        _set(prod_engine, str(company), status="active", read_only_reason=None, purge_after=None)
        assert events.consume(prod_engine, CONSUMER, settings=settings) == 0
        assert processed == []
        # 付款恢復時解除暫停（`bills.pay` → `events.resume_company`）
        with Session(prod_engine) as db:
            events.resume_company(db, company, clock.utcnow())
            db.commit()
        assert events.consume(prod_engine, CONSUMER, settings=settings) == 1
        assert len(processed) == 1
        # 延後的工作提前到現在（m-6），排在以後的工作不動
        [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE id = :i", i=job_id)
        assert job["run_after"] <= clock.utcnow() and job["deferred_at"] is None
        [other] = _rows(prod_engine, "SELECT * FROM bg_job WHERE id = :i", i=scheduled)
        assert other["run_after"] == later
        with prod_engine.begin() as conn:
            conn.execute(text("DELETE FROM bg_job WHERE id = :i"), {"i": scheduled})

        # 公司刪除（封存）：讀取方不處理、公司的工作結束為完成
        pipeline.run_system(
            prod_engine,
            settings,
            company_id=company,
            action=system_helpers.EMIT,
            handler=system_helpers.emit_handler,
            payload={"n": 1},
            key="t10-emit-2",
        )
        with prod_engine.begin() as conn:
            conn.execute(
                text("UPDATE workspace SET archived_at = now() WHERE id = :c"), {"c": company}
            )
            conn.execute(
                text("UPDATE bg_job SET run_after = now() - interval '1 s' WHERE id = :i"),
                {"i": job_id},
            )
        assert events.consume(prod_engine, CONSUMER, settings=settings) == 0
        failures = "SELECT count(*) FROM evt_consumer_failure WHERE consumer = :n"
        assert _scalar(prod_engine, failures, n=CONSUMER) == 0
        assert _run_kind(cloud, prod_engine, JOB_KIND) == 1
        [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE id = :i", i=job_id)
        assert job["status"] == "done"
    finally:
        events.unregister_consumer(CONSUMER)
        jobs.unregister_kind(JOB_KIND)


def test_mark_paid_for_purged_company_ends_cleanly(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """Task 9 轉交：已刪除公司的帳單沖銷，直接在平台表登記已付，工作完成（不會 dead）。"""
    from src.modules.billing import settlement

    company = boss.ready()
    bill_id = uuid.uuid4()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO billing_bill (id, company_id, operator_company_id, plan_code, cycle, "
                "extra_seats, period_start, period_end, lines, amount_net, tax, total, status, "
                "due_date, issued_at, updated_at) VALUES (:id, :c, :op, 'standard', 'yearly', 0, "
                "current_date, current_date + 365, '[]', 1000, 50, 1050, 'open', current_date, "
                "now(), now())"
            ),
            {"id": bill_id, "c": company, "op": OPERATOR},
        )
    _purge_due(prod_engine, company)
    purge.purge_company(prod_engine, uuid.UUID(company), clock.utcnow())
    with Session(prod_engine) as db:
        jobs.insert_job(
            db,
            settlement.MARK_PAID,
            {"bill_id": str(bill_id), "event_id": 1, "event_type": settlement.SETTLED},
            company_id=None,
        )
        db.commit()
    assert _run_kind(cloud, prod_engine, settlement.MARK_PAID) == 1
    [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE kind = :k", k=settlement.MARK_PAID)
    assert job["status"] == "done"
    [bill] = _rows(prod_engine, "SELECT * FROM billing_bill WHERE id = :i", i=bill_id)
    assert bill["status"] == "paid"
    assert _sub(prod_engine, company)["status"] == "closed"


# --- 修正回合 1 -------------------------------------------------------------------------

# 名稱像密鑰的欄位（比原本的機械規則寬）：每一個都必須在欄位說明標明是或不是密鑰（m-4）
SECRET_LIKE = re.compile(
    r"(_enc|_hash|_key)$|(^|_)(token|secret|ciphertext|password|passwd|private|signing|otp|totp"
    r"|pin)(_|$)"
)


def test_secret_like_columns_are_marked(cloud: TestClient, prod_engine: Engine) -> None:
    """m-4：公司表（匯出包的範圍）裡名稱像密鑰的欄位，欄位說明一定標了 `[secret]` 或
    `[not secret]`；標為密鑰的欄位不輸出。新增這種欄位時要在 migration 加上 COMMENT ON COLUMN。"""
    from src.modules.company_export import builder

    with Session(prod_engine) as db:
        schema = company_data.discover(db)
    unmarked = sorted(
        f"{table}.{column}"
        for table, info in schema.tables.items()
        for column in info.columns
        if SECRET_LIKE.search(column) and column not in info.secret | info.plain
    )
    assert unmarked == []
    secret = {f"{t}.{c}" for t, info in schema.tables.items() for c in info.secret}
    assert {
        "einvoice.carrier_id_enc",
        "sal_order.carrier_id_enc",
        "webhook_endpoint.secret_enc",
        "logistics_account.route_token",
    } <= secret
    assert "secret_enc" not in builder._columns(schema, "webhook_endpoint")
    assert "url" in builder._columns(schema, "webhook_endpoint")


def test_purge_resumes_after_crash_after_commit(
    cloud: TestClient,
    prod_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I-1：資料庫刪除已提交、刪檔失敗（例如沒有權限，或工作程序當掉）：工作失敗而不是當作刪掉；
    重試用完變成 dead 後，每日排程以新的去重鍵重新排入，重跑的工作看到已刪除的公司只接續刪檔，
    補寫 `purge.finished`（筆數取自刪除紀錄）。"""
    a = LaunchUser(cloud.app, prod_engine, "a@example.com")
    company = a.ready(tax_id=TAX_IDS[0])
    a.ok(a.post(ITEMS, {"name": "甲的商品"}))
    folder = tmp_path / "attachments" / company
    folder.mkdir(parents=True)
    (folder / "receipt.jpg").write_bytes(JPG)
    _purge_due(prod_engine, company)
    _tick(cloud, prod_engine, clock.utcnow())

    def denied(path: Any, *args: Any, **kwargs: Any) -> None:
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(purge.shutil, "rmtree", denied)
        assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    [job] = _rows(prod_engine, "SELECT * FROM bg_job WHERE kind = 'billing.purge'")
    assert job["status"] == "failed" and "PermissionError" in job["last_error"]
    assert _sub(prod_engine, company)["status"] == "closed"
    assert folder.is_dir()
    finished = "SELECT detail FROM platform_audit_log WHERE action = 'purge.finished'"
    assert _rows(prod_engine, finished) == []

    # 重試用完（dead）：已刪除的公司不在一般的候選名單，由排程的 dead 檢查重新排入（一天一次）
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET status = 'dead' WHERE id = :i"), {"i": job["id"]})
    _tick(cloud, prod_engine, clock.utcnow())
    _tick(cloud, prod_engine, clock.utcnow())
    jobs_ = _rows(prod_engine, "SELECT * FROM bg_job WHERE kind = 'billing.purge' ORDER BY id")
    assert len(jobs_) == 2
    day = subscription.taipei_date(clock.utcnow()).isoformat()
    assert jobs_[1]["dedup_key"] == f"billing.purge:{company}:retry:{day}"
    requeued = "SELECT count(*) FROM platform_audit_log WHERE action = 'purge.requeued'"
    assert _scalar(prod_engine, requeued) == 1
    assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert not folder.exists()
    [record] = _rows(
        prod_engine,
        "SELECT purged_counts FROM billing_company_record WHERE company_id = :c",
        c=company,
    )
    [detail] = [r["detail"] for r in _rows(prod_engine, finished)]
    assert detail["counts"] == record["purged_counts"] and detail["counts"]["inv_item"] >= 1
    assert detail["folders"] == 1
    # 已完成：不再重新排入；再跑一次也不重寫
    _tick(cloud, prod_engine, clock.utcnow() + timedelta(days=1))
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'") == 2
    assert purge.finish_files(prod_engine, uuid.UUID(company), str(tmp_path)) is False


def test_dead_purge_job_requeued(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-1：刪除的交易一直失敗、工作停在 dead（同一個刪除日期的去重鍵已被占用）：每日排程以帶
    今天日期的去重鍵重新排入並記平台稽核；恢復付費的公司不再排入。"""
    company = boss.ready()
    _purge_due(prod_engine, company)
    _tick(cloud, prod_engine, clock.utcnow())

    def broken(*_args: Any) -> dict[str, int]:
        raise RuntimeError("broken")

    with monkeypatch.context() as patch:
        patch.setattr(purge, "_delete_rows", broken)
        assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert _sub(prod_engine, company)["status"] == "cancelled"
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET status = 'dead' WHERE kind = 'billing.purge'"))
    # 一般的排入照樣被 dead 工作的去重鍵擋住；dead 檢查以新的鍵排入
    _tick(cloud, prod_engine, clock.utcnow())
    count = "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'"
    assert _scalar(prod_engine, count) == 2
    [alert] = _rows(prod_engine, "SELECT * FROM platform_audit_log WHERE action = 'purge.requeued'")
    assert str(alert["company_id"]) == company and alert["detail"]["job_id"]
    assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert _sub(prod_engine, company)["status"] == "closed"

    # 另一家：dead 之後恢復付費，不再排入
    other = LaunchUser(cloud.app, prod_engine, "other@example.com")
    second = other.ready(tax_id=TAX_IDS[1])
    _purge_due(prod_engine, second)
    _tick(cloud, prod_engine, clock.utcnow())
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE bg_job SET status = 'dead' WHERE kind = 'billing.purge' "
                "AND payload ->> 'company_id' = :c"
            ),
            {"c": second},
        )
    _set(prod_engine, second, status="active", read_only_reason=None, purge_after=None)
    _tick(cloud, prod_engine, clock.utcnow())
    assert _scalar(prod_engine, count) == 3


def test_resume_on_purge_day_stops_purge(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """m-2：刪除日當天（排程已排入刪除工作）恢復訂閱：刪除日期延到現在起 7 天，排入的刪除
    工作不刪（`purge.skipped`），開出新的帳單。"""
    company = boss.ready()
    _purge_due(prod_engine, company)
    _tick(cloud, prod_engine, clock.utcnow())
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job WHERE kind = 'billing.purge'") == 1
    boss.ok(boss.post(RESUME, {}))
    row = _sub(prod_engine, company)
    assert row["status"] == "cancelled"
    assert subscription.days_until(row["purge_after"], clock.utcnow()) == 7
    assert row["read_only_until"] == row["purge_after"]
    assert _run_kind(cloud, prod_engine, purge.KIND) == 1
    assert _sub(prod_engine, company)["status"] == "cancelled"
    skipped = "SELECT count(*) FROM platform_audit_log WHERE action = 'purge.skipped'"
    assert _scalar(prod_engine, skipped) == 1
    bill_jobs = "SELECT count(*) FROM bg_job WHERE kind = :k"
    assert _scalar(prod_engine, bill_jobs, k=subscription.ISSUE_BILL) == 1


def test_company_missing_stops_only_when_company_gone(
    boss: LaunchUser, cloud: TestClient, prod_engine: Engine
) -> None:
    """m-5：404 company_missing 只有在公司真的不存在或已封存時才結束工作（`Stopped`）；代為執行的
    帳號已不是成員（同一個 404）時照一般失敗處理。"""
    from src.core.problem import Problem

    company = uuid.UUID(boss.ready())
    now = clock.utcnow()

    def missing(_ctx: CommandContext, _payload: dict[str, Any]) -> str:
        raise Problem(404, "company_missing", "找不到公司")

    context = jobs.JobContext(
        engine=prod_engine,
        settings=_settings(cloud),
        job=jobs.JobRow(
            id=0, kind=JOB_KIND, company_id=company, payload={}, run_after=now, created_at=now
        ),
        now=now,
    )
    with pytest.raises(Problem):
        context.run_system(
            company_id=company, action=system_helpers.EMIT, handler=missing, payload={}, key="m5-1"
        )
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE workspace SET archived_at = now() WHERE id = :c"), {"c": company})
    with pytest.raises(jobs.Stopped):
        context.run_system(
            company_id=company, action=system_helpers.EMIT, handler=missing, payload={}, key="m5-2"
        )
