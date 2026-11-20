"""檔案匯入框架的子專案 6 擴充：`.xls`、範本種類檢查、說明頁、匯入選項、合計列、
不能部分匯入的種類、背景寫入（整批寫入或整批不寫）與 `created_ref`。

測試內以 `register_kind` 登記一個只在測試中存在的背景種類 `test_bg`：commit 依序寫入測試表
`test_bg_item`，`code == "BOOM"` 的列拋出 `RowCommitError`。
"""

import base64
import csv
import dataclasses
import io
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import Engine, text
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.platform import commands, jobs
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.fileimport import kinds, reader, service
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowCommitError,
    RowResult,
    set_created_ref,
)

# fixture：雲端版正式模式的 app 與 owner
from tests.erp.conftest import erp_app, owner  # noqa: F401
from tests.erp.helpers import ErpUser, add_member
from tests.job_helpers import run_due_once
from tests.prod_helpers import error

KIND = "test_bg"
UPLOAD = f"/api/v1/imports/{KIND}/upload"
BATCHES = "/api/v1/imports/batches"
FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "fileimport" / "sample.xls"
# 與 scripts/make_xls_fixture.py 寫進 sample.xls「資料」頁的內容相同
XLS_ROWS: list[list[Any]] = [
    ["商品編號", "數量", "到貨日"],
    ["A1", 3, "2026-11-04"],
    ["A2", 1.5, "2026-01-31"],
    ["B3", 1200, None],
]

# precheck 讀的外部條件
STATE: dict[str, Any] = {"warn_code": None}

_TABLE = (
    "CREATE TABLE IF NOT EXISTS test_bg_item ("
    "id UUID PRIMARY KEY, company_id UUID NOT NULL, code TEXT NOT NULL, qty NUMERIC NOT NULL)"
)


def _params(_ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if set(body) - {"min_qty"}:
        raise Problem(422, "payload_invalid", "參數不符")
    min_qty = body.get("min_qty", 0)
    if not isinstance(min_qty, int) or isinstance(min_qty, bool) or min_qty < 0:
        raise Problem(422, "payload_invalid", "最小數量要是 0 以上的整數")
    return {"min_qty": min_qty}


def _precheck(
    _ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    out: list[RowResult] = []
    for row in rows:
        if row.values["qty"] < 0:
            out.append(RowResult(row.row_no, "error", "qty_negative", {"field": "qty"}))
        elif row.values["qty"] < batch.params.get("min_qty", 0):
            out.append(RowResult(row.row_no, "warning", "below_min", {"field": "qty"}))
        elif STATE["warn_code"] is not None and row.values["code"] == STATE["warn_code"]:
            out.append(RowResult(row.row_no, "warning", "flagged", {}))
    return out


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> str:
    company = ctx.require_workspace()
    for r in rows:
        values = kinds.typed_values(TEST_KIND, r.values)
        if values["code"] == "BOOM":
            raise RowCommitError(r.row_no, Problem(422, "boom", "這一列寫不進去"))
        ref = uuid.uuid4()
        ctx.db.execute(
            text("INSERT INTO test_bg_item (id, company_id, code, qty) VALUES (:i, :c, :k, :q)"),
            {"i": ref, "c": company.id, "k": values["code"], "q": values["qty"]},
        )
        set_created_ref(ctx, batch.id, r.row_no, ref)
    return str(batch.id)


def _is_total(row: NormalizedRow) -> bool:
    return row.values["code"] is None and row.values["qty"] is not None


TEST_KIND = ImportKind(
    kind=KIND,
    module="inventory",
    permission="inventory:write",
    read_permission="inventory:read",
    label="測試背景匯入",
    fields=(
        FieldDef("code", "商品編號", True, "text"),
        FieldDef("qty", "數量", True, "number"),
        FieldDef("due", "到貨日", False, "date"),
        FieldDef("unit", "單位", False, "enum", ("pcs", "box"), ("個", "箱")),
    ),
    max_rows=2000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    messages={"qty_negative": "數量不能是負數", "below_min": "數量少於最小數量"},
    background=True,
    template_id_prefix="test_bg@",
    total_row=_is_total,
    params_editable=True,
    retain_rows=True,
    extensions=(".csv", ".xlsx", ".xls"),
)
OTHER_KIND = dataclasses.replace(
    TEST_KIND, kind="test_other", label="測試其他範本", template_id_prefix="test_other@"
)


@pytest.fixture
def bg_kind(monkeypatch: pytest.MonkeyPatch, prod_engine: Engine) -> Iterator[None]:
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    monkeypatch.setattr(kinds, "_KINDS", dict(kinds._KINDS))
    kinds.register_kind(TEST_KIND)
    kinds.register_kind(OTHER_KIND)
    STATE["warn_code"] = None
    with prod_engine.begin() as conn:
        conn.execute(text(_TABLE))
    yield


def _register(**changes: Any) -> None:
    kinds.register_kind(dataclasses.replace(TEST_KIND, **changes))


def _csv(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _xlsx(
    rows: list[list[Any]],
    *,
    fields: list[list[str]] | None = None,
    before: tuple[str, ...] = (),
    after: tuple[str, ...] = (),
) -> bytes:
    wb = Workbook()
    first = wb.active
    assert first is not None
    wb.remove(first)
    for title in before:
        wb.create_sheet(title).append(["說明文字"])
    ws = wb.create_sheet("資料")
    for row in rows:
        ws.append(row)
    for title in after:
        wb.create_sheet(title).append(["說明文字"])
    if fields is not None:
        hidden = wb.create_sheet("_fields")
        for row in fields:
            hidden.append(row)
        hidden.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _body(data: bytes, file_name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "file_name": file_name,
        "content_base64": base64.b64encode(data).decode(),
        "params": params or {},
    }


def _upload(user: ErpUser, data: bytes, file_name: str = "items.csv", **params: Any) -> str:
    res = user.post(UPLOAD, _body(data, file_name, params))
    assert res.status_code == 200, res.text
    return res.json()["result"]


def _batch(user: ErpUser, batch_id: str) -> dict[str, Any]:
    return user.ok(user.get(f"{BATCHES}/{batch_id}"))


def _rows(batch: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {r["row_no"]: r for r in batch["rows"]}


def _run_jobs(app: TestClient) -> int:
    settings: Settings = app.app.state.settings  # type: ignore[attr-defined]
    engine: Engine = app.app.state.engine  # type: ignore[attr-defined]
    return run_due_once(engine, settings, service.COMMIT_JOB)


def _items(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM test_bg_item")).scalar_one())


def _audits(engine: Engine, event: str) -> list[Any]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT account_id, actor_kind, on_behalf_of_account_id FROM audit_log "
                    "WHERE event = :e"
                ),
                {"e": event},
            ).all()
        )


# --- 讀檔 ------------------------------------------------------------------------------


def test_read_xls():
    data = FIXTURE.read_bytes()
    assert len(data) < 8 * 1024
    xls = reader.read_table(data, "items.xls", extensions=(".xls",))
    xlsx = reader.read_table(
        _xlsx(
            [[c for c in row] for row in XLS_ROWS],
            fields=[["code", "qty", "due"], ["test_bg@1"]],
            before=("說明",),
        ),
        "items.xlsx",
    )
    assert xls.encoding == "xls"
    assert (
        xls.rows
        == xlsx.rows
        == [
            ["商品編號", "數量", "到貨日"],
            ["A1", "3", "2026-11-04"],
            ["A2", "1.5", "2026-01-31"],
            ["B3", "1200"],
        ]
    )
    assert xls.field_keys == xlsx.field_keys == ["code", "qty", "due"]
    assert xls.template_id == xlsx.template_id == "test_bg@1"
    # 日期儲存格不是數字儲存格（不會被當成 Excel 日期序號以外的數字）
    assert xls.numeric_cols(1) == (1,)
    assert xls.numeric_cols(3) == (1,)

    # 種類沒有宣告 .xls 時照舊 422；壞掉的 .xls 422 file_encoding
    with pytest.raises(Problem) as exc:
        reader.read_table(data, "items.xls")
    assert (exc.value.status, exc.value.code) == (422, "file_encoding")
    with pytest.raises(Problem) as exc:
        reader.read_table(b"not an xls" * 100, "items.xls", extensions=(".xls",))
    assert (exc.value.status, exc.value.code) == (422, "file_encoding")


def test_xls_upload_and_problem_file(owner: ErpUser, bg_kind: None):  # noqa: F811
    owner.ready()
    batch_id = _upload(owner, FIXTURE.read_bytes(), "items.xls")
    batch = _batch(owner, batch_id)
    assert batch["encoding"] == "xls"
    assert batch["template_id"] == "test_bg@1"
    assert batch["mapping"] == {"code": 0, "qty": 1, "due": 2}
    assert batch["summary"] == {"ok": 3, "warning": 0, "error": 0, "existing": 0}

    owner.ok(owner.post(f"{BATCHES}/{batch_id}/params", {"params": {"min_qty": 2}}))
    res = owner.get(f"{BATCHES}/{batch_id}/problems")
    assert res.status_code == 200
    assert res.headers["content-type"] == service.XLSX_MEDIA_TYPE
    assert (
        "items_" in res.headers["content-disposition"]
        and ".xlsx" in res.headers["content-disposition"]
    )
    wb = load_workbook(io.BytesIO(res.content))
    assert wb.sheetnames == ["問題清單", "_fields"]
    hidden = wb["_fields"]
    assert [c.value for c in hidden[1]] == ["code", "qty", "due"]
    assert hidden["A2"].value == "test_bg@1"
    ws = wb["問題清單"]
    assert ws.cell(row=3, column=4).value == "數量少於最小數量"
    assert ws.cell(row=3, column=2).fill.fgColor.rgb.endswith(service.PROBLEM_FILL)


# --- 範本與說明頁 ----------------------------------------------------------------------


def test_template_kind_mismatch(owner: ErpUser, bg_kind: None):  # noqa: F811
    owner.ready()
    rows: list[list[Any]] = [["商品編號", "數量"], ["A1", 3]]
    other = _xlsx(rows, fields=[["code", "qty"], ["test_other@1"]])
    assert error(owner.post(UPLOAD, _body(other, "a.xlsx"))) == (422, "template_kind_mismatch")
    res = owner.post(UPLOAD, _body(other, "a.xlsx"))
    assert res.json()["error"]["message"] == "這是「測試其他範本」的範本，請到對應的步驟上傳"

    unknown = _xlsx(rows, fields=[["code", "qty"], ["nobody@1"]])
    res = owner.post(UPLOAD, _body(unknown, "a.xlsx"))
    assert error(res) == (422, "template_kind_mismatch")
    assert res.json()["error"]["message"] == "這不是這一步的範本"

    ok = _xlsx(rows, fields=[["code", "qty"], ["test_bg@1"]])
    batch = _batch(owner, _upload(owner, ok, "a.xlsx"))
    assert batch["template_id"] == "test_bg@1"
    assert batch["status"] == "checked"

    # 沒有範本種類的 _fields（舊範本）與一般檔案照舊
    plain = _xlsx(rows, fields=[["code", "qty"]])
    assert _batch(owner, _upload(owner, plain, "a.xlsx"))["template_id"] is None


def test_template_kind_mismatch_on_kind_without_prefix(owner: ErpUser, bg_kind: None):  # noqa: F811
    _register(template_id_prefix=None)
    owner.ready()
    data = _xlsx([["商品編號", "數量"], ["A1", 3]], fields=[["code", "qty"], ["test_other@1"]])
    assert error(owner.post(UPLOAD, _body(data, "a.xlsx"))) == (422, "template_kind_mismatch")


def test_info_sheets_allowed_only_with_fields(owner: ErpUser, bg_kind: None):  # noqa: F811
    rows: list[list[Any]] = [["商品編號", "數量"], ["A1", 3]]
    fields = [["code", "qty"], ["test_bg@1"]]
    data = _xlsx(rows, fields=fields, before=("說明",), after=("範例",))
    table = reader.read_table(data, "a.xlsx")
    assert table.rows == [["商品編號", "數量"], ["A1", "3"]]

    for bad in (
        _xlsx(rows, before=("說明",)),
        _xlsx(rows, fields=fields, after=("備註",)),
    ):
        with pytest.raises(Problem) as exc:
            reader.read_table(bad, "a.xlsx")
        assert (exc.value.status, exc.value.code) == (422, "file_structure")

    owner.ready()
    batch = _batch(owner, _upload(owner, data, "a.xlsx"))
    assert batch["summary"]["ok"] == 1


# --- 列舉名稱、合計列、匯入選項、部分匯入 ----------------------------------------------


def test_enum_label_matches(owner: ErpUser, bg_kind: None, prod_engine: Engine):  # noqa: F811
    owner.ready()
    data = _csv(
        [["商品編號", "數量", "單位"], ["A1", "1", "箱"], ["A2", "1", "pcs"], ["A3", "1", "盒"]]
    )
    batch_id = _upload(owner, data)
    batch = _batch(owner, batch_id)
    assert _rows(batch)[4]["code"] == "enum_unmapped"
    with Session(prod_engine) as db:
        found = db.exec(select(ImpRowRow).where(ImpRowRow.batch_id == uuid.UUID(batch_id)))
        stored = {r.row_no: r.values for r in found}
    assert stored[2]["unit"] == "box" and stored[3]["unit"] == "pcs"


def test_total_row_skipped(owner: ErpUser, bg_kind: None):  # noqa: F811
    owner.ready()
    data = _csv(
        [
            ["商品編號", "數量"],
            ["A1", "3"],
            ["", "5"],
            ["A2", "2"],
            ["", "10"],
        ]
    )
    batch_id = _upload(owner, data)
    batch = _batch(owner, batch_id)
    rows = _rows(batch)
    assert rows[5]["level"] == "warning"
    assert rows[5]["code"] == "total_row_skipped"
    assert rows[5]["skipped"] is True
    assert rows[5]["message"]
    assert rows[3]["code"] == "required_missing" and rows[3]["skipped"] is False
    assert batch["summary"] == {"ok": 2, "warning": 0, "error": 1, "existing": 0}

    # 使用者取消略過後，重新檢查不再自動略過
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/skip", {"rows": [5], "skip": False}))
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/recheck"))
    rows = _rows(_batch(owner, batch_id))
    assert rows[5]["code"] == "total_row_skipped" and rows[5]["skipped"] is False


def test_params_update_reruns_precheck(owner: ErpUser, bg_kind: None):  # noqa: F811
    owner.ready()
    data = _csv([["商品編號", "數量"], ["A1", "3"], ["A2", "1"]])
    batch_id = _upload(owner, data)
    assert _batch(owner, batch_id)["summary"]["ok"] == 2

    owner.ok(owner.post(f"{BATCHES}/{batch_id}/params", {"params": {"min_qty": 2}}))
    batch = _batch(owner, batch_id)
    assert batch["params"] == {"min_qty": 2}
    assert batch["summary"] == {"ok": 1, "warning": 1, "error": 0, "existing": 0}
    assert _rows(batch)[3]["code"] == "below_min"

    for bad in ({"params": {"min_qty": -1}}, {"params": {"other": 1}}, {"params": 3}, {}):
        assert error(owner.post(f"{BATCHES}/{batch_id}/params", bad)) == (422, "payload_invalid")
    assert _batch(owner, batch_id)["params"] == {"min_qty": 2}


def test_params_only_for_editable_kinds(owner: ErpUser, bg_kind: None):  # noqa: F811
    kinds.register_kind(
        dataclasses.replace(TEST_KIND, kind="test_plain", params_editable=False, background=False)
    )
    declared = {cmd.action for _m, cmd in commands.all_commands()}
    assert {"import.test_bg.params", "import.test_bg.commit"} <= declared
    assert "import.test_plain.confirm" in declared
    assert not {"import.test_plain.params", "import.test_plain.commit"} & declared
    commit = commands.get("import.test_bg.commit")
    assert (commit.kind, commit.allow_system, commit.label) == (
        "system",
        True,
        "背景寫入匯入檔：測試背景匯入",
    )
    assert commands.get("import.test_bg.params").label == "修改匯入選項：測試背景匯入"

    owner.ready()
    res = owner.post(
        "/api/v1/imports/test_plain/upload",
        _body(_csv([["商品編號", "數量"], ["A1", "3"]]), "a.csv"),
    )
    batch_id = res.json()["result"]
    res = owner.post(f"{BATCHES}/{batch_id}/params", {"params": {"min_qty": 2}})
    assert error(res) == (404, "not_available_in_production")


def test_partial_disallowed(owner: ErpUser, bg_kind: None):  # noqa: F811
    _register(allow_partial=False)
    owner.ready()
    data = _csv([["商品編號", "數量"], ["A1", "3"], ["A2", "-1"], ["A3", "1"]])
    batch_id = _upload(owner, data)
    batch = _batch(owner, batch_id)
    assert batch["allow_partial"] is False
    res = owner.post(f"{BATCHES}/{batch_id}/skip", {"rows": [3], "skip": True})
    assert error(res) == (409, "import_unresolved")
    assert res.json()["error"]["message"] == "這一類資料不能只匯入部分列，請修正檔案後重新上傳"
    # 略過沒有問題的列照樣可以
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/skip", {"rows": [4], "skip": True}))
    assert error(owner.post(f"{BATCHES}/{batch_id}/confirm")) == (409, "import_unresolved")


# --- 背景寫入 --------------------------------------------------------------------------


def test_background_commit_all_or_nothing(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    owner.ready()
    header = ["商品編號", "數量"]
    rows = [[f"C{n:04d}", "1"] for n in range(1, 1001)]
    bad = [*rows]
    # 檔案的第 900 列（第 1 列是表頭）
    bad[898] = ["BOOM", "1"]
    batch_id = _upload(owner, _csv([header, *bad]))

    res = owner.post(f"{BATCHES}/{batch_id}/confirm")
    assert res.status_code == 200, res.text
    assert res.json()["result"] == batch_id
    batch = _batch(owner, batch_id)
    assert batch["status"] == "committing"
    # 寫入中不能再改
    assert error(owner.post(f"{BATCHES}/{batch_id}/recheck")) == (409, "import_committing")

    assert _run_jobs(erp_app) == 1
    assert _items(prod_engine) == 0
    batch = _batch(owner, batch_id)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["row_no"] == 900
    assert batch["commit_error"]["code"] == "boom"
    assert _audits(prod_engine, "import.test_bg.commit") == []
    with prod_engine.connect() as conn:
        job = conn.execute(
            text("SELECT status, dedup_key FROM bg_job WHERE kind = :k"),
            {"k": service.COMMIT_JOB},
        ).one()
    assert (job.status, job.dedup_key) == ("done", None)

    # 修正後重新上傳確認
    fixed = _upload(owner, _csv([header, *rows]), "fixed.csv")
    owner.ok(owner.post(f"{BATCHES}/{fixed}/confirm"))
    assert _run_jobs(erp_app) == 1
    assert _items(prod_engine) == 1000
    batch = _batch(owner, fixed)
    assert batch["status"] == "committed"
    assert batch["commit_error"] is None
    with prod_engine.connect() as conn:
        refs = conn.execute(
            text("SELECT count(*) FROM imp_row WHERE batch_id = :b AND created_ref IS NOT NULL"),
            {"b": fixed},
        ).scalar_one()
        file_data = conn.execute(
            text("SELECT file_data FROM imp_batch WHERE id = :b"), {"b": fixed}
        ).scalar_one()
    assert refs == 1000
    assert file_data is None
    audits = _audits(prod_engine, "import.test_bg.commit")
    assert len(audits) == 1
    assert audits[0].actor_kind == "system"
    assert audits[0].on_behalf_of_account_id == owner.account_id

    # retain_rows：確認超過 7 天的列保留（created_ref 可以追溯）
    with Session(prod_engine) as db:
        service.purge_expired(db, clock.utcnow() + timedelta(days=8))
        db.commit()
    with prod_engine.connect() as conn:
        kept = conn.execute(
            text("SELECT count(*) FROM imp_row WHERE batch_id = :b"), {"b": fixed}
        ).scalar_one()
    assert kept == 1000


def test_failed_batch_recheck_and_confirm_again(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    owner.ready()
    batch_id = _upload(owner, _csv([["商品編號", "數量"], ["A1", "1"], ["A2", "2"]]))
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/confirm"))
    STATE["warn_code"] = "A2"
    assert _run_jobs(erp_app) == 1
    batch = _batch(owner, batch_id)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "batch_changed"
    assert batch["commit_error"]["row_no"] is None
    assert batch["commit_error"]["params"]["summary"]["warning"] == 1
    assert error(owner.post(f"{BATCHES}/{batch_id}/confirm")) == (409, "import_failed")

    owner.ok(owner.post(f"{BATCHES}/{batch_id}/recheck"))
    batch = _batch(owner, batch_id)
    assert (batch["status"], batch["commit_error"]) == ("checked", None)
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/confirm"))
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, batch_id)["status"] == "committed"
    assert _items(prod_engine) == 2


def test_background_commit_rechecks(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    company = owner.ready()
    data = _csv([["商品編號", "數量"], ["A1", "1"], ["A2", "2"]])

    # 確認後、執行前改變外部條件
    first = _upload(owner, data)
    owner.ok(owner.post(f"{BATCHES}/{first}/confirm"))
    STATE["warn_code"] = "A1"
    assert _run_jobs(erp_app) == 1
    batch = _batch(owner, first)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "batch_changed"
    STATE["warn_code"] = None

    # 確認的人在執行前被移出公司
    clerk = ErpUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, company, "warehouse")
    second = _upload(clerk, data, "second.csv")
    clerk.ok(clerk.post(f"{BATCHES}/{second}/confirm"))
    with prod_engine.begin() as conn:
        for table in ("membership_role", "membership"):
            conn.execute(
                text(f"DELETE FROM {table} WHERE company_id = :c AND account_id = :a"),
                {"c": company, "a": clerk.account_id},
            )
    assert _run_jobs(erp_app) == 1
    batch = _batch(owner, second)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "permission_denied"

    # 確認的人還在公司、但角色已經沒有這項權限
    sales = ErpUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "warehouse")
    third = _upload(sales, data, "third.csv")
    sales.ok(sales.post(f"{BATCHES}/{third}/confirm"))
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE membership_role SET role = 'sales' "
                "WHERE company_id = :c AND account_id = :a"
            ),
            {"c": company, "a": sales.account_id},
        )
    assert _run_jobs(erp_app) == 1
    batch = _batch(owner, third)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "permission_denied"
    assert _items(prod_engine) == 0


def test_background_commit_rate_limit_retries(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    owner.ready()
    batch_id = _upload(owner, _csv([["商品編號", "數量"], ["A1", "1"]]))
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/confirm"))

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise Problem(429, "rate_limit", "忙碌中")

    monkeypatch.setattr(jobs.JobContext, "run_system", busy)
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, batch_id)["status"] == "committing"
    with erp_app.app.state.engine.connect() as conn:  # type: ignore[attr-defined]
        job = conn.execute(
            text("SELECT status, attempts FROM bg_job WHERE kind = :k"),
            {"k": service.COMMIT_JOB},
        ).one()
    assert (job.status, job.attempts) == ("failed", 1)


def test_sync_kinds_unchanged(owner: ErpUser, bg_kind: None, prod_engine: Engine):  # noqa: F811
    _register(background=False)
    owner.ready()
    batch_id = _upload(owner, _csv([["商品編號", "數量"], ["A1", "1"]]))
    res = owner.post(f"{BATCHES}/{batch_id}/confirm")
    assert res.status_code == 200
    assert res.json()["result"] == batch_id
    assert _batch(owner, batch_id)["status"] == "committed"
    assert _items(prod_engine) == 1


# --- 修正第 1 輪：中斷的背景寫入、已確認的批次不過期、讀取的模組閘 -------------------------


def _kill_commit_job(engine: Engine) -> None:
    """模擬工作程序在最後一次執行中當掉：執行中、租期已過、次數用完。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE bg_job SET status = 'running', attempts = max_attempts, "
                "locked_by = 'gone', locked_until = now() - interval '1 minute' "
                "WHERE kind = :k AND status = 'queued'"
            ),
            {"k": service.COMMIT_JOB},
        )


def _job_ctx(app: TestClient) -> jobs.JobContext:
    now = clock.utcnow()
    return jobs.JobContext(
        engine=app.app.state.engine,  # type: ignore[attr-defined]
        settings=app.app.state.settings,  # type: ignore[attr-defined]
        job=jobs.JobRow(id=0, kind=service.SWEEP_JOB, payload={}, run_after=now, created_at=now),
        now=now,
    )


def test_dead_commit_job_recoverable(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    owner.ready()
    data = _csv([["商品編號", "數量"], ["A1", "1"]])

    # recheck：沒有工作會再執行的 committing 批次視同 failed
    first = _upload(owner, data)
    owner.ok(owner.post(f"{BATCHES}/{first}/confirm"))
    _kill_commit_job(prod_engine)
    # 租期過了、次數用完：取工作時標成 dead，handler 沒有執行
    assert _run_jobs(erp_app) == 0
    with prod_engine.connect() as conn:
        status = conn.execute(
            text("SELECT status FROM bg_job WHERE kind = :k"), {"k": service.COMMIT_JOB}
        ).scalar_one()
    assert status == "dead"
    assert _batch(owner, first)["status"] == "committing"
    owner.ok(owner.post(f"{BATCHES}/{first}/recheck"))
    assert _batch(owner, first)["status"] == "checked"
    owner.ok(owner.post(f"{BATCHES}/{first}/confirm"))
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, first)["status"] == "committed"
    assert _items(prod_engine) == 1

    # 週期清理：標成 failed，之後照樣可以重新檢查再確認
    second = _upload(owner, data, "second.csv")
    owner.ok(owner.post(f"{BATCHES}/{second}/confirm"))
    # 工作還在排隊（還會執行）時不動
    assert service.sweep_stalled(_job_ctx(erp_app)) == 0
    assert error(owner.post(f"{BATCHES}/{second}/recheck")) == (409, "import_committing")
    _kill_commit_job(prod_engine)
    assert _run_jobs(erp_app) == 0
    # 剛確認的批次（一個租期內）先不清
    assert service.sweep_stalled(_job_ctx(erp_app)) == 0
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE imp_batch SET updated_at = now() - interval '1 hour' WHERE id = :b"),
            {"b": second},
        )
    assert service.sweep_stalled(_job_ctx(erp_app)) == 1
    batch = _batch(owner, second)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "import_commit_aborted"
    owner.ok(owner.post(f"{BATCHES}/{second}/recheck"))
    owner.ok(owner.post(f"{BATCHES}/{second}/confirm"))
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, second)["status"] == "committed"
    assert _items(prod_engine) == 2
    assert service.SWEEP_JOB in jobs.scheduled_kinds()


def test_live_job_check_uses_dedup_index(prod_engine: Engine):
    """T2 n-1：「這個批次還有會執行的工作」以公司與 dedup_key（`commit:{批次}`）找，走公司的索引
    （`bg_job_company_dedup_idx` 或狀態索引，由規劃器決定），不再以 payload 比對、掃全部的匯入
    工作歷史。"""
    sql = text("EXPLAIN SELECT 1 FROM imp_batch b WHERE b.id = :batch AND NOT " + service._LIVE_JOB)
    with prod_engine.connect() as conn:
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            conn.execute(
                sql, {"batch": uuid.uuid4(), "kind": service.COMMIT_JOB, "now": clock.utcnow()}
            ).scalars()
        )
    bg_job = [line for line in plan.splitlines() if " on bg_job " in line]
    assert bg_job and all("Index" in line for line in bg_job), plan
    assert "payload" not in plan and "dedup_key" in plan, plan


def test_committing_batch_not_expired_or_purged(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    owner.ready()
    data = _csv([["商品編號", "數量"], ["A1", "1"]])
    pending = _upload(owner, data)
    confirmed = _upload(owner, data, "confirmed.csv")
    owner.ok(owner.post(f"{BATCHES}/{confirmed}/confirm"))
    later = clock.utcnow() + timedelta(days=8)
    with Session(prod_engine) as db:
        batch = db.get(ImpBatchRow, uuid.UUID(confirmed))
        assert batch is not None and batch.status == "committing"
        assert not service._expired(batch, later)
        unconfirmed = db.get(ImpBatchRow, uuid.UUID(pending))
        assert unconfirmed is not None and service._expired(unconfirmed, later)
        assert service.purge_expired(db, later) == 1
        db.commit()
    with prod_engine.connect() as conn:
        left = conn.execute(text("SELECT id::text FROM imp_batch")).scalars().all()
        rows = conn.execute(
            text("SELECT count(*) FROM imp_row WHERE batch_id = :b"), {"b": confirmed}
        ).scalar_one()
    assert left == [confirmed] and rows == 1
    # 工作晚了照樣寫入
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, confirmed)["status"] == "committed"


def test_read_gate_fails_closed(owner: ErpUser, bg_kind: None):  # noqa: F811
    with pytest.raises(ValueError, match="不是正式模式的模組或平台功能"):
        kinds.register_kind(dataclasses.replace(TEST_KIND, kind="test_typo", module="inventroy"))

    # 未知的模組（繞過登記檢查）、沒有啟用的業務模組：403；平台功能略過
    unknown = dataclasses.replace(TEST_KIND, module="inventroy")
    no_modules: list[str] = []
    for k, enabled in ((unknown, no_modules), (TEST_KIND, ["sales"])):
        with pytest.raises(Problem) as exc:
            kinds.read_gate(k, enabled)
        assert (exc.value.status, exc.value.code) == (403, "module_disabled")
    kinds.read_gate(TEST_KIND, ["inventory"])
    platform = dataclasses.replace(TEST_KIND, kind="test_platform", module="migration")
    kinds.read_gate(platform, [])

    # 平台功能的種類：公司啟用的模組裡沒有它，讀取路由照樣可用
    kinds.register_kind(platform)
    company = owner.ready()
    with Session(owner.engine) as db:
        ws = db.get(WorkspaceRow, uuid.UUID(company))
        assert ws is not None and "migration" not in ws.modules
    info = owner.ok(owner.get("/api/v1/imports/test_platform/info"))
    assert info["kind"] == "test_platform"


# --- 與限制介面（Task 1）的整合 --------------------------------------------------------


def test_platform_kind_writes_pass_module_gate(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    """平台功能（`migration`）的匯入：寫入路由（上傳、確認）與背景寫入都不經過模組閘
    （preflight R-1，與讀取路由的 `read_gate` 一致），也不受方案模組限制。"""
    platform = dataclasses.replace(
        TEST_KIND, kind="test_mig", module="migration", template_id_prefix="test_mig@"
    )
    kinds.register_kind(platform)
    owner.ready()
    res = owner.post(
        "/api/v1/imports/test_mig/upload", _body(_csv([["商品編號", "數量"], ["M1", "2"]]), "m.csv")
    )
    assert res.status_code == 200, res.text
    batch_id = res.json()["result"]
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/recheck"))
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/confirm"))
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, batch_id)["status"] == "committed"
    assert _items(prod_engine) == 1


def test_background_commit_deferred_while_read_only(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    """背景寫入（系統命令 `import.*.commit`）不在唯讀放行清單：唯讀期間工作延後 1 小時、
    不計次數、批次維持寫入中；恢復可寫之後照常寫入。重新檢查在唯讀時放行。"""
    from tests.launch.helpers import clear_limits, set_limits

    commit = commands.get(kinds.action(KIND, "commit"))
    assert commit.allow_system and not commit.allowed_when_read_only
    assert commands.get(kinds.action(KIND, "recheck")).allowed_when_read_only

    company = owner.ready()
    batch_id = _upload(owner, _csv([["商品編號", "數量"], ["A1", "1"], ["A2", "2"]]))
    owner.ok(owner.post(f"{BATCHES}/{batch_id}/confirm"))

    set_limits(company, write_allowed=False, read_only_reason="past_due")
    assert _run_jobs(erp_app) == 1
    with prod_engine.connect() as conn:
        job = conn.execute(
            text("SELECT id, status, attempts, last_error FROM bg_job WHERE kind = :k"),
            {"k": service.COMMIT_JOB},
        ).one()
    assert (job.status, job.attempts, job.last_error) == ("queued", 0, None)
    assert _batch(owner, batch_id)["status"] == "committing"
    assert _items(prod_engine) == 0

    clear_limits(company)
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET run_after = now() - interval '1 s' WHERE id = :id"),
            {"id": job.id},
        )
    assert _run_jobs(erp_app) == 1
    assert _batch(owner, batch_id)["status"] == "committed"
    assert _items(prod_engine) == 2


def test_upload_replay_while_read_only(
    owner: ErpUser,  # noqa: F811
    bg_kind: None,
):
    """上傳（鎖外先做準備工作的命令）的重送：唯讀或降級之後以同一個 Idempotency-Key 重送，
    拿到原本的結果（重送不寫入，preflight R-3）；新的上傳照樣被擋（修正第 1 輪 I-1）。"""
    from tests.launch.helpers import set_limits

    company = owner.ready()
    body = _body(_csv([["商品編號", "數量"], ["A1", "1"]]), "items.csv")
    first = owner.post(UPLOAD, body, key="upload-replay-0001")
    assert first.status_code == 200, first.text

    set_limits(company, write_allowed=False, read_only_reason="trial_expired")
    again = owner.post(UPLOAD, body, key="upload-replay-0001")
    assert again.status_code == 200, again.text
    assert again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]
    assert error(owner.post(UPLOAD, body, key="upload-replay-0002")) == (403, "read_only")

    # 降級（方案不含這個模組）之後的重送也一樣
    set_limits(company, modules=["sales", "crm"])
    again = owner.post(UPLOAD, body, key="upload-replay-0001")
    assert again.status_code == 200, again.text
    assert again.json()["replayed"] is True
    assert error(owner.post(UPLOAD, body, key="upload-replay-0003")) == (403, "plan_module")
