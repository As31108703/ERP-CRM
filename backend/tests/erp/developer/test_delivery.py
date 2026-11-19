"""開發者：webhook 投遞（簽章、重試排程與放棄、自動停用、轉址與 SSRF、沙盒、手動重送、
回應遮蔽）（子專案 5 Task 5）。"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from src.core import clock
from src.modules.developer import delivery, outbound, signing
from src.platform import jobs
from tests.erp.developer.helpers import DEV, DevUser, FrozenClock, Receiver, rows
from tests.erp.helpers import erp_ctx
from tests.helpers import ApiClient, workspace_ctx
from tests.integrations.test_ssrf import fake_resolver
from tests.prod_helpers import TAX_IDS, error


def test_next_attempt_schedule() -> None:
    first = datetime(2026, 1, 1, tzinfo=UTC)
    offsets = [delivery.next_attempt_at(first, n) for n in range(10)]
    assert [o - first if o else None for o in offsets] == [
        timedelta(0),
        timedelta(minutes=1),
        timedelta(minutes=6),
        timedelta(minutes=36),
        timedelta(hours=2, minutes=36),
        timedelta(hours=8, minutes=36),
        timedelta(hours=20, minutes=36),
        timedelta(hours=44, minutes=36),
        timedelta(hours=68, minutes=36),
        None,
    ]


def test_signature_headers_and_body(frozen: FrozenClock, dev: DevUser) -> None:
    receiver = Receiver().install()
    _endpoint_id, secret = dev.hook(events=["order.accepted", "order.shipped"])
    event_id = dev.publish("order.shipped", {"order": {"id": "SO-1", "名稱": "測試"}})
    dev.run_jobs()
    assert len(receiver.requests) == 1
    request = receiver.requests[0]
    assert signing.verify(
        request.headers["Erp-Signature"], secret, request.content, int(frozen.now.timestamp())
    )
    body = json.loads(request.content)
    assert request.headers["Erp-Event-Id"] == body["id"] == event_id
    assert event_id.startswith("evt_") and len(event_id) == 30
    assert request.headers["Erp-Event-Type"] == body["type"] == "order.shipped"
    assert request.headers["User-Agent"] == "ERP-CRM-Webhook/1"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Host"] == "hooks.example.com"
    assert set(body) == {"id", "type", "created_at", "data"}
    assert body["data"] == {"order": {"id": "SO-1", "名稱": "測試"}}
    # 鍵排序、不轉義中文、沒有多餘空白
    assert request.content == json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    [row] = dev.deliveries()
    assert (row["status"], row["attempt"], row["last_status_code"]) == ("delivered", 1, 200)

    # 沒有訂閱的事件不建立投遞；同一個 dedup_key 只發一次
    dev.publish("invoice.issued")
    assert len(dev.deliveries()) == 1
    assert dev.company_id is not None
    with erp_ctx(dev.engine, dev.app_settings, dev.company_id) as ctx:
        assert outbound.publish(ctx, "order.accepted", {}, dedup_key="same") is not None
        assert outbound.publish(ctx, "order.accepted", {}, dedup_key="same") is None
    assert len(dev.deliveries()) == 2

    page = dev.dev_get("/deliveries")
    assert page["items"][0]["status_label"] == "等待送出"
    assert page["items"][1]["status_label"] == "已送達"
    assert page["items"][1]["event_type"] == "order.shipped"


def test_retry_schedule_and_give_up(
    frozen: FrozenClock, dev: DevUser, outbox: list[dict[str, str]], prod_engine: Engine
) -> None:
    receiver = Receiver(lambda _r: httpx.Response(500, text="boom")).install()
    endpoint_id, _ = dev.hook()
    start = frozen.now
    dev.publish()
    expected = [
        timedelta(0),
        timedelta(minutes=1),
        timedelta(minutes=6),
        timedelta(minutes=36),
        timedelta(hours=2, minutes=36),
        timedelta(hours=8, minutes=36),
        timedelta(hours=20, minutes=36),
        timedelta(hours=44, minutes=36),
        timedelta(hours=68, minutes=36),
    ]
    attempts = []
    for offset in expected:
        # 時間還沒到不會送
        frozen.at(start, offset - timedelta(seconds=1))
        if offset:
            dev.run_jobs()
            assert len(receiver.requests) == len(attempts)
        frozen.at(start, offset)
        dev.run_jobs()
        assert len(receiver.requests) == len(attempts) + 1
        attempts.append(frozen.now)
        [row] = dev.deliveries()
        assert row["attempt"] == len(attempts)
        assert row["last_status_code"] == 500
        assert row["last_attempt_at"] == frozen.now
    [row] = dev.deliveries()
    assert (row["status"], row["attempt"], row["next_attempt_at"]) == ("failed", 9, None)
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] == start
    assert dev.endpoint(endpoint_id)["status"] == "active"
    frozen.at(start, timedelta(days=4))
    dev.run_jobs()
    assert len(receiver.requests) == 9

    # 連續失敗滿 3 天：端點自動停用（系統身分），寄信給 owner
    endpoint = dev.endpoint(endpoint_id)
    assert (endpoint["status"], endpoint["disabled_reason"]) == ("disabled", "連續 3 天送不到")
    audit = rows(
        prod_engine,
        "SELECT actor_kind, account_id, target_id FROM audit_log "
        "WHERE event = 'webhook_endpoint.auto_disable'",
    )
    assert audit == [{"actor_kind": "system", "account_id": None, "target_id": endpoint_id}]
    subjects = [m["subject"] for m in outbox if m["to"] == "owner@example.com"]
    assert subjects == ["官網通知已暫停：webhook 端點連續 3 天送不到"]
    assert "hooks.example.com" in outbox[-1]["body"] and "/erp/webhook" not in outbox[-1]["body"]


def test_success_resets_failure_streak(frozen: FrozenClock, dev: DevUser) -> None:
    status = {"code": 500}
    Receiver(lambda _r: httpx.Response(status["code"])).install()
    endpoint_id, _ = dev.hook()
    dev.publish()
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] is not None
    status["code"] = 204
    frozen.advance(minutes=1)
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] is None
    frozen.advance(days=4)
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["status"] == "active"


def test_redirect_and_ssrf_are_failures(dev: DevUser) -> None:
    receiver = Receiver(
        lambda _r: httpx.Response(302, headers={"Location": "https://elsewhere.example.com/"})
    ).install()
    dev.hook()
    dev.publish()
    dev.run_jobs()
    [row] = dev.deliveries()
    assert (row["status"], row["last_status_code"], row["attempt"]) == ("pending", 302, 1)
    assert row["delivered_at"] is None
    assert "轉址" in row["last_error"]
    assert len(receiver.requests) == 1

    receiver.requests.clear()
    delivery.set_resolver_for_tests(fake_resolver("10.0.0.1"))
    dev.publish()
    dev.run_jobs()
    row = dev.deliveries()[-1]
    assert row["status"] == "pending" and row["last_status_code"] is None
    assert "內部網路" in row["last_error"]
    assert receiver.requests == []


def test_simulation_worker_delivers(sim: ApiClient, db_engine: Engine) -> None:
    receiver = Receiver().install()
    res = sim.mutate(
        "POST",
        f"{DEV}/webhooks",
        {"url": "http://hooks.example.com/erp", "events": ["order.shipped"]},
    )
    assert res.status_code == 200, res.text
    secret = res.json()["reveal"]["secret"]
    settings = sim.client.app.state.settings
    with Session(db_engine, expire_on_commit=False) as db:
        ctx = workspace_ctx(db, settings)
        event_id = outbound.publish(ctx, "order.shipped", {"order": {"id": "S1"}}, dedup_key="s1")
        db.commit()
    assert event_id is not None
    ran = 0
    while jobs.run_once(db_engine, settings):
        ran += 1
    assert ran == 1
    [request] = receiver.requests
    assert request.headers["Erp-Event-Id"] == event_id
    assert signing.verify(request.headers["Erp-Signature"], secret, request.content, _now())
    page = sim.get(f"{DEV}/deliveries").json()
    assert page["items"][0]["status"] == "delivered"
    summary = sim.get(f"{DEV}/summary").json()
    assert summary["endpoints_active"] == 1 and summary["failures_24h"] == 0


def _now() -> int:
    return int(clock.utcnow().timestamp())


def test_manual_redeliver_and_send_test(dev: DevUser) -> None:
    receiver = Receiver().install()
    first_id, _ = dev.hook()
    second_id, _ = dev.hook()

    res = dev.hook_verb(first_id, "test")
    assert res.status_code == 200, res.text
    ping_id = res.json()["result"]
    dev.run_jobs()
    assert len(receiver.requests) == 1
    assert receiver.requests[0].headers["Erp-Event-Type"] == "ping"
    assert receiver.bodies()[0]["id"] == ping_id
    assert [d["endpoint_id"] for d in dev.deliveries()] == [uuid.UUID(first_id)]

    # 送出前端點被停用：投遞標為送不到；重新啟用後手動重送，再送一次
    receiver.requests.clear()
    dev.publish()
    assert dev.hook_verb(second_id, "disable").status_code == 200
    dev.run_jobs()
    failed = [d for d in dev.deliveries() if str(d["endpoint_id"]) == second_id][0]
    assert (failed["status"], failed["last_error"], failed["attempt"]) == (
        "failed",
        "端點已停用",
        0,
    )
    assert error(dev.post(f"{DEV}/deliveries/{failed['id']}/redeliver")) == (
        409,
        "webhook_endpoint_disabled",
    )
    assert dev.hook_verb(second_id, "enable").status_code == 200
    res = dev.post(f"{DEV}/deliveries/{failed['id']}/redeliver")
    assert res.status_code == 200, res.text
    dev.run_jobs()
    again = [d for d in dev.deliveries() if d["id"] == failed["id"]][0]
    assert (again["status"], again["attempt"]) == ("delivered", 1)
    assert error(dev.post(f"{DEV}/deliveries/{failed['id']}/redeliver")) == (
        409,
        "webhook_delivery_not_failed",
    )
    assert error(dev.post(f"{DEV}/deliveries/999999/redeliver")) == (
        404,
        "webhook_delivery_missing",
    )


def test_error_excerpt_masked(dev: DevUser) -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        text = f"bad {request.headers['Erp-Signature']} secret={secret} " + "x" * 2000
        return httpx.Response(500, text=text)

    Receiver(echo).install()
    _endpoint_id, secret = dev.hook()
    dev.publish()
    dev.run_jobs()
    [row] = dev.deliveries()
    excerpt = row["last_response_excerpt"]
    assert excerpt.startswith("bad ")
    assert secret not in excerpt
    assert len(excerpt) <= 512
    item = dev.dev_get("/deliveries")["items"][0]
    assert secret not in json.dumps(item)
    assert item["status_label"] == "等待重試"


def test_deliveries_paging_and_filters(dev: DevUser, erp_app: TestClient) -> None:
    Receiver().install()
    endpoint_id, _ = dev.hook()
    for _ in range(3):
        dev.publish()
    page = dev.dev_get("/deliveries?limit=2")
    assert len(page["items"]) == 2 and page["next_cursor"]
    rest = dev.dev_get(f"/deliveries?limit=2&cursor={page['next_cursor']}")
    assert len(rest["items"]) == 1 and rest["next_cursor"] is None
    assert dev.dev_get(f"/deliveries?endpoint_id={endpoint_id}&status=pending")["items"]
    assert dev.dev_get("/deliveries?status=delivered")["items"] == []
    assert error(dev.get(f"{DEV}/deliveries?status=bogus")) == (422, "query_invalid")
    summary = dev.dev_get("/summary")
    assert summary["orders_24h"] == 0 and summary["endpoints_active"] == 1


# --- Fix round 1 -----------------------------------------------------------------------


def _set_company(engine: Engine, company_id: str, sql: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE workspace SET {sql} WHERE id = :c"), {"c": company_id})  # noqa: S608


def test_archived_company_does_not_send(dev: DevUser, prod_engine: Engine) -> None:
    receiver = Receiver().install()
    dev.hook()
    dev.publish()
    assert dev.company_id is not None
    _set_company(prod_engine, dev.company_id, "archived_at = now()")
    dev.run_jobs()
    assert receiver.requests == []
    [row] = dev.deliveries()
    assert (row["status"], row["last_error"], row["attempt"]) == ("failed", "公司已封存", 0)


def test_module_off_does_not_send_or_publish(dev: DevUser, prod_engine: Engine) -> None:
    receiver = Receiver().install()
    dev.hook()
    dev.publish()
    assert dev.company_id is not None
    _set_company(prod_engine, dev.company_id, "modules = array_remove(modules, 'developer')")
    dev.run_jobs()
    assert receiver.requests == []
    [row] = dev.deliveries()
    assert (row["status"], row["last_error"]) == ("failed", "開發者模組未啟用")

    # 模組關閉時發布：事件照樣寫入，但不建立投遞
    event_id = dev.publish()
    assert rows(prod_engine, "SELECT id FROM outbound_event WHERE id = :i", i=event_id)
    assert len(dev.deliveries()) == 1

    # 重新開啟模組後可以手動重送
    _set_company(prod_engine, dev.company_id, "modules = array_append(modules, 'developer')")
    assert dev.post(f"{DEV}/deliveries/{row['id']}/redeliver").status_code == 200
    dev.run_jobs()
    assert dev.deliveries()[0]["status"] == "delivered"


def test_health_job_noop_when_inactive(
    frozen: FrozenClock, dev: DevUser, prod_engine: Engine, outbox: list[dict[str, str]]
) -> None:
    Receiver(lambda _r: httpx.Response(500)).install()
    endpoint_id, _ = dev.hook()
    dev.publish()
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] is not None
    assert dev.company_id is not None
    _set_company(prod_engine, dev.company_id, "modules = array_remove(modules, 'developer')")
    frozen.advance(days=4)
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["status"] == "active"
    health = rows(
        prod_engine,
        "SELECT status FROM bg_job WHERE kind = :k",
        k=delivery.HEALTH_KIND,
    )
    assert health == [{"status": "done"}]
    assert outbox == []
    # 這段連續失敗的起點已清除；恢復之後再失敗會排入新的檢查工作
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] is None
    _set_company(prod_engine, dev.company_id, "modules = array_append(modules, 'developer')")
    dev.publish()
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["consecutive_failure_since"] == frozen.now
    health = rows(
        prod_engine,
        "SELECT status FROM bg_job WHERE kind = :k ORDER BY id",
        k=delivery.HEALTH_KIND,
    )
    assert health == [{"status": "done"}, {"status": "queued"}]
    frozen.advance(days=3, seconds=1)
    dev.run_jobs()
    assert dev.endpoint(endpoint_id)["status"] == "disabled"


def test_redeliver_starts_fresh_schedule(frozen: FrozenClock, dev: DevUser) -> None:
    status = {"code": 200}
    receiver = Receiver(lambda _r: httpx.Response(status["code"])).install()
    endpoint_id, _ = dev.hook()
    dev.publish()
    assert dev.hook_verb(endpoint_id, "disable").status_code == 200
    dev.run_jobs()
    [row] = dev.deliveries()
    assert row["status"] == "failed"

    # 10 天後重新啟用並手動重送，官網仍然送不到：只送一次，下一次在 1 分鐘後（不會連續補送）
    frozen.advance(days=10)
    dev.login()
    assert dev.hook_verb(endpoint_id, "enable").status_code == 200
    status["code"] = 500
    assert dev.post(f"{DEV}/deliveries/{row['id']}/redeliver").status_code == 200
    dev.run_jobs()
    assert len(receiver.requests) == 1
    [row] = dev.deliveries()
    assert (row["status"], row["attempt"]) == ("pending", 1)
    assert row["first_attempt_at"] == frozen.now
    assert row["next_attempt_at"] == frozen.now + timedelta(minutes=1)


def test_late_worker_retries_from_last_attempt(frozen: FrozenClock, dev: DevUser) -> None:
    receiver = Receiver(lambda _r: httpx.Response(500)).install()
    dev.hook()
    dev.publish()
    dev.run_jobs()
    # 工作程序停了 3 小時才恢復：只補送一次，下一次從這次往後算 5 分鐘
    frozen.advance(hours=3)
    dev.run_jobs()
    assert len(receiver.requests) == 2
    [row] = dev.deliveries()
    assert row["next_attempt_at"] == frozen.now + timedelta(minutes=5)


def test_stuck_pending_can_be_resent(
    frozen: FrozenClock, dev: DevUser, prod_engine: Engine
) -> None:
    receiver = Receiver().install()
    dev.hook()
    dev.publish()
    [row] = dev.deliveries()
    # 等待中、時間還沒過 1 小時：不能手動重送
    assert error(dev.post(f"{DEV}/deliveries/{row['id']}/redeliver")) == (
        409,
        "webhook_delivery_not_failed",
    )
    # 背景工作連續出錯而停止（dead），投遞卡在等待中
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET status = 'dead' WHERE kind = :k"), {"k": delivery.DELIVER_KIND}
        )
    frozen.advance(hours=2)
    dev.run_jobs()
    assert receiver.requests == []
    assert dev.post(f"{DEV}/deliveries/{row['id']}/redeliver").status_code == 200
    dev.run_jobs()
    assert len(receiver.requests) == 1
    assert dev.deliveries()[0]["status"] == "delivered"


def test_delivery_event_must_belong_to_workspace(
    dev: DevUser, erp_app: TestClient, prod_engine: Engine
) -> None:
    endpoint_id, _ = dev.hook()
    other = DevUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    foreign_event = other.publish()
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO webhook_delivery (workspace_id, endpoint_id, event_id, created_at) "
                "VALUES (:w, :e, :ev, now())"
            ),
            {"w": dev.company_id, "e": endpoint_id, "ev": foreign_event},
        )


def test_prepared_repr_hides_secrets() -> None:
    prepared = delivery._Prepared(
        delivery_id=1,
        workspace_id=uuid.uuid4(),
        endpoint_id=uuid.uuid4(),
        attempt=1,
        url="https://hooks.example.com/x",
        event_id="evt_x",
        event_type="ping",
        body=b"body-content",
        secrets=["whsec_topsecret"],
    )
    assert "whsec_topsecret" not in repr(prepared) and "body-content" not in repr(prepared)


# --- 端點斷路器（最終審查 I-3） ---------------------------------------------------------


def test_breaker_single_probe_defers_others(frozen: FrozenClock, dev: DevUser) -> None:
    """連續送不到 `BREAKER_AFTER` 次之後只送一筆探測，其他投遞順延、不算次數；探測送達後
    斷路器關閉，順延的投遞照常送出。"""
    status = {"code": 500}
    receiver = Receiver(lambda _r: httpx.Response(status["code"])).install()
    endpoint_id, _ = dev.hook()
    for _ in range(delivery.BREAKER_AFTER):
        dev.publish()
    dev.run_jobs()
    assert len(receiver.requests) == delivery.BREAKER_AFTER
    endpoint = dev.endpoint(endpoint_id)
    assert endpoint["consecutive_failures"] == delivery.BREAKER_AFTER
    assert endpoint["probe_after"] == frozen.now + timedelta(minutes=1)

    # 冷卻期間新的事件不送出，順延到可以探測的時間，次數不變
    for _ in range(3):
        dev.publish()
    dev.run_jobs()
    assert len(receiver.requests) == delivery.BREAKER_AFTER
    fresh = dev.deliveries()[delivery.BREAKER_AFTER :]
    assert [(r["attempt"], r["next_attempt_at"]) for r in fresh] == [
        (0, endpoint["probe_after"])
    ] * 3

    # 冷卻期過了：所有到期的投遞裡只有一筆真的送出（探測），失敗後冷卻加長
    frozen.advance(minutes=1)
    dev.run_jobs()
    assert len(receiver.requests) == delivery.BREAKER_AFTER + 1
    endpoint = dev.endpoint(endpoint_id)
    assert endpoint["consecutive_failures"] == delivery.BREAKER_AFTER + 1
    assert endpoint["probe_after"] == frozen.now + timedelta(minutes=2)
    # 重試次數只算真的送出的那幾次
    assert sum(r["attempt"] for r in dev.deliveries()) == len(receiver.requests)
    assert all(r["status"] == "pending" for r in dev.deliveries())

    # 官網恢復：探測送達、斷路器關閉，其他投遞在同一輪照常送出
    status["code"] = 204
    frozen.advance(minutes=2)
    dev.run_jobs()
    # 上一次探測失敗的那一筆照自己的重試排程（5 分鐘後）再送，其他都已送達
    waiting = [r for r in dev.deliveries() if r["status"] != "delivered"]
    assert [(r["attempt"], r["status"]) for r in waiting] == [(2, "pending")]
    frozen.advance(minutes=5)
    dev.run_jobs()
    assert all(r["status"] == "delivered" for r in dev.deliveries())
    assert sum(r["attempt"] for r in dev.deliveries()) == len(receiver.requests)
    endpoint = dev.endpoint(endpoint_id)
    assert (
        endpoint["consecutive_failures"],
        endpoint["probe_after"],
        endpoint["consecutive_failure_since"],
    ) == (0, None, None)


def _job_context(dev: DevUser) -> jobs.JobContext:
    now = clock.utcnow()
    row = jobs.JobRow(
        id=0,
        kind=delivery.DELIVER_KIND,
        company_id=uuid.UUID(dev.company_id),
        payload={},
        run_after=now,
        created_at=now,
    )
    return jobs.JobContext(engine=dev.engine, settings=dev.app_settings, job=row, now=now)


def test_breaker_only_one_probe_in_flight(
    frozen: FrozenClock, dev: DevUser, prod_engine: Engine
) -> None:
    """探測送出期間（還沒記下結果），同一個端點的其他投遞不送出、順延到探測的租期之後。"""
    Receiver(lambda _r: httpx.Response(500)).install()
    endpoint_id, _ = dev.hook()
    dev.publish()
    dev.publish()
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_endpoint SET consecutive_failures = :n WHERE id = :i"),
            {"n": delivery.BREAKER_AFTER, "i": endpoint_id},
        )
    first, second = dev.deliveries()
    jc = _job_context(dev)
    probe = delivery._prepare(jc, first["id"], frozen.now)
    assert probe is not None
    assert dev.endpoint(endpoint_id)["probe_after"] == frozen.now + delivery.PROBE_LEASE
    assert delivery._prepare(jc, second["id"], frozen.now) is None
    [deferred] = [r for r in dev.deliveries() if r["id"] == second["id"]]
    assert (deferred["attempt"], deferred["next_attempt_at"]) == (
        0,
        frozen.now + delivery.PROBE_LEASE,
    )


def test_breaker_reset_on_enable_and_url_change(dev: DevUser, prod_engine: Engine) -> None:
    endpoint_id, _ = dev.hook()
    for verb in ("enable", "url"):
        with prod_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE webhook_endpoint SET consecutive_failures = 9, probe_after = now(), "
                    "status = CASE WHEN :v = 'enable' THEN 'disabled' ELSE status END, "
                    "disabled_reason = CASE WHEN :v = 'enable' THEN '手動停用' "
                    "ELSE disabled_reason END WHERE id = :i"
                ),
                {"v": verb, "i": endpoint_id},
            )
        if verb == "enable":
            assert dev.hook_verb(endpoint_id, "enable").status_code == 200
        else:
            res = dev.patch(
                f"{DEV}/webhooks/{endpoint_id}",
                {"url": "https://hooks.example.com/other"},
            )
            assert res.status_code == 200, res.text
        endpoint = dev.endpoint(endpoint_id)
        assert (endpoint["consecutive_failures"], endpoint["probe_after"]) == (0, None)


def test_can_redeliver_matches_rule(frozen: FrozenClock, dev: DevUser, prod_engine: Engine) -> None:
    """投遞紀錄的 `can_redeliver` 與手動重送同一個規則：送不到、或卡住超過 1 小時的等待中
    （最終審查前端 I-3）；端點的 `actions` 依狀態。"""
    Receiver().install()
    endpoint_id, _ = dev.hook()
    dev.publish()

    def listed() -> dict:
        [item] = dev.ok(dev.get(f"{DEV}/deliveries"))["items"]
        return item

    assert listed()["can_redeliver"] is False
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET status = 'dead' WHERE kind = :k"), {"k": delivery.DELIVER_KIND}
        )
    frozen.advance(hours=2)
    item = listed()
    assert (item["status"], item["can_redeliver"]) == ("pending", True)
    assert dev.post(f"{DEV}/deliveries/{item['id']}/redeliver").status_code == 200
    dev.run_jobs()
    assert listed()["can_redeliver"] is False

    [ep] = dev.ok(dev.get(f"{DEV}/webhooks"))["items"]
    assert ep["actions"] == {"test": True, "rotate_secret": True, "disable": True, "enable": False}
    assert dev.hook_verb(endpoint_id, "disable").status_code == 200
    [ep] = dev.ok(dev.get(f"{DEV}/webhooks"))["items"]
    assert ep["actions"] == {
        "test": False,
        "rotate_secret": False,
        "disable": False,
        "enable": True,
    }
    assert "24 小時" in dev.ok(dev.get(f"{DEV}/options"))["rotation_note"]
