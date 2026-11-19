"""背景工作（子專案 2 §5.18 第 2 項）：取工作、重試與退避、去重、排程鎖、心跳與工作程序。"""

import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import time as dtime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform import jobs
from tests.erp.helpers import ErpUser, erp_ctx
from tests.prod_helpers import TAX_IDS

SECRET = "sk-live-0123456789abcdef"


@pytest.fixture
def kinds() -> Iterator[list[str]]:
    """測試登記的工作種類，結束時移除。"""
    added: list[str] = []
    yield added
    for kind in added:
        jobs.unregister_kind(kind)


def _job(engine: Engine, job_id: int) -> dict:
    with engine.connect() as conn:
        return dict(
            conn.execute(text("SELECT * FROM bg_job WHERE id = :id"), {"id": job_id})
            .mappings()
            .one()
        )


def _make_due(engine: Engine, job_id: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET run_after = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )


def test_backoff_values():
    assert [jobs.backoff(n) for n in (1, 2, 3, 4, 5, 6, 10)] == [
        timedelta(minutes=m) for m in (1, 2, 4, 8, 16, 30, 30)
    ]


def test_two_workers_never_run_same_job(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    company_id = owner.ready()
    ran: list[int] = []

    def handler(ctx: jobs.JobContext) -> None:
        ran.append(ctx.job.id)
        time.sleep(0.3)

    jobs.register_kind("test.once", handler)
    kinds.append("test.once")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.once", {"a": 1})
    counts: list[int] = []
    threads = [
        threading.Thread(
            target=lambda i=i: counts.append(
                jobs.run_once(prod_engine, prod_settings, worker_id=f"w{i}")
            )
        )
        for i in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert ran == [job_id]
    assert sorted(counts) == [0, 1]
    row = _job(prod_engine, job_id)
    assert row["status"] == "done" and row["attempts"] == 1
    assert str(row["company_id"]) == company_id


def test_enqueue_same_transaction(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    """工作與業務資料同一個交易：交易回滾時工作也不存在。"""
    company_id = owner.ready()
    jobs.register_kind("test.tx", lambda _ctx: None)
    kinds.append("test.tx")
    with erp_ctx(prod_engine, prod_settings, company_id, commit=False) as ctx:
        assert jobs.enqueue(ctx, "test.tx", {}) is not None
        ctx.db.rollback()
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM bg_job")).scalar_one() == 0


def test_backoff_then_dead(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    company_id = owner.ready()

    def handler(_ctx: jobs.JobContext) -> None:
        raise RuntimeError(f"連線失敗 api_key={SECRET} " + "很長的說明" * 300)

    jobs.register_kind("test.fail", handler, max_attempts=3)
    kinds.append("test.fail")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.fail", {})
    for attempt, delay in ((1, 1), (2, 2)):
        before = clock.utcnow()
        assert jobs.run_once(prod_engine, prod_settings) == 1
        row = _job(prod_engine, job_id)
        assert row["status"] == "failed" and row["attempts"] == attempt
        assert row["run_after"] - before >= timedelta(minutes=delay)
        assert row["run_after"] - before < timedelta(minutes=delay, seconds=30)
        # 還沒到時間不會再取
        assert jobs.run_once(prod_engine, prod_settings) == 0
        _make_due(prod_engine, job_id)
    assert jobs.run_once(prod_engine, prod_settings) == 1
    row = _job(prod_engine, job_id)
    assert row["status"] == "dead" and row["attempts"] == 3
    assert SECRET not in row["last_error"]
    assert len(row["last_error"]) <= 512
    assert jobs.run_once(prod_engine, prod_settings) == 0


def test_settings_secret_redacted(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    """設定中的密鑰值即使不是 key=value 的寫法也會遮蔽。"""
    company_id = owner.ready()
    secret = prod_settings.app.secret_key.get_secret_value()

    def handler(_ctx: jobs.JobContext) -> None:
        raise RuntimeError(f"無法解密：{secret}")

    jobs.register_kind("test.leak", handler, max_attempts=1)
    kinds.append("test.leak")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.leak", {})
    jobs.run_once(prod_engine, prod_settings)
    row = _job(prod_engine, job_id)
    assert row["status"] == "dead"
    assert secret not in row["last_error"]


def test_dedup_key_and_scheduler_lock(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    company_id = owner.ready()
    jobs.register_kind("test.dedup", lambda _ctx: None)
    kinds.append("test.dedup")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        first = jobs.enqueue(ctx, "test.dedup", {}, dedup_key="k1")
        second = jobs.enqueue(ctx, "test.dedup", {}, dedup_key="k1")
    assert first is not None and second is None

    jobs.register_kind("test.tick", lambda _ctx: None)
    kinds.append("test.tick")
    jobs.schedule("test.tick", every=timedelta(minutes=10))
    jobs.register_kind("test.daily", lambda _ctx: None)
    kinds.append("test.daily")
    jobs.schedule("test.daily", daily_at=dtime(3, 0))
    now = datetime(2026, 11, 4, 1, 5, tzinfo=UTC)  # 台北 09:05
    counts: list[int] = []
    threads = [
        threading.Thread(target=lambda: counts.append(jobs.run_scheduler_tick(prod_engine, now)))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT kind, dedup_key, run_after FROM bg_job "
                "WHERE kind IN ('test.tick', 'test.daily') ORDER BY kind"
            )
        ).all()
        total = conn.execute(text("SELECT count(*) FROM bg_job WHERE dedup_key <> 'k1'")).scalar()
    # 兩個實例同時排程，每個排程時間只排入一次（其他模組登記的週期工作也一樣）
    assert sum(counts) == total
    assert [(r.kind, r.run_after) for r in rows] == [
        # 台北 03:00 = UTC 前一天 19:00
        ("test.daily", datetime(2026, 11, 3, 19, 0, tzinfo=UTC)),
        ("test.tick", datetime(2026, 11, 4, 1, 0, tzinfo=UTC)),
    ]
    # 同一個排程時間再跑一次不會重複排入（只看這裡登記的工作：其他模組可能有更短週期的工作，
    # 例如每 5 秒的事件讀取方，一分鐘後本來就有新的排程時間）
    jobs.run_scheduler_tick(prod_engine, now + timedelta(minutes=1))
    with prod_engine.connect() as conn:
        again = conn.execute(
            text("SELECT count(*) FROM bg_job WHERE kind IN ('test.tick', 'test.daily')")
        ).scalar()
    assert again == 2


def test_simulation_worker_runs_only_simulation_kinds(
    db_engine: Engine, test_settings: Settings, kinds: list[str]
):
    ran: list[str] = []
    jobs.register_kind("test.prod_only", lambda ctx: ran.append(ctx.job.kind))
    jobs.register_kind("test.sandbox", lambda ctx: ran.append(ctx.job.kind), simulation=True)
    kinds.extend(["test.prod_only", "test.sandbox"])
    with Session(db_engine) as db:
        jobs.insert_job(db, "test.prod_only", {}, company_id=None)
        jobs.insert_job(db, "test.sandbox", {}, company_id=None)
        db.commit()
    assert jobs.run_once(db_engine, test_settings) == 1
    assert jobs.run_once(db_engine, test_settings) == 0
    assert ran == ["test.sandbox"]
    # 指定種類也一樣
    assert jobs.run_once(db_engine, test_settings, kind="test.prod_only") == 0


def test_health_worker_ok(erp_app: TestClient, prod_engine: Engine):
    assert erp_app.get("/api/health").json()["worker_ok"] is False
    now = clock.utcnow()
    jobs.heartbeat(prod_engine, "w1", now)
    assert erp_app.get("/api/health").json()["worker_ok"] is True
    with prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM bg_worker_heartbeat"))
    jobs.heartbeat(prod_engine, "w1", now - timedelta(minutes=6))
    assert erp_app.get("/api/health").json()["worker_ok"] is False
    with Session(prod_engine) as db:
        assert jobs.worker_ok(db, now) is False
        assert jobs.worker_ok(db, now - timedelta(minutes=2)) is True


def test_health_simulation_unchanged(client: TestClient):
    assert "worker_ok" not in client.get("/api/health").json()


def test_cli_jobs_run_once(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str], capsys
):
    from src import cli

    company_id = owner.ready()
    ran: list[int] = []
    jobs.register_kind("test.cli", lambda ctx: ran.append(ctx.job.id))
    kinds.append("test.cli")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.cli", {})
    assert cli.main(["jobs", "run-once", "--kind", "test.cli"], settings=prod_settings) == 0
    assert ran == [job_id]
    assert "1" in capsys.readouterr().out


def test_worker_cycle_runs_scheduled_and_heartbeat(
    prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    from src import worker

    ran: list[str] = []
    jobs.register_kind("test.cycle", lambda ctx: ran.append(ctx.job.kind))
    kinds.append("test.cycle")
    jobs.schedule("test.cycle", every=timedelta(seconds=5))
    w = worker.Worker(prod_engine, prod_settings, worker_id="cycle")
    w.cycle(clock.utcnow())
    assert ran == ["test.cycle"]
    with Session(prod_engine) as db:
        assert jobs.worker_ok(db, clock.utcnow())


# --- 修正回合 1 ------------------------------------------------------------------------


def _expire(engine: Engine, job_id: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET locked_until = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )


def test_crashed_job_dead_after_max_attempts(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    """工作程序執行中當掉（取走後沒有結束）：租期過後可再取，但次數用完就標為 dead。"""
    company_id = owner.ready()
    ran: list[int] = []
    jobs.register_kind("test.poison", lambda ctx: ran.append(ctx.job.id), max_attempts=2)
    kinds.append("test.poison")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.poison", {})
    for _ in range(2):
        # 模擬取走後工作程序當掉：只取不結束
        assert jobs._claim(prod_engine, ["test.poison"], "crashed", clock.utcnow()) is not None
        _expire(prod_engine, job_id)
    assert jobs.run_once(prod_engine, prod_settings) == 0
    row = _job(prod_engine, job_id)
    assert row["status"] == "dead" and row["attempts"] == 2
    assert row["last_error"] == "租期逾時"
    assert row["locked_by"] is None
    assert ran == []


def test_lease_renewed_while_running(
    owner: ErpUser,
    prod_engine: Engine,
    prod_settings: Settings,
    kinds: list[str],
    monkeypatch: pytest.MonkeyPatch,
):
    """執行時間超過租期的工作會持續續約，不會被另一個工作程序重複執行。"""
    company_id = owner.ready()
    monkeypatch.setattr(jobs, "LEASE", timedelta(seconds=1.2))
    ran: list[int] = []

    def handler(ctx: jobs.JobContext) -> None:
        ran.append(ctx.job.id)
        time.sleep(2.5)

    jobs.register_kind("test.long", handler)
    kinds.append("test.long")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.long", {})
    first = threading.Thread(target=lambda: jobs.run_once(prod_engine, prod_settings))
    first.start()
    time.sleep(1.8)  # 超過原本的租期
    assert jobs.run_once(prod_engine, prod_settings, worker_id="other") == 0
    first.join()
    assert ran == [job_id]
    row = _job(prod_engine, job_id)
    assert row["status"] == "done" and row["locked_until"] is None


def test_extend_lease(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    company_id = owner.ready()
    seen: list[datetime] = []

    def handler(ctx: jobs.JobContext) -> None:
        ctx.extend_lease(timedelta(hours=2))
        seen.append(_job(ctx.engine, ctx.job.id)["locked_until"])

    jobs.register_kind("test.extend", handler)
    kinds.append("test.extend")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        jobs.enqueue(ctx, "test.extend", {})
    assert jobs.run_once(prod_engine, prod_settings) == 1
    assert seen[0] - clock.utcnow() > timedelta(hours=1, minutes=50)


def test_dedup_key_scoped_per_company(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    """不同公司的同一個 dedup_key 不會互相吞掉；平台層工作（沒有公司）之間仍唯一。"""
    first_company = owner.ready()
    second_company = owner.create_company(TAX_IDS[1], name="乙公司")
    jobs.register_kind("test.scoped", lambda _ctx: None)
    kinds.append("test.scoped")
    with erp_ctx(prod_engine, prod_settings, first_company) as ctx:
        assert jobs.enqueue(ctx, "test.scoped", {}, dedup_key="same") is not None
        assert jobs.enqueue(ctx, "test.scoped", {}, dedup_key="same") is None
        # 沒有 dedup_key 的工作不受限制
        assert jobs.enqueue(ctx, "test.scoped", {}) is not None
        assert jobs.enqueue(ctx, "test.scoped", {}) is not None
    with erp_ctx(prod_engine, prod_settings, second_company) as ctx:
        assert jobs.enqueue(ctx, "test.scoped", {}, dedup_key="same") is not None
    with Session(prod_engine) as db:
        assert jobs.insert_job(db, "test.scoped", {}, company_id=None, dedup_key="same")
        assert jobs.insert_job(db, "test.scoped", {}, company_id=None, dedup_key="same") is None
        db.commit()


def test_job_context_run_system_bound_to_company(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    from src.core.problem import Problem
    from tests.erp.system_helpers import EMIT, emit_handler

    first_company = owner.ready()
    second_company = owner.create_company(TAX_IDS[1], name="乙公司")
    outcome: list[object] = []

    def handler(ctx: jobs.JobContext) -> None:
        with pytest.raises(RuntimeError):
            ctx.run_system(
                company_id=uuid.UUID(second_company),
                action=EMIT,
                handler=emit_handler,
                payload={"n": 1},
                key="bound-key-0001",
            )
        outcome.append(
            ctx.run_system(
                company_id=uuid.UUID(first_company),
                action=EMIT,
                handler=emit_handler,
                payload={"n": 1},
                key="bound-key-0002",
            )
        )
        # 代表的帳號必須是這家公司的成員
        with pytest.raises(Problem) as exc:
            ctx.run_system(
                company_id=uuid.UUID(first_company),
                action=EMIT,
                handler=emit_handler,
                payload={"n": 1},
                key="bound-key-0003",
                on_behalf_of_account_id=uuid.uuid4(),
            )
        outcome.append(exc.value.code)

    jobs.register_kind("test.bound", handler)
    kinds.append("test.bound")
    with erp_ctx(prod_engine, prod_settings, first_company) as ctx:
        job_id = jobs.enqueue(ctx, "test.bound", {})
    assert jobs.run_once(prod_engine, prod_settings) == 1
    assert _job(prod_engine, job_id)["status"] == "done"
    assert outcome[0].replayed is False  # type: ignore[attr-defined]
    assert outcome[1] == "permission_denied"


def test_simulation_enqueue_records_workspace(
    api, db_engine: Engine, test_settings: Settings, kinds: list[str]
):
    from tests.helpers import workspace_ctx

    api.setup()
    jobs.register_kind("test.sim_ws", lambda _ctx: None, simulation=True)
    kinds.append("test.sim_ws")
    with Session(db_engine) as db:
        ctx = workspace_ctx(db, test_settings)
        job_id = jobs.enqueue(ctx, "test.sim_ws", {})
        db.commit()
        workspace_id = ctx.workspace.id
    assert _job(db_engine, job_id)["company_id"] == workspace_id


def test_worker_heartbeat_during_long_cycle(
    prod_engine: Engine, prod_settings: Settings, kinds: list[str], monkeypatch: pytest.MonkeyPatch
):
    """一輪執行很多工作時，心跳間隔到了也會寫入。"""
    from src import worker

    beats: list[datetime] = []
    real = jobs.heartbeat
    monkeypatch.setattr(
        jobs, "heartbeat", lambda engine, wid, now: (beats.append(now), real(engine, wid, now))
    )
    monkeypatch.setattr(worker, "HEARTBEAT_EVERY", timedelta(seconds=0.2))
    # 只計這個測試排入的工作：正式版的每日排程（例如一致性檢查）不在這一輪排入
    monkeypatch.setattr(jobs, "_SCHEDULES", {})

    jobs.register_kind("test.slowish", lambda _ctx: time.sleep(0.15))
    kinds.append("test.slowish")
    with Session(prod_engine) as db:
        for _ in range(4):
            jobs.insert_job(db, "test.slowish", {}, company_id=None)
        db.commit()
    w = worker.Worker(prod_engine, prod_settings, worker_id="beat")
    assert w.cycle(clock.utcnow()) == 4
    assert len(beats) >= 2


# --- 修正回合 2 ------------------------------------------------------------------------


def test_lease_lost_flag(
    owner: ErpUser,
    prod_engine: Engine,
    prod_settings: Settings,
    kinds: list[str],
    monkeypatch: pytest.MonkeyPatch,
):
    """續約時發現工作已被別人取走：記下旗標讓 handler 知道，不覆寫別人的租期。"""
    company_id = owner.ready()
    monkeypatch.setattr(jobs, "LEASE", timedelta(seconds=0.6))
    seen: list[bool] = []

    def handler(ctx: jobs.JobContext) -> None:
        seen.append(ctx.lease_lost)
        with ctx.engine.begin() as conn:
            conn.execute(
                text("UPDATE bg_job SET locked_by = 'thief' WHERE id = :id"), {"id": ctx.job.id}
            )
        time.sleep(0.6)
        seen.append(ctx.lease_lost)

    jobs.register_kind("test.stolen", handler)
    kinds.append("test.stolen")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        job_id = jobs.enqueue(ctx, "test.stolen", {})
    assert jobs.run_once(prod_engine, prod_settings) == 1
    assert seen == [False, True]
    assert _job(prod_engine, job_id)["locked_by"] == "thief"


def test_extend_lease_reports_lost(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings, kinds: list[str]
):
    company_id = owner.ready()
    seen: list[bool] = []

    def handler(ctx: jobs.JobContext) -> None:
        with ctx.engine.begin() as conn:
            conn.execute(
                text("UPDATE bg_job SET locked_by = 'thief' WHERE id = :id"), {"id": ctx.job.id}
            )
        ctx.extend_lease()
        seen.append(ctx.lease_lost)

    jobs.register_kind("test.stolen2", handler)
    kinds.append("test.stolen2")
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        jobs.enqueue(ctx, "test.stolen2", {})
    jobs.run_once(prod_engine, prod_settings)
    assert seen == [True]


def test_worker_heartbeat_during_single_long_job(
    prod_engine: Engine, prod_settings: Settings, kinds: list[str], monkeypatch: pytest.MonkeyPatch
):
    """單一工作執行很久時，工作程序仍持續寫心跳。"""
    from src import worker

    beats: list[datetime] = []
    real = jobs.heartbeat
    monkeypatch.setattr(
        jobs, "heartbeat", lambda engine, wid, now: (beats.append(now), real(engine, wid, now))
    )
    monkeypatch.setattr(worker, "HEARTBEAT_EVERY", timedelta(seconds=0.1))
    # 只計這個測試排入的工作：正式版的每日排程（例如一致性檢查）不在這一輪排入
    monkeypatch.setattr(jobs, "_SCHEDULES", {})
    monkeypatch.setattr(jobs, "TICK_MAX", timedelta(seconds=0.2))
    jobs.register_kind("test.marathon", lambda _ctx: time.sleep(1.1))
    kinds.append("test.marathon")
    with Session(prod_engine) as db:
        jobs.insert_job(db, "test.marathon", {}, company_id=None)
        db.commit()
    w = worker.Worker(prod_engine, prod_settings, worker_id="marathon")
    assert w.cycle(clock.utcnow()) == 1
    # 一輪開始一次，執行期間至少再寫三次
    assert len(beats) >= 4


def test_run_due_once_tolerates_clock_stepping_back(
    owner: ErpUser,
    prod_engine: Engine,
    prod_settings: Settings,
    kinds: list[str],
    monkeypatch: pytest.MonkeyPatch,
):
    """測試的共用輔助 `run_due_once`：工作以「現在」排入後主機時鐘往回跳 1 秒，正式的取工作規則
    取不到（`run_after <= now`），輔助仍取得到；刻意排到之後的工作（例如 2 秒後）照樣不取。"""
    from tests.job_helpers import run_due_once

    company_id = owner.ready()
    ran: list[int] = []
    jobs.register_kind("test.skew", lambda ctx: ran.append(ctx.job.id))
    kinds.append("test.skew")
    enqueued_at = clock.utcnow()
    monkeypatch.setattr(clock, "utcnow", lambda: enqueued_at)
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        due = jobs.enqueue(ctx, "test.skew", {})
        later = jobs.enqueue(ctx, "test.skew", {}, run_after=enqueued_at + timedelta(seconds=2))
    # 時鐘往回跳 1 秒：正式規則取不到
    monkeypatch.setattr(clock, "utcnow", lambda: enqueued_at - timedelta(seconds=1))
    assert jobs.run_once(prod_engine, prod_settings, kind="test.skew") == 0
    assert run_due_once(prod_engine, prod_settings, kind="test.skew") == 1
    assert run_due_once(prod_engine, prod_settings, kind="test.skew") == 0
    assert ran == [due]
    assert _job(prod_engine, later)["status"] == "queued"
