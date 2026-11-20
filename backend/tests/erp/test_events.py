"""事件紀錄與讀取游標（子專案 2 §5.18 第 1 項）。"""

import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform import events
from src.platform.context import CommandContext
from tests.erp.helpers import ErpUser, erp_ctx
from tests.erp.system_helpers import run_emit
from tests.prod_helpers import TAX_IDS, error


def _events(engine: Engine, company_id: str) -> list[tuple[int, int]]:
    with engine.connect() as conn:
        return [
            (r.id, r.seq)
            for r in conn.execute(
                text("SELECT id, seq FROM evt_business_event WHERE company_id = :c ORDER BY id"),
                {"c": company_id},
            )
        ]


def test_emit_requires_production_transaction(test_settings: Settings, db_engine: Engine):
    with Session(db_engine) as db:
        ctx = CommandContext(
            db=db, session_row=None, workspace=None, now=clock.utcnow(), settings=test_settings
        )
        with pytest.raises(RuntimeError):
            events.emit(ctx, "test.happened", None, {})


def test_emit_fills_schema_actor_and_doc(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company_id = owner.ready()
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        ctx.account = None
        doc = events.DocRef("sal_shipment", uuid.uuid4(), "SH-202611-0001")
        first = events.emit(ctx, "sales.shipment_posted", doc, {"net": 100})
        second = events.emit(
            ctx,
            "sales.shipment_posted",
            doc,
            {"net": -100, "reversal": True},
            reverses_event_id=first,
        )
    with Session(prod_engine) as db:
        rows = events.read_after(db, uuid.UUID(company_id), 0)
    assert [r.id for r in rows] == [first, second]
    assert rows[0].payload == {"schema": 1, "net": 100}
    assert rows[0].actor_kind == "account"
    assert rows[0].doc_kind == "sal_shipment" and rows[0].doc_no == "SH-202611-0001"
    assert rows[1].reverses_event_id == first
    assert [r.seq for r in rows] == [1, 2]


def test_event_actor_account(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """帳號命令記下操作的帳號；系統身分記下代表的帳號，排程觸發時為空。"""
    company_id = owner.ready()
    on_behalf = uuid.UUID(str(owner.account_id))
    run_emit(prod_engine, prod_settings, company_id, on_behalf_of=on_behalf)
    run_emit(prod_engine, prod_settings, company_id)
    with Session(prod_engine) as db:
        rows = events.read_after(db, uuid.UUID(company_id), 0)
        from src.modules.auth.entity import AccountRow

        account = db.get(AccountRow, on_behalf)
    assert [(r.actor_kind, r.actor_account_id) for r in rows] == [
        ("system", on_behalf),
        ("system", None),
    ]
    with erp_ctx(prod_engine, prod_settings, company_id) as ctx:
        ctx.account = account
        events.emit(ctx, "test.happened", None, {})
    with Session(prod_engine) as db:
        last = events.read_after(db, uuid.UUID(company_id), 2)
    assert [(r.actor_kind, r.actor_account_id) for r in last] == [("account", on_behalf)]


def test_seq_contiguous_under_concurrency(
    erp_app: TestClient, owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company_id = owner.ready()
    other = owner.create_company(TAX_IDS[1], name="乙公司")
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for _ in range(5):
                run_emit(prod_engine, prod_settings, company_id)
        except BaseException as exc:  # pragma: no cover - 失敗時才會到這裡
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    rows = _events(prod_engine, company_id)
    assert [seq for _, seq in rows] == list(range(1, 11))
    run_emit(prod_engine, prod_settings, other)
    assert [seq for _, seq in _events(prod_engine, other)] == [1]


def test_consumer_cursor_no_gap_no_duplicate(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company_id = owner.ready()
    seen: list[int] = []

    def handler(db: Session, event: events.BusinessEventRow) -> None:
        # handler 的寫入與游標同一個交易；失敗時只回滾這個事件的寫入
        db.execute(
            text("INSERT INTO bg_worker_heartbeat (worker_id, beat_at) VALUES (:w, now())"),
            {"w": f"side-{event.seq}"},
        )
        if event.seq == 4:
            raise RuntimeError(
                f"處理失敗 password={prod_settings.app.secret_key.get_secret_value()}"
            )
        seen.append(event.seq)

    events.register_consumer("test.cursor", handler, event_types=frozenset({"test.happened"}))
    try:
        run_emit(prod_engine, prod_settings, company_id, n=3)
        assert events.consume(prod_engine, "test.cursor") == 3
        assert seen == [1, 2, 3]
        assert events.consume(prod_engine, "test.cursor") == 0
        run_emit(prod_engine, prod_settings, company_id, n=2)
        run_emit(prod_engine, prod_settings, company_id, event_type="test.other")
        assert events.consume(prod_engine, "test.cursor") == 2
        assert seen == [1, 2, 3, 5]
        with prod_engine.connect() as conn:
            cursor = conn.execute(
                text(
                    "SELECT last_seq FROM evt_consumer_cursor "
                    "WHERE consumer = 'test.cursor' AND company_id = :c"
                ),
                {"c": company_id},
            ).scalar_one()
            failures = conn.execute(
                text(
                    "SELECT e.seq, f.error FROM evt_consumer_failure f "
                    "JOIN evt_business_event e ON e.id = f.event_id "
                    "WHERE f.consumer = 'test.cursor'"
                )
            ).all()
            side = (
                conn.execute(text("SELECT worker_id FROM bg_worker_heartbeat ORDER BY worker_id"))
                .scalars()
                .all()
            )
        assert side == ["side-1", "side-2", "side-3", "side-5"]
        # 不認得的型別（test.other，seq 6）也推進游標，不會一直重讀
        assert cursor == 6
        assert [seq for seq, _ in failures] == [4]
        assert prod_settings.app.secret_key.get_secret_value() not in failures[0].error
        assert len(failures[0].error) <= 512
    finally:
        events.unregister_consumer("test.cursor")


def test_consumer_with_settings(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    got: list[Settings] = []

    def handler(_db: Session, _event: events.BusinessEventRow, settings: Settings) -> None:
        got.append(settings)

    events.register_consumer("test.settings", handler, with_settings=True)
    try:
        run_emit(prod_engine, prod_settings, company_id)
        assert events.consume(prod_engine, "test.settings", settings=prod_settings) == 1
        assert got == [prod_settings]
    finally:
        events.unregister_consumer("test.settings")


def test_consumer_registers_periodic_job():
    from src.platform import jobs

    events.register_consumer("test.periodic", lambda _db, _e: None)
    try:
        assert "events.consume:test.periodic" in jobs.registered_kinds()
        assert "events.consume:test.periodic" in jobs.scheduled_kinds()
    finally:
        events.unregister_consumer("test.periodic")
    assert "events.consume:test.periodic" not in jobs.scheduled_kinds()


def test_event_table_append_only(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    run_emit(prod_engine, prod_settings, company_id)
    for sql in (
        "UPDATE evt_business_event SET event_type = 'x'",
        "DELETE FROM evt_business_event",
        "TRUNCATE evt_business_event CASCADE",
    ):
        with pytest.raises(DBAPIError), prod_engine.begin() as conn:
            conn.execute(text(sql))
    assert len(_events(prod_engine, company_id)) == 1


def test_events_api(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company_id = owner.ready()
    run_emit(prod_engine, prod_settings, company_id, n=3)
    run_emit(prod_engine, prod_settings, company_id, event_type="test.other")
    body = owner.ok(owner.get("/api/v1/erp/events?limit=2"))
    assert [i["seq"] for i in body["items"]] == [4, 3]
    assert set(body["items"][0]) == {
        "id",
        "seq",
        "event_type",
        "occurred_on",
        "doc_kind",
        "doc_id",
        "doc_no",
        "reverses_event_id",
        "actor_kind",
        "actor_account_id",
        "payload",
        "created_at",
    }
    more = owner.ok(owner.get(f"/api/v1/erp/events?limit=2&cursor={body['next_cursor']}"))
    assert [i["seq"] for i in more["items"]] == [2, 1]
    assert more["next_cursor"] is None
    only = owner.ok(owner.get("/api/v1/erp/events?event_type=test.other"))
    assert [i["seq"] for i in only["items"]] == [4]
    assert error(owner.get("/api/v1/erp/events?cursor=abc")) == (422, "query_invalid")
    assert error(owner.get("/api/v1/erp/events?limit=x")) == (422, "query_invalid")


def test_consumer_run_system_bound_to_event_company(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """讀取方以 `events.run_system` 進入命令管線，公司固定是事件所屬的公司。"""
    from tests.erp.system_helpers import EMIT, emit_handler

    first_company = owner.ready()
    second_company = owner.create_company(TAX_IDS[1], name="乙公司")
    results: list[events.BusinessEventRow] = []

    def handler(db: Session, event: events.BusinessEventRow, settings: Settings) -> None:
        if event.event_type != "test.trigger":
            return
        events.run_system(
            db.get_bind(),
            settings,
            event,
            action=EMIT,
            handler=emit_handler,
            payload={"n": 1, "event_type": "test.derived"},
            key=f"test.bound:{event.id}",
        )
        results.append(event)

    events.register_consumer(
        "test.bound", handler, event_types=frozenset({"test.trigger"}), with_settings=True
    )
    try:
        run_emit(prod_engine, prod_settings, second_company, event_type="test.trigger")
        assert events.consume(prod_engine, "test.bound", settings=prod_settings) == 1
    finally:
        events.unregister_consumer("test.bound")
    with prod_engine.connect() as conn:
        failures = conn.execute(text("SELECT error FROM evt_consumer_failure")).scalars().all()
        derived = (
            conn.execute(
                text("SELECT company_id FROM evt_business_event WHERE event_type = 'test.derived'")
            )
            .scalars()
            .all()
        )
    assert failures == []
    assert [str(c) for c in derived] == [second_company]
    assert first_company != second_company and len(results) == 1


def test_consume_round_robin_across_companies(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """一家公司積了很多事件（例如啟用會計後游標退回 0）也不會用掉整個額度：每一輪每家公司
    處理一個事件，另一家公司每次都有進度（SP6 (c) I-2）。"""
    busy = owner.ready()
    quiet = owner.create_company(TAX_IDS[1], name="乙公司")
    seen: list[tuple[str, int]] = []

    def handler(_db: Session, event: events.BusinessEventRow) -> None:
        seen.append((str(event.company_id), event.seq))

    events.register_consumer("test.fair", handler, event_types=frozenset({"test.happened"}))
    try:
        run_emit(prod_engine, prod_settings, busy, n=250)
        run_emit(prod_engine, prod_settings, quiet, n=2)
        # 額度 3：兩家公司都處理到（不是先把 busy 的 250 筆做完）
        assert events.consume(prod_engine, "test.fair", batch=3) == 3
        assert {c for c, _ in seen} == {busy, quiet}
        assert events.consume(prod_engine, "test.fair", batch=3) == 3
        assert [s for c, s in seen if c == quiet] == [1, 2]
        # 積壓超過一次的額度：分幾次處理完，同一家公司依序、不漏不重複
        while events.consume(prod_engine, "test.fair", batch=100):
            pass
        assert [s for c, s in seen if c == busy] == list(range(1, 251))
        assert events.consume(prod_engine, "test.fair", batch=100) == 0
    finally:
        events.unregister_consumer("test.fair")


def test_consume_backlog_larger_than_batch_needs_several_ticks(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    seen: list[int] = []
    events.register_consumer(
        "test.backlog",
        lambda _db, event: seen.append(event.seq),
        event_types=frozenset({"test.happened"}),
    )
    try:
        run_emit(prod_engine, prod_settings, company, n=150)
        assert events.consume(prod_engine, "test.backlog", batch=100) == 100
        assert seen == list(range(1, 101))
        assert events.consume(prod_engine, "test.backlog", batch=100) == 50
        assert seen == list(range(1, 151))
    finally:
        events.unregister_consumer("test.backlog")
