"""通路、物流、開發者、撥款進件模組的登錄、權限表與既有公司的補加（子專案 5 Task 3）。"""

import json
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from src.config.settings import Settings
from src.platform import commands
from src.platform.permissions import ROLE_HINTS, ROLE_PERMISSIONS
from tests.erp.channels.helpers import ChnUser
from tests.prod_helpers import TAX_IDS

NEW = ["channels", "logistics", "developer", "settlement_inbox"]
BACKFILL = (
    Path(__file__).resolve().parents[3]
    / "migrations"
    / "20261104000404_channels_module_backfill.sql"
)


def _perms(role: str, *prefixes: str) -> set[str]:
    return {p for p in ROLE_PERMISSIONS[role] if p.split(":")[0] in prefixes}


def test_templates_and_permissions(
    make_prod_client, client: TestClient, test_settings: Settings, prod_settings: Settings
):
    prod = make_prod_client()
    items = {t["id"]: t for t in prod.get("/api/templates").json()["items"]}
    for template in ("retail", "manufacturing"):
        assert items[template]["modules"][-5:] == ["einvoice", *NEW]
    deps = items["retail"]["module_dependencies"]
    assert deps["channels"] == ["sales"]
    assert deps["logistics"] == ["sales", "channels"]
    assert deps["developer"] == ["channels"]
    assert deps["settlement_inbox"] == ["accounting", "channels"]
    # 模擬模式不變：沒有任何範本含這四個模組
    sim = {t["id"]: t for t in client.get("/api/templates").json()["items"]}
    assert sim["retail"]["modules"] == ["inventory", "sales", "wallets", "crm"]
    assert all(not set(NEW) & set(t["modules"]) for t in sim.values())

    warehouse = ROLE_PERMISSIONS["warehouse"]
    assert {"channels:write", "logistics:write"} <= warehouse
    assert not {"channels:manage", "logistics:manage", "developer:manage"} & warehouse
    assert _perms("sales", "channels", "logistics") == {
        "channels:read",
        "channels:write",
        "logistics:read",
        "logistics:write",
    }
    for role in ("bookkeeper", "accountant"):
        assert _perms(role, "channels", "logistics", "developer") == {
            "channels:read",
            "logistics:read",
        }
    assert _perms("owner", "channels", "logistics", "developer") == {
        "channels:read",
        "channels:write",
        "channels:manage",
        "logistics:read",
        "logistics:write",
        "logistics:manage",
        "developer:manage",
    }
    # 角色說明跟著權限表（裁定 R-13）
    assert "通路與物流設定" in ROLE_HINTS["owner"] and "API 金鑰" in ROLE_HINTS["owner"]
    for role in ("sales", "warehouse"):
        assert "上傳平台報表" in ROLE_HINTS[role] and "出貨與單號" in ROLE_HINTS[role]
    for role in ("accountant", "bookkeeper"):
        assert "查看通路與物流" in ROLE_HINTS[role]
    commands.validate_all(test_settings)
    commands.validate_all(prod_settings)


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


def test_backfill_idempotent(prod_engine: Engine):
    books = ["inventory", "purchasing", "sales", "retail", "crm", "accounting", "einvoice"]
    sales_only = ["inventory", "purchasing", "sales", "crm", "einvoice"]
    with prod_engine.begin() as conn:
        old = _insert_workspace(conn, books, tax_id=TAX_IDS[1])
        no_books = _insert_workspace(conn, sales_only, tax_id=TAX_IDS[2])
        no_sales = _insert_workspace(conn, ["crm"], tax_id=TAX_IDS[3])
        sim = _insert_workspace(conn, ["inventory", "sales", "wallets", "crm"], tax_id=None)

    _run_backfill(prod_engine)
    _run_backfill(prod_engine)

    with prod_engine.connect() as conn:
        modules = dict(conn.execute(text("SELECT id, modules FROM workspace")).all())
    assert modules[old] == [*books, *NEW]
    assert all(modules[old].count(m) == 1 for m in NEW)
    assert modules[no_books] == [*sales_only, "channels", "logistics", "developer"]
    # 沒有 sales 的公司與模擬工作區不受影響
    assert modules[no_sales] == ["crm"]
    assert modules[sim] == ["inventory", "sales", "wallets", "crm"]


def test_tables_guard_company_and_revisions(chn_owner: ChnUser, prod_engine: Engine):
    """外鍵帶公司（裁定 R-14）：別家公司的通路帳號接不上；修訂紀錄只能改 unified、不能刪。"""
    chn_owner.ready_channels()
    account = chn_owner.channel_account("website", "官網")
    other = uuid.uuid4()
    insert_order = text(
        "INSERT INTO channel_order (workspace_id, id, channel_account_id, external_order_id, "
        "status, observed_at, raw_digest, unified, money_digest) VALUES "
        "(:w, :i, :a, 'W-1', 'awaiting_shipment', now(), 'r', '{}'::jsonb, 'm')"
    )
    with pytest.raises(IntegrityError), prod_engine.begin() as conn:
        conn.execute(insert_order, {"w": str(other), "i": str(uuid.uuid4()), "a": account})
    order_id = str(uuid.uuid4())
    unified = {
        "status": "awaiting_shipment",
        "buyer": {"name": "王小明"},
        "recipient": {"name": "王小明", "address": "臺北市"},
        "amounts": {"order_total": 360},
        "lines": [{"external_line_id": "1"}],
    }
    with prod_engine.begin() as conn:
        conn.execute(insert_order, {"w": chn_owner.company_id, "i": order_id, "a": account})
        rev = conn.execute(
            text(
                "INSERT INTO channel_order_revision (workspace_id, channel_order_id, at, origin, "
                "raw_digest, status_after, unified) VALUES (:w, :o, now(), 'open_api', 'r', "
                "'awaiting_shipment', CAST(:u AS jsonb)) RETURNING id"
            ),
            {"w": chn_owner.company_id, "o": order_id, "u": json.dumps(unified)},
        ).scalar_one()
        # 個資遮蔽：只把 unified 的 buyer、recipient 改成遮蔽後的樣子可以（Task 17 收窄）
        conn.execute(
            text(
                "UPDATE channel_order_revision SET unified = jsonb_set(jsonb_set(unified, "
                "'{buyer,name}', '\"王○○\"'), '{recipient}', '{\"name\": \"王○○\"}') "
                "WHERE id = :r"
            ),
            {"r": rev},
        )
    for sql in (
        # 金額、明細、狀態寫在 unified 裡也不能改
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{amounts,order_total}', "
        "'1') WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{lines}', '[]') "
        "WHERE id = :r",
        "UPDATE channel_order_revision SET unified = jsonb_set(unified, '{status}', '\"shipped\"') "
        "WHERE id = :r",
        "UPDATE channel_order_revision SET status_after = 'shipped' WHERE id = :r",
        "DELETE FROM channel_order_revision WHERE id = :r",
    ):
        with pytest.raises(DBAPIError), prod_engine.begin() as conn:
            conn.execute(text(sql), {"r": rev})
    [kept] = chn_owner.rows("SELECT unified FROM channel_order_revision WHERE id = :r", r=rev)
    assert kept["unified"]["buyer"] == {"name": "王○○"}
    assert kept["unified"]["recipient"] == {"name": "王○○"}
    assert kept["unified"]["amounts"] == {"order_total": 360}
    assert kept["unified"]["status"] == "awaiting_shipment"
