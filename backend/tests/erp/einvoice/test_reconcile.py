"""每日字軌比對（Task 13）。"""

import uuid
from dataclasses import replace

import pytest
from sqlmodel import Session

from src.modules.einvoice import reconcile
from src.modules.einvoice.providers.base import TrackRange
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import jobs
from tests.erp.einvoice.helpers import EINV, EinvUser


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
