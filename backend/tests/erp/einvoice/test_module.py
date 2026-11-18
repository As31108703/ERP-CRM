"""電子發票模組的登錄、權限表、設定列、既有公司補建與供應商工廠（子專案 4 Task 2）。"""

import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import commands
from src.platform.permissions import ROLE_HINTS, ROLE_PERMISSIONS
from tests.erp.einvoice.helpers import EinvUser
from tests.prod_helpers import TAX_IDS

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
BACKFILL = (
    Path(__file__).resolve().parents[3]
    / "migrations"
    / "20261104000303_einvoice_module_backfill.sql"
)


def _einvoice_permissions(role: str) -> set[str]:
    return {p for p in ROLE_PERMISSIONS[role] if p.startswith("einvoice:")}


def test_templates_and_permissions(
    make_prod_client, client: TestClient, test_settings: Settings, prod_settings: Settings
):
    prod = make_prod_client()
    items = {t["id"]: t for t in prod.get("/api/templates").json()["items"]}
    assert items["retail"]["modules"] == RETAIL
    # 子專案 5 的四個模組接在 einvoice 之後
    assert items["manufacturing"]["modules"][-5] == "einvoice"
    assert items["retail"]["module_dependencies"]["einvoice"] == ["sales"]
    # 模擬模式不變：沒有任何範本含 einvoice
    sim = {t["id"]: t for t in client.get("/api/templates").json()["items"]}
    assert all("einvoice" not in t["modules"] for t in sim.values())

    assert _einvoice_permissions("warehouse") == {"einvoice:read"}
    bookkeeper = ROLE_PERMISSIONS["bookkeeper"]
    assert "einvoice:register_external" in bookkeeper
    assert "einvoice:void" not in bookkeeper
    sales = ROLE_PERMISSIONS["sales"]
    assert "einvoice:issue" in sales
    assert "einvoice:void" not in sales
    assert _einvoice_permissions("accountant") == {
        "einvoice:read",
        "einvoice:issue",
        "einvoice:void",
        "einvoice:register_external",
    }
    assert _einvoice_permissions("owner") == _einvoice_permissions("accountant") | {
        "einvoice:manage"
    }
    # 角色說明跟著權限表（裁定 R-23）
    assert "外部發票" in ROLE_HINTS["bookkeeper"]
    assert "手動開立發票" in ROLE_HINTS["sales"]
    commands.validate_all(test_settings)
    commands.validate_all(prod_settings)


def test_new_company_setting_row(einv_owner: EinvUser, prod_engine: Engine):
    company_id = einv_owner.ready_books()
    assert einv_owner.view()["modules"] == RETAIL
    with prod_engine.connect() as conn:
        row = (
            conn.execute(
                text("SELECT * FROM einvoice_setting WHERE company_id = :c"), {"c": company_id}
            )
            .mappings()
            .one()
        )
    assert row["status"] == "not_configured"
    assert row["auto_issue"] is True
    assert row["provider"] == "ecpay"
    assert row["default_carrier_policy"] == "vendor_member_carrier"
    assert row["wizard_acks"] == {}


def _backfill_sql() -> str:
    match = re.search(
        r"-- \+goose Up\n-- \+goose StatementBegin\n(.*?)-- \+goose StatementEnd",
        BACKFILL.read_text(),
        re.S,
    )
    assert match is not None
    return match.group(1)


def _run_backfill(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(_backfill_sql())


def _insert_workspace(conn: Connection, modules: list[str], *, tax_id: str | None) -> uuid.UUID:
    session_id = None
    if tax_id is None:
        session_id = conn.execute(
            text("INSERT INTO workspace_session (token_hash, csrf) VALUES (:t, :c) RETURNING id"),
            {"t": uuid.uuid4().hex * 2, "c": uuid.uuid4().hex * 2},
        ).scalar_one()
    return conn.execute(
        text(
            "INSERT INTO workspace (session_id, generation_id, industry, company_name, modules, "
            "template_version, tax_id) VALUES (:s, 'g1', 'retail', '舊公司', :m, 1, :t) "
            "RETURNING id"
        ),
        {"s": session_id, "m": modules, "t": tax_id},
    ).scalar_one()


def test_backfill_sql_idempotent(prod_engine: Engine):
    old_modules = ["inventory", "purchasing", "sales", "retail", "crm", "accounting"]
    with prod_engine.begin() as conn:
        old = _insert_workspace(conn, old_modules, tax_id=TAX_IDS[1])
        no_sales = _insert_workspace(conn, ["crm"], tax_id=TAX_IDS[2])
        sim = _insert_workspace(conn, ["inventory", "sales", "wallets", "crm"], tax_id=None)

    _run_backfill(prod_engine)
    _run_backfill(prod_engine)

    with prod_engine.connect() as conn:
        modules = dict(conn.execute(text("SELECT id, modules FROM workspace")).all())
        settings = conn.execute(
            text("SELECT company_id, status, auto_issue FROM einvoice_setting")
        ).all()
    assert modules[old] == [*old_modules, "einvoice"]
    assert modules[old].count("einvoice") == 1
    assert settings == [(old, "not_configured", True)]
    # 沒有 sales 的公司與模擬工作區不受影響
    assert modules[no_sales] == ["crm"]
    assert modules[sim] == ["inventory", "sales", "wallets", "crm"]


def test_simulation_factory_only_simulated(
    einv_owner: EinvUser, prod_engine: Engine, test_settings: Settings, prod_settings: Settings
):
    """Review Focus 4：模擬設定下即使公司設定的加值中心是綠界，也只會拿到 SimulatedProvider。"""
    company_id = uuid.UUID(einv_owner.ready_einvoice())

    def _never(_cid: uuid.UUID, _env: str) -> SimulatedProvider:
        raise AssertionError("模擬模式不該經過 override")

    with Session(prod_engine) as db:
        provider = db.execute(
            text("SELECT provider FROM einvoice_setting WHERE company_id = :c"), {"c": company_id}
        ).scalar_one()
        assert provider == "ecpay"
        for env in ("test", "live"):
            with factory.override(_never):
                got = factory.get_provider(test_settings, db, company_id, environment=env)
            assert isinstance(got, SimulatedProvider) and got.code == "simulated"
            with factory.override(None):
                got = factory.get_provider(test_settings, db, company_id, environment=env)
            assert isinstance(got, SimulatedProvider)
        # 正式模式沒有 override 時依公司設定建立：綠界在 Task 4 才接上
        with factory.override(None), pytest.raises(RuntimeError):
            factory.get_provider(prod_settings, db, company_id, environment="test")
        # 正式模式的測試 override（conftest）
        got = factory.get_provider(prod_settings, db, company_id, environment="live")
        assert isinstance(got, SimulatedProvider)
