"""搬遷範本（細部設計 §5.3.3）、開帳狀態與開帳日設定（§5.3.1、§5.3.9）。"""

import base64
import dataclasses
import io
import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, text

from src.core import clock
from src.modules.migration import kinds as migration_kinds
from src.modules.migration import templates
from src.platform import commands
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport import reader
from src.platform.fileimport.kinds import ImportKind

# fixture：雲端版正式模式的 app 與 owner
from tests.erp.conftest import erp_app, owner  # noqa: F401
from tests.erp.helpers import ErpUser, add_member
from tests.prod_helpers import error

STATUS = "/api/v1/migration/status"
OPENING_DATE = "/api/v1/migration/opening-date"
SKIP = "/api/v1/migration/skip"
UNSKIP = "/api/v1/migration/unskip"
MIGRATION_SQL = Path(__file__).resolve().parents[2] / "migrations" / "20261104000503_migration.sql"
# Task 4 之前代替 `migration.item` 的測試種類：同一份欄位定義與範本種類，模組用已啟用的 inventory
STAND_IN = "migration.test_item"


def _template(user: ErpUser, kind: str) -> Any:
    res = user.get(f"/api/v1/migration/templates/{kind}.xlsx")
    assert res.status_code == 200, res.text
    return res, load_workbook(io.BytesIO(res.content))


def _validations(ws: Any) -> dict[str, str]:
    """資料頁的資料驗證：欄（字母）→ formula1。"""
    out: dict[str, str] = {}
    for dv in ws.data_validations.dataValidation:
        for rng in dv.sqref.ranges:
            out[re.sub(r"\d", "", rng.coord.split(":")[0])] = dv.formula1
    return out


def _column(ws: Any, label: str) -> str:
    return next(c.column_letter for c in ws[1] if c.value == label)


def _resolve(wb: Any, formula: str) -> list[str]:
    """`"a,b"` 或 `'_fields'!$A$4:$A$5` → 選項。"""
    if formula.startswith('"'):
        return formula.strip('"').split(",")
    sheet, cells = formula.split("!")
    return [c[0].value for c in wb[sheet.strip("'")][cells.replace("$", "")]]


def test_template_sheets_and_dropdowns(owner: ErpUser):  # noqa: F811
    owner.ready()
    res, wb = _template(owner, "migration.item")
    assert unquote(res.headers["content-disposition"]).endswith("UTF-8''商品範本.xlsx")
    assert wb.sheetnames == ["資料", "說明", "範例", "_fields"]
    hidden = wb["_fields"]
    assert hidden.sheet_state == "hidden"
    assert hidden["A2"].value == "migration.item@1"
    assert [c.value for c in hidden[1]][:3] == ["code", "name", "spec"]
    data = wb["資料"]
    assert data["A1"].value == "商品編號＊"
    assert data["A1"].fill.start_color.rgb.endswith("FFF2CC")
    assert data["C1"].value == "規格"
    assert data["C1"].fill.fill_type is None
    assert data.max_row == 1
    validations = _validations(data)
    assert validations[_column(data, "稅別")] == '"應稅,零稅率,免稅"'
    assert validations[_column(data, "商品型態")] == '"一般商品,原物料,半成品,製成品,勞務,組合商品"'
    assert validations[_column(data, "批號管理")] == '"是,否"'
    assert _column(data, "商品編號＊") not in validations
    help_rows = [[c.value for c in row] for row in wb["說明"].iter_rows()]
    assert help_rows[0] == ["欄位", "說明", "是否必填", "格式", "例子", "允許值"]
    by_field = {r[0]: r for r in help_rows[1:]}
    assert by_field["稅別"][1:] == [
        "不填為應稅",
        "選填",
        "從下拉選單選一個",
        "應稅",
        "應稅／零稅率／免稅",
    ]
    assert by_field["零售含稅價"][3] == "金額，元，最多 2 位小數"
    assert by_field["商品編號"][2] == "必填"
    samples = list(wb["範例"].iter_rows(values_only=True))
    assert samples[0][0] == "商品編號＊" and len(samples) == 4


def test_text_columns_keep_leading_zeros(owner: ErpUser):  # noqa: F811
    """文字欄的欄格式是 `@`：Excel 把 04595257、0912345678、00017 存成文字，讀回來前面的 0 還在。"""
    owner.ready()
    _res, wb = _template(owner, "migration.customer")
    data = wb["資料"]
    columns = {
        key: _column(data, label)
        for key, label in (("code", "客戶編號＊"), ("tax_id", "統一編號"), ("phone", "電話"))
    }
    for letter in columns.values():
        assert data.column_dimensions[letter].number_format == "@"
    # 數字欄不是文字格式
    assert data.column_dimensions[_column(data, "月結天數")].number_format != "@"
    values = {"code": "00017", "tax_id": "04595257", "phone": "0912345678"}
    for key, letter in columns.items():
        # Excel 在文字格式的欄裡輸入時存成文字儲存格
        cell = data[f"{letter}2"]
        cell.number_format = data.column_dimensions[letter].number_format
        cell.value = values[key]
    data[f"{_column(data, '客戶名稱＊')}2"] = "好客商行"
    buf = io.BytesIO()
    wb.save(buf)
    table = reader.read_table(buf.getvalue(), "客戶範本.xlsx")
    row = table.rows[1]
    keys = table.field_keys or []
    assert {k: row[keys.index(k)] for k in values} == values
    assert table.template_id == "migration.customer@1"


def test_dropdowns_warn_with_backend_text(owner: ErpUser):  # noqa: F811
    owner.ready()
    _res, wb = _template(owner, "migration.item")
    dvs = wb["資料"].data_validations.dataValidation
    assert dvs
    for dv in dvs:
        assert dv.showErrorMessage is True and dv.errorStyle == "warning"
        assert dv.error == templates.VALIDATION_ERROR
        assert dv.errorTitle == templates.VALIDATION_TITLE


def test_unknown_template_kind(owner: ErpUser):  # noqa: F811
    owner.ready()
    res = owner.get("/api/v1/migration/templates/migration.nope.xlsx")
    assert error(res) == (404, "migration_kind_missing")


def test_opening_stock_dropdown_lists_warehouses(owner: ErpUser):  # noqa: F811
    owner.ready()
    owner.warehouse("中山店", code="W2")
    _res, wb = _template(owner, "migration.opening_stock")
    data = wb["資料"]
    formula = _validations(data)[_column(data, "倉庫代號")]
    assert _resolve(wb, formula) == ["W2", "WH01"]
    assert wb["_fields"]["A2"].value == "migration.opening_stock@1"


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[ImportKind]:
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    monkeypatch.setattr(fileimport, "_KINDS", dict(fileimport._KINDS))
    from src.modules.migration import fields

    k = migration_kinds.build(
        fields.KINDS["migration.item"], precheck=lambda *_: [], commit=lambda *_: ""
    )
    k = dataclasses.replace(
        k,
        kind=STAND_IN,
        module="inventory",
        permission="inventory:write",
        read_permission="inventory:read",
    )
    fileimport.register_kind(k)
    yield k


def test_template_roundtrip_autodetects(owner: ErpUser, stand_in: ImportKind):  # noqa: F811
    owner.ready()
    _res, wb = _template(owner, "migration.item")
    data = wb["資料"]
    row = {"商品編號＊": "A-1001", "品名＊": "紅茶", "庫存單位＊": "瓶", "稅別": "零稅率"}
    row |= {"零售含稅價": 45, "商品型態": "一般商品", "批號管理": "否"}
    for cell in data[1]:
        if cell.value in row:
            data.cell(row=2, column=cell.column, value=row[cell.value])
    buf = io.BytesIO()
    wb.save(buf)
    body = {
        "file_name": "商品範本.xlsx",
        "content_base64": base64.b64encode(buf.getvalue()).decode(),
        "params": {},
    }
    res = owner.post(f"/api/v1/imports/{STAND_IN}/upload", body)
    assert res.status_code == 200, res.text
    batch = owner.ok(owner.get(f"/api/v1/imports/batches/{res.json()['result']}"))
    assert batch["status"] == "checked"
    assert batch["unmapped_required"] == []
    assert batch["template_id"] == "migration.item@1"
    assert batch["summary"]["ok"] == 1 and batch["summary"]["error"] == 0
    assert batch["params"] == {"existing_policy": "skip"}


def _next_month(today: date) -> date:
    first = today.replace(day=1)
    return date(first.year + 1, 1, 1) if first.month == 12 else first.replace(month=first.month + 1)


def test_status_and_opening_date(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):  # noqa: F811
    company = owner.ready()
    status = owner.ok(owner.get(STATUS))
    assert status["opening_status"] == "not_started"
    assert status["completed_at"] is None
    assert status["accounting_enabled"] is True
    assert status["opening_date_locked"] is False
    assert status["row_version"] == 1
    assert [s["key"] for s in status["steps"]][:3] == [
        "migration.warehouse",
        "migration.item",
        "migration.bundle_line",
    ]
    assert {s["status"] for s in status["steps"]} == {"todo"}
    assert status["steps"][1] == {
        "key": "migration.item",
        "label": "商品",
        "order": "2",
        "status": "todo",
        "batches": [],
        "skipped": False,
    }
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    nxt = _next_month(today)
    res = owner.post(
        OPENING_DATE, {"opening_date": nxt.replace(day=15).isoformat()}, record_version=1
    )
    assert error(res) == (422, "opening_date_invalid")
    res = owner.post(OPENING_DATE, {"opening_date": nxt.isoformat()})
    assert error(res) == (428, "record_version_required")
    res = owner.post(OPENING_DATE, {"opening_date": nxt.isoformat()}, record_version=1)
    assert res.status_code == 200, res.text
    status = owner.ok(owner.get(STATUS))
    assert status["opening_date"] == nxt.isoformat() and status["row_version"] == 2
    # 與 PATCH /erp/settings 同一份開帳日
    assert owner.settings()["opening_date"] == nxt.isoformat()
    items = owner.ok(owner.get("/api/v1/company/audit?event=migration.set_opening_date"))["items"]
    assert len(items) == 1
    assert items[0]["event_label"] == "設定開帳日"
    assert items[0]["changes"]["opening_date"]["to"] == nxt.isoformat()
    # 倉管看得到精靈，但不能設定開帳日
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert keeper.ok(keeper.get(STATUS))["opening_status"] == "not_started"
    res = keeper.post(
        OPENING_DATE, {"opening_date": today.replace(day=1).isoformat()}, record_version=2
    )
    assert error(res) == (403, "permission_denied")
    # 業務沒有任何搬遷權限
    seller = ErpUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    assert error(seller.get(STATUS)) == (403, "permission_denied")
    assert error(seller.get("/api/v1/migration/templates/migration.item.xlsx")) == (
        403,
        "permission_denied",
    )


def test_cross_company_is_not_found(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):  # noqa: F811
    owner.ready()
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id="53100003")
    assert error(owner.get(STATUS, company=other.company_id))[0] == 404


def test_skip_steps(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):  # noqa: F811
    company = owner.ready()
    res = owner.post(SKIP, {"kind": "migration.warehouse"})
    assert res.status_code == 200, res.text
    # 重複略過不改變任何東西
    assert owner.post(SKIP, {"kind": "migration.warehouse"}).status_code == 200
    steps = {s["key"]: s for s in owner.ok(owner.get(STATUS))["steps"]}
    assert steps["migration.warehouse"]["status"] == "skipped"
    assert steps["migration.warehouse"]["skipped"] is True
    assert error(owner.post(SKIP, {"kind": "migration.nope"})) == (422, "payload_invalid")
    items = owner.ok(owner.get("/api/v1/company/audit?event=migration.skip_step"))["items"]
    assert items[0]["event_label"] == "略過搬遷步驟"
    # 倉管只能略過自己那一步（期初庫存），不能略過商品
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    assert error(keeper.post(SKIP, {"kind": "migration.item"})) == (403, "permission_denied")
    assert keeper.post(SKIP, {"kind": "migration.opening_stock"}).status_code == 200
    res = owner.post(UNSKIP, {"kind": "migration.warehouse"})
    assert res.status_code == 200, res.text
    steps = {s["key"]: s for s in owner.ok(owner.get(STATUS))["steps"]}
    assert steps["migration.warehouse"]["status"] == "todo"
    assert steps["migration.opening_stock"]["status"] == "skipped"
    # 會計模組未啟用時，會計步驟鎖住
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    status = owner.ok(owner.get(STATUS))
    assert status["accounting_enabled"] is False
    locked = [s["key"] for s in status["steps"] if s["status"] == "locked"]
    assert locked == [
        "migration.receivable",
        "migration.payable",
        "migration.account",
        "migration.account_balance",
    ]
    # 完成開帳後不能再略過
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE mig_settings SET opening_status = 'completed' WHERE company_id = :c"),
            {"c": company},
        )
    assert error(owner.post(SKIP, {"kind": "migration.item"})) == (409, "opening_completed")


def test_options_expose_master_labels(owner: ErpUser):  # noqa: F811
    owner.ready()
    out = owner.ok(owner.get("/api/v1/erp/options"))
    assert out["warehouse_kinds"] == [
        {"value": "warehouse", "label": "一般倉庫"},
        {"value": "store", "label": "門市"},
        {"value": "subcontractor", "label": "委外加工廠"},
    ]
    assert out["payment_terms"] == [
        {"value": "cash", "label": "現結"},
        {"value": "monthly", "label": "月結"},
    ]


def test_not_mounted_in_simulation(client: TestClient):
    assert client.get(STATUS).status_code == 404
    assert client.get("/api/v1/migration/templates/migration.item.xlsx").status_code == 404


def test_existing_companies_backfilled_completed(owner: ErpUser, prod_engine: Engine):  # noqa: F811
    """migration 之前已存在的公司：以 migration 檔裡的回填 SQL 驗證（測試資料庫在建立公司前就已
    跑過 migration，建立公司的掛鉤寫 not_started）。"""
    company = owner.ready()
    sql = MIGRATION_SQL.read_text(encoding="utf-8")
    backfill = sql.split("-- backfill:begin", 1)[1].split("-- backfill:end", 1)[0]
    with prod_engine.begin() as conn:
        state = conn.execute(
            text("SELECT opening_status FROM mig_settings WHERE company_id = :c"), {"c": company}
        ).scalar_one()
        assert state == "not_started"
        conn.execute(text("DELETE FROM mig_settings WHERE company_id = :c"), {"c": company})
        conn.execute(text(backfill))
        row = conn.execute(
            text(
                "SELECT opening_status, completed_at, completed_by FROM mig_settings "
                "WHERE company_id = :c"
            ),
            {"c": company},
        ).one()
    assert row[0] == "completed" and row[1] is not None and row[2] is None
    assert owner.ok(owner.get(STATUS))["opening_status"] == "completed"
