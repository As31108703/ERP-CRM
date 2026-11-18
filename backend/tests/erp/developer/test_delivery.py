"""開發者：webhook 投遞（簽章、重試排程與放棄、自動停用、轉址與 SSRF、沙盒、手動重送、
回應遮蔽）（子專案 5 Task 5）。"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session

from src.core import clock
from src.modules.developer import delivery, outbound, signing
from src.platform import jobs
from tests.erp.developer.helpers import DEV, DevUser, FrozenClock, Receiver, rows
from tests.erp.helpers import erp_ctx
from tests.helpers import ApiClient, workspace_ctx
from tests.integrations.test_ssrf import fake_resolver
from tests.prod_helpers import error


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
