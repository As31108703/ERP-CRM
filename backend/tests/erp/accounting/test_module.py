"""會計模組啟用、權限表與會計設定（子專案 3 Task 1）。"""

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.config.settings import Settings
from src.core import clock
from src.modules.erp import routers as _routers  # noqa: F401
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.settings import _fiscal_year, _year_range
from src.platform import commands
from src.platform.permissions import ROLE_PERMISSIONS, nav_open_groups
from tests.erp.accounting.helpers import ACC_SETTINGS, AccUser
from tests.prod_helpers import TAX_IDS, error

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
ACCOUNTING_PREFIXES = ("accounting:", "arap:", "expense:", "recon:", "vat:")


def _accounting_permissions(role: str) -> set[str]:
    return {p for p in ROLE_PERMISSIONS[role] if p.startswith(ACCOUNTING_PREFIXES)}


def test_templates_include_accounting(make_prod_client, client: TestClient, prod_engine: Engine):
    prod = make_prod_client()
    items = {t["id"]: t for t in prod.get("/api/templates").json()["items"]}
    assert items["retail"]["modules"] == RETAIL
    assert items["manufacturing"]["modules"] == MANUFACTURING
    assert items["retail"]["module_dependencies"]["accounting"] == ["crm"]
    # 模擬模式不變
    sim = {t["id"]: t for t in client.get("/api/templates").json()["items"]}
    assert sim["retail"]["modules"] == ["inventory", "sales", "wallets", "crm"]
    assert all("accounting" not in t["modules"] for t in sim.values())


def test_permission_rows(test_settings: Settings, prod_settings: Settings):
    accountant = ROLE_PERMISSIONS["accountant"]
    assert "accounting:close" in accountant
    assert "accounting:reopen" not in accountant
    assert _accounting_permissions("warehouse") == {"expense:write"}
    assert _accounting_permissions("sales") == {"arap:read", "expense:write"}
    assert "accounting:read" not in ROLE_PERMISSIONS["sales"]
    assert {"accounting:reopen", "accounting:settings", "vat:prepare"} <= ROLE_PERMISSIONS[
        "bookkeeper"
    ]
    assert _accounting_permissions("owner") == _accounting_permissions("bookkeeper")
    assert len(_accounting_permissions("owner")) == 12
    assert nav_open_groups(frozenset({"bookkeeper"})) == ["accounting"]
    assert nav_open_groups(frozenset({"accountant", "sales"})) == ["accounting"]
    assert nav_open_groups(frozenset({"owner", "sales", "warehouse"})) == []
    commands.validate_all(test_settings)
    commands.validate_all(prod_settings)


def test_setting_defaults_and_lock(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    owner.ready_books()
    current = owner.acc_settings()
    assert current == {
        "coa_template": "tw-112",
        "coa_template_label": "商業會計項目表（112 年度及以後適用）",
        "fiscal_start_month": 1,
        "vat_cycle": "bimonthly",
        "vat_cycle_label": "每兩個月申報一次",
        "require_review_before_close": False,
        "opening_skipped": False,
        "row_version": 1,
        "fiscal_year_locked": False,
        "vat_cycle_locked": False,
        # 營業稅申報人資料（Task 19 修正波次 1）：還沒填
        "vat_tax_registration_no": None,
        "vat_county_code": None,
        "vat_county_label": None,
        "vat_filer_mode": None,
        "vat_filer_mode_label": None,
        "vat_filer_id": None,
        "vat_filer_name": None,
        "vat_filer_phone_area": None,
        "vat_filer_phone": None,
        "vat_filer_phone_ext": None,
        "vat_agent_registration_no": None,
    }
    # 科目表範本與「沒有期初餘額」不能經 API 改；其他欄位與值也要檢查
    for body in (
        {"coa_template": "tw-117"},
        {"opening_skipped": True},
        {},
        {"note": "x"},
        {"fiscal_start_month": 13},
        {"fiscal_start_month": True},
        {"fiscal_start_month": "7"},
        {"vat_cycle": "yearly"},
        {"require_review_before_close": "yes"},
    ):
        assert error(owner.patch(ACC_SETTINGS, body, record_version=1)) == (
            422,
            "payload_invalid",
        ), body
    # 沒有帶紀錄版本 428；版本不符 409
    assert error(owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7})) == (
        428,
        "record_version_required",
    )
    res = owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=5)
    assert error(res) == (409, "record_stale")
    res = owner.patch(
        ACC_SETTINGS,
        {"fiscal_start_month": 7, "vat_cycle": "monthly", "require_review_before_close": True},
        record_version=1,
    )
    assert res.status_code == 200, res.text
    after = owner.acc_settings()
    assert (after["fiscal_start_month"], after["vat_cycle"], after["row_version"]) == (
        7,
        "monthly",
        2,
    )
    assert after["require_review_before_close"] is True and after["coa_template"] == "tw-112"
    items = owner.ok(owner.get("/api/v1/company/audit?event=accounting_setting.update"))["items"]
    assert len(items) == 1
    assert items[0]["event_label"] == "修改會計設定"
    assert items[0]["changes"]["fiscal_start_month"] == {"from": 1, "to": 7}
    assert items[0]["changes"]["vat_cycle"] == {"from": "bimonthly", "to": "monthly"}
    # 申報週期的選項由後端提供
    options = owner.ok(owner.get("/api/v1/erp/options"))["vat_cycles"]
    assert [o["value"] for o in options] == ["bimonthly", "monthly"]

    # 2028-01-05（台北時間）建立的公司用 117 年度版；之後不自動變更
    future = datetime(2028, 1, 4, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(clock, "utcnow", lambda: future)
    later = AccUser(erp_app.app, prod_engine, "later@example.com")
    later.ready_books(tax_id=TAX_IDS[1])
    assert later.acc_settings()["coa_template"] == "tw-117"
    # 2027-12-31（台北時間）建立的仍是 112 年度版（以台北時間的月份判斷）
    assert acc_settings.coa_template_for(datetime(2027, 12, 31, 15, 59, tzinfo=UTC)) == "tw-112"
    assert acc_settings.coa_template_for(datetime(2027, 12, 31, 16, 0, tzinfo=UTC)) == "tw-117"


def test_fiscal_year_rules():
    """會計年度以最後一個月所在的西元年表示。"""
    assert _fiscal_year(1, date(2026, 1, 1)) == 2026
    assert _fiscal_year(1, date(2026, 12, 31)) == 2026
    assert _year_range(1, 2026) == (date(2026, 1, 1), date(2026, 12, 31))
    # 7 月制：2026-07-01～2027-06-30 是 2027 年度
    assert _fiscal_year(7, date(2026, 7, 1)) == 2027
    assert _fiscal_year(7, date(2027, 6, 30)) == 2027
    assert _fiscal_year(7, date(2026, 6, 30)) == 2026
    assert _year_range(7, 2027) == (date(2026, 7, 1), date(2027, 6, 30))
    assert _year_range(3, 2028) == (date(2027, 3, 1), date(2028, 2, 29))


def test_fiscal_year_of_company(erp_app: TestClient, prod_engine: Engine):
    from sqlmodel import Session

    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = owner.ready_books("manufacturing")
    with Session(prod_engine) as db:
        assert acc_settings.fiscal_year_of(db, company, date(2026, 11, 5)) == 2026
        assert acc_settings.year_range(db, company, 2026) == (date(2026, 1, 1), date(2026, 12, 31))


def test_permissions_by_role(erp_app: TestClient, prod_engine: Engine):
    """讀取需要 accounting:read，修改需要 accounting:settings；業務、倉管都不能讀。"""
    from tests.erp.helpers import add_member

    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = owner.ready_books()
    sales = AccUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    # 預設展開的選單分組依角色由後端算出（會計、記帳士展開「會計」）
    assert owner.view()["nav_open_groups"] == []
    assert sales.view()["nav_open_groups"] == []
    assert error(sales.get(ACC_SETTINGS)) == (403, "permission_denied")
    res = sales.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=1)
    assert error(res) == (403, "permission_denied")
    accountant = AccUser(erp_app.app, prod_engine, "acc@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    assert accountant.view()["nav_open_groups"] == ["accounting"]
    assert accountant.acc_settings()["row_version"] == 1
    res = accountant.patch(ACC_SETTINGS, {"vat_cycle": "monthly"}, record_version=1)
    assert res.status_code == 200, res.text


def test_accounting_hidden_in_simulation(client: TestClient):
    res = client.get(ACC_SETTINGS)
    assert res.status_code == 404
    assert client.patch(ACC_SETTINGS, json={"fiscal_start_month": 7}).status_code == 404
