"""進站事件收件匣（子專案 5 Task 2）：先驗簽章才寫入、去重、本文上限與速率、處理失敗的錯誤遮蔽，
只在正式模式提供。"""

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform import jobs
from src.platform.context import WorkspaceRow
from src.platform.integrations import inbound
from tests.conftest import TEST_SECRET_KEY

SOURCE = "test_hook"
MARKER = "MARKER-7f3c1d"
TOKEN = "route-token-a"
HOOK = f"/api/hooks/{SOURCE}/{TOKEN}"
NOW = datetime(2026, 11, 18, 3, 0, 10, tzinfo=UTC)


class Behaviour:
    """測試來源：簽章是 `X-Test-Sig == "ok"`、路由碼對應公司、dedup_key 取本文的 `id`；
    存進資料庫的本文移除 `secret` 欄位。processor 的行為可以換。"""

    def __init__(self) -> None:
        self.routes: dict[str, uuid.UUID] = {}
        self.processed: list[int] = []
        self.fail_with: Exception | None = None

    def verify(
        self, _db: Session, _settings: Settings, token: str, fields: dict[str, str], raw: bytes
    ) -> inbound.VerifiedInbound:
        if fields.get("x-test-sig") != "ok" or token not in self.routes:
            raise inbound.HookRejected("簽章不符")
        body = json.loads(raw)
        body.pop("secret", None)
        return inbound.VerifiedInbound(self.routes[token], str(body["id"]), body)

    def process(self, _ctx: jobs.JobContext, row: inbound.InboundEventRow) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.processed.append(row.id)


@pytest.fixture
def source() -> Iterator[Behaviour]:
    behaviour = Behaviour()
    inbound.register_source(
        inbound.InboundSource(
            name=SOURCE,
            verify=behaviour.verify,
            ok_body="1|OK",
            ok_media_type="text/plain",
            processor=behaviour.process,
        )
    )
    yield behaviour
    inbound.unregister_source(SOURCE)


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    current = [NOW]
    monkeypatch.setattr(clock, "utcnow", lambda: current[0])
    return current


@pytest.fixture
def hook(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, source: Behaviour
) -> TestClient:
    client = make_prod_client()
    source.routes[TOKEN] = _workspace(prod_engine, "22099131")
    return client


def _workspace(engine: Engine, tax_id: str) -> uuid.UUID:
    with Session(engine) as db:
        row = WorkspaceRow(
            generation_id="test",
            industry="retail",
            company_name=f"測試公司{tax_id}",
            modules=[],
            template_version=1,
            tax_id=tax_id,
        )
        db.add(row)
        db.commit()
        return row.id


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _tables_containing(engine: Engine, needle: str) -> list[str]:
    with engine.connect() as conn:
        tables = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars()
        return [
            t
            for t in list(tables)
            if conn.execute(
                text(f'SELECT count(*) FROM "public"."{t}" AS r WHERE r::text LIKE :needle'),
                {"needle": f"%{needle}%"},
            ).scalar()
        ]


def _body(**extra: Any) -> bytes:
    return json.dumps({"id": "evt-1", "status": "delivered", "secret": MARKER} | extra).encode()


def test_verify_before_store(hook: TestClient, prod_engine: Engine, frozen: list[datetime]):
    res = hook.post(HOOK, content=_body(note=MARKER), headers={"X-Test-Sig": "bad"})
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "hook_signature_invalid"
    assert MARKER not in res.text
    assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 0
    today = NOW.astimezone(jobs.TAIPEI).date()
    assert (
        _scalar(
            prod_engine,
            "SELECT count FROM inbound_reject WHERE source = :s AND day = :d",
            s=SOURCE,
            d=today,
        )
        == 1
    )
    assert _tables_containing(prod_engine, MARKER) == []
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job") == 0

    for _ in range(2):
        res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
        assert res.status_code == 200
        assert res.text == "1|OK"
        assert res.headers["content-type"].startswith("text/plain")
        assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 1
        assert (
            _scalar(
                prod_engine, "SELECT count(*) FROM bg_job WHERE kind = :k", k=inbound.PROCESS_KIND
            )
            == 1
        )
    # 來源移除的密鑰欄位不會存進資料庫
    assert _tables_containing(prod_engine, MARKER) == []
    with prod_engine.connect() as conn:
        event = conn.execute(text("SELECT * FROM inbound_event")).mappings().one()
        job = conn.execute(text("SELECT * FROM bg_job")).mappings().one()
    assert event["source"] == SOURCE and event["dedup_key"] == "evt-1"
    assert event["body"] == {"id": "evt-1", "status": "delivered"}
    assert job["payload"] == {"inbound_event_id": event["id"]}
    assert job["company_id"] == event["workspace_id"]
    assert job["dedup_key"] == f"inbound:{event['id']}"
    # 拒絕的計數沒有因為成功的請求增加
    assert _scalar(prod_engine, "SELECT sum(count) FROM inbound_reject") == 1


def test_unknown_source_and_token(hook: TestClient, prod_engine: Engine):
    res = hook.post(f"/api/hooks/nope/{TOKEN}", content=_body(), headers={"X-Test-Sig": "ok"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    res = hook.post(f"/api/hooks/{SOURCE}/{'x' * 129}", content=_body())
    assert res.status_code == 404
    # 路由碼對不到公司：與簽章錯誤同一個回應
    res = hook.post(f"/api/hooks/{SOURCE}/other", content=_body(), headers={"X-Test-Sig": "ok"})
    assert (res.status_code, res.json()["error"]["code"]) == (401, "hook_signature_invalid")
    assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 0


def test_form_fields_passed_to_verify(hook: TestClient, source: Behaviour):
    seen: list[dict[str, str]] = []

    def capture(_db, _settings, _token, fields, _raw):  # type: ignore[no-untyped-def]
        seen.append(fields)
        raise inbound.HookRejected("x")

    # 同名重複登記時取代（fixture 結束時移除）
    inbound.register_source(
        inbound.InboundSource(SOURCE, capture, "1|OK", "text/plain", source.process)
    )
    hook.post(HOOK, data={"RtnCode": "300", "CheckMacValue": "ABC"})
    hook.post(HOOK, content=b"{}", headers={"X-Test-Sig": "ok"})
    assert seen[0] == {"RtnCode": "300", "CheckMacValue": "ABC"}
    assert seen[1]["x-test-sig"] == "ok"


def test_body_limit_and_rate(hook: TestClient, prod_engine: Engine, frozen: list[datetime]):
    big = b"x" * (70 * 1024)
    res = hook.post(HOOK, content=big, headers={"X-Test-Sig": "ok"})
    assert (res.status_code, res.json()["error"]["code"]) == (413, "payload_too_large")

    # 沒有 Content-Length（分段傳送）也邊讀邊擋
    def chunks() -> Iterator[bytes]:
        for _ in range(70):
            yield b"x" * 1024

    res = hook.post(HOOK, content=chunks(), headers={"X-Test-Sig": "ok"})
    assert (res.status_code, res.json()["error"]["code"]) == (413, "payload_too_large")
    assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 0

    # 上面兩次 413 中，分段傳送的那次計入速率（宣告的長度超過上限時在計數前就拒絕）
    for i in range(299):
        res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
        assert res.status_code == 200, i
    res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
    assert (res.status_code, res.json()["error"]["code"]) == (429, "rate_limit")
    assert res.headers["Retry-After"] == "50"
    # 別的路由碼不受影響（簽章錯的照常 401，不是 429）
    res = hook.post(f"/api/hooks/{SOURCE}/other", content=_body(), headers={"X-Test-Sig": "ok"})
    assert res.status_code == 401
    # 下一分鐘重新計數
    frozen[0] = NOW + timedelta(minutes=1)
    res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
    assert res.status_code == 200
    assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 1


def test_processor_success(
    hook: TestClient, prod_engine: Engine, prod_settings: Settings, source: Behaviour
):
    assert hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"}).status_code == 200
    assert jobs.run_once(prod_engine, prod_settings, kind=inbound.PROCESS_KIND) == 1
    with prod_engine.connect() as conn:
        event = conn.execute(text("SELECT * FROM inbound_event")).mappings().one()
        job = conn.execute(text("SELECT status FROM bg_job")).scalar()
    assert source.processed == [event["id"]]
    assert event["processed_at"] is not None and event["error"] is None
    assert event["attempts"] == 1
    assert job == "done"


def test_processor_failure_masked(
    hook: TestClient, prod_engine: Engine, prod_settings: Settings, source: Behaviour
):
    assert hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"}).status_code == 200
    leaked = "SUPERSECRETVALUE99"
    source.fail_with = RuntimeError(
        f"平台回應錯誤 api_key={leaked} key={TEST_SECRET_KEY} " + "很長的說明" * 200
    )
    assert jobs.run_once(prod_engine, prod_settings, kind=inbound.PROCESS_KIND) == 1
    with prod_engine.connect() as conn:
        event = conn.execute(text("SELECT * FROM inbound_event")).mappings().one()
        job = conn.execute(text("SELECT * FROM bg_job")).mappings().one()
    assert event["processed_at"] is None
    assert event["attempts"] == 1
    error = event["error"]
    assert error is not None and len(error) <= 512
    assert leaked not in error and TEST_SECRET_KEY not in error
    assert "平台回應錯誤" in error
    # 工作稍後重試（退避），錯誤內容同樣遮蔽
    assert job["status"] == "failed"
    assert job["run_after"] > clock.utcnow()
    assert leaked not in job["last_error"]

    # 下一次成功：寫入處理時間並清除錯誤
    source.fail_with = None
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET run_after = now() - interval '1 second'"))
    assert jobs.run_once(prod_engine, prod_settings, kind=inbound.PROCESS_KIND) == 1
    with prod_engine.connect() as conn:
        event = conn.execute(text("SELECT * FROM inbound_event")).mappings().one()
    assert event["processed_at"] is not None and event["error"] is None
    assert event["attempts"] == 2


def test_not_mounted_in_simulation(client: TestClient, source: Behaviour):
    res = client.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
    assert res.status_code == 404
    assert inbound.PROCESS_KIND in jobs.registered_kinds()


def test_dedup_is_per_workspace(hook: TestClient, prod_engine: Engine, source: Behaviour):
    # 別家公司以自己的憑證送出相同 dedup_key 的通知，不會擋掉這家公司的通知
    source.routes["route-token-b"] = _workspace(prod_engine, "53100003")
    for path in (HOOK, f"/api/hooks/{SOURCE}/route-token-b", HOOK):
        res = hook.post(path, content=_body(), headers={"X-Test-Sig": "ok"})
        assert res.status_code == 200
    with prod_engine.connect() as conn:
        rows = conn.execute(text("SELECT workspace_id, dedup_key FROM inbound_event")).all()
        job_companies = set(conn.execute(text("SELECT company_id FROM bg_job")).scalars())
    assert sorted(str(r.workspace_id) for r in rows) == sorted(
        str(source.routes[t]) for t in (TOKEN, "route-token-b")
    )
    assert {r.dedup_key for r in rows} == {"evt-1"}
    assert job_companies == {source.routes[TOKEN], source.routes["route-token-b"]}


def test_concurrent_duplicate_posts(hook: TestClient, prod_engine: Engine):
    barrier = threading.Barrier(4)
    statuses: list[int] = []

    def post() -> None:
        barrier.wait()
        res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
        statuses.append(res.status_code)

    threads = [threading.Thread(target=post) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert statuses == [200, 200, 200, 200]
    assert _scalar(prod_engine, "SELECT count(*) FROM inbound_event") == 1
    assert _scalar(prod_engine, "SELECT count(*) FROM bg_job") == 1
    assert _scalar(prod_engine, "SELECT count FROM inbound_rate") == 4


def test_rate_cleanup_skips_locked_rows(
    hook: TestClient, prod_engine: Engine, frozen: list[datetime]
):
    old = NOW - timedelta(hours=3)
    with prod_engine.begin() as conn:
        for token in ("stale-locked", "stale-free"):
            conn.execute(
                text(
                    "INSERT INTO inbound_rate (source, route_token, window_start, count) "
                    "VALUES (:s, :t, :w, 1)"
                ),
                {"s": SOURCE, "t": token, "w": old},
            )
    # 另一個交易鎖著其中一列（例如正在替那個路由碼計數）：清理不等它，也不讓通知失敗
    with prod_engine.connect() as holder:
        trans = holder.begin()
        holder.execute(
            text("SELECT 1 FROM inbound_rate WHERE route_token = 'stale-locked' FOR UPDATE")
        )
        started = datetime.now(UTC)
        res = hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"})
        assert res.status_code == 200
        assert datetime.now(UTC) - started < timedelta(seconds=10)
        trans.rollback()
    tokens = set(
        _scalar_list(prod_engine, "SELECT route_token FROM inbound_rate ORDER BY route_token")
    )
    assert tokens == {"stale-locked", TOKEN}


def _scalar_list(engine: Engine, sql: str) -> list[Any]:
    with engine.connect() as conn:
        return list(conn.execute(text(sql)).scalars())


def test_rate_window_never_moves_back(
    hook: TestClient, prod_engine: Engine, frozen: list[datetime]
):
    # 另一個程序已經開了下一分鐘的視窗；這個程序的時鐘稍慢，仍計入較新的視窗
    newer = NOW.replace(second=0) + timedelta(minutes=1)
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inbound_rate (source, route_token, window_start, count) "
                "VALUES (:s, :t, :w, 5)"
            ),
            {"s": SOURCE, "t": TOKEN, "w": newer},
        )
    assert hook.post(HOOK, content=_body(), headers={"X-Test-Sig": "ok"}).status_code == 200
    with prod_engine.connect() as conn:
        row = conn.execute(text("SELECT window_start, count FROM inbound_rate")).one()
    assert row.window_start == newer
    assert row.count == 6
