"""API 金鑰身分（子專案 5 Task 1）：金鑰格式與雜湊、驗證、環境、IP 白名單、速率、權限範圍、
金鑰收據、稽核與模擬模式（沙盒）不寫 history。

以測試專用的探針命令與路由驗證管線（`pipeline.run_api_key`、`pipeline.api_key_read`）。"""

import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from src.core import clock
from src.modules.workspace import service as ws_service
from src.platform import commands, pipeline, receipts
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyLimits
from tests.helpers import ApiClient
from tests.prod_helpers import CLOUD_MAIL, SITE, TAX_IDS, User

PROBE = "probe.api"
REVEAL = "probe.reveal"
commands.register_production(
    "channels",
    Command(PROBE, "channels:write", "create", label="測試"),
    Command(REVEAL, "company:manage", "create", label="測試：只顯示一次的值"),
)

OPEN_PREFIX = "/api/open/v1"
PROBE_PATH = "/api/open/v1/_probe/orders"
READ_PATH = "/api/open/v1/_probe/read"
REVEAL_PATH = "/api/v1/channels/_probe/reveal"
REVEAL_SIM_PATH = "/api/v1/_probe/reveal"
_CALLS: list[dict[str, Any]] = []


def _probe_handler(ctx: CommandContext, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    _CALLS.append(body)
    return 201, {"id": str(uuid.uuid4()), "n": body.get("n"), "mode": ctx.mode}


def _reveal_handler(ctx: CommandContext, _body: dict[str, Any]) -> str | None:
    ctx.reveal = {"key": "erp_live_只顯示一次"}
    return "revealed"


def _open_probe_router() -> APIRouter:
    """開放 API 子應用（`/api/open/v1`）裡的探針路由：路徑是子應用內的相對路徑。"""
    router = APIRouter()

    @router.post(PROBE_PATH.removeprefix(OPEN_PREFIX))
    def probe(request: Request, raw: bytes = Depends(pipeline.raw_body)) -> JSONResponse:
        return pipeline.run_api_key(
            request, raw, action=PROBE, scope="orders:write", handler=_probe_handler
        )

    @router.get(READ_PATH.removeprefix(OPEN_PREFIX))
    def read(
        ctx: CommandContext = Depends(pipeline.api_key_read("orders:read")),
    ) -> dict[str, Any]:
        return {"workspace": ctx.workspace_id, "api_key_id": str(ctx.api_key_id)}

    return router


def _install_probes(app: Any) -> None:
    """揭露探針掛在主應用；開放 API 探針掛進已掛載的開放 API 子應用（`/api/open/v1` 的
    掛載點會先比對到，主應用上同前綴的路由收不到請求）。"""
    app.include_router(_probe_router())
    mount = next(r for r in app.routes if getattr(r, "path", None) == OPEN_PREFIX)
    mount.app.include_router(_open_probe_router())


def _probe_router() -> APIRouter:
    router = APIRouter()

    @router.post(REVEAL_PATH)
    @router.post(REVEAL_SIM_PATH)
    def reveal(
        request: Request,
        raw: bytes = Depends(pipeline.raw_body),
        p: pipeline.CommandPipeline = Depends(pipeline.get_pipeline),
    ) -> pipeline.MutationResponse:
        return p.mutate(request, raw, action=REVEAL, handler=_reveal_handler, needs_workspace=False)

    return router


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    _CALLS.clear()
    saved = list(apikeys._LIMITS)
    yield
    apikeys._LIMITS[:] = saved


@pytest.fixture
def prod_app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    client = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    _install_probes(client.app)
    return client


@pytest.fixture
def owner(prod_app: TestClient, prod_engine: Engine) -> User:
    user = User(prod_app.app, prod_engine, "owner@example.com")
    user.create_company(TAX_IDS[0])
    return user


@pytest.fixture
def sim_app(make_client: Callable[..., TestClient]) -> TestClient:
    client = make_client()
    _install_probes(client.app)
    return client


def make_key(
    engine: Engine, workspace_id: str, environment: apikeys.Environment = "live", **kw: Any
) -> tuple[uuid.UUID, str]:
    with Session(engine) as db:
        row, generated = apikeys.insert_key(
            db,
            workspace_id=uuid.UUID(workspace_id),
            environment=environment,
            name=kw.pop("name", "官網"),
            now=clock.utcnow(),
            scopes=kw.pop("scopes", apikeys.SCOPES),
            **kw,
        )
        key_id = row.id
        db.commit()
    return key_id, generated.token


def call(
    client: TestClient,
    token: str | None,
    body: dict[str, Any] | None = None,
    *,
    key: str | None = "order-0001",
    path: str = PROBE_PATH,
) -> Any:
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(path, json=body if body is not None else {"n": 1}, headers=headers)


def read(client: TestClient, token: str) -> Any:
    return client.get(READ_PATH, headers={"Authorization": f"Bearer {token}"})


def err(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar_one()


# --- 金鑰格式 ---------------------------------------------------------------------------


def test_key_format_and_hash_only(owner: User, prod_engine: Engine):
    generated = apikeys.generate("live")
    assert re.fullmatch(r"erp_live_[0-9A-Za-z]{12}_[0-9A-Za-z]{43}", generated.token)
    assert generated.token not in repr(generated)
    assert re.fullmatch(r"erp_test_[0-9A-Za-z]{12}_[0-9A-Za-z]{43}", apikeys.generate("test").token)
    parsed = apikeys.parse(generated.token)
    assert parsed is not None and parsed.public_id == generated.public_id
    assert apikeys.parse(generated.token + "x") is None

    assert owner.company_id is not None
    key_id, token = make_key(prod_engine, owner.company_id)
    secret = token.rsplit("_", 1)[1]
    with prod_engine.connect() as conn:
        dumped = conn.execute(
            text("SELECT row_to_json(k)::text FROM api_key k WHERE id = :id"), {"id": key_id}
        ).scalar_one()
        last4 = conn.execute(
            text("SELECT last4 FROM api_key WHERE id = :id"), {"id": key_id}
        ).scalar_one()
    assert secret not in dumped and token not in dumped
    assert last4 == secret[-4:]
    with Session(prod_engine) as db:
        row = db.get(apikeys.ApiKeyRow, (uuid.UUID(owner.company_id), key_id))
        assert row is not None
        assert "secret_hash" not in repr(row) and row.secret_hash.hex() not in repr(row)
        assert row.public_id in repr(row)


# --- 驗證 ------------------------------------------------------------------------------


def test_authenticate_failures_indistinct(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    _, token = make_key(prod_engine, owner.company_id)
    revoked_id, revoked = make_key(prod_engine, owner.company_id)
    expired_id, expired = make_key(prod_engine, owner.company_id)
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE api_key SET revoked_at = now() WHERE id = :id"), {"id": revoked_id}
        )
        conn.execute(
            text("UPDATE api_key SET expires_at = now() - interval '1 minute' WHERE id = :id"),
            {"id": expired_id},
        )
    missing = apikeys.generate("live").token
    wrong_secret = token[: -len("x")] + ("A" if token[-1] != "A" else "B")
    messages = set()
    for bad in (missing, wrong_secret, revoked, expired, "not-a-key"):
        res = call(prod_app, bad)
        assert err(res) == (401, "api_key_invalid"), bad
        messages.add(res.json()["error"]["message"])
    assert err(call(prod_app, None)) == (401, "api_key_invalid")
    assert messages == {"API 金鑰無效、已撤銷或已過期，請到『開發者』頁確認"}

    # 撤銷後下一個請求立刻失敗（不快取）
    assert read(prod_app, token).status_code == 200
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE api_key SET revoked_at = now() WHERE revoked_at IS NULL"))
    assert err(read(prod_app, token)) == (401, "api_key_invalid")
    assert err(call(prod_app, token)) == (401, "api_key_invalid")
    assert _CALLS == []


def test_wrong_environment(prod_app: TestClient, sim_app: TestClient):
    res = call(prod_app, apikeys.generate("test").token)
    assert err(res) == (401, "api_key_wrong_environment")
    assert res.json()["error"]["message"] == "這是模擬環境（沙盒）的金鑰，不能用在正式環境"
    res = call(sim_app, apikeys.generate("live").token)
    assert err(res) == (401, "api_key_wrong_environment")
    assert res.json()["error"]["message"] == "這是正式環境的金鑰，不能用在模擬環境（沙盒）"


def test_ip_allowlist(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    _, token = make_key(prod_engine, owner.company_id, ip_allowlist=["203.0.113.0/24"])
    inside = TestClient(prod_app.app, client=("203.0.113.10", 50000))
    outside = TestClient(prod_app.app, client=("198.51.100.7", 50000))
    assert read(inside, token).status_code == 200
    assert call(inside, token).status_code == 201
    res = read(outside, token)
    assert err(res) == (403, "ip_not_allowed")
    assert "198.51.100.7" in res.json()["error"]["message"]
    assert err(call(outside, token, key="order-0002")) == (403, "ip_not_allowed")
    assert len(_CALLS) == 1


def test_rate_limit_per_key(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    _, first = make_key(prod_engine, owner.company_id)
    _, second = make_key(prod_engine, owner.company_id)
    for _ in range(120):
        assert read(prod_app, first).status_code == 200
    res = read(prod_app, first)
    assert err(res) == (429, "rate_limit")
    assert 0 < res.json()["error"]["detail"]["retry_after_ms"] <= 60_000
    assert read(prod_app, second).status_code == 200
    used = _scalar(
        prod_engine,
        "SELECT rate_count FROM api_key WHERE workspace_id = :w AND last_used_at IS NOT NULL "
        "ORDER BY rate_count DESC LIMIT 1",
        w=owner.company_id,
    )
    assert used == 120

    apikeys.register_limits(lambda db, ws: ApiKeyLimits(per_minute=2))
    _, third = make_key(prod_engine, owner.company_id)
    assert call(prod_app, third, key="k1").status_code == 201
    assert call(prod_app, third, key="k2").status_code == 201
    assert err(call(prod_app, third, key="k3")) == (429, "rate_limit")
    assert len(_CALLS) == 2


def test_scope_missing(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    _, token = make_key(prod_engine, owner.company_id, scopes=["orders:read"])
    res = call(prod_app, token)
    assert err(res) == (403, "scope_missing")
    assert res.json()["error"]["detail"] == {"missing": "orders:write"}
    assert "orders:write" in res.json()["error"]["message"]
    assert read(prod_app, token).status_code == 200
    _, writer = make_key(prod_engine, owner.company_id, scopes=["orders:write"])
    assert err(read(prod_app, writer)) == (403, "scope_missing")
    assert _CALLS == []


def test_module_gate(prod_app: TestClient, owner: User, prod_engine: Engine):
    """子專案 5 Task 3 起 `channels` 有正式版 ModuleSpec：探針命令（宣告在 channels）受模組閘
    管制，範本預設的公司有 channels 可以呼叫，拿掉 channels 後 403 module_disabled。"""
    assert owner.company_id is not None
    assert "channels" in owner.view()["modules"]
    _, token = make_key(prod_engine, owner.company_id)
    assert call(prod_app, token, key="gate-0001").status_code == 201
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'channels') WHERE id = :c"),
            {"c": owner.company_id},
        )
    assert err(call(prod_app, token, key="gate-0002")) == (403, "module_disabled")
    assert len(_CALLS) == 1


# --- 收據 ------------------------------------------------------------------------------


def test_idempotency_receipts(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    key_id, token = make_key(prod_engine, owner.company_id)
    assert err(call(prod_app, token, key=None)) == (422, "idempotency_key_required")
    assert err(call(prod_app, token, key="has space")) == (422, "idempotency_key_required")
    assert err(call(prod_app, token, key="x" * 101)) == (422, "idempotency_key_required")

    first = call(prod_app, token, {"n": 1}, key="ord:2026.11-01")
    assert first.status_code == 201
    assert "idempotent-replayed" not in first.headers
    again = call(prod_app, token, {"n": 1}, key="ord:2026.11-01")
    assert again.status_code == 201
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert len(_CALLS) == 1
    assert err(call(prod_app, token, {"n": 2}, key="ord:2026.11-01")) == (
        409,
        "idempotency_conflict",
    )
    assert len(_CALLS) == 1

    # 另一把金鑰的同一個 key 是不同的範圍
    _, other = make_key(prod_engine, owner.company_id)
    assert (
        "idempotent-replayed" not in call(prod_app, other, {"n": 1}, key="ord:2026.11-01").headers
    )
    assert len(_CALLS) == 2

    with Session(prod_engine) as db:
        assert receipts.find_api_key(db, key_id, "ord:2026.11-01") is not None
        assert receipts.purge_production(db, clock.utcnow() + timedelta(hours=23)) == 0
        assert receipts.purge_production(db, clock.utcnow() + timedelta(hours=25)) >= 2
        db.commit()
        left = db.execute(text("SELECT count(*) FROM receipt WHERE api_key_id IS NOT NULL"))
        assert left.scalar_one() == 0
        assert receipts.find_api_key(db, key_id, "ord:2026.11-01") is None
    # 清除後同一個 key 會重新執行
    assert (
        "idempotent-replayed" not in call(prod_app, token, {"n": 1}, key="ord:2026.11-01").headers
    )
    assert len(_CALLS) == 3


def test_receipt_scope_check(owner: User, prod_engine: Engine):
    """金鑰收據必須有狀態碼與本文、公司必須是金鑰所屬的公司，且不能同時屬於其他範圍。"""
    assert owner.company_id is not None
    key_id, _ = make_key(prod_engine, owner.company_id)
    base = (
        "INSERT INTO receipt (key, hash, expected_version, version, action, created_at, "
        "api_key_id, company_id, status_code, response_body{extra}) "
        "VALUES ('k', 'h', 0, 0, 'a', now(), :k, :c, {status}, {body}{extra_value})"
    )

    def insert(status: str = "200", body: str = "'{}'::jsonb", company: str | None = None, **kw):
        sql = base.format(
            status=status,
            body=body,
            extra=kw.get("extra", ""),
            extra_value=kw.get("extra_value", ""),
        )
        with prod_engine.begin() as conn:
            conn.execute(text(sql), {"k": key_id, "c": company or owner.company_id})

    for bad in (
        {"status": "NULL"},
        {"body": "NULL"},
        {"body": "'null'::jsonb"},
        {"body": "'[1]'::jsonb"},
        {"company": str(uuid.uuid4())},
        {"extra": ", system_scope", "extra_value": ", true"},
    ):
        with pytest.raises(IntegrityError):
            insert(**bad)
    insert()
    with pytest.raises(IntegrityError):
        insert()


# --- 稽核與模擬模式 --------------------------------------------------------------------


def test_audit_actor_api_key(prod_app: TestClient, owner: User, prod_engine: Engine):
    assert owner.company_id is not None
    key_id, token = make_key(prod_engine, owner.company_id, name="官網金鑰")
    seq = _scalar(prod_engine, "SELECT seq FROM workspace WHERE id = :c", c=owner.company_id)
    res = call(prod_app, token)
    assert res.status_code == 201 and res.json()["mode"] == "production"
    with prod_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT actor_kind, account_id, api_key_id, target_id FROM audit_log "
                "WHERE company_id = :c AND event = :e"
            ),
            {"c": owner.company_id, "e": PROBE},
        ).one()
    assert row.actor_kind == "api_key"
    assert row.account_id is None
    assert row.api_key_id == key_id
    assert row.target_id == res.json()["id"]
    assert _scalar(prod_engine, "SELECT seq FROM workspace WHERE id = :c", c=owner.company_id) == (
        seq + 1
    )

    items = owner.get(f"/api/v1/company/audit?event={PROBE}").json()["items"]
    assert len(items) == 1
    assert items[0]["actor"] is None and items[0]["actor_kind"] == "api_key"
    assert items[0]["api_key"] == {"id": str(key_id), "name": "官網金鑰"}
    # 其他身分沒有金鑰
    owner.create_customer()
    customer = owner.get("/api/v1/company/audit?event=customer.create").json()["items"][0]
    assert customer["api_key"] is None


def test_other_company_key_scoped(prod_app: TestClient, owner: User, prod_engine: Engine):
    """金鑰只代表自己的公司：另一家公司的成員看不到這筆稽核，讀取依賴交出的是金鑰的公司。"""
    assert owner.company_id is not None
    other = User(prod_app.app, prod_engine, "other@example.com")
    other_company = other.create_company(TAX_IDS[1], name="乙公司")
    key_id, token = make_key(prod_engine, owner.company_id)
    out = read(prod_app, token).json()
    assert out == {"workspace": owner.company_id, "api_key_id": str(key_id)}
    assert call(prod_app, token).status_code == 201
    assert other.get(f"/api/v1/company/audit?event={PROBE}").json()["items"] == []
    assert (
        other.get(f"/api/v1/company/audit?event={PROBE}", company=owner.company_id).status_code
        == 404
    )
    assert other_company != owner.company_id


def test_simulation_no_history(sim_app: TestClient, db_engine: Engine):
    api = ApiClient(sim_app)
    api.setup()
    workspace_id = str(_scalar(db_engine, "SELECT id FROM workspace"))
    key_id, token = make_key(db_engine, workspace_id, "test")
    before = (
        _scalar(db_engine, "SELECT count(*) FROM history WHERE workspace_id = :w", w=workspace_id),
        _scalar(db_engine, "SELECT seq FROM workspace WHERE id = :w", w=workspace_id),
    )
    version = api.state()["version"]
    res = call(sim_app, token)
    assert res.status_code == 201 and res.json()["mode"] == "simulation"
    # 開著的畫面看得到沙盒被 API 改過；回放不再遞增
    assert api.state()["version"] == version + 1
    again = call(sim_app, token)
    assert again.headers["idempotent-replayed"] == "true" and again.json() == res.json()
    assert len(_CALLS) == 1
    assert api.state()["version"] == version + 1
    after = (
        _scalar(db_engine, "SELECT count(*) FROM history WHERE workspace_id = :w", w=workspace_id),
        _scalar(db_engine, "SELECT seq FROM workspace WHERE id = :w", w=workspace_id),
    )
    assert after == before
    assert _scalar(db_engine, "SELECT count(*) FROM audit_log") == 0
    assert read(sim_app, token).json() == {"workspace": workspace_id, "api_key_id": str(key_id)}
    # 沙盒收據掛在工作區上，沒有 session
    with db_engine.connect() as conn:
        row = conn.execute(
            text("SELECT session_id, company_id, status_code FROM receipt WHERE api_key_id = :k"),
            {"k": key_id},
        ).one()
    assert row.session_id is None and str(row.company_id) == workspace_id and row.status_code == 201
    with Session(db_engine) as db:
        assert receipts.purge_api_key(db, clock.utcnow() + timedelta(hours=25)) == 1
        db.commit()
    # 清除工作區時金鑰與收據一起刪除
    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM workspace WHERE id = :w"), {"w": workspace_id})
    assert _scalar(db_engine, "SELECT count(*) FROM api_key") == 0
    assert err(call(sim_app, token, key="order-0002")) == (401, "api_key_invalid")


# --- 只顯示一次的值（裁定 R-11） -------------------------------------------------------


def test_reveal_once_production(prod_app: TestClient, owner: User):
    first = owner.post(REVEAL_PATH, {}, key="reveal-key-0001")
    assert first.status_code == 200, first.text
    assert first.json()["reveal"] == {"key": "erp_live_只顯示一次"}
    again = owner.post(REVEAL_PATH, {}, key="reveal-key-0001")
    assert again.json()["replayed"] is True
    assert "reveal" not in again.json()


def test_reveal_once_simulation(sim_app: TestClient, db_engine: Engine):
    api = ApiClient(sim_app)
    first = api.mutate("POST", REVEAL_SIM_PATH, {}, key="reveal-key-0001")
    assert first.status_code == 200, first.text
    assert first.json()["reveal"] == {"key": "erp_live_只顯示一次"}
    again = api.mutate("POST", REVEAL_SIM_PATH, {}, key="reveal-key-0001", version=0)
    assert again.json()["replayed"] is True
    assert "reveal" not in again.json()
    with db_engine.connect() as conn:
        stored = conn.execute(text("SELECT row_to_json(r)::text FROM receipt r")).scalars().all()
    assert all("只顯示一次" not in s for s in stored)


# --- 並行、沙盒的鎖與一致性檢查、日誌（修正第 1 輪） -------------------------------------


def _in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    out: list[Any] = []
    thread = threading.Thread(target=lambda: out.append(fn()))
    thread.start()
    return thread, out


def test_concurrent_same_idempotency_key(prod_app: TestClient, owner: User, prod_engine: Engine):
    """兩個同時送出、帶同一個 Idempotency-Key 的請求：handler 只執行一次，另一個回放。"""
    assert owner.company_id is not None
    _, token = make_key(prod_engine, owner.company_id)
    clients = [TestClient(prod_app.app) for _ in range(2)]
    # 先鎖住公司列，讓兩個請求都在鎖前排隊，再一起放行
    with prod_engine.connect() as conn:
        conn.execute(
            text("SELECT id FROM workspace WHERE id = :c FOR UPDATE"), {"c": owner.company_id}
        )
        runs = [_in_thread(lambda c=c: call(c, token, key="same-key-1")) for c in clients]
        time.sleep(0.5)
        assert all(t.is_alive() for t, _ in runs)
        conn.rollback()
    for thread, _ in runs:
        thread.join(timeout=30)
    results = [out[0] for _, out in runs]
    assert sorted(r.status_code for r in results) == [201, 201]
    assert sorted(r.headers.get("idempotent-replayed", "") for r in results) == ["", "true"]
    assert results[0].json() == results[1].json()
    assert len(_CALLS) == 1


def test_sandbox_serializes_with_ui_mutation(sim_app: TestClient, db_engine: Engine):
    """沙盒的 API 寫入與畫面上的命令鎖同一個 session 列：畫面命令持鎖時，API 寫入會等待。"""
    api = ApiClient(sim_app)
    api.setup()
    workspace_id = str(_scalar(db_engine, "SELECT id FROM workspace"))
    _, token = make_key(db_engine, workspace_id, "test")
    session_id = _scalar(
        db_engine, "SELECT session_id FROM workspace WHERE id = :w", w=workspace_id
    )
    version = api.state()["version"]
    with db_engine.connect() as conn:
        # 模擬一個執行中的畫面命令：它持有 workspace_session 列鎖
        conn.execute(
            text("SELECT id FROM workspace_session WHERE id = :s FOR UPDATE"), {"s": session_id}
        )
        thread, out = _in_thread(lambda: call(TestClient(sim_app.app), token))
        time.sleep(0.5)
        assert thread.is_alive() and _CALLS == []
        conn.rollback()
    thread.join(timeout=30)
    assert out[0].status_code == 201
    assert len(_CALLS) == 1
    # 畫面命令照常以新的版本號寫入；舊版本號被擋下
    stale = api.mutate("POST", REVEAL_SIM_PATH, {}, version=version)
    assert stale.status_code == 412
    assert api.mutate("POST", REVEAL_SIM_PATH, {}).status_code == 200


def test_sandbox_workspace_limit(
    sim_app: TestClient, db_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """沙盒經 API 寫入也受工作區大小上限限制，超過時整筆回滾。"""
    api = ApiClient(sim_app)
    api.setup()
    workspace_id = str(_scalar(db_engine, "SELECT id FROM workspace"))
    _, token = make_key(db_engine, workspace_id, "test")
    version = api.state()["version"]
    monkeypatch.setattr(ws_service, "WORKSPACE_LIMIT", 10)
    assert err(call(sim_app, token)) == (422, "workspace_limit")
    assert _scalar(db_engine, "SELECT count(*) FROM receipt WHERE api_key_id IS NOT NULL") == 0
    assert api.state()["version"] == version
    monkeypatch.undo()
    assert call(sim_app, token).status_code == 201


def test_auth_failures_not_logged(prod_app: TestClient, owner: User, prod_engine: Engine):
    """401／403 的路徑不記任何與金鑰有關的內容（原文、Bearer）。"""
    assert owner.company_id is not None
    _, token = make_key(prod_engine, owner.company_id, scopes=["orders:read"])
    _, fenced = make_key(prod_engine, owner.company_id, ip_allowlist=["203.0.113.0/24"])
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        missing = apikeys.generate("live").token
        bad = [
            (call(prod_app, missing), 401),
            (call(prod_app, token[:-1] + ("A" if token[-1] != "A" else "B")), 401),
            (call(prod_app, apikeys.generate("test").token), 401),
            (call(prod_app, token), 403),
            (call(TestClient(prod_app.app, client=("198.51.100.7", 1)), fenced), 403),
        ]
    finally:
        logger.remove(sink)
    assert [r.status_code for r, _ in bad] == [s for _, s in bad]
    text_out = "\n".join(lines)
    for secret in (missing, token, fenced, token.rsplit("_", 1)[1]):
        assert secret not in text_out
    assert "Bearer" not in text_out and "erp_live_" not in text_out and "erp_test_" not in text_out
