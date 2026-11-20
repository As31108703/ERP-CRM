"""搬遷主檔匯入（細部設計 §5.3.2 第 1–4a 項）：倉庫、商品、組合商品組成、客戶、供應商、會員。

上傳、預檢與確認都走 HTTP（`/api/v1/imports/{kind}/…`），寫入是背景工作
`fileimport.commit`（`run_due_once`）。
"""

import base64
import csv
import io
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.common import docs
from src.modules.erp.inventory import items as items_service
from src.modules.erp.parties import service as parties_service
from src.modules.migration import lookup
from src.platform.events import TAIPEI
from src.platform.fileimport import service

# fixture：雲端版正式模式的 app 與 owner
from tests.erp.conftest import erp_app, owner  # noqa: F401
from tests.erp.helpers import ITEMS, MEMBERS, SUPPLIERS, ErpUser, add_member
from tests.job_helpers import run_due_once
from tests.prod_helpers import error

BATCHES = "/api/v1/imports/batches"
CUSTOMERS = "/api/v1/crm/customers"
ITEM_HEADER = ["商品編號", "品名", "條碼", "商品型態", "庫存單位", "稅別", "零售含稅價"]


def _csv(rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _upload(user: ErpUser, kind: str, rows: list[list[Any]], **params: Any) -> str:
    return user.upload_import(kind, _csv(rows), params, f"{kind}.csv")


def _batch(user: ErpUser, batch_id: str) -> dict[str, Any]:
    return user.import_batch(batch_id)


def _rows(batch: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """列號 → 列（批次輸出只列有狀況的列，其餘補成 ok；檔案沒有空白列，資料從第 2 列起）。"""
    listed = {r["row_no"]: r for r in batch["rows"]}
    ok = {"level": "ok", "code": None, "params": {}, "skipped": False, "message": None}
    total = batch["counts"]["total"]
    return {n: listed.get(n, {"row_no": n, **ok}) for n in range(2, total + 2)}


def _run(app: TestClient) -> int:
    settings: Settings = app.app.state.settings  # type: ignore[attr-defined]
    engine: Engine = app.app.state.engine  # type: ignore[attr-defined]
    return run_due_once(engine, settings, service.COMMIT_JOB)


def _commit(user: ErpUser, app: TestClient, batch_id: str) -> dict[str, Any]:
    """確認並執行背景寫入，回傳批次。"""
    user.ok(user.import_verb(batch_id, "confirm"))
    assert _run(app) == 1
    return _batch(user, batch_id)


# 建立公司時系統自己建立的商品（運費）
SEEDED = {"SHIPPING"}


def _items(user: ErpUser) -> dict[str, dict[str, Any]]:
    """商品編號 → 商品（含組成），不含建立公司時系統建立的商品。"""
    listed = user.ok(user.get(f"{ITEMS}?limit=200"))["items"]
    return {
        i["code"]: user.ok(user.get(f"{ITEMS}/{i['id']}"))
        for i in listed
        if i["code"] not in SEEDED
    }


def _refs(engine: Engine, batch_id: str) -> dict[int, str | None]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT row_no, created_ref FROM imp_row WHERE batch_id = :b ORDER BY row_no"),
            {"b": batch_id},
        ).all()
    return {r.row_no: (str(r.created_ref) if r.created_ref else None) for r in rows}


def _customers(user: ErpUser) -> list[dict[str, Any]]:
    return user.ok(user.get(f"{CUSTOMERS}?limit=200"))["items"]


def _set_modules(engine: Engine, company: str, *, add: str | None = None, drop: str | None = None):
    with engine.begin() as conn:
        if add is not None:
            conn.execute(
                text("UPDATE workspace SET modules = array_append(modules, :m) WHERE id = :c"),
                {"m": add, "c": company},
            )
        if drop is not None:
            conn.execute(
                text("UPDATE workspace SET modules = array_remove(modules, :m) WHERE id = :c"),
                {"m": drop, "c": company},
            )


# --- 商品 -------------------------------------------------------------------------------


def test_item_import_with_barcode_duplicate_message(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    first = ["A-1001", "有機紅茶", "4710000000000", "", "瓶", "零稅率", "45"]
    rows = [
        ITEM_HEADER,
        first,
        ["A-1002", "綠茶", "4710000000000", "", "瓶", "", "40"],
        ["B-2001", "手工皂", "", "一般商品", "個", "應稅", "120"],
    ]
    batch_id = _upload(owner, "migration.item", rows)
    batch = _batch(owner, batch_id)
    assert batch["params"] == {"existing_policy": "skip"}
    by_row = _rows(batch)
    assert (by_row[2]["level"], by_row[2]["code"]) == ("error", "barcode_duplicate_in_file")
    assert (by_row[3]["level"], by_row[3]["code"]) == ("error", "barcode_duplicate_in_file")
    assert by_row[4]["level"] == "ok"
    expected = (
        "條碼 4710000000000 和第 2 列重複。一個條碼只能對應一項商品，"
        "請刪掉其中一列，或把其中一列的條碼清空"
    )
    assert by_row[3]["message"] == expected

    res = owner.get(f"{BATCHES}/{batch_id}/problems")
    assert res.status_code == 200
    table = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
    note = table[0].index("問題說明")
    assert table[2][note] == expected
    assert table[1][note].startswith("條碼 4710000000000 和第 3 列重複")

    # 刪掉一列重傳後確認
    fixed = _upload(owner, "migration.item", [ITEM_HEADER, first, rows[3]])
    assert _batch(owner, fixed)["summary"]["error"] == 0
    batch = _commit(owner, erp_app, fixed)
    assert batch["status"] == "committed"
    assert batch["result"] == {"created": 2, "updated": 0, "skipped": 0}
    got = _items(owner)
    assert set(got) == {"A-1001", "B-2001"}
    assert got["A-1001"]["sale_price_minor"] == 4500
    assert got["A-1001"]["tax_type"] == "zero_rated"
    assert got["A-1001"]["barcode"] == "4710000000000"
    assert got["B-2001"]["tax_type"] == "taxable"
    refs = _refs(owner.engine, fixed)
    assert refs == {2: got["A-1001"]["id"], 3: got["B-2001"]["id"]}
    status = owner.ok(owner.get("/api/v1/migration/status"))
    assert status["opening_status"] == "in_progress"
    item_step = next(s for s in status["steps"] if s["key"] == "migration.item")
    assert item_step["status"] == "done"
    # 稽核：一筆批次層級的紀錄，不是每項商品一筆
    audits = owner.ok(owner.get("/api/v1/company/audit?event=import.migration.item.commit"))
    assert len(audits["items"]) == 1
    assert audits["items"][0]["changes"]["rows"]["to"] == 2


def test_item_existing_policy_update(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    owner.ready()
    item_id = owner.item("舊名稱", code="A-1001")
    version = owner.doc(ITEMS, item_id)["row_version"]
    rows = [ITEM_HEADER, ["a-1001", "新名稱", "", "", "瓶", "", "50"]]
    batch_id = _upload(owner, "migration.item", rows)
    row = _rows(_batch(owner, batch_id))[2]
    assert (row["level"], row["code"]) == ("existing", "code_taken")
    batch = _commit(owner, erp_app, batch_id)
    assert batch["result"] == {"created": 0, "updated": 0, "skipped": 1}
    assert owner.doc(ITEMS, item_id)["name"] == "舊名稱"
    assert _refs(prod_engine, batch_id) == {2: None}

    batch_id = _upload(owner, "migration.item", rows)
    owner.ok(owner.import_verb(batch_id, "params", {"params": {"existing_policy": "update"}}))
    batch = _batch(owner, batch_id)
    assert batch["params"] == {"existing_policy": "update"}
    assert _rows(batch)[2]["level"] == "existing"
    batch = _commit(owner, erp_app, batch_id)
    assert batch["result"] == {"created": 0, "updated": 1, "skipped": 0}
    item = owner.doc(ITEMS, item_id)
    assert item["name"] == "新名稱"
    assert item["code"] == "A-1001"
    assert item["sale_price_minor"] == 5000
    assert item["row_version"] == version + 1
    assert _refs(prod_engine, batch_id) == {2: item_id}

    # 參數只能是略過或更新
    other = _upload(owner, "migration.item", rows)
    res = owner.import_verb(other, "params", {"params": {"existing_policy": "merge"}})
    assert error(res) == (422, "payload_invalid")


def test_item_commit_rolls_back_on_late_conflict(
    owner: ErpUser,  # noqa: F811
    erp_app: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    owner.ready()
    data = [[f"P{n:04d}", f"商品{n}", f"47100{n:08d}", "", "個", "", "10"] for n in range(1, 900)]
    # 檔案的第 900 列（第 1 列是表頭）
    late_barcode = data[898][2]
    rows = [ITEM_HEADER, *data]
    batch_id = _upload(owner, "migration.item", rows)
    assert _batch(owner, batch_id)["summary"]["ok"] == 899
    owner.ok(owner.import_verb(batch_id, "confirm"))
    # 預檢之後有人先建立了同條碼的商品：背景寫入重跑預檢，結果不同
    owner.item("搶先的商品", code="X-1", barcode=late_barcode)
    assert _run(erp_app) == 1
    batch = _batch(owner, batch_id)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["code"] == "batch_changed"
    assert set(_items(owner)) == {"X-1"}
    # 重新檢查後第 900 列是錯誤
    owner.ok(owner.import_verb(batch_id, "recheck"))
    row = _rows(_batch(owner, batch_id))[900]
    assert (row["code"], row["params"]["other_code"]) == ("barcode_taken_in_system", "X-1")

    # 預檢沒察覺（替換條碼查詢）時，寫入第 900 列撞到條碼唯一：整批回滾
    monkeypatch.setattr(lookup, "items_by_barcode", lambda *_a, **_k: {})
    batch_id = _upload(owner, "migration.item", rows)
    assert _batch(owner, batch_id)["summary"]["error"] == 0
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "failed"
    assert batch["commit_error"]["row_no"] == 900
    assert batch["commit_error"]["code"] == "barcode_taken"
    assert set(_items(owner)) == {"X-1"}
    assert set(_refs(owner.engine, batch_id).values()) == {None}


def test_item_rules(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    company = owner.ready()
    _set_modules(prod_engine, company, drop="manufacturing")
    header = [*ITEM_HEADER, "批號管理", "保存天數", "採購單位換算", "批發價"]
    rows = [
        header,
        ["S-1", "半成品甲", "", "半成品", "個", "", "", "", "", "", ""],
        ["SV-1", "安裝服務", "", "勞務", "次", "", "100", "是", "", "", ""],
        ["G-1", "商品甲", "", "", "個", "", "12.345", "", "", "", ""],
        ["G-2", "商品乙", "", "", "個", "", "0", "", "", "", ""],
        ["G-3", "商品丙", "", "", "個", "", "10", "否", "30", "", ""],
        ["G-4", "商品丁", "", "", "個", "", "10", "", "", "2.5", "-1"],
        ["G-5", "商品戊", "abc", "", "個", "", "10", "", "", "", ""],
        ["SET-1", "禮盒", "", "組合商品", "組", "", "500", "", "", "", ""],
    ]
    batch_id = _upload(owner, "migration.item", rows)
    got = {n: (r["level"], r["code"]) for n, r in _rows(_batch(owner, batch_id)).items()}
    assert got == {
        2: ("error", "item_type_manufacturing"),
        3: ("error", "bundle_lot_invalid"),
        4: ("error", "money_precision"),
        5: ("warning", "unit_price_zero"),
        6: ("error", "shelf_life_without_lot"),
        7: ("error", "purchase_factor_invalid"),
        8: ("error", "barcode_invalid"),
        9: ("warning", "bundle_lines_pending"),
    }
    by_row = _rows(_batch(owner, batch_id))
    assert by_row[2]["message"] == (
        "『商品型態』是『半成品』，要先啟用製造模組才能使用；請改成一般商品或原物料"
    )
    assert by_row[4]["message"] == "『零售含稅價』是『12.345』，金額最多到小數第 2 位（角、分）"
    # 啟用製造模組後半成品可以匯入
    _set_modules(prod_engine, company, add="manufacturing")
    owner.ok(owner.import_verb(batch_id, "recheck"))
    assert _rows(_batch(owner, batch_id))[2]["level"] == "ok"

    # 使用者取消略過的合計列：寫入時整批拒絕
    total = _upload(
        owner,
        "migration.item",
        [ITEM_HEADER, ["T-1", "商品", "", "", "個", "", "10"], ["", "", "", "", "", "", "10"]],
    )
    row = _rows(_batch(owner, total))[3]
    assert (row["code"], row["skipped"]) == ("total_row_skipped", True)
    owner.ok(owner.import_verb(total, "skip", {"rows": [3], "skip": False}))
    batch = _commit(owner, erp_app, total)
    assert batch["status"] == "failed"
    assert (batch["commit_error"]["code"], batch["commit_error"]["row_no"]) == ("total_row", 3)
    assert "T-1" not in _items(owner)


# --- 組合商品組成 -----------------------------------------------------------------------


def test_bundle_lines_rules(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    rows = [
        ITEM_HEADER,
        ["A-1001", "紅茶", "", "", "瓶", "", "45"],
        ["B-2001", "手工皂", "", "", "個", "", "120"],
        ["SV-1", "包裝服務", "", "勞務", "次", "", "50"],
        ["Z-1", "外銷品", "", "", "個", "零稅率", "10"],
        ["SET-1", "紅茶禮盒", "", "組合商品", "組", "", "500"],
    ]
    batch = _commit(owner, erp_app, _upload(owner, "migration.item", rows))
    assert batch["status"] == "committed"
    bundle = _items(owner)["SET-1"]
    assert bundle["item_type"] == "bundle" and bundle["bundle_lines"] == []
    # 還沒有組成的組合商品不能開單據
    customer = owner.create_doc(CUSTOMERS, {"name": "客戶甲"})
    res = owner.post(
        "/api/v1/sales/sales-orders",
        {
            "customer_id": customer,
            "lines": [{"item_id": bundle["id"], "qty": "1", "unit_price_minor": 50000}],
        },
    )
    assert error(res) == (409, "bundle_empty")

    header = ["組合商品編號", "單品編號", "每組數量"]
    bad = [
        header,
        ["SET-1", "SV-1", "1"],
        ["SET-1", "Z-1", "1"],
        ["SET-1", "A-1001", "6"],
        ["A-1001", "B-2001", "1"],
        ["SET-1", "NOPE", "1"],
        ["SET-1", "B-2001", "1.5"],
    ]
    batch_id = _upload(owner, "migration.bundle_line", bad)
    got = {n: (r["level"], r["code"]) for n, r in _rows(_batch(owner, batch_id)).items()}
    assert got == {
        2: ("error", "component_invalid"),
        3: ("error", "bundle_mixed_tax"),
        4: ("error", "bundle_group_invalid"),
        5: ("error", "bundle_missing"),
        6: ("error", "component_missing"),
        7: ("error", "quantity_fraction"),
    }
    assert _rows(_batch(owner, batch_id))[3]["message"] == (
        "單品 Z-1 的稅別是『零稅率』，和組合商品 SET-1 的『應稅』不同。"
        "組合商品的組成必須是同一種稅別"
    )
    assert _rows(_batch(owner, batch_id))[7]["message"] == (
        "商品 B-2001 的數量不能有小數，『每組數量』是『1.5』"
    )

    good = [header, ["SET-1", "A-1001", "6"], ["set-1", "B-2001", "1"]]
    batch_id = _upload(owner, "migration.bundle_line", good)
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "committed"
    item = owner.ok(owner.get(f"{ITEMS}/{bundle['id']}"))
    assert [(line["code"], line["qty"]) for line in item["bundle_lines"]] == [
        ("A-1001", "6"),
        ("B-2001", "1"),
    ]
    assert set(_refs(owner.engine, batch_id).values()) == {bundle["id"]}

    # 已經有組成：略過時已存在，更新時整份取代
    again = _upload(owner, "migration.bundle_line", [header, ["SET-1", "A-1001", "12"]])
    assert _rows(_batch(owner, again))[2]["level"] == "existing"
    owner.ok(owner.import_verb(again, "params", {"params": {"existing_policy": "update"}}))
    batch = _commit(owner, erp_app, again)
    assert batch["result"] == {"created": 0, "updated": 1, "skipped": 0}
    item = owner.ok(owner.get(f"{ITEMS}/{bundle['id']}"))
    assert [(line["code"], line["qty"]) for line in item["bundle_lines"]] == [("A-1001", "12")]


# --- 客戶、供應商 -----------------------------------------------------------------------

PARTY_HEADER = ["客戶編號", "客戶名稱", "統一編號", "電話", "電子郵件", "收款條件", "月結天數"]


def test_customer_import_creates_profile_with_code(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    rows = [PARTY_HEADER, ["C-OLD-17", "好客商行", "12345675", "", "", "月結", "30"]]
    batch_id = _upload(owner, "migration.customer", rows)
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "committed"
    customer_id = _refs(owner.engine, batch_id)[2]
    profile = owner.ok(owner.get(f"{CUSTOMERS}/{customer_id}/profile"))
    assert profile["code"] == "C-OLD-17"
    assert profile["tax_id"] == "12345675"
    assert (profile["payment_terms"], profile["terms_days"]) == ("monthly", 30)
    assert [c["name"] for c in _customers(owner)] == ["好客商行"]

    bad = [
        PARTY_HEADER,
        ["C-1", "甲", "12345678", "", "", "", ""],
        ["C-2", "乙", "04595257", "", "", "", ""],
        ["C-3", "丙", "0459-5257", "", "", "", ""],
        ["C-4", "丁", "12345675", "", "", "", ""],
        ["C-5", "戊", "", "", "", "現結", "30"],
        ["c-old-17", "好客", "", "", "", "", ""],
    ]
    batch = _batch(owner, _upload(owner, "migration.customer", bad))
    by_row = _rows(batch)
    got = {n: (r["level"], r["code"]) for n, r in by_row.items()}
    assert got == {
        2: ("error", "tax_id_checksum"),
        3: ("error", "tax_id_duplicate_in_file"),
        4: ("error", "tax_id_duplicate_in_file"),
        5: ("error", "tax_id_taken"),
        6: ("error", "payment_terms_invalid"),
        7: ("existing", "code_taken"),
    }
    assert by_row[2]["message"] == (
        "『統一編號』12345678 的檢查碼不對，請對照發票或經濟部商工登記資料再填一次。"
    )
    assert by_row[3]["params"]["other_row"] == 4
    assert by_row[5]["params"]["other_code"] == "C-OLD-17"


def test_supplier_import_always_has_profile(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    header = ["供應商編號", "供應商名稱", "付款條件", "月結天數", "銀行代號", "銀行帳號"]
    rows = [
        header,
        ["S-OLD-3", "茶葉行", "月結", "60", "812", "1234-5678-90"],
        ["S-OLD-4", "包材公司", "", "", "", ""],
    ]
    batch_id = _upload(owner, "migration.supplier", rows)
    batch = _commit(owner, erp_app, batch_id)
    assert batch["result"] == {"created": 2, "updated": 0, "skipped": 0}
    refs = _refs(owner.engine, batch_id)
    first = owner.ok(owner.get(f"{SUPPLIERS}/{refs[2]}"))
    second = owner.ok(owner.get(f"{SUPPLIERS}/{refs[3]}"))
    assert first["profile"] is not None and second["profile"] is not None
    assert first["profile"]["code"] == "S-OLD-3"
    assert first["profile"]["bank_accounts"] == [{"bank_code": "812", "account_no": "1234567890"}]
    assert second["profile"]["code"] == "S-OLD-4"

    # 銀行帳號已屬於另一家、格式不對
    more = [
        header,
        ["S-OLD-9", "別家", "", "", "812", "1234567890"],
        ["S-OLD-10", "格式錯", "", "", "81", "123"],
    ]
    by_row = _rows(_batch(owner, _upload(owner, "migration.supplier", more)))
    assert (by_row[2]["code"], by_row[2]["params"]["other_code"]) == (
        "bank_account_taken",
        "S-OLD-3",
    )
    assert by_row[3]["code"] == "bank_account_invalid"
    # 帳號不出現在說明裡
    assert "1234567890" not in by_row[2]["message"]

    # 用檔案內容更新：版本照常加 1，仍是同一位供應商
    update = _upload(
        owner, "migration.supplier", [header, ["s-old-4", "包材公司（新）", "", "", "", ""]]
    )
    owner.ok(owner.import_verb(update, "params", {"params": {"existing_policy": "update"}}))
    batch = _commit(owner, erp_app, update)
    assert batch["result"] == {"created": 0, "updated": 1, "skipped": 0}
    after = owner.ok(owner.get(f"{SUPPLIERS}/{refs[3]}"))
    assert after["name"] == "包材公司（新）"
    assert after["row_version"] == second["row_version"] + 1
    assert after["profile"]["code"] == "S-OLD-4"


def test_supplier_update_without_profile_fails_row(
    owner: ErpUser,  # noqa: F811
    erp_app: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """更新時對象沒有交易資料（資料不一致）：不補建，整批失敗，`profile_missing` 指出列號。"""
    owner.ready()
    header = ["供應商編號", "供應商名稱"]
    supplier = owner.supplier("茶葉行", code="S-1")
    batch_id = _upload(owner, "migration.supplier", [header, ["S-1", "茶葉行（新）"]])
    owner.ok(owner.import_verb(batch_id, "params", {"params": {"existing_policy": "update"}}))
    # 交易資料讀不到（預檢以編號比對不受影響）
    monkeypatch.setattr(parties_service, "find_profile", lambda *_a, **_k: None)
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "failed"
    assert (batch["commit_error"]["code"], batch["commit_error"]["row_no"]) == (
        "profile_missing",
        2,
    )
    monkeypatch.undo()
    assert owner.ok(owner.get(f"{SUPPLIERS}/{supplier}"))["name"] == "茶葉行"


def test_possible_duplicate_is_warning_only(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    existing = owner.create_doc(CUSTOMERS, {"name": "王小明", "phone": "0912-345-678"})
    code = owner.ok(owner.get(f"{CUSTOMERS}/{existing}/profile"))["code"]
    rows = [PARTY_HEADER, ["C-NEW", "王先生", "", "0912345678", "", "", ""]]
    batch_id = _upload(owner, "migration.customer", rows)
    row = _rows(_batch(owner, batch_id))[2]
    assert (row["level"], row["code"]) == ("warning", "possible_duplicate")
    assert row["params"]["other_codes"] == code
    # 手機是個資，不寫進說明
    assert "0912" not in row["message"]
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "committed"
    assert sorted(c["name"] for c in _customers(owner)) == ["王先生", "王小明"]


def test_no_name_matching(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    existing = owner.create_doc(CUSTOMERS, {"name": "好客商行"})
    assert owner.ok(owner.get(f"{CUSTOMERS}/{existing}/profile"))["code"] == "C000001"
    rows = [PARTY_HEADER, ["C-NEW", "好客商行", "", "", "", "", ""]]
    batch_id = _upload(owner, "migration.customer", rows)
    row = _rows(_batch(owner, batch_id))[2]
    assert (row["level"], row["code"]) == ("ok", None)
    _commit(owner, erp_app, batch_id)
    assert [c["name"] for c in _customers(owner)] == ["好客商行", "好客商行"]


# --- 倉庫、會員 -------------------------------------------------------------------------


def test_warehouse_import(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    header = ["倉庫代號", "倉庫名稱", "倉庫類型"]
    rows = [header, ["W2", "中山店", "門市"], ["wh01", "總倉（改）", ""], ["W3", "內湖倉", ""]]
    batch_id = _upload(owner, "migration.warehouse", rows)
    got = {n: (r["level"], r["code"]) for n, r in _rows(_batch(owner, batch_id)).items()}
    assert got == {2: ("ok", None), 3: ("existing", "code_taken"), 4: ("ok", None)}
    batch = _commit(owner, erp_app, batch_id)
    assert batch["result"] == {"created": 2, "updated": 0, "skipped": 1}
    houses = {h["code"]: h for h in owner.ok(owner.get("/api/v1/inventory/warehouses"))["items"]}
    assert houses["W2"]["kind"] == "store" and houses["W3"]["kind"] == "warehouse"
    assert houses["WH01"]["name"] == "總倉"
    # 更新時不能改倉庫類型
    again = _upload(owner, "migration.warehouse", [header, ["W2", "中山門市", "一般倉庫"]])
    owner.ok(owner.import_verb(again, "params", {"params": {"existing_policy": "update"}}))
    row = _rows(_batch(owner, again))[2]
    assert (row["level"], row["code"]) == ("error", "warehouse_kind_locked")
    dup = _upload(owner, "migration.warehouse", [header, ["W9", "甲", ""], ["w9", "乙", ""]])
    assert {r["code"] for r in _batch(owner, dup)["rows"]} == {"duplicate_in_file"}


def test_member_phone_rules(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    existing = owner.create_doc(
        MEMBERS, {"name": "陳美玲", "member_no": "M0001", "phone": "0922000111"}
    )
    owner.create_doc(MEMBERS, {"name": "林小姐", "member_no": "M0005", "phone": "0955000555"})
    header = ["會員編號", "姓名", "手機", "生日"]
    rows = [
        header,
        ["M0002", "林志明", "0911111111", ""],
        ["M0003", "張小華", "0911-111-111", ""],
        ["M0009", "王小美", "0955-000-555", ""],
        ["", "陳小姐", "0922000111", "1990/05/20"],
        ["M0010", "李大同", "0933222444", "1990/05/20"],
    ]
    batch_id = _upload(owner, "migration.member", rows)
    by_row = _rows(_batch(owner, batch_id))
    got = {n: (r["level"], r["code"]) for n, r in by_row.items()}
    assert got == {
        2: ("error", "phone_duplicate_in_file"),
        3: ("error", "phone_duplicate_in_file"),
        4: ("error", "phone_taken"),
        5: ("existing", "phone_taken"),
        6: ("ok", None),
    }
    assert "0955" not in by_row[4]["message"] and "M0005" in by_row[4]["message"]
    assert by_row[5]["params"]["id"] == existing
    owner.ok(owner.import_verb(batch_id, "skip", {"rows": [2, 3, 4], "skip": True}))
    owner.ok(owner.import_verb(batch_id, "params", {"params": {"existing_policy": "update"}}))
    batch = _commit(owner, erp_app, batch_id)
    assert batch["result"] == {"created": 1, "updated": 1, "skipped": 0}
    listed = owner.ok(owner.get(f"{MEMBERS}?limit=200"))["items"]
    member = next(m for m in listed if m["id"] == existing)
    assert {m["member_no"] for m in listed} == {"M0001", "M0005", "M0010"}
    assert (member["name"], member["member_no"], member["birthday"]) == (
        "陳小姐",
        "M0001",
        "1990-05-20",
    )


def test_member_needs_retail(owner: ErpUser, prod_engine: Engine):  # noqa: F811
    company = owner.ready()
    _set_modules(prod_engine, company, drop="retail")
    batch_id = _upload(owner, "migration.member", [["會員編號", "姓名"], ["M1", "甲"]])
    row = _rows(_batch(owner, batch_id))[2]
    assert (row["level"], row["code"]) == ("error", "module_off")


# --- 身分與權限 -------------------------------------------------------------------------


def test_system_identity_creator(
    owner: ErpUser,  # noqa: F811
    erp_app: TestClient,  # noqa: F811
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    """背景寫入以系統身分代表按確認的人：服務層的建立者（`docs.account_id`）是確認的帳號。"""
    company = owner.ready()
    accountant = ErpUser(erp_app.app, prod_engine, "acc@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    seen: list[Any] = []
    original = items_service.create_item

    def spy(ctx: Any, body: dict[str, Any], *args: Any, **kw: Any) -> str:
        seen.append((ctx.account, docs.account_id(ctx)))
        return original(ctx, body, *args, **kw)

    monkeypatch.setattr(items_service, "create_item", spy)
    batch_id = _upload(
        owner, "migration.item", [ITEM_HEADER, ["A-1", "紅茶", "", "", "瓶", "", "45"]]
    )
    _commit(accountant, erp_app, batch_id)
    assert seen == [(None, accountant.account_id)]
    with prod_engine.connect() as conn:
        audit = conn.execute(
            text(
                "SELECT actor_kind, on_behalf_of_account_id FROM audit_log "
                "WHERE event = 'import.migration.item.commit'"
            )
        ).one()
        committed_by = conn.execute(
            text("SELECT committed_by FROM imp_batch WHERE id = :b"), {"b": batch_id}
        ).scalar_one()
    assert audit.actor_kind == "system"
    assert str(audit.on_behalf_of_account_id) == str(accountant.account_id)
    assert str(committed_by) == str(accountant.account_id)


def test_permissions(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):  # noqa: F811
    company = owner.ready()
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    accountant = ErpUser(erp_app.app, prod_engine, "acc@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    body = _csv([ITEM_HEADER, ["A-1", "紅茶", "", "", "瓶", "", "45"]])
    upload = {"file_name": "a.csv", "content_base64": base64.b64encode(body).decode(), "params": {}}
    res = keeper.post("/api/v1/imports/migration.item/upload", upload)
    assert error(res) == (403, "permission_denied")
    assert accountant.upload_import("migration.item", body, {}, "a.csv")


def test_template_roundtrip_with_problem_file(owner: ErpUser):  # noqa: F811
    """範本上傳後的問題清單（XLSX）仍帶範本種類，修正後可以直接重傳。"""
    owner.ready()
    res = owner.get("/api/v1/migration/templates/migration.item.xlsx")
    wb = load_workbook(io.BytesIO(res.content))
    data = wb["資料"]
    values = {"商品編號＊": "A-1", "品名＊": "紅茶", "庫存單位＊": "瓶", "零售含稅價": "1.234"}
    for cell in data[1]:
        if cell.value in values:
            data.cell(row=2, column=cell.column, value=values[cell.value])
    buf = io.BytesIO()
    wb.save(buf)
    batch_id = owner.upload_import("migration.item", buf.getvalue(), {}, "商品範本.xlsx")
    row = _rows(_batch(owner, batch_id))[2]
    assert row["code"] == "money_precision"
    problems = owner.get(f"{BATCHES}/{batch_id}/problems")
    sheet = load_workbook(io.BytesIO(problems.content))
    assert sheet["_fields"]["A2"].value == "migration.item@1"
    # 問題清單以範本為底（T3 m4）：下拉選單、必填標色、說明與範例頁照樣保留
    assert sheet.sheetnames == ["資料", "說明", "範例", "_fields"]
    template = wb["資料"]
    data = sheet["資料"]
    assert (
        len(data.data_validations.dataValidation)
        == len(template.data_validations.dataValidation)
        > 0
    )
    header = [c.value for c in data[1]]
    note = header.index("問題說明")
    assert header[:note] == [c.value for c in template[1]]
    assert data.cell(row=1, column=1).fill.fgColor.rgb == template.cell(1, 1).fill.fgColor.rgb
    assert data.cell(row=2, column=note + 1).value  # 這一列的問題說明
    price = header.index("零售含稅價") + 1
    assert data.cell(row=2, column=price).fill.fgColor.rgb.endswith(service.PROBLEM_FILL)
    assert data.cell(row=2, column=1).value == "A-1"
    # 修正後直接重傳問題清單
    data.cell(row=2, column=price, value="1.23")
    buf = io.BytesIO()
    sheet.save(buf)
    fixed = owner.upload_import("migration.item", buf.getvalue(), {}, "商品範本-問題.xlsx")
    assert _batch(owner, fixed)["summary"]["error"] == 0


# --- 修正第 1 輪 ------------------------------------------------------------------------


def _bundle_setup(user: ErpUser, app: TestClient) -> dict[str, dict[str, Any]]:
    rows = [
        ITEM_HEADER,
        ["A-1001", "紅茶", "", "", "瓶", "", "45"],
        ["B-2001", "手工皂", "", "", "個", "", "120"],
        ["C-3001", "茶杯", "", "", "個", "", "80"],
        ["SET-1", "紅茶禮盒", "", "組合商品", "組", "", "500"],
        ["SET-2", "茶杯組", "", "組合商品", "組", "", "300"],
    ]
    assert _commit(user, app, _upload(user, "migration.item", rows))["status"] == "committed"
    return _items(user)


def test_bundle_group_with_left_out_line_is_rejected(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    """同一個組合商品有一列略過（或框架檢查就有問題）時不能只寫入其他列：整批失敗、組成不變；
    把整個組合商品的列都略過時，其他組合商品照常匯入。"""
    owner.ready()
    got = _bundle_setup(owner, erp_app)
    header = ["組合商品編號", "單品編號", "每組數量"]
    rows = [
        header,
        ["SET-1", "A-1001", "6"],
        ["SET-1", "B-2001", "1"],
        ["SET-1", "C-3001", ""],
        ["SET-2", "C-3001", "2"],
    ]
    batch_id = _upload(owner, "migration.bundle_line", rows)
    row = _rows(_batch(owner, batch_id))[4]
    assert (row["level"], row["code"]) == ("error", "required_missing")
    owner.ok(owner.import_verb(batch_id, "skip", {"rows": [4], "skip": True}))
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "failed"
    error_ = batch["commit_error"]
    assert (error_["code"], error_["row_no"]) == ("bundle_group_invalid", 2)
    assert "SET-1 的第 4 列" in error_["message"]
    assert _items(owner)["SET-1"]["bundle_lines"] == []
    assert _items(owner)["SET-2"]["bundle_lines"] == []

    # 略過沒有問題的一列也一樣
    clean = _upload(owner, "migration.bundle_line", [header, *rows[1:3], rows[4]])
    owner.ok(owner.import_verb(clean, "skip", {"rows": [3], "skip": True}))
    batch = _commit(owner, erp_app, clean)
    assert (batch["status"], batch["commit_error"]["code"]) == ("failed", "bundle_group_invalid")

    # 整個 SET-1 都略過：SET-2 照常寫入（其他組合商品仍可部分匯入）
    owner.ok(owner.import_verb(batch_id, "recheck"))
    owner.ok(owner.import_verb(batch_id, "skip", {"rows": [2, 3, 4], "skip": True}))
    batch = _commit(owner, erp_app, batch_id)
    assert batch["status"] == "committed"
    after = _items(owner)
    assert after["SET-1"]["bundle_lines"] == []
    assert [(x["code"], x["qty"]) for x in after["SET-2"]["bundle_lines"]] == [("C-3001", "2")]
    assert got["SET-2"]["id"] == after["SET-2"]["id"]


def test_supplier_update_merges_bank_accounts(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    banks = [
        {"bank_code": "812", "account_no": "1111111111"},
        {"bank_code": "700", "account_no": "2222222222"},
    ]
    supplier = owner.supplier("茶葉行", code="S-1", bank_accounts=banks)
    header = ["供應商編號", "供應商名稱", "銀行代號", "銀行帳號"]
    for account, expected in (
        ("2222-2222-22", 2),  # 已有的帳號：不變
        ("3333-3333-33", 3),  # 新帳號：併入，不取代
    ):
        batch_id = _upload(owner, "migration.supplier", [header, ["S-1", "茶葉行", "700", account]])
        owner.ok(owner.import_verb(batch_id, "params", {"params": {"existing_policy": "update"}}))
        assert _commit(owner, erp_app, batch_id)["status"] == "committed"
        stored = owner.ok(owner.get(f"{SUPPLIERS}/{supplier}"))["profile"]["bank_accounts"]
        assert len(stored) == expected
    assert {(b["bank_code"], b["account_no"]) for b in stored} == {
        ("812", "1111111111"),
        ("700", "2222222222"),
        ("700", "3333333333"),
    }


def test_item_purchase_price(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    header = ["商品編號", "品名", "庫存單位", "最近進價"]
    batch_id = _upload(owner, "migration.item", [header, ["A-1", "紅茶", "瓶", "30.5"]])
    _commit(owner, erp_app, batch_id)
    item = _items(owner)["A-1"]
    assert item["purchase_price_minor"] == 3050
    update = _upload(owner, "migration.item", [header, ["A-1", "紅茶", "瓶", "35"]])
    owner.ok(owner.import_verb(update, "params", {"params": {"existing_policy": "update"}}))
    _commit(owner, erp_app, update)
    assert owner.doc(ITEMS, item["id"])["purchase_price_minor"] == 3500


def test_store_sale_import_rejects_empty_bundle(owner: ErpUser, erp_app: TestClient):  # noqa: F811
    owner.ready()
    rows = [ITEM_HEADER, ["SET-1", "紅茶禮盒", "4710000000017", "組合商品", "組", "", "500"]]
    _commit(owner, erp_app, _upload(owner, "migration.item", rows))
    store = owner.warehouse("中山店", kind="store")
    today = datetime.now(TAIPEI).date().isoformat()
    data = _csv([["日期", "條碼", "數量", "含稅金額"], [today, "4710000000017", "1", "500"]])
    batch_id = owner.upload_import(
        "store_sale", data, {"warehouse_id": store, "key_type": "barcode"}, "pos.csv"
    )
    row = owner.import_batch(batch_id)["rows"][0]
    assert (row["level"], row["code"]) == ("error", "bundle_empty")
    assert row["message"] == "組合商品「4710000000017」還沒有設定組成，請先到商品頁設定組成的單品"
