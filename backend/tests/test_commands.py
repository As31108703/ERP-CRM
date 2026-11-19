"""宣告式命令表與正式模式的功能開關。"""

import re
from datetime import timedelta

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import Engine, create_engine, text
from starlette.requests import Request
from starlette.routing import Match

from src.app import ROUTERS as SIMULATION_ROUTERS
from src.config.settings import MailConfig, Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.administration import router as administration_router
from src.modules.catalog.templates import resolve_modules
from src.modules.crm import router as crm_router
from src.modules.erp.routers import ROUTERS as ERP_ROUTERS
from src.modules.inventory import router as inventory_router
from src.modules.learning.service import _ACTIONS as LEARNING_ACTIONS
from src.modules.manufacturing import router as manufacturing_router
from src.modules.projects import router as projects_router
from src.modules.sales import router as sales_router
from src.modules.services import router as services_router
from src.modules.wallets import router as wallets_router
from src.modules.workspace.retention import run_purge
from src.platform import commands, registry
from src.platform.context import WorkspaceSessionRow
from tests.helpers import ApiClient

NOT_AVAILABLE = "not_available_in_production"


def test_every_command_declares_permission(test_settings: Settings, prod_settings: Settings):
    declared = commands.all_commands()
    assert declared, "命令表是空的"
    for module, cmd in declared:
        assert module, cmd.action
        assert cmd.permission, cmd.action
        assert commands.get(cmd.action) is cmd
    commands.validate_all(test_settings)
    commands.validate_all(prod_settings)


@pytest.mark.parametrize(
    "router",
    [
        administration_router,
        crm_router,
        inventory_router,
        manufacturing_router,
        projects_router,
        sales_router,
        services_router,
        wallets_router,
    ],
)
def test_every_handler_action_declared(router):
    """router 的 HANDLERS 每個 action 都在命令表，而且登記在同一個模組下。"""
    for action in router.HANDLERS:
        assert commands.module_of(action) == router.MODULE, action


def test_learning_step_actions_declared():
    for action, (module, _handler) in LEARNING_ACTIONS.items():
        assert commands.module_of(action) == module


def test_delete_command_rejected_in_production(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings, prod_settings: Settings
):
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    commands.register("crm", commands.Command("customer.purge", "crm:write", "delete"))
    with pytest.raises(ValueError, match="customer.purge"):
        commands.validate_all(prod_settings)
    commands.validate_all(test_settings)


def test_simulation_only_delete_allowed_in_production(
    monkeypatch: pytest.MonkeyPatch, prod_settings: Settings
):
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    commands.register(
        "crm", commands.Command("customer.purge", "crm:write", "delete", simulation_only=True)
    )
    commands.validate_all(prod_settings)


def test_missing_permission_rejected(monkeypatch: pytest.MonkeyPatch, test_settings: Settings):
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    commands.register("crm", commands.Command("customer.tag", "", "update"))
    with pytest.raises(ValueError, match="customer.tag"):
        commands.validate_all(test_settings)


def test_same_action_in_two_modules_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    with pytest.raises(ValueError, match="customer.create"):
        commands.register("sales", commands.Command("customer.create", "sales:write", "create"))


def test_require_available_is_noop_in_simulation(test_settings: Settings):
    # 模擬模式只做宣告，不檢查可用性，連未宣告的命令（測試用路由）也照常執行
    commands.require_available(test_settings, "wallet.fund", "wallets")
    commands.require_available(test_settings, "test.echo", None)
    commands.require_available(test_settings, "deal.create", "crm", path="/api/v1/crm/deals")


def test_require_available_in_production(prod_settings: Settings):
    commands.require_available(
        prod_settings, "customer.create", "crm", path="/api/v1/crm/customers"
    )
    commands.require_available(
        prod_settings, "contact.update", "crm", path="/api/v1/crm/contacts/{record_id}"
    )
    commands.require_available(prod_settings, "guide.skip", None)
    commands.require_available(prod_settings, "deal.create", "crm", path="/api/v1/crm/deals")
    # 開放 API（子專案 5）不是模組的集合路由：只開放部分集合的模組照樣可用
    commands.require_available(prod_settings, "customer.create", "crm", path="/api/open/v1/orders")
    blocked = [
        ("wallet.fund", "wallets", None),
        ("order.create", "sales", None),
        ("case.create", "crm", "/api/v1/crm/cases"),
        # 路徑不屬於模組時視為集合不明，一律關閉
        ("customer.create", "crm", "/api/v1/learning/x/execute"),
        ("customer.create", "crm", None),
        # 管線的模組閘是未知模組時一律關閉
        ("guide.skip", "moon", None),
        ("workspace.setup", None, None),
        ("test.echo", None, None),
    ]
    for action, module, path in blocked:
        with pytest.raises(Problem) as exc:
            commands.require_available(prod_settings, action, module, path=path)
        assert (exc.value.status, exc.value.code) == (404, NOT_AVAILABLE), action


def test_route_path_includes_mount_point():
    """掛載的子應用（開放 API）的路由樣板補上掛載點；最上層的應用照舊。"""

    class _Route:
        path = "/orders/{external_order_id}"

    def path_of(scope: dict) -> str | None:
        return commands.route_path(Request({"type": "http", "route": _Route(), **scope}))

    assert path_of({}) == "/orders/{external_order_id}"
    mounted = {"root_path": "/api/open/v1", "app_root_path": ""}
    assert path_of(mounted) == "/api/open/v1/orders/{external_order_id}"
    behind_proxy = {"root_path": "/erp/api/open/v1", "app_root_path": "/erp"}
    assert path_of(behind_proxy) == "/api/open/v1/orders/{external_order_id}"
    assert commands.route_path(Request({"type": "http"})) is None


def test_module_specs_production_flags():
    ready = {s.name for s in registry.all_specs() if s.production_ready}
    assert ready == {"crm"}
    crm = next(s for s in registry.all_specs() if s.name == "crm")
    assert crm.production_collections == ("customers", "contacts", "deals")


HIDDEN_ROUTES = [
    ("POST", "/api/v1/wallets/x/fund"),
    ("POST", "/api/v1/wallets"),
    ("POST", "/api/v1/workspace/clear"),
    ("POST", "/api/v1/workspace/setup"),
    ("POST", "/api/v1/backup/import"),
    ("GET", "/api/v1/backup/export"),
    ("GET", "/api/v1/backup/launch-kit"),
    ("POST", "/api/v1/administration/demo"),
    ("POST", "/api/v1/administration/enable"),
    ("GET", "/api/v1/administration/overview"),
    ("GET", "/api/v1/administration/export.csv"),
    ("GET", "/api/v1/learning"),
    ("GET", "/api/v1/learning/x"),
    ("POST", "/api/v1/learning/x/start"),
    ("POST", "/api/v1/learning/x/restart"),
    ("PATCH", "/api/v1/learning/x/view"),
    ("POST", "/api/v1/learning/x/execute"),
    ("GET", "/api/v1/reports"),
    ("GET", "/api/v1/workbench"),
    ("GET", "/api/v1/workbench/search"),
    ("GET", "/api/v1/workbench/first-run"),
    ("POST", "/api/v1/crm/cases"),
    ("PATCH", "/api/v1/crm/cases/x"),
    ("POST", "/api/v1/crm/quotes"),
    ("POST", "/api/v1/crm/quotes/x/issue"),
    ("POST", "/api/v1/crm/quotes/x/confirm"),
    ("POST", "/api/v1/sales/orders"),
    ("POST", "/api/v1/inventory/products"),
    ("POST", "/api/v1/services"),
    ("POST", "/api/v1/manufacturing/work-orders/x/reserve"),
    ("POST", "/api/v1/projects/tasks"),
]
# 子專案 2 起正式模式開放商機（§5.8）：不再屬於正式模式隱藏的路由，模擬模式的行為照舊
DEAL_ROUTES = [
    ("POST", "/api/v1/crm/deals"),
    ("PATCH", "/api/v1/crm/deals/x"),
    ("POST", "/api/v1/crm/deals/x/followups"),
]
# 子專案 2 第二段起正式模式開放製造（§5.9）：BOM 與模擬版同路徑，由正式版處理；模擬模式照舊
MFG_ROUTES = [
    ("POST", "/api/v1/manufacturing/boms"),
    ("POST", "/api/v1/manufacturing/work-orders"),
    ("POST", "/api/v1/manufacturing/work-orders/x/complete"),
]
# 正式模式下正式版與模擬版方法相同、路徑重疊的路由（正式版先掛，由正式版處理）。
# 這是測試的斷言值：新增重疊時這裡會失敗，提醒確認正式版仍然先掛
INTENDED_OVERLAPS = {
    ("POST", "/api/v1/manufacturing/boms"),
    ("POST", "/api/v1/manufacturing/work-orders"),
    ("POST", "/api/v1/manufacturing/work-orders/{doc_id}/complete"),
}


def _flatten(routes) -> list[APIRoute]:
    """依比對順序展開的 APIRoute；FastAPI 把 `include_router` 掛上的 router 包成一個項目
    （`original_router`，本 app 都沒有另加 prefix），依掛上的順序比對。"""
    out: list[APIRoute] = []
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            assert route.include_context.prefix == ""
            out.extend(_flatten(inner.routes))
        elif isinstance(route, APIRoute):
            out.append(route)
    return out


def _api_routes(app) -> list[APIRoute]:
    return _flatten(app.router.routes)


def _first_match(routes: list[APIRoute], method: str, path: str) -> APIRoute | None:
    scope = {"type": "http", "method": method, "path": path, "root_path": ""}
    for route in routes:
        if route.matches(scope)[0] == Match.FULL:
            return route
    return None


def _sample_path(path: str) -> str:
    """路徑參數換成一段固定文字，得到這條路由會處理的實際網址。"""
    return re.sub(r"\{[^}]+\}", "x", path)


def test_production_routes_not_shadowed(make_prod_client, client):
    """正式模式：每條正式版路由的網址都由正式版自己處理（不被先掛的模擬版遮住），
    重疊的只有 `INTENDED_OVERLAPS`；模擬模式完全沒有掛正式版的路由。"""
    erp = [r for router in ERP_ROUTERS for r in router.routes if isinstance(r, APIRoute)]
    erp_endpoints = {r.endpoint for r in erp}
    prod_routes = _api_routes(make_prod_client().app)
    simulation = [r for r in prod_routes if r.endpoint not in erp_endpoints]
    overlaps: set[tuple[str, str]] = set()
    for route in erp:
        for method in route.methods:
            sample = _sample_path(route.path)
            found = _first_match(prod_routes, method, sample)
            assert found is not None and found.endpoint is route.endpoint, (method, route.path)
            if _first_match(simulation, method, sample) is not None:
                overlaps.add((method, route.path))
    assert overlaps == INTENDED_OVERLAPS

    sim_routes = _api_routes(client.app)
    assert not any(r.endpoint in erp_endpoints for r in sim_routes)
    expected = [
        (r.path, sorted(r.methods))
        for router in SIMULATION_ROUTERS
        for r in router.routes
        if isinstance(r, APIRoute)
    ]
    mounted = [(r.path, sorted(r.methods)) for r in sim_routes]
    # 測試用的 app 另外在最後掛了測試專用的 router
    assert mounted[: len(expected)] == expected


@pytest.mark.parametrize(("method", "path"), HIDDEN_ROUTES)
def test_simulation_only_routes_hidden_in_production(make_prod_client, method: str, path: str):
    # 沒有 Origin、CSRF 與登入：可用性檢查在身分檢查之前，回應必須是 404 而不是 403
    client = make_prod_client()
    res = client.request(method, path, content=b"{}")
    assert res.status_code == 404, res.text
    assert res.json()["error"]["code"] == NOT_AVAILABLE


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/crm/customers"),
        ("PATCH", "/api/v1/crm/customers/x"),
        ("POST", "/api/v1/crm/contacts"),
        ("PATCH", "/api/v1/crm/contacts/x"),
        ("POST", "/api/v1/guide/skip"),
        *DEAL_ROUTES,
        *MFG_ROUTES,
    ],
)
def test_production_routes_reach_pipeline(
    make_prod_client, prod_engine: Engine, method: str, path: str
):
    """開放的命令照常進入管線（不是 404）。正式模式的順序是可用性 → 帳號 → 帳號速率 →
    Origin＋CSRF → X-Company-Id：未登入時由帳號檢查擋下（401），已登入但沒有 Origin 時
    由 Origin 檢查擋下（403），Origin 與 CSRF 正確但沒有指定公司時 422 company_required。"""
    from tests.prod_helpers import ORIGIN, User

    client = make_prod_client()
    res = client.request(method, path, content=b"{}")
    assert (res.status_code, res.json()["error"]["code"]) == (401, "auth_required"), res.text
    res = client.request(method, path, content=b"{}", headers={"Origin": ORIGIN})
    assert (res.status_code, res.json()["error"]["code"]) == (401, "auth_required"), res.text

    user = User(client.app, prod_engine, "a@example.com")
    res = user.client.request(method, path, content=b"{}")
    assert (res.status_code, res.json()["error"]["code"]) == (403, "origin_invalid"), res.text
    res = user.client.request(method, path, content=b"{}", headers={"Origin": ORIGIN})
    assert (res.status_code, res.json()["error"]["code"]) == (403, "csrf_invalid"), res.text
    headers = {"Origin": ORIGIN, "x-csrf-token": user.csrf}
    res = user.client.request(method, path, content=b"{}", headers=headers)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "company_required"), res.text


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        *(
            (m, p, 403, "origin_invalid")
            for m, p in (*HIDDEN_ROUTES, *DEAL_ROUTES, *MFG_ROUTES)
            if m != "GET"
        ),
        ("GET", "/api/v1/backup/export", 409, "workspace_missing"),
        ("GET", "/api/v1/reports", 409, "workspace_missing"),
        ("GET", "/api/v1/workbench", 409, "workspace_missing"),
        ("GET", "/api/v1/administration/overview", 409, "workspace_missing"),
    ],
)
def test_simulation_routes_unchanged(client, method: str, path: str, status: int, code: str):
    """模擬模式不受開關影響：沒有 Origin 的寫入照舊回 403 origin_invalid，
    沒有工作區的讀取照舊回 409 workspace_missing。"""
    res = client.request(method, path, content=b"{}")
    assert (res.status_code, res.json()["error"]["code"]) == (status, code), res.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/learning"),
        ("GET", "/api/v1/backup/launch-kit?industry=retail&company_name=A"),
    ],
)
def test_simulation_reads_unchanged(client, method: str, path: str):
    assert client.request(method, path).status_code == 200


def test_available_unknown_module_fails_closed(make_prod_client):
    """讀取依賴的模組名稱不是已登錄的模組或平台功能時，正式模式一律關閉。"""
    from fastapi import Depends

    client = make_prod_client()
    app = client.app

    @app.get("/api/v1/_test/unknown-module", dependencies=[Depends(commands.available("moon"))])
    def _unknown() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/api/v1/_test/known-feature", dependencies=[Depends(commands.available("guide"))])
    def _known() -> dict[str, str]:
        return {"ok": "yes"}

    res = client.get("/api/v1/_test/unknown-module")
    assert (res.status_code, res.json()["error"]["code"]) == (404, NOT_AVAILABLE)
    assert client.get("/api/v1/_test/known-feature").status_code == 200


def test_production_templates_limited(make_prod_client):
    client = make_prod_client()
    body = client.get("/api/templates").json()
    assert [t["id"] for t in body["items"]] == ["retail", "manufacturing"]
    modules = {t["id"]: t["modules"] for t in body["items"]}
    assert modules == {
        "retail": [
            "inventory",
            "purchasing",
            "sales",
            "retail",
            "crm",
            "accounting",
            "einvoice",
            "channels",
            "logistics",
            "developer",
            "settlement_inbox",
        ],
        "manufacturing": [
            "inventory",
            "purchasing",
            "sales",
            "manufacturing",
            "crm",
            "accounting",
            "einvoice",
            "channels",
            "logistics",
            "developer",
            "settlement_inbox",
        ],
    }


def test_simulation_templates_unchanged(client):
    body = client.get("/api/templates").json()
    assert len(body["items"]) == 8
    retail = next(t for t in body["items"] if t["id"] == "retail")
    assert retail["modules"] == ["inventory", "sales", "wallets", "crm"]


def test_resolve_modules_production():
    assert resolve_modules("retail", None, production=True) == [
        "inventory",
        "purchasing",
        "sales",
        "retail",
        "crm",
        "accounting",
        "einvoice",
        "channels",
        "logistics",
        "developer",
        "settlement_inbox",
    ]
    assert resolve_modules("manufacturing", ["crm"], production=True) == ["crm"]
    with pytest.raises(Problem) as exc:
        resolve_modules("retail", ["sales"], production=True)
    assert exc.value.code == "module_dependency"
    with pytest.raises(Problem) as exc:
        resolve_modules("retail", ["wallets"], production=True)
    assert exc.value.code == "module_invalid"
    with pytest.raises(Problem) as exc:
        resolve_modules("service", None, production=True)
    assert exc.value.code == "industry_invalid"
    # 模擬模式不變
    assert resolve_modules("retail", None) == ["inventory", "sales", "wallets", "crm"]


def test_production_retention_keeps_workspaces(api: ApiClient, db_engine: Engine):
    """正式模式的保留排程不刪任何有資料的 session，即使誤傳 public_demo=True。"""
    api.setup()
    long_ago = clock.utcnow() - timedelta(hours=200)
    with db_engine.begin() as conn:
        conn.execute(WorkspaceSessionRow.__table__.update().values(last_seen_at=long_ago))
    assert run_purge(db_engine, clock.utcnow(), public_demo=True, production=True) == 0
    assert api.view()["workspace"] is not None


@pytest.mark.parametrize(
    "path",
    [p for m, p in HIDDEN_ROUTES if m == "GET"],
)
def test_hidden_reads_gate_before_session(make_prod_client, prod_engine: Engine, path: str):
    """讀取路由的開關在 touch_session 之前執行：關閉的路由不建立 session、不計入速率。"""
    client = make_prod_client()
    assert client.get(path).status_code == 404
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM workspace_session")).scalar_one() == 0


def _session_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM workspace_session")).scalar_one()


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p in HIDDEN_ROUTES if m != "GET"])
def test_hidden_writes_gate_before_session(
    make_prod_client, prod_engine: Engine, method: str, path: str
):
    """寫入路由的開關在鎖住 session 列之前執行：關閉的路由不建立 session、不計入速率。"""
    client = make_prod_client()
    res = client.request(method, path, content=b"{}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, NOT_AVAILABLE)
    assert _session_count(prod_engine) == 0


def test_throttled_client_still_gets_404(make_prod_client, prod_engine: Engine, outbox):
    """速率已滿的帳號呼叫關閉的路由仍回 404，不回 429，也不透露路由存在。

    正式模式改以 `erpcrm_auth` 帳號計算速率（不再建立模擬 session），因此改用登入的帳號。"""
    # 自架版不開放註冊，改用雲端版建立帳號
    mail = MailConfig(backend="smtp", host="smtp.example.test", sender="noreply@example.test")
    client = make_prod_client(deployment="cloud", mail=mail, public_url="https://erp.example.test")
    origin = {"Origin": "http://testserver"}
    body = {"email": "a@example.com", "password": "correct horse battery", "display_name": "甲"}
    assert client.post("/api/v1/auth/register", json=body, headers=origin).status_code == 202
    token = re.search(r"token=([0-9a-f]{64})", outbox[-1]["body"]).group(1)
    assert (
        client.post("/api/v1/auth/verify", json={"token": token}, headers=origin).status_code == 200
    )
    res = client.post("/api/v1/auth/login", json=body, headers=origin)
    csrf = res.json()["csrf"]
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE account SET rate_count = 100000, rate_start = now()"))
    headers = {**origin, "x-csrf-token": csrf}
    assert client.post("/api/v1/crm/customers", content=b"{}", headers=headers).status_code == 429
    for method, path in HIDDEN_ROUTES:
        res = client.request(method, path, content=b"{}", headers=headers)
        assert (res.status_code, res.json()["error"]["code"]) == (404, NOT_AVAILABLE), path
    assert _session_count(prod_engine) == 0


def test_production_scheduler_never_purges_workspaces():
    from src.modules.workspace.retention import start_scheduler

    engine = create_engine("postgresql+psycopg://unused@localhost/unused")
    scheduler = start_scheduler(engine, public_demo=True, production=True)
    try:
        assert scheduler.get_jobs()[0].kwargs == {"public_demo": False}
    finally:
        scheduler.shutdown(wait=False)
        engine.dispose()


@pytest.mark.parametrize(
    ("kind", "allow_system"),
    [("update", True), ("system", False), ("create", False)],
)
def test_module_exempt_only_on_system_commands(kind: str, allow_system: bool):
    """略過模組閘（保存期限的義務，子專案 5 Task 17）只能宣告在 `allow_system` 的 `system` 命令；
    其他命令宣告時直接拒絕，不會登記（審查 m-9）。"""
    from src.platform import commands
    from src.platform.commands import Command

    action = f"test_exempt.{kind}.{allow_system}"
    with pytest.raises(ValueError, match="不能略過模組閘"):
        commands.register_production(
            "test_exempt",
            Command(action, "x:write", kind, allow_system=allow_system, module_exempt=True),  # type: ignore[arg-type]
        )
    with pytest.raises(KeyError):
        commands.get(action)
