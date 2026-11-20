"""搬遷的新增科目、科目期初餘額、開帳核對、完成與重新開帳、月結前置條件與新手引導步驟
（細部設計 §5.3.1、§5.3.2 第 8 項、§5.3.8）。

情境（`scene`）：同 Task 5（開帳日 2027-01-01；商品 `A-1001`、`B-2001`；倉庫 `WH01`、`W2`；
客戶 `C-OLD-17`、`C-OLD-19`，供應商 `S-OLD-3`），另外已寫入：
- 期初庫存 120,000 元（`WH01` 的 B-2001 60 個 × 1,000 元、`W2` 的 B-2001 50 個 × 1,200 元）；
- 期初應收 3 筆合計 39,900 元；期初應付 1 筆 15,750 元。
月結與成本結算的測試另用開帳日 2026-10-01 的公司（開帳月已經結束，才能結算）。
"""

import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp.accounting.closing import preconditions as closing_preconditions
from src.modules.erp.accounting.closing.month import lock as month_lock
from src.modules.erp.accounting.opening import service as acc_opening_service
from src.modules.erp.costing import api as costing_api
from src.modules.erp.costing.close import close as cost_close_fn
from src.modules.migration import accounts, completion, state
from tests.erp.accounting.helpers import ACCOUNTS, OPENING, AccUser, consume_all
from tests.erp.conftest import erp_app  # noqa: F401
from tests.erp.helpers import OPENINGS, erp_ctx
from tests.launch.test_migration_opening import (
    ITEM_HEADER,
    OPEN_HEADER,
    PAY_HEADER,
    STOCK_HEADER,
    _commit,
    _engage_bookkeeper,
    _rows,
    _run,
    _try_upload,
    _upload,
)
from tests.prod_helpers import error

STATUS = "/api/v1/migration/status"
RECON = "/api/v1/migration/reconciliation"
POST_OPENING = "/api/v1/migration/post-opening"
COMPLETE = "/api/v1/migration/complete"
REOPEN = "/api/v1/migration/reopen"
ACCOUNT = "migration.account"
BALANCE = "migration.account_balance"
ACCOUNT_HEADER = ["科目代碼", "科目名稱", "上層科目代碼"]
BALANCE_HEADER = ["科目代碼", "借方餘額", "貸方餘額"]
COSTING = "/api/v1/costing/periods"
CLOSING = "/api/v1/accounting/closing"
AUDIT = "/api/v1/company/audit"


def _commit_ok(user: AccUser, app: TestClient, kind: str, rows: list[list[Any]]) -> None:
    batch = _commit(user, app, _upload(user, kind, rows))
    assert batch["status"] == "committed", batch.get("commit_error")


def _status(user: AccUser) -> dict[str, Any]:
    return user.ok(user.get(STATUS))


def _recon(user: AccUser) -> dict[str, Any]:
    return user.ok(user.get(RECON))


def _complete(user: AccUser) -> Any:
    return user.post(COMPLETE, {}, record_version=_status(user)["opening_version"])


def _reopen(user: AccUser, reason: str = "期初庫存數量填錯") -> Any:
    return user.post(REOPEN, {"reason": reason}, record_version=_status(user)["opening_version"])


def _code(user: AccUser, role: str) -> str:
    return user.role_account(role)["code"]


def _balances(user: AccUser, *, retained: bool) -> list[list[Any]]:
    """現金 100,000、應收 39,900、存貨 120,000、應付 15,750；`retained` 時補累積盈虧讓借貸平衡。"""
    rows: list[list[Any]] = [
        BALANCE_HEADER,
        [_code(user, "cash"), "100000", ""],
        [_code(user, "ar"), "39900", ""],
        [_code(user, "inventory_goods"), "120000", ""],
        [_code(user, "ap"), "", "15750"],
    ]
    if retained:
        rows.append([_code(user, "retained_earnings"), "", "244150"])
    return rows


@pytest.fixture
def scene(erp_app: TestClient, prod_engine: Engine) -> AccUser:  # noqa: F811
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    user.set_opening("2027-01-01")
    for kind, rows in (
        ("migration.warehouse", [["倉庫代號", "倉庫名稱", "倉庫類型"], ["W2", "中山店", "門市"]]),
        (
            "migration.item",
            [
                ITEM_HEADER,
                ["A-1001", "有機紅茶", "", "瓶", "是"],
                ["B-2001", "手工皂", "", "個", ""],
            ],
        ),
        (
            "migration.customer",
            [["客戶編號", "客戶名稱"], ["C-OLD-17", "好客商行"], ["C-OLD-19", "大同餐廳"]],
        ),
        ("migration.supplier", [["供應商編號", "供應商名稱"], ["S-OLD-3", "茶葉行"]]),
        (
            "migration.opening_stock",
            [
                STOCK_HEADER,
                ["WH01", "B-2001", "", "", "60", "1000"],
                ["W2", "B-2001", "", "", "50", "1200"],
            ],
        ),
        (
            "migration.receivable",
            [
                OPEN_HEADER,
                ["C-OLD-17", "AB001", "2026/12/01", "2027/01/31", "21000", "21000", ""],
                ["C-OLD-17", "AB002", "2026/12/05", "2026/12/15", "8400", "8400", ""],
                ["C-OLD-19", "AB003", "2026/12/20", "", "12000", "10500", ""],
            ],
        ),
        (
            "migration.payable",
            [PAY_HEADER, ["S-OLD-3", "CD001", "2026/12/10", "2027/02/10", "15750", "15750", ""]],
        ),
    ):
        _commit_ok(user, erp_app, kind, rows)
    return user


# --- 新增科目 -------------------------------------------------------------------------------


def test_account_import_parent_order(scene: AccUser, erp_app: TestClient):  # noqa: F811
    rows = [
        ACCOUNT_HEADER,
        ["6125-01-01", "文具用品－紙張", "6125-01"],
        ["６１２５－０１", "文具用品", "6125"],  # 全形代碼以 normalize_code 比對
        ["6125-02", "影印", "6125"],
    ]
    batch_id = _upload(scene, ACCOUNT, rows)
    by_row = _rows(scene, batch_id)
    # 6125 第一次有子科目：身上的系統用途會移到新科目（子專案 3 的規則），只在第一個子科目提醒
    assert {n: (r["level"], r["code"]) for n, r in by_row.items()} == {
        3: ("warning", "parent_roles_move"),
    }
    assert "會移到新的科目 ６１２５－０１" in by_row[3]["message"]
    assert _commit(scene, erp_app, batch_id)["status"] == "committed"
    child = scene.account("6125-01")
    assert child["parent_id"] == scene.account("6125")["id"]
    assert scene.account("6125-01-01")["parent_id"] == child["id"]
    assert scene.account("6125-02")["parent_id"] == scene.account("6125")["id"]

    # 已存在、上層不存在、循環、重複
    rows = [
        ACCOUNT_HEADER,
        ["6125-01", "重複", "6125"],
        ["9999-01", "沒有上層", "9999"],
        ["X-1", "循環甲", "X-2"],
        ["X-2", "循環乙", "X-1"],
        ["6125-03", "甲", "6125"],
        ["6125-03", "乙", "6125"],
    ]
    by_row = _rows(scene, _upload(scene, ACCOUNT, rows))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "account_exists",
        3: "parent_missing",
        4: "parent_missing",
        5: "parent_missing",
        6: "duplicate_in_file",
        7: "duplicate_in_file",
    }
    assert by_row[2]["message"] == (
        "『科目代碼』6125-01 已經在科目表裡（文具用品），請換一個代碼，或刪掉這一列"
    )


def test_split_parent_with_opening_items_rejected(scene: AccUser):
    """期初應收已經記在 1191 上：再分細項會讓這些項目留在不可記帳的科目（I-1）。"""
    ar = scene.account("1191")
    by_row = _rows(scene, _upload(scene, ACCOUNT, [ACCOUNT_HEADER, ["1191-01", "關係人", "1191"]]))
    assert by_row[2]["code"] == "parent_has_open_items"
    assert by_row[2]["message"] == (
        "上層科目 1191 應收帳款 已經有期初未沖項目，不能再分細項，否則這些項目會留在不能記帳的"
        "科目上。請先匯入新增科目、再匯入期初應收應付，或到『期初餘額』移除這些項目後再分"
    )
    # 子專案 3 的科目表也一樣擋下
    res = scene.post(ACCOUNTS, {"parent_id": ar["id"], "name": "應收帳款－關係人"})
    assert error(res) == (409, "account_has_open_items")
    assert scene.account("1191")["postable"] is True

    # 銀行帳戶專用的科目不能分細項（子專案 3 的 account_linked）
    bank = scene.bank_account()
    code = scene.bank_account_code(bank)
    rows = [ACCOUNT_HEADER, [f"{code}-01", "分項", code]]
    by_row = _rows(scene, _upload(scene, ACCOUNT, rows))
    assert by_row[2]["code"] == "parent_linked"


def test_accounts_before_open_items_normal_order(
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    """正常順序：先新增科目（應收角色移到子科目），再匯入期初應收，核對與過帳都正常。"""
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    user.set_opening("2027-01-01")
    _commit_ok(user, erp_app, "migration.customer", [["客戶編號", "客戶名稱"], ["C-1", "好客"]])
    _commit_ok(user, erp_app, ACCOUNT, [ACCOUNT_HEADER, ["1191-01", "應收帳款－一般", "1191"]])
    assert _code(user, "ar") == "1191-01"
    rows = [OPEN_HEADER, ["C-1", "AB1", "2026/12/01", "", "10000", "10000", ""]]
    _commit_ok(user, erp_app, "migration.receivable", rows)
    rows = [
        BALANCE_HEADER,
        [_code(user, "cash"), "5000", ""],
        ["1191-01", "10000", ""],
        [_code(user, "retained_earnings"), "", "15000"],
    ]
    _commit_ok(user, erp_app, BALANCE, rows)
    recon = _recon(user)
    ar = next(c for c in recon["controls"] if c["role"] == "ar")
    assert (ar["detail_total"], ar["ledger_amount"], ar["ok"]) == (10000, 10000, True)
    assert user.post(POST_OPENING, {}).status_code == 200
    recon = _recon(user)
    assert recon["balanced"] is True and recon["blockers"] == []
    assert sum(a["amount"] for a in recon["ar_aging"]) == 10000


def test_control_labels_from_role():
    """應收、應付、存貨用固定說法；預付、預收等其他統制科目由角色名稱推得（m-1）。"""
    assert accounts.control_labels("ar") == ("期初應收明細", "發票")
    assert accounts.control_labels("ap") == ("期初應付明細", "發票")
    assert accounts.control_labels("inventory_goods") == ("期初庫存明細", "期初開帳單")
    assert accounts.control_labels("prepaid_purchase") == ("期初預付貨款明細", "單據")
    assert accounts.control_labels("advance_receipts") == ("期初預收貨款明細", "單據")


# --- 科目期初餘額 ---------------------------------------------------------------------------


def test_control_mismatch_message(scene: AccUser):
    rows = _balances(scene, retained=True)
    rows[2] = [_code(scene, "ar"), "44400", ""]
    rows += [["9999", "1", ""], [_code(scene, "cash"), "1", ""]]
    by_row = _rows(scene, _upload(scene, BALANCE, rows))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "duplicate_in_file",
        3: "control_mismatch",
        7: "account_missing",
        8: "duplicate_in_file",
    }
    assert by_row[3]["message"] == (
        "應收帳款：您填 44,400，期初應收明細合計 39,900，差 4,500。請檢查是否漏了某張發票"
    )
    assert by_row[7]["message"] == (
        "『科目代碼』9999 不在公司的科目表。請先到會計的科目表新增，或用『新增科目』範本一起匯入"
    )


def test_balance_row_rules(scene: AccUser):
    cash = _code(scene, "cash")
    summary = next(a for a in scene.accounts() if not a["postable"] and not a["archived"])
    rows = [
        BALANCE_HEADER,
        [cash, "100", "200"],  # both_sides
        [_code(scene, "ar"), "", ""],  # amount_missing
        [summary["code"], "10", ""],  # 底下還有細項 → account_not_postable
        [_code(scene, "retained_earnings"), "", "10.5"],  # money_integer
        [_code(scene, "inventory_goods"), "120000", ""],  # 與明細相符
        [_code(scene, "ap"), "-3", ""],  # money_invalid
    ]
    by_row = _rows(scene, _upload(scene, BALANCE, rows))
    assert {n: r["code"] for n, r in by_row.items()} == {
        2: "both_sides",
        3: "amount_missing",
        4: "account_not_postable",
        5: "money_integer",
        7: "money_invalid",
    }
    assert by_row[4]["message"] == (
        f"科目 {summary['code']} {summary['name']}底下還有細項，請改填可以記帳的科目"
    )
    assert by_row[2]["message"] == "『借方餘額』和『貸方餘額』都有填，一個科目只能填其中一邊"


def test_balance_lines_cap(scene: AccUser, monkeypatch: pytest.MonkeyPatch):
    """超過子專案 3 的期初餘額上限（`LINES_MAX`）的列在預檢就擋下（m-4）。"""
    monkeypatch.setattr(acc_opening_service, "LINES_MAX", 2)
    rows = _balances(scene, retained=True)
    by_row = _rows(scene, _upload(scene, BALANCE, rows))
    assert {n: r["code"] for n, r in by_row.items()} == {
        n: "too_many_accounts" for n in range(4, len(rows) + 1)
    }


def test_balance_and_post(scene: AccUser, erp_app: TestClient):  # noqa: F811
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=False))
    recon = _recon(scene)
    assert (recon["debit_total"], recon["credit_total"]) == (259900, 15750)
    assert recon["balanced"] is False
    assert recon["blockers"][0] == (
        "借方合計 259,900、貸方合計 15,750，差 244,150。"
        "差額通常是本期損益還沒結轉到保留盈餘，請跟記帳士確認"
    )
    assert error(scene.post(POST_OPENING, {})) == (422, "opening_unbalanced")
    # 補累積盈虧後重新匯入（整份取代非統制科目）→ 過帳成功
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=True))
    assert scene.post(POST_OPENING, {}).status_code == 200
    assert scene.opening()["state"] == "posted"
    recon = _recon(scene)
    assert recon["balanced"] is True
    assert (recon["debit_total"], recon["credit_total"]) == (259900, 259900)
    controls = {c["role"]: c for c in recon["controls"]}
    for role, amount in (("ar", 39900), ("ap", 15750), ("inventory_goods", 120000)):
        assert controls[role] == {
            "role": role,
            "label": controls[role]["label"],
            "detail_total": amount,
            "ledger_amount": amount,
            "diff": 0,
            "ok": True,
        }
    assert all(c["ok"] for c in recon["controls"])
    assert recon["trial_balance_ok"] is True
    assert recon["suspense_amount"] == 0
    assert recon["blockers"] == []
    assert [
        (s["warehouse_code"], s["item_count"], s["value_total_minor"])
        for s in recon["stock_summary"]
    ] == [("WH01", 1, 6_000_000), ("W2", 1, 6_000_000)]
    ar = {a["bucket"]: a["amount"] for a in recon["ar_aging"]}
    # 開帳日（2027-01-01）：AB001 未到期，AB002 逾期 17 天，AB003（沒有到期日）逾期 12 天
    assert (ar["current"], ar["d1_30"]) == (21000, 18900)
    ap = {a["bucket"]: a["amount"] for a in recon["ap_aging"]}
    assert ap["current"] == 15750
    # 已過帳後再上傳科目餘額 → 預檢每列 opening_posted（I-3）
    by_row = _rows(scene, _upload(scene, BALANCE, _balances(scene, retained=True)))
    assert {r["code"] for r in by_row.values()} == {"opening_posted"} and len(by_row) == 5


def test_failed_batch_is_warning(
    scene: AccUser,
    erp_app: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """寫入失敗的批次整批回滾、沒有寫入資料：只提醒，不擋完成開帳（裁定 I-3）。"""
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=True))
    batch_id = _upload(scene, BALANCE, _balances(scene, retained=True))

    def broken(*_args: Any, **_kw: Any) -> None:
        raise Problem(409, "test_failure", "測試用的寫入失敗")

    monkeypatch.setattr(acc_opening_service, "save", broken)
    batch = _commit(scene, erp_app, batch_id)
    monkeypatch.undo()
    assert batch["status"] == "failed"
    assert scene.post(POST_OPENING, {}).status_code == 200
    recon = _recon(scene)
    assert recon["blockers"] == []
    assert (
        "科目期初餘額批次 #2 寫入失敗，沒有寫入任何資料；需要這份資料的話請重新檢查後再確認"
        in (recon["warnings"])
    )
    assert _complete(scene).status_code == 200


# --- 完成開帳 -------------------------------------------------------------------------------


def test_complete_blocked_then_ok(
    scene: AccUser,
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=True))
    assert scene.post(POST_OPENING, {}).status_code == 200
    # 一批供應商確認了、背景還沒寫入
    batch_id = _upload(scene, "migration.supplier", [["供應商編號", "供應商名稱"], ["S-9", "新廠"]])
    scene.ok(scene.import_verb(batch_id, "confirm"))
    res = _complete(scene)
    assert error(res) == (409, "opening_not_ready")
    assert "還有 1 個搬遷批次正在寫入" in res.json()["error"]["detail"]["reasons"]
    steps = {s["key"]: s["status"] for s in _status(scene)["steps"]}
    assert (steps["reconcile"], steps["complete"]) == ("todo", "todo")
    assert _run(erp_app) == 1

    # 記帳士可以看核對，不能完成開帳
    keeper = AccUser(erp_app.app, prod_engine, "keeper@example.com")
    _engage_bookkeeper(prod_engine, scene.company_id, keeper)
    assert keeper.ok(keeper.get(RECON))["blockers"] == []
    assert error(keeper.post(COMPLETE, {}, record_version=_status(scene)["opening_version"])) == (
        403,
        "permission_denied",
    )
    # 版本不符 409；缺版本 428
    assert error(scene.post(COMPLETE, {}, record_version=999)) == (409, "record_stale")
    assert error(scene.post(COMPLETE, {})) == (428, "record_version_required")

    res = _complete(scene)
    assert res.status_code == 200, res.text
    status = _status(scene)
    assert status["opening_status"] == "completed"
    assert status["completed_at"] is not None
    steps = {s["key"]: s["status"] for s in status["steps"]}
    assert (steps["reconcile"], steps["complete"]) == ("done", "done")
    with prod_engine.connect() as conn:
        by = conn.execute(
            text("SELECT completed_by FROM mig_settings WHERE company_id = :c"),
            {"c": scene.company_id},
        ).scalar_one()
    assert by == scene.account_id
    items = scene.ok(scene.get(f"{AUDIT}?event=migration.complete"))["items"]
    assert items[0]["event_label"] == "完成開帳"
    # 已完成：再完成 409、過帳開帳傳票 409
    assert error(_complete(scene)) == (409, "opening_completed")
    assert error(scene.post(POST_OPENING, {})) == (409, "opening_completed")


def test_suspense_allowed_with_warning(scene: AccUser, erp_app: TestClient):  # noqa: F811
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=False))
    res = scene.post(POST_OPENING, {"suspense": True})
    assert res.status_code == 200, res.text
    recon = _recon(scene)
    assert recon["balanced"] is True
    assert recon["suspense_amount"] == 244150
    assert recon["blockers"] == []
    assert _complete(scene).status_code == 200
    assert "期初待確認還有 244,150 元，之後請記帳士調整" in _recon(scene)["warnings"]


def test_opening_imports_blocked_after_completion(scene: AccUser, erp_app: TestClient):  # noqa: F811
    _commit_ok(scene, erp_app, BALANCE, _balances(scene, retained=True))
    assert scene.post(POST_OPENING, {}).status_code == 200
    assert _complete(scene).status_code == 200
    res = _try_upload(
        scene, "migration.opening_stock", [STOCK_HEADER, ["WH01", "B-2001", "", "", "1", "1"]]
    )
    assert error(res) == (409, "opening_completed")
    res = _try_upload(scene, BALANCE, _balances(scene, retained=True))
    assert error(res) == (409, "opening_completed")


def test_non_jan_warning(erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    user.set_opening("2027-04-01")
    assert (
        "開帳日不是 1 月 1 日：損益類科目請填今年 1 月 1 日到開帳日前一天的累計數"
        in _recon(user)["warnings"]
    )
    user.set_opening("2027-01-01")
    assert _recon(user)["warnings"] == []


def test_status_voided_derived_from_docs(scene: AccUser, prod_engine: Engine):
    """期初開帳單在期初開帳頁逐張作廢（沒有經過作廢重匯命令）也算批次已作廢（T5 m-R1）。"""
    with prod_engine.connect() as conn:
        docs = conn.execute(
            text(
                "SELECT d.id FROM inv_opening d JOIN imp_batch b ON b.id = d.source_id "
                "WHERE b.company_id = :c AND b.kind = 'migration.opening_stock' ORDER BY d.doc_no"
            ),
            {"c": scene.company_id},
        ).scalars()
        doc_ids = [str(d) for d in docs]
    assert len(doc_ids) == 2

    def stock_step() -> dict[str, Any]:
        return next(s for s in _status(scene)["steps"] if s["key"] == "migration.opening_stock")

    res = scene.verb(OPENINGS, doc_ids[0], "void", {"reason": "數量打錯"})
    assert res.status_code == 200, res.text
    step = stock_step()
    assert (step["status"], step["batches"][0]["voided"]) == ("done", False)
    res = scene.verb(OPENINGS, doc_ids[1], "void", {"reason": "數量打錯"})
    assert res.status_code == 200, res.text
    step = stock_step()
    assert (step["status"], step["batches"][0]["voided"]) == ("todo", True)
    assert _recon(scene)["stock_summary"] == []


# --- 月結前置條件與重新開帳 -------------------------------------------------------------------


@pytest.fixture
def books(erp_app: TestClient, prod_engine: Engine) -> AccUser:  # noqa: F811
    """開帳日 2026-10-01、選了「沒有期初餘額」、沒有搬遷資料的公司。"""
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.books("2026-10-01")
    assert user.post(f"{OPENING}/skip", {}).status_code == 200
    return user


def _closing_reasons(user: AccUser, period: str) -> list[str]:
    data = user.ok(user.get(f"{CLOSING}/{period}"))
    [documents] = [s for s in data["steps"] if s["key"] == "documents"]
    return [r["text"] for r in documents["reasons"]], documents["status"]  # type: ignore[return-value]


def _cost_reasons(user: AccUser, period: str) -> list[str]:
    checks = user.ok(user.get(f"{COSTING}/{period}/checks"))
    return [p["message"] for p in checks["preconditions"]]


def test_preconditions_block_opening_month(books: AccUser):
    reason = completion.NOT_COMPLETED
    res = books.post(f"{COSTING}/202610/close", {})
    assert error(res) == (409, "period_not_ready")
    assert reason in res.json()["error"]["detail"]["reasons"]
    assert reason in _cost_reasons(books, "202610")
    texts, status = _closing_reasons(books, "202610")
    assert status == "blocked" and reason in texts
    # 下一個月份不受這條影響（只看開帳月）
    assert reason not in _cost_reasons(books, "202611")
    assert reason not in _closing_reasons(books, "202611")[0]

    assert _complete(books).status_code == 200
    assert reason not in _cost_reasons(books, "202610")
    assert reason not in _closing_reasons(books, "202610")[0]
    assert books.post(f"{COSTING}/202610/close", {}).status_code == 200


def test_closing_precondition_not_duplicated_while_opening_draft(
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
):
    """期初餘額還是草稿時子專案 3 自己的原因已經擋下，不重複（裁定 R-20）；成本結算照樣擋。"""
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.books("2026-10-01")
    texts, _status_ = _closing_reasons(user, "202610")
    assert completion.NOT_COMPLETED not in texts
    assert any("期初餘額還沒完成" in t for t in texts)
    assert completion.NOT_COMPLETED in _cost_reasons(user, "202610")


def test_reopen_rules(books: AccUser, prod_engine: Engine):
    assert error(_reopen(books)) == (409, "opening_not_completed")
    assert _complete(books).status_code == 200
    assert error(books.post(REOPEN, {}, record_version=_status(books)["opening_version"])) == (
        422,
        "payload_invalid",
    )
    res = _reopen(books)
    assert res.status_code == 200, res.text
    status = _status(books)
    assert status["opening_status"] == "in_progress"
    with prod_engine.connect() as conn:
        count = conn.execute(
            text("SELECT reopened_count FROM mig_settings WHERE company_id = :c"),
            {"c": books.company_id},
        ).scalar_one()
    assert count == 1
    [item] = books.ok(books.get(f"{AUDIT}?event=migration.reopen"))["items"]
    assert item["event_label"] == "重新開帳"
    assert item["changes"]["reason"] == {"to": "期初庫存數量填錯"}

    assert _complete(books).status_code == 200
    assert books.post(f"{COSTING}/202610/close", {}).status_code == 200
    res = _reopen(books)
    assert error(res) == (409, "reopen_blocked")
    body = res.json()["error"]
    assert "不能重新開帳" in body["message"]
    assert body["message"].startswith("開帳月已經結算成本")
    assert body["detail"]["links"] == [
        {"label": "去盤點", "path": "/erp/inventory/counts"},
        {"label": "新增調整傳票", "path": "/erp/accounting/vouchers/new"},
    ]


# --- 新手引導 -------------------------------------------------------------------------------


def test_guide_migration_step(erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    user = AccUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready()
    guide = user.view()["guide"]
    ids = [s["id"] for s in guide["steps"]]
    assert ids[:4] == ["workspace", "company-profile", "migration", "invite"]
    step = next(s for s in guide["steps"] if s["id"] == "migration")
    assert step["done"] is False
    assert step["title"] == "從舊系統搬資料（或略過）"
    assert step["kind"] == "erp-migration"
    assert user.patch("/api/v1/company", {"name": "好日子商行"}).status_code == 200
    assert user.post(f"{OPENING}/skip", {}).status_code == 200
    assert _complete(user).status_code == 200
    step = next(s for s in user.view()["guide"]["steps"] if s["id"] == "migration")
    assert step["done"] is True


# --- 鎖的順序（m-6、I-4） ---------------------------------------------------------------------


def _in_thread(fn: Callable[[], Any], out: dict[str, Any], key: str) -> threading.Thread:
    def run() -> None:
        try:
            out[key] = fn()
        except Problem as exc:
            out[key] = exc
        except Exception as exc:  # noqa: BLE001  （死結等資料庫錯誤也要記下來給斷言）
            out[key] = exc
        out[f"{key}_at"] = time.monotonic()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_lock_order_reopen_vs_cost_and_month_close(
    books: AccUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """重新開帳與開帳月的成本結算、月結同時進行：後到的一方等前一方交易結束，結果固定，沒有死結。"""
    company = books.company_id
    assert _complete(books).status_code == 200
    month = "202610"

    def reopen() -> str:
        with erp_ctx(prod_engine, prod_settings, company) as ctx:
            version = state.read(ctx.db, ctx.require_workspace().id).row_version  # type: ignore[union-attr]
            return completion.reopen(ctx, {"reason": "測試"}, version)

    # 1. 成本結算先在前置條件以共享鎖讀到開帳狀態並持有，重新開帳等它結束後看到已結算 → 擋下
    cost_holds = threading.Event()
    original_cost = costing_api.close_preconditions._entries[completion.PRECONDITION].fn

    def cost_and_hold(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
        out = original_cost(db, company_id, yyyymm)
        cost_holds.set()
        time.sleep(1.0)  # 讓重新開帳先去等開帳狀態列的鎖
        return out

    monkeypatch.setitem(
        costing_api.close_preconditions._entries,
        completion.PRECONDITION,
        costing_api._Entry(completion.PRECONDITION, cost_and_hold),
    )

    def cost_close() -> str:
        with erp_ctx(prod_engine, prod_settings, company) as ctx:
            return cost_close_fn(ctx, {}, month)

    out: dict[str, Any] = {}
    c = _in_thread(cost_close, out, "cost")
    assert cost_holds.wait(10)
    r = _in_thread(reopen, out, "reopen")
    c.join(30)
    r.join(30)
    assert isinstance(out["cost"], str), out["cost"]
    assert isinstance(out["reopen"], Problem) and out["reopen"].code == "reopen_blocked"
    assert out["reopen"].message.startswith("開帳月已經結算成本")
    assert out["reopen_at"] > out["cost_at"]
    monkeypatch.undo()
    consume_all(prod_engine, prod_settings)  # 成本結算的事件先入帳，月結第 1 步才不會等它

    # 2. 月結先鎖期間列；重新開帳先鎖開帳狀態列再等期間列。月結的前置條件只做一般讀取，
    #    不會反過來等開帳狀態列（I-4），月結完成後重新開帳看到已結帳 → 擋下
    reopen_holds = threading.Event()
    original_blocked = completion.reopen_blocked

    def blocked_after_signal(db: Session, workspace: Any) -> Problem | None:
        reopen_holds.set()  # 這時已持有開帳狀態列的 FOR UPDATE
        return original_blocked(db, workspace)

    monkeypatch.setattr(completion, "reopen_blocked", blocked_after_signal)
    original_closing = closing_preconditions._CHECKS[completion.PRECONDITION]

    def closing_after_reopen(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
        assert reopen_holds.wait(10)
        return original_closing(db, company_id, yyyymm)

    monkeypatch.setitem(
        closing_preconditions._CHECKS, completion.PRECONDITION, closing_after_reopen
    )

    def month_close() -> None:
        with erp_ctx(prod_engine, prod_settings, company) as ctx:
            ctx.roles = frozenset({"owner"})
            month_lock(ctx, month, acknowledge_drafts=True)

    out = {}
    m = _in_thread(month_close, out, "month")
    time.sleep(0.5)  # 月結先拿到期間列的鎖
    r = _in_thread(reopen, out, "reopen")
    m.join(30)
    r.join(30)
    assert out["month"] is None, out["month"]
    assert isinstance(out["reopen"], Problem) and out["reopen"].code == "reopen_blocked"
    assert out["reopen"].message.startswith("開帳月已經結帳")
    assert out["reopen_at"] > out["month_at"]
    assert _status(books)["opening_status"] == "completed"


def test_precondition_locks_only_in_cost_close_command(books: AccUser, prod_engine: Engine):
    """檢查頁與月結的前置條件是一般讀取；只有成本結算命令內加共享鎖（m-9、I-4）。"""
    seen: list[bool] = []
    original = state.opening_completed

    def spy(db: Session, company_id: uuid.UUID, *, share_lock: bool = False) -> bool:
        seen.append(share_lock)
        return original(db, company_id, share_lock=share_lock)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(state, "opening_completed", spy)
        _cost_reasons(books, "202610")
        _closing_reasons(books, "202610")
        assert seen and not any(seen)
        seen.clear()
        books.post(f"{COSTING}/202610/close", {})
        assert seen == [True]
