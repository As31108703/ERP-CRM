"""每日字軌比對（Task 13）。"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlmodel import Session

from src.modules.einvoice import reconcile
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.base import TrackRange
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import jobs
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock


def tpe(y: int, m: int, d: int, h: int = 10, minute: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=TAIPEI).astimezone(UTC)


def _daily(o: EinvUser) -> None:
    with Session(o.engine) as db:
        jobs.insert_job(db, reconcile.DAILY_KIND, {}, company_id=None)
        db.commit()
    o.run_jobs()


def _rerun(o: EinvUser) -> None:
    """同一天再比對一次（不經每日排程的 dedup）。"""
    assert o.company_id is not None
    company = uuid.UUID(o.company_id)
    with Session(o.engine) as db:
        jobs.insert_job(
            db, reconcile.RECONCILE_KIND, {"company_id": str(company)}, company_id=company
        )
        db.commit()
    o.run_jobs()


def test_daily_reconcile_mismatch(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    o.sell()
    o.sell()
    o.run_jobs()
    original = SimulatedProvider.list_tracks
    extra = {"n": 1}

    def inflated(self: SimulatedProvider, period: str) -> list[TrackRange]:
        return [replace(r, used_count=r.used_count + extra["n"]) for r in original(self, period)]

    monkeypatch.setattr(SimulatedProvider, "list_tracks", inflated)
    _daily(o)
    [run] = o.rows("SELECT * FROM einvoice_reconcile_run")
    assert run["ok"] is False
    assert any("已用 3 張，系統只有 2 張" in m for m in run["detail"]["mismatches"])
    data = o.ok(o.get(f"{EINV}/attention"))
    [item] = [i for i in data["items"] if i["code"] == "reconcile_mismatch"]
    assert "加值中心顯示字軌 ZZ 已用 3 張，系統只有 2 張" in item["title"]
    assert data["count"] == 0  # 比對不符不計入發票異常

    extra["n"] = 0
    _rerun(o)
    [run] = o.rows("SELECT * FROM einvoice_reconcile_run")
    assert run["ok"] is True and run["detail"]["mismatches"] == []
    data = o.ok(o.get(f"{EINV}/attention"))
    assert [i for i in data["items"] if i["code"] == "reconcile_mismatch"] == []
    [audit] = o.rows("SELECT count(*) AS n FROM audit_log WHERE event = 'einvoice.job.reconcile'")
    assert audit["n"] == 2


def test_daily_reconcile_only_live(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice(live=False)
    _daily(o)
    assert o.jobs_of(reconcile.RECONCILE_KIND) == []


def test_reconcile_tolerates_invoices_after_snapshot(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """T13 M-4：查加值中心之後才開出的發票不在快照裡，不算「系統卻有」。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5, 10))
    o.login()
    o.ready_einvoice()
    o.sell()
    o.run_jobs()
    original = SimulatedProvider.list_tracks

    def before_issue(self: SimulatedProvider, period: str) -> list[TrackRange]:
        # 快照抓在開立之前：加值中心還沒算到這一張
        return [replace(r, used_count=max(r.used_count - 1, 0)) for r in original(self, period)]

    monkeypatch.setattr(SimulatedProvider, "list_tracks", before_issue)
    clk.set(tpe(2026, 11, 5, 9), o)  # 抓快照的時間早於開立時間
    _rerun(o)
    [run] = o.rows("SELECT * FROM einvoice_reconcile_run")
    assert run["ok"] is True, run["detail"]
    assert run["detail"]["snapshot_at"]
    # 快照時間晚於開立時間仍少一張：系統卻有
    clk.set(tpe(2026, 11, 5, 11), o)
    _rerun(o)
    [run] = o.rows("SELECT * FROM einvoice_reconcile_run")
    assert run["ok"] is False
    assert any("已用 0 張，系統卻有 1 張" in m for m in run["detail"]["mismatches"])


def test_reconcile_failed_or_stale_listed(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """T13 M-4：比對工作重試多次仍失敗（dead）、或最近的比對太舊時另列一項。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5, 10))
    o.login()
    o.ready_einvoice()
    _rerun(o)
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert not {"reconcile_failed", "reconcile_stale"} & set(codes)
    assert o.company_id is not None
    company = uuid.UUID(o.company_id)
    with Session(o.engine) as db:
        job_id = jobs.insert_job(
            db, reconcile.RECONCILE_KIND, {"company_id": str(company)}, company_id=company
        )
        db.commit()
    assert job_id is not None
    clk.set(tpe(2026, 11, 6, 5), o)
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE bg_job SET status = 'dead', finished_at = :t, last_error = 'x'"
                " WHERE id = :i"
            ),
            {"t": tpe(2026, 11, 6, 4, 30), "i": job_id},
        )
    items = o.ok(o.get(f"{EINV}/attention"))["items"]
    [failed] = [i for i in items if i["code"] == "reconcile_failed"]
    assert failed["title"].startswith("每日發票比對重試多次仍然失敗")
    assert "x" not in failed["title"]  # 不顯示內部錯誤
    # 之後比對成功：不再列失敗
    _rerun(o)
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert "reconcile_failed" not in codes
    # 三天沒有新的比對結果
    clk.set(tpe(2026, 11, 9, 10), o)
    items = o.ok(o.get(f"{EINV}/attention"))["items"]
    [stale] = [i for i in items if i["code"] == "reconcile_stale"]
    assert stale["title"] == "最近一次完成的每日發票比對是 2026-11-06，之後沒有新的比對結果"
    # 暫停中的公司不列
    o.set_einvoice(status="suspended")
    codes = [i["code"] for i in o.ok(o.get(f"{EINV}/attention"))["items"]]
    assert "reconcile_stale" not in codes
