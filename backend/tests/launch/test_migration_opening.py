"""搬遷的期初庫存與期初應收應付（細部設計 §5.3.2 第 5–7 項）。

情境：開帳日 2027-01-01；已匯入商品 `A-1001`（批號管理）、`B-2001`、組合 `SET-1`；倉庫 `WH01`
總倉（建立公司時的）、`W2` 中山店；客戶 `C-OLD-17`、`C-OLD-19`，供應商 `S-OLD-3`。
上傳、預檢與確認走 HTTP（`/api/v1/imports/{kind}/…`），寫入是背景工作 `fileimport.commit`。
"""

import csv
import io
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory import doc_lines
from src.platform.fileimport import service
from tests.erp.accounting.helpers import OPENING_ITEMS, AccUser
from tests.erp.conftest import erp_app  # noqa: F401
from tests.erp.helpers import ErpUser
from tests.job_helpers import run_due_once
from tests.launch.helpers import clear_limits, set_limits
from tests.prod_helpers import TAX_IDS, error

OPENING_DAY = "2027-01-01"
STOCK = "migration.opening_stock"
RECEIVABLE = "migration.receivable"
PAYABLE = "migration.payable"
VOID = "/api/v1/migration/void-opening-batch"
STOCK_HEADER = ["倉庫代號", "商品編號", "批號", "有效期限", "數量", "單位成本"]
ITEM_HEADER = ["商品編號", "品名", "商品型態", "庫存單位", "批號管理"]
OPEN_HEADER = ["客戶編號", "原單據號碼", "單據日期", "到期日", "原金額", "未收金額", "發票號碼"]
PAY_HEADER = ["供應商編號", "原單據號碼", "單據日期", "到期日", "原金額", "未付金額", "發票號碼"]


def _csv(rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _upload(user: ErpUser, kind: str, rows: list[list[Any]], **params: Any) -> str:
    return user.upload_import(kind, _csv(rows), params, f"{kind}.csv")


def _try_upload(user: ErpUser, kind: str, rows: list[list[Any]], **params: Any) -> Any:
    import base64

    body = {
        "file_name": f"{kind}.csv",
        "content_base64": base64.b64encode(_csv(rows)).decode(),
        "params": params,
    }
    return user.post(f"/api/v1/imports/{kind}/upload", body)


def _rows(user: ErpUser, batch_id: str) -> dict[int, dict[str, Any]]:
    """列號 → 列（只列有狀況的列）。"""
    return {r["row_no"]: r for r in user.import_batch(batch_id)["rows"]}


def _run(app: TestClient) -> int:
    settings: Settings = app.app.state.settings  # type: ignore[attr-defined]
    engine: Engine = app.app.state.engine  # type: ignore[attr-defined]
    return run_due_once(engine, settings, service.COMMIT_JOB)


def _commit(user: ErpUser, app: TestClient, batch_id: str) -> dict[str, Any]:
    user.ok(user.import_verb(batch_id, "confirm"))
    assert _run(app) == 1
    return user.import_batch(batch_id)


def _query(engine: Engine, sql: str, **params: Any) -> list[Any]:
    with engine.connect() as conn:
        return list(conn.execute(text(sql), params).all())


def _docs(engine: Engine, batch_id: str) -> list[Any]:
    return _query(
        engine,
        "SELECT id, doc_no, doc_date, status, source_kind, source_id FROM inv_opening "
        "WHERE source_id = :b ORDER BY doc_no",
        b=batch_id,
    )


def _stock_step(user: ErpUser) -> dict[str, Any]:
    steps = user.ok(user.get("/api/v1/migration/status"))["steps"]
    return next(st for st in steps if st["key"] == STOCK)


@pytest.fixture
def acc(erp_app: TestClient, prod_engine: Engine) -> AccUser:  # noqa: F811
    """建立好情境（見模組說明）的 owner。"""
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    user.set_opening(OPENING_DAY)
    for kind, rows in (
        ("migration.warehouse", [["倉庫代號", "倉庫名稱", "倉庫類型"], ["W2", "中山店", "門市"]]),
        (
            "migration.item",
            [
                ITEM_HEADER,
                ["A-1001", "有機紅茶", "", "瓶", "是"],
                ["B-2001", "手工皂", "", "個", ""],
                ["SET-1", "紅茶禮盒", "組合商品", "組", ""],
            ],
        ),
        (
            "migration.customer",
            [["客戶編號", "客戶名稱"], ["C-OLD-17", "好客商行"], ["C-OLD-19", "大同餐廳"]],
        ),
        ("migration.supplier", [["供應商編號", "供應商名稱"], ["S-OLD-3", "茶葉行"]]),
    ):
        batch = _commit(user, erp_app, _upload(user, kind, rows))
        assert batch["status"] == "committed", batch
    return user


# --- 期初庫存 ---------------------------------------------------------------------------


def test_opening_stock_per_warehouse_docs(acc: AccUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "期初", "2027/06/30", "120", "30"],
        ["WH01", "B-2001", "", "", "50", "12.5"],
        ["W2", "B-2001", "", "", "20", "13"],
        ["W2", "A-1001", "L2", "", "10", "31.255"],
    ]
    batch_id = _upload(acc, STOCK, rows)
    by_row = _rows(acc, batch_id)
    assert {n: (r["level"], r["code"]) for n, r in by_row.items()} == {
        5: ("warning", "cost_rounded")
    }
    assert by_row[5]["message"] == "『單位成本』31.255 元超過 2 位小數，會四捨五入成 31.26 元"
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "committed", batch["commit_error"]
    assert batch["result"] == {"created": 4, "docs": 2, "skipped": 0}

    found = _docs(prod_engine, batch_id)
    assert len(found) == 2
    for doc in found:
        assert doc.doc_no.startswith("OB-202701-")
        assert doc.source_kind == "migration_batch"
        assert str(doc.source_id) == batch_id
        assert doc.doc_date.isoformat() == OPENING_DAY
        assert doc.status == "posted"
    # 每列的 created_ref 是它所在倉庫的期初開帳單
    refs = _query(
        prod_engine,
        "SELECT r.row_no, w.code FROM imp_row r "
        "JOIN inv_opening_line l ON l.doc_id = r.created_ref "
        "JOIN inv_warehouse w ON w.id = l.warehouse_id WHERE r.batch_id = :b "
        "GROUP BY r.row_no, w.code ORDER BY r.row_no",
        b=batch_id,
    )
    assert [(r.row_no, r.code) for r in refs] == [(2, "WH01"), (3, "WH01"), (4, "W2"), (5, "W2")]
    # 單位成本 round_half_up(元 × 100)：31.255 元 → 3126 分
    expected = 120 * 3000 + 50 * 1250 + 20 * 1300 + 10 * 3126
    with Session(prod_engine) as db:
        assert inventory_api.opening_value(db, uuid.UUID(acc.company_id)) == {"goods": expected}
    status = acc.ok(acc.get("/api/v1/migration/status"))
    assert status["opening_status"] == "in_progress"


def test_opening_stock_rules_and_messages(acc: AccUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "", "", "5", "30"],  # 2 lot_required
        ["", "B-2001", "", "", "5", "10"],  # 3 空白 → 總倉
        ["W2", "SET-1", "", "", "1", "100"],  # 4 bundle_in_opening
        ["W2", "B-2001", "X1", "", "2", "10"],  # 5 lot_not_tracked（warning）
        ["W2", "A-1001", "L1", "2026/12/01", "3", "0"],  # 6 expiry_past（warning）
        ["W9", "B-2001", "", "", "1", "10"],  # 7 warehouse_missing
        ["WH01", "NOPE", "", "", "1", "10"],  # 8 item_missing
        ["W2", "A-1001", "L9", "", "1.5", "10"],  # 9 quantity_fraction
        ["W2", "A-1001", "L10", "", "0", "10"],  # 10 qty_invalid
        ["W2", "A-1001", "L11", "", "1", "0.001"],  # 11 unit_cost_zero（warning）
    ]
    batch_id = _upload(acc, STOCK, rows)
    by_row = _rows(acc, batch_id)
    got = {n: (r["level"], r["code"]) for n, r in by_row.items()}
    assert got == {
        2: ("error", "lot_required"),
        4: ("error", "bundle_in_opening"),
        5: ("warning", "lot_not_tracked"),
        6: ("warning", "expiry_past"),
        7: ("error", "warehouse_missing"),
        8: ("error", "item_missing"),
        9: ("error", "quantity_fraction"),
        10: ("error", "qty_invalid"),
        11: ("warning", "unit_cost_zero"),
    }
    assert by_row[2]["message"] == (
        "商品 A-1001 有批號管理，但『批號』是空的。請填批號；如果這批貨沒有批號，可以填『期初』。"
    )
    assert by_row[7]["message"] == "『倉庫代號』W9 不存在。目前的倉庫有：WH01 總倉、W2 中山店。"
    assert by_row[4]["message"] == (
        "商品 SET-1 是組合商品。組合商品沒有自己的庫存，請改填組成的單品"
    )
    assert by_row[6]["message"] == (
        "『有效期限』2026/12/01 早於開帳日 2027/01/01，這批貨在開帳時已經過期"
    )
    assert by_row[9]["message"] == "商品 A-1001 的數量不能有小數，『數量』是『1.5』"

    # 略過有問題的列後確認：空白倉庫寫入總倉，非批號商品的批號忽略
    errors = [n for n, r in by_row.items() if r["level"] == "error"]
    acc.ok(acc.import_verb(batch_id, "skip", {"rows": errors, "skip": True}))
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "committed", batch["commit_error"]
    lines = _query(
        prod_engine,
        "SELECT w.code, i.code AS item, l.lot_no FROM inv_opening_line l "
        "JOIN inv_opening d ON d.id = l.doc_id JOIN inv_warehouse w ON w.id = l.warehouse_id "
        "JOIN inv_item i ON i.id = l.item_id WHERE d.source_id = :b ORDER BY w.code, i.code",
        b=batch_id,
    )
    assert {(r.code, r.item, r.lot_no) for r in lines} == {
        ("WH01", "B-2001", None),
        ("W2", "B-2001", None),
        ("W2", "A-1001", "L1"),
        ("W2", "A-1001", "L11"),
    }


def test_opening_stock_requires_committed_items(acc: AccUser):
    pending = _upload(acc, "migration.item", [ITEM_HEADER, ["C-3001", "新品", "", "個", ""]])
    assert acc.import_batch(pending)["status"] == "checked"
    rows = [STOCK_HEADER, ["WH01", "c-3001", "", "", "1", "10"], ["WH01", "Z-1", "", "", "1", "1"]]
    by_row = _rows(acc, _upload(acc, STOCK, rows))
    assert (by_row[2]["level"], by_row[2]["code"]) == ("error", "item_not_committed")
    assert by_row[2]["message"] == (
        "商品 c-3001 在還沒確認匯入的商品檔裡。請先確認匯入商品，再上傳期初庫存"
    )
    assert by_row[3]["code"] == "item_missing"


def test_opening_kinds_reject_existing(acc: AccUser, erp_app: TestClient):  # noqa: F811
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "期初", "", "5", "30"],
        ["W2", "B-2001", "", "", "2", "9"],
    ]
    assert _commit(acc, erp_app, _upload(acc, STOCK, rows))["status"] == "committed"
    again = [
        STOCK_HEADER,
        ["wh01", "a-1001", "期初", "", "1", "30"],
        ["W2", "B-2001", "", "", "1", "9"],
        ["", "B-2001", "", "", "1", "9"],  # 4 空白是總倉：和第 5 列重複
        ["WH01", "b-2001", "", "", "1", "9"],
    ]
    by_row = _rows(acc, _upload(acc, STOCK, again))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "opening_exists",
        3: "opening_exists",
        4: "duplicate_in_file",
        5: "duplicate_in_file",
    }
    assert by_row[2]["message"] == (
        "倉庫 WH01 的商品 A-1001 批號 期初 已經有期初資料。期初單據要改請作廢重匯"
    )
    assert by_row[3]["message"] == "倉庫 W2 的商品 B-2001 已經有期初資料。期初單據要改請作廢重匯"
    assert by_row[4]["message"] == "『商品編號』B-2001 和第 5 列重複，請刪掉其中一列"
    res = _try_upload(acc, STOCK, again, existing_policy="update")
    assert error(res) == (422, "payload_invalid")
    res = _try_upload(acc, RECEIVABLE, [OPEN_HEADER], existing_policy="update")
    assert error(res) == (422, "payload_invalid")


def test_void_and_reimport_before_completion(
    acc: AccUser,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "期初", "", "5", "30"],
        ["W2", "B-2001", "", "", "2", "9"],
    ]
    batch_id = _upload(acc, STOCK, rows)
    assert _commit(acc, erp_app, batch_id)["status"] == "committed"
    assert len(_docs(prod_engine, batch_id)) == 2

    assert _stock_step(acc)["status"] == "done"
    res = acc.post(VOID, {"batch_id": batch_id})
    assert res.status_code == 200, res.text
    assert [d.status for d in _docs(prod_engine, batch_id)] == ["voided", "voided"]
    with Session(prod_engine) as db:
        assert inventory_api.opening_value(db, uuid.UUID(acc.company_id)) == {}
    # 批次記下作廢：批次輸出、精靈步驟（全部作廢 → todo）與一筆批次稽核紀錄
    result = acc.import_batch(batch_id)["result"]
    assert result["voided_docs"] == 2 and result["voided_at"]
    step = _stock_step(acc)
    assert step["status"] == "todo"
    assert [(b["id"], b["voided"]) for b in step["batches"]] == [(batch_id, True)]
    notes = _query(
        prod_engine,
        "SELECT changes FROM audit_log WHERE target_kind = 'imp_batch' "
        "AND target_id = :b AND changes ? 'voided_docs'",
        b=batch_id,
    )
    assert [n.changes["voided_docs"]["to"] for n in notes] == [2]
    assert error(acc.post(VOID, {"batch_id": batch_id})) == (409, "opening_voided")
    assert error(acc.post(VOID, {"batch_id": str(uuid.uuid4())})) == (404, "import_batch_missing")

    again = _upload(acc, STOCK, rows)
    assert _rows(acc, again) == {}
    assert _commit(acc, erp_app, again)["status"] == "committed"
    assert [d.status for d in _docs(prod_engine, again)] == ["posted", "posted"]
    step = _stock_step(acc)
    assert step["status"] == "done"
    assert [b["voided"] for b in step["batches"]] == [True, False]

    # 完成開帳後：不能作廢，也不能再上傳期初資料
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE mig_settings SET opening_status = 'completed' WHERE company_id = :c"),
            {"c": acc.company_id},
        )
    assert error(acc.post(VOID, {"batch_id": again})) == (409, "opening_completed")
    res = _try_upload(acc, STOCK, rows)
    assert error(res) == (409, "opening_completed")
    assert res.json()["error"]["message"] == "已經完成開帳，期初資料已鎖定。要修改請先『重新開帳』"
    assert error(_try_upload(acc, RECEIVABLE, [OPEN_HEADER])) == (409, "opening_completed")


def test_void_blocked_while_accounting_opening_posted(
    acc: AccUser,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    rows = [STOCK_HEADER, ["WH01", "B-2001", "", "", "2", "10"]]
    batch_id = _upload(acc, STOCK, rows)
    assert _commit(acc, erp_app, batch_id)["status"] == "committed"
    assert acc.save_opening([("cash", 1000, 0), ("3111", 0, 1000)]).status_code == 200
    res = acc.post_opening(suspense=True)
    assert res.status_code == 200, res.text
    res = acc.post(VOID, {"batch_id": batch_id})
    assert error(res) == (409, "opening_posted")
    assert [d.status for d in _docs(prod_engine, batch_id)] == ["posted"]

    # 開帳傳票已過帳時寫入期初庫存：整批失敗，記下會計的原因
    later = _upload(acc, STOCK, [STOCK_HEADER, ["W2", "B-2001", "", "", "1", "10"]])
    batch = _commit(acc, erp_app, later)
    assert batch["status"] == "failed"
    assert (batch["commit_error"]["code"], batch["commit_error"]["row_no"]) == ("opening_posted", 2)
    assert _docs(prod_engine, later) == []


# --- 期初應收應付 -----------------------------------------------------------------------


def test_receivables_import(acc: AccUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    rows = [
        OPEN_HEADER,
        ["C-OLD-17", "AB12345678", "2026/11/20", "2026/12/31", "52500", "31500", "AB12345678"],
        ["c-old-17", "AB12345679", "2026/12/05", "", "8400", "8400", ""],
        ["C-OLD-19", "OPENING", "2026/12/31", "", "12000", "12000", ""],
    ]
    batch_id = _upload(acc, RECEIVABLE, rows)
    assert _rows(acc, batch_id) == {}
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "committed", batch["commit_error"]
    assert batch["result"] == {"created": 3, "skipped": 0}
    items = acc.ok(acc.get(OPENING_ITEMS))["items"]
    got = sorted((i["doc_no"], i["original_amount"], i["open_amount"], i["side"]) for i in items)
    assert got == [
        ("AB12345678", 52500, 31500, "receivable"),
        ("AB12345679", 8400, 8400, "receivable"),
        ("OPENING", 12000, 12000, "receivable"),
    ]
    refs = _query(prod_engine, "SELECT created_ref FROM imp_row WHERE batch_id = :b", b=batch_id)
    assert {str(r.created_ref) for r in refs} == {i["id"] for i in items}

    bad = [
        OPEN_HEADER,
        ["C-OLD-17", "X-1", "2027/01/01", "", "100", "100", ""],  # 2 doc_after_opening
        ["C-OLD-17", "X-2", "2026/12/01", "", "100", "150", ""],  # 3 amount_invalid
        ["C-OLD-99", "X-3", "2026/12/01", "", "100", "100", ""],  # 4 party_missing
        ["C-OLD-17", "X-4", "2026/12/01", "", "100.5", "100", ""],  # 5 money_integer
        ["C-OLD-19", "opening", "2026/12/01", "", "100", "100", ""],  # 6 opening_exists
        ["C-OLD-19", "X-6", "2026/12/01", "2026/11/01", "100", "100", ""],  # 7 due_before_doc
        ["C-OLD-19", "X-7", "2026/12/01", "", "100", "100", ""],  # 8 和第 9 列重複
        ["c-old-19", "x-7", "2026/12/02", "", "100", "100", ""],  # 9
    ]
    by_row = _rows(acc, _upload(acc, RECEIVABLE, bad))
    got_codes = {n: (r["level"], r["code"]) for n, r in by_row.items()}
    assert got_codes == {
        2: ("error", "doc_after_opening"),
        3: ("error", "amount_invalid"),
        4: ("error", "party_missing"),
        5: ("error", "money_integer"),
        6: ("error", "opening_exists"),
        7: ("error", "due_before_doc"),
        8: ("error", "duplicate_in_file"),
        9: ("error", "duplicate_in_file"),
    }
    assert by_row[2]["message"] == (
        "單據日期 2027/01/01 不在開帳日 2027/01/01 之前；開帳日當天起的交易請在新系統做"
    )
    assert by_row[3]["message"] == (
        "『未收金額』是 150、『原金額』是 100：未結清的金額要大於 0，而且不能超過原金額"
    )
    assert by_row[4]["message"] == "『客戶編號』C-OLD-99 不在系統裡，請先匯入客戶"
    assert by_row[6]["message"] == (
        "客戶 C-OLD-19 的單據 opening 已經有期初資料。"
        "要改請到『期初餘額』修改或移除這筆期初未沖項目"
    )


def test_payables_import(acc: AccUser, erp_app: TestClient):  # noqa: F811
    rows = [
        PAY_HEADER,
        ["S-OLD-3", "CD23456789", "2026/12/10", "2027/02/10", "15750", "15750", "CD23456789"],
        ["S-OLD-3", "OPENING", "2026/12/31", "", "3300", "3300", ""],
    ]
    # 客戶編號不能當供應商用
    by_row = _rows(
        acc, _upload(acc, PAYABLE, [PAY_HEADER, ["C-OLD-17", "P1", "2026/12/01", "", "1", "1", ""]])
    )
    assert by_row[2]["code"] == "party_missing"
    assert by_row[2]["message"] == "『供應商編號』C-OLD-17 不在系統裡，請先匯入供應商"
    batch = _commit(acc, erp_app, _upload(acc, PAYABLE, rows))
    assert batch["status"] == "committed", batch["commit_error"]
    items = acc.ok(acc.get(OPENING_ITEMS))["items"]
    assert sorted((i["side"], i["doc_no"], i["open_amount"]) for i in items) == [
        ("payable", "CD23456789", 15750),
        ("payable", "OPENING", 3300),
    ]


def test_finance_kinds_disallow_partial(acc: AccUser):
    rows = [
        OPEN_HEADER,
        ["C-OLD-17", "A-1", "2026/12/01", "", "100", "100", ""],
        ["C-OLD-17", "A-2", "2027/01/05", "", "100", "100", ""],
    ]
    batch_id = _upload(acc, RECEIVABLE, rows)
    assert _rows(acc, batch_id)[3]["code"] == "doc_after_opening"
    res = acc.import_verb(batch_id, "skip", {"rows": [3], "skip": True})
    assert error(res) == (409, "import_unresolved")
    assert error(acc.import_verb(batch_id, "confirm")) == (409, "import_unresolved")


def test_receivable_after_opening_posted(acc: AccUser, erp_app: TestClient):  # noqa: F811
    rows = [OPEN_HEADER, ["C-OLD-17", "A-1", "2026/12/01", "", "100", "100", ""]]
    batch_id = _upload(acc, RECEIVABLE, rows)
    assert acc.save_opening([("cash", 1000, 0), ("3111", 0, 1000)]).status_code == 200
    res = acc.post_opening(suspense=True)
    assert res.status_code == 200, res.text
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "opening_posted"
    assert "請先沖回開帳傳票" in batch["commit_error"]["message"]
    assert acc.ok(acc.get(OPENING_ITEMS))["items"] == []


def test_receivables_need_accounting(acc: AccUser, prod_engine: Engine):
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": acc.company_id},
        )
    res = _try_upload(
        acc, RECEIVABLE, [OPEN_HEADER, ["C-OLD-17", "A", "2026/12/01", "", "1", "1", ""]]
    )
    assert error(res) == (409, "not_available_in_production")
    assert res.json()["error"]["message"] == "會計模組完成後開放"


def _engage_bookkeeper(engine: Engine, company: str, keeper: ErpUser) -> None:
    """雲端版的記帳士經由事務所委任取得公司的 bookkeeper 角色。"""
    with engine.begin() as conn:
        firm = conn.execute(
            text("INSERT INTO firm (name, created_by) VALUES ('事務所', :a) RETURNING id"),
            {"a": keeper.account_id},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO firm_member (firm_id, account_id, role, status, joined_at) "
                "VALUES (:f, :a, 'firm_owner', 'active', now())"
            ),
            {"f": firm, "a": keeper.account_id},
        )
        engagement = conn.execute(
            text(
                "INSERT INTO engagement (company_id, firm_id, status, initiated_by, activated_at)"
                " VALUES (:c, :f, 'active', 'company', now()) RETURNING id"
            ),
            {"c": company, "f": firm},
        ).scalar_one()
        conn.execute(
            text("INSERT INTO engagement_assignment (engagement_id, account_id) VALUES (:e, :a)"),
            {"e": engagement, "a": keeper.account_id},
        )
    keeper.company_id = company


def test_bookkeeper_can_import_receivables_not_stock(
    acc: AccUser,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    keeper = AccUser(erp_app.app, prod_engine, "keeper@example.com")
    _engage_bookkeeper(prod_engine, acc.company_id, keeper)
    rows = [OPEN_HEADER, ["C-OLD-17", "A-1", "2026/12/01", "", "100", "100", ""]]
    batch_id = _upload(keeper, RECEIVABLE, rows)
    assert _commit(keeper, erp_app, batch_id)["status"] == "committed"
    res = _try_upload(keeper, STOCK, [STOCK_HEADER, ["WH01", "B-2001", "", "", "1", "1"]])
    assert error(res) == (403, "permission_denied")


def test_total_row_unskipped_fails_commit(acc: AccUser, erp_app: TestClient):  # noqa: F811
    rows = [
        STOCK_HEADER,
        ["WH01", "B-2001", "", "", "2", "10"],
        ["", "", "", "", "2", "20"],
    ]
    batch_id = _upload(acc, STOCK, rows)
    assert _rows(acc, batch_id)[3]["code"] == "total_row_skipped"
    acc.ok(acc.import_verb(batch_id, "skip", {"rows": [3], "skip": False}))
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "failed"
    assert (batch["commit_error"]["code"], batch["commit_error"]["row_no"]) == ("total_row", 3)


# --- 修正第 1 輪 ------------------------------------------------------------------------


def test_lot_expiry_conflicts(acc: AccUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    first = _upload(acc, STOCK, [STOCK_HEADER, ["WH01", "A-1001", "L1", "2027/06/30", "5", "30"]])
    assert _commit(acc, erp_app, first)["status"] == "committed"
    assert acc.post(VOID, {"batch_id": first}).status_code == 200

    # 作廢後重匯：批號還在，檔案填了不同的有效期限 → error（不會默默沿用舊日期）
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "L1", "2027/09/30", "5", "30"],
        ["WH01", "A-1001", "L5", "2027/03/31", "1", "30"],
        ["W2", "A-1001", "l5", "2027/04/30", "1", "30"],
        ["W2", "A-1001", "L1", "", "1", "30"],
    ]
    by_row = _rows(acc, _upload(acc, STOCK, rows))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "lot_expiry_conflict",
        3: "lot_expiry_conflict",
        4: "lot_expiry_conflict",
    }
    assert by_row[2]["message"] == (
        "商品 A-1001 批號 L1 的『有效期限』是 2027/09/30，和系統裡已有的批號的 2027/06/30 不同。"
        "同一個批號只能有一個有效期限，批號建立後不能改有效期限。"
        "請把這一列的有效期限改成 2027/06/30 或清空，或改用其他批號"
    )
    assert by_row[4]["message"] == (
        "商品 A-1001 批號 l5 的『有效期限』是 2027/04/30，和第 3 列的 2027/03/31 不同。"
        "同一個批號只能有一個有效期限，請把兩列改成一致"
    )
    # 空白沿用既有批號的有效期限（第 5 列沒有問題），一致的日期可以匯入
    fixed = [
        STOCK_HEADER,
        ["WH01", "A-1001", "L1", "2027/06/30", "5", "30"],
        ["WH01", "A-1001", "L5", "2027/03/31", "1", "30"],
        ["W2", "A-1001", "l5", "2027/03/31", "1", "30"],
    ]
    batch_id = _upload(acc, STOCK, fixed)
    assert _rows(acc, batch_id) == {}
    assert _commit(acc, erp_app, batch_id)["status"] == "committed"
    lots = _query(
        prod_engine,
        "SELECT lot_no, expiry_date FROM inv_lot WHERE workspace_id = :c ORDER BY lot_no",
        c=acc.company_id,
    )
    assert [(r.lot_no, r.expiry_date.isoformat()) for r in lots] == [
        ("L1", "2027-06-30"),
        ("L5", "2027-03-31"),
    ]


def test_opening_stock_splits_large_warehouse(
    acc: AccUser,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(doc_lines, "LINES_MAX", 2)
    rows = [
        STOCK_HEADER,
        ["WH01", "A-1001", "L1", "", "1", "30"],
        ["WH01", "A-1001", "L2", "", "1", "30"],
        ["WH01", "B-2001", "", "", "1", "10"],
    ]
    batch_id = _upload(acc, STOCK, rows)
    batch = _commit(acc, erp_app, batch_id)
    assert batch["status"] == "committed", batch["commit_error"]
    assert batch["result"]["docs"] == 2
    docs = _docs(prod_engine, batch_id)
    assert [d.status for d in docs] == ["posted", "posted"]
    refs = _query(
        prod_engine,
        "SELECT row_no, created_ref FROM imp_row WHERE batch_id = :b ORDER BY row_no",
        b=batch_id,
    )
    first, second = (str(d.id) for d in docs)
    assert [str(r.created_ref) for r in refs] == [first, first, second]
    assert acc.post(VOID, {"batch_id": batch_id}).status_code == 200
    assert [d.status for d in _docs(prod_engine, batch_id)] == ["voided", "voided"]


def test_void_command_paths(acc: AccUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    rows = [STOCK_HEADER, ["WH01", "B-2001", "", "", "1", "10"]]
    batch_id = _upload(acc, STOCK, rows)
    # 還沒確認的批次
    assert error(acc.post(VOID, {"batch_id": batch_id})) == (409, "import_not_committed")
    assert _commit(acc, erp_app, batch_id)["status"] == "committed"
    # 不是期初庫存的批次
    receivable = _upload(
        acc, RECEIVABLE, [OPEN_HEADER, ["C-OLD-17", "A", "2026/12/01", "", "1", "1", ""]]
    )
    assert error(acc.post(VOID, {"batch_id": receivable})) == (404, "import_batch_missing")
    assert error(acc.post(VOID, {"batch_id": "x"})) == (404, "import_batch_missing")
    assert error(acc.post(VOID, {"batch": batch_id})) == (422, "payload_invalid")
    # 別家公司的批次
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    assert error(other.post(VOID, {"batch_id": batch_id})) == (404, "import_batch_missing")
    # 記帳士沒有 migration:inventory
    keeper = AccUser(erp_app.app, prod_engine, "keeper@example.com")
    _engage_bookkeeper(prod_engine, acc.company_id, keeper)
    assert error(keeper.post(VOID, {"batch_id": batch_id})) == (403, "permission_denied")
    # 公司唯讀
    set_limits(acc.company_id, write_allowed=False, read_only_reason="trial_expired")
    assert error(acc.post(VOID, {"batch_id": batch_id})) == (403, "read_only")
    clear_limits(acc.company_id)
    assert [d.status for d in _docs(prod_engine, batch_id)] == ["posted"]
    assert acc.post(VOID, {"batch_id": batch_id}).status_code == 200


def test_pending_items_count_only_rows_to_write(acc: AccUser):
    rows = [
        ITEM_HEADER,
        ["C-3001", "新品", "", "個", ""],
        ["C-3002", "", "", "個", ""],  # 品名空白：error，不會匯入
        ["C-3003", "略過的", "", "個", ""],
    ]
    pending = _upload(acc, "migration.item", rows)
    acc.ok(acc.import_verb(pending, "skip", {"rows": [4], "skip": True}))
    stock = [
        STOCK_HEADER,
        ["WH01", "C-3001", "", "", "1", "10"],
        ["WH01", "C-3002", "", "", "1", "10"],
        ["WH01", "C-3003", "", "", "1", "10"],
    ]
    by_row = _rows(acc, _upload(acc, STOCK, stock))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "item_not_committed",
        3: "item_missing",
        4: "item_missing",
    }
