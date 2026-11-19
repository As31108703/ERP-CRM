"""模組依模式登錄、正式版範本模組與權限表（細部設計 §5.1、§5.14）。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.config.settings import Settings
from src.core.problem import Problem
from src.platform import commands, registry
from src.platform.commands import Command
from src.platform.permissions import ROLE_PERMISSIONS, known_permissions
from tests.erp.helpers import ErpUser

NOT_AVAILABLE = "not_available_in_production"
RETAIL = [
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
MANUFACTURING = [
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
]


@pytest.fixture
def scratch_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """測試中宣告的命令不留到其他測試。"""
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))


@pytest.mark.parametrize("path", ["/api/v1/sales/orders", "/api/v1/inventory/products"])
def test_simulation_commands_hidden_where_production_impl_exists(
    make_prod_client, path: str, prod_settings: Settings, scratch_commands: None
):
    client = make_prod_client()
    res = client.post(path, content=b"{}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, NOT_AVAILABLE)
    # 模擬版的命令在正式模式不可用（模組有正式版實作，命令卻不是以正式版宣告）
    for action, module in (("product.create", "inventory"), ("order.create", "sales")):
        with pytest.raises(Problem) as exc:
            commands.require_available(prod_settings, action, module)
        assert exc.value.code == NOT_AVAILABLE
    # 以 register_production 宣告的命令可用
    commands.register_production(
        "inventory", Command("probe.x", "inventory:write", "create", label="測試")
    )
    commands.require_available(prod_settings, "probe.x", "inventory")
    assert registry.has_production_impl("inventory")
    assert not registry.has_production_impl("crm")
    # 正式模式先找正式版實作，沒有再找共用登錄
    assert registry.get_spec("inventory", mode="production") is not registry.get_spec("inventory")
    assert registry.get_spec("crm", mode="production") is registry.get_spec("crm")


def test_production_template_modules(make_prod_client, client: TestClient, prod_engine: Engine):
    prod = make_prod_client()
    items = {t["id"]: t for t in prod.get("/api/templates").json()["items"]}
    assert items["retail"]["modules"] == RETAIL
    assert items["manufacturing"]["modules"] == MANUFACTURING
    assert items["retail"]["module_dependencies"] == {
        "purchasing": ["inventory", "crm"],
        "sales": ["inventory", "crm"],
        "retail": ["inventory", "sales"],
        "manufacturing": ["inventory", "purchasing"],
        "accounting": ["crm"],
        "einvoice": ["sales"],
        "channels": ["sales"],
        "logistics": ["sales", "channels"],
        "developer": ["channels"],
        "settlement_inbox": ["accounting", "channels"],
    }
    for item in items.values():
        assert "production_modules" not in item
    owner = ErpUser(prod.app, prod_engine, "owner@example.com")
    owner.ready("retail")
    assert owner.view()["modules"] == RETAIL
    # 模擬模式不變，也不輸出正式版的模組清單
    sim = {t["id"]: t for t in client.get("/api/templates").json()["items"]}
    assert sim["retail"]["modules"] == ["inventory", "sales", "wallets", "crm"]
    assert all("production_modules" not in t for t in sim.values())


def test_permission_table_rows(test_settings: Settings, prod_settings: Settings):
    warehouse = ROLE_PERMISSIONS["warehouse"]
    assert {"inventory:write", "sales:ship", "purchasing:write"} <= warehouse
    assert "sales:write" not in warehouse
    assert "cost:read" not in warehouse
    assert "cost:close" in ROLE_PERMISSIONS["bookkeeper"]
    assert "inventory:manage" in ROLE_PERMISSIONS["accountant"]
    assert "manufacturing:write" not in ROLE_PERMISSIONS["accountant"]
    assert {"inventory:manage", "sales:ship", "cost:close"} <= known_permissions()
    commands.validate_all(test_settings)
    commands.validate_all(prod_settings)


def test_unknown_permission_rejected(prod_settings: Settings, scratch_commands: None):
    commands.register_production(
        "inventory", Command("probe.z", "inventory:destroy", "update", label="測試")
    )
    with pytest.raises(ValueError, match="probe.z"):
        commands.validate_all(prod_settings)


def test_production_command_requires_label(prod_settings: Settings, scratch_commands: None):
    commands.register_production("inventory", Command("probe.y", "inventory:write", "create"))
    with pytest.raises(ValueError, match="probe.y"):
        commands.validate_all(prod_settings)


def test_production_command_cannot_reuse_simulation_action(scratch_commands: None):
    with pytest.raises(ValueError, match="product.create"):
        commands.register_production(
            "inventory", Command("product.create", "inventory:write", "create", label="測試")
        )


def test_simulation_register_cannot_reuse_production_action(scratch_commands: None):
    commands.register_production(
        "inventory", Command("probe.w", "inventory:write", "create", label="測試")
    )
    # 正式版重新匯入（同一個宣告）可以
    commands.register_production(
        "inventory", Command("probe.w", "inventory:write", "create", label="測試")
    )
    with pytest.raises(ValueError, match="probe.w"):
        commands.register("inventory", Command("probe.w", "inventory:write", "create"))
