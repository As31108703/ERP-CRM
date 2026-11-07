"""正式模式的工單（子專案 2 §5.9）：用料快照、BOM 缺漏與直接填用料、狀態流程、作廢規則、
跨公司的 id。"""

from datetime import datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.platform.events import TAIPEI
from tests.erp.helpers import (
    BOMS,
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    WAREHOUSES,
    WORK_ORDERS,
    ErpUser,
)
from tests.prod_helpers import TAX_IDS, error

SOURCE = "mfg_work_order"


def _line(item: str, qty: str = "1", **fields: Any) -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty, **fields}


def _maker(user: ErpUser, tax_id: str = TAX_IDS[0]) -> str:
    return user.ready("manufacturing", tax_id)


def _from_wo(wo: str) -> dict[str, str]:
    return {"source_kind": SOURCE, "source_id": wo}


def _materials(user: ErpUser, wo: str) -> list[dict[str, Any]]:
    return user.doc(WORK_ORDERS, wo)["materials"]


def test_create_copies_bom_snapshot(owner: ErpUser):
    _maker(owner)
    main = owner.main_warehouse()
    fg = owner.item("成品甲", code="F1", item_type="finished", stock_unit="件")
    x = owner.item("鋼材", code="X1", item_type="material", stock_unit="公斤", allow_fraction=True)
    bom = owner.bom(fg, [_line(x, "20", scrap_pct="5")], base_qty="10")
    wo = owner.work_order(fg, "5", release=False)
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["status_label"], doc["source_kind"]) == ("draft", "草稿", "manual")
    assert doc["doc_no"].startswith("WO-")
    assert (doc["item_code"], doc["item_name"], doc["unit"]) == ("F1", "成品甲", "件")
    assert (doc["bom_id"], doc["bom_version"]) == (bom, 1)
    assert (doc["planned_qty"], doc["completed_qty"]) == ("5", "0")
    assert doc["issue_warehouse_id"] == doc["fg_warehouse_id"] == main
    assert doc["issue_warehouse_name"] == "總倉"
    assert (doc["subcontract"], doc["supplier_id"], doc["supplier_name"]) == (False, None, None)
    assert doc["next_action"] == {"verb": "release", "label": "下達工單"}
    assert (doc["create_actions"], doc["secondary_actions"]) == ([], [])
    [m] = doc["materials"]
    assert (m["item_code"], m["item_name"], m["unit"]) == ("X1", "鋼材", "公斤")
    assert (m["line_qty"], m["base_qty"], m["scrap_pct"], m["backflush"]) == ("20", "10", "5", True)
    # 5 × 20 ÷ 10 × 1.05
    assert m["required_qty"] == "10.5"
    assert (m["issued_qty"], m["returned_qty"], m["sent_qty"]) == ("0", "0", "0")

    # BOM 複製成新版本並啟用（X 改 30）：已開的工單用料不變
    res = owner.verb(BOMS, bom, "copy")
    assert res.status_code == 200, res.text
    b2 = res.json()["result"]
    res = owner.update_doc(BOMS, b2, {"lines": [_line(x, "30", scrap_pct="5")]})
    assert res.status_code == 200, res.text
    assert owner.verb(BOMS, b2, "activate").status_code == 200
    [m] = _materials(owner, wo)
    assert (m["line_qty"], m["required_qty"]) == ("20", "10.5")
    # 修改計畫數量時依快照重算應領量
    res = owner.update_doc(WORK_ORDERS, wo, {"planned_qty": "10"})
    assert res.status_code == 200, res.text
    [m] = _materials(owner, wo)
    assert (m["line_qty"], m["required_qty"]) == ("20", "21")
    # 新工單用新版本
    wo2 = owner.work_order(fg, "5", release=False)
    doc2 = owner.doc(WORK_ORDERS, wo2)
    assert (doc2["bom_id"], doc2["materials"][0]["required_qty"]) == (b2, "15.75")
    # 清單有狀態名稱
    rows = owner.ok(owner.get(WORK_ORDERS))["items"]
    assert {r["id"]: r["status_label"] for r in rows} == {wo: "草稿", wo2: "草稿"}


def test_bom_missing_and_manual_materials(owner: ErpUser):
    _maker(owner)
    fg = owner.item("成品乙", item_type="finished")
    x = owner.item("板材", item_type="material")
    y = owner.item("螺絲", item_type="material")
    res = owner.post(WORK_ORDERS, {"item_id": fg, "planned_qty": "3"})
    assert error(res) == (409, "bom_missing")
    assert res.json()["error"]["message"] == (
        "『成品乙』還沒有啟用的 BOM。請先建立並啟用 BOM，或在工單上直接填用料"
    )
    materials = [
        {"item_id": x, "line_qty": "2"},
        {"item_id": y, "line_qty": "1", "base_qty": "2", "backflush": False},
    ]
    wo = owner.work_order(fg, "3", release=False, materials=materials)
    doc = owner.doc(WORK_ORDERS, wo)
    assert doc["bom_id"] is None
    assert [(m["required_qty"], m["backflush"]) for m in doc["materials"]] == [
        ("6", True),
        # 3 × 1 ÷ 2 = 1.5，不允許小數 → 2
        ("2", False),
    ]
    # 主件只能是半成品或製成品；用料不能重複
    res = owner.post(WORK_ORDERS, {"item_id": x, "planned_qty": "1", "materials": materials})
    assert error(res) == (422, "payload_invalid")
    dup = [{"item_id": x, "line_qty": "1"}, {"item_id": x, "line_qty": "2"}]
    res = owner.post(WORK_ORDERS, {"item_id": fg, "planned_qty": "1", "materials": dup})
    assert error(res) == (422, "payload_invalid")
    # 組合商品
    bundle = owner.item(
        "禮盒", item_type="bundle", bundle_lines=[{"component_item_id": x, "qty": "1"}]
    )
    res = owner.post(WORK_ORDERS, {"item_id": bundle, "planned_qty": "1", "materials": materials})
    assert error(res) == (409, "bundle_not_stocked")
    # 委外：沒有供應商 422 supplier_required；有預設供應商時帶入，材料一律倒扣
    res = owner.post(
        WORK_ORDERS,
        {"item_id": fg, "planned_qty": "1", "subcontract": True, "materials": materials},
    )
    assert error(res) == (422, "supplier_required")
    vendor = owner.supplier("精工電鍍")
    sub = owner.item(
        "電鍍件", item_type="semi", replenish="subcontract", default_supplier_id=vendor
    )
    wo = owner.work_order(sub, "2", release=False, materials=materials)
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["subcontract"], doc["supplier_id"], doc["supplier_name"]) == (
        True,
        vendor,
        "精工電鍍",
    )
    assert [m["backflush"] for m in doc["materials"]] == [True, True]


def test_unsubcontract_restores_bom_backflush_and_qty_field(owner: ErpUser):
    _maker(owner)
    vendor = owner.supplier("精工電鍍")
    sub = owner.item(
        "電鍍件", item_type="semi", replenish="subcontract", default_supplier_id=vendor
    )
    x = owner.item("鐵件", item_type="material")
    y = owner.item("藥水", item_type="material")
    owner.bom(sub, [_line(x, "1", backflush=False), _line(y, "1")])
    wo = owner.work_order(sub, "2", release=False)
    doc = owner.doc(WORK_ORDERS, wo)
    assert doc["subcontract"] is True
    assert [m["backflush"] for m in doc["materials"]] == [True, True]
    # 取消委外：倒扣設定改回 BOM 的
    assert owner.update_doc(WORK_ORDERS, wo, {"subcontract": False}).status_code == 200
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["subcontract"], doc["supplier_id"]) == (False, None)
    assert [m["backflush"] for m in doc["materials"]] == [False, True]
    # 算出的應領量超出範圍：標示工單的 planned_qty
    big = [{"item_id": x, "line_qty": "10"}]
    res = owner.post(
        WORK_ORDERS,
        {"item_id": sub, "planned_qty": "99999999999999", "subcontract": False, "materials": big},
    )
    assert error(res) == (422, "quantity_invalid")
    assert res.json()["error"]["detail"]["field"] == "planned_qty"
    res = owner.update_doc(WORK_ORDERS, wo, {"planned_qty": "99999999999999", "materials": big})
    assert error(res) == (422, "quantity_invalid")
    assert res.json()["error"]["detail"]["field"] == "planned_qty"


def test_status_machine(owner: ErpUser):
    _maker(owner)
    main = owner.main_warehouse()
    fg = owner.item("成品丙", item_type="finished")
    x = owner.item("鋁條", item_type="material")
    owner.bom(fg, [_line(x, "2", backflush=False)])
    owner.stock(x, main, "100")
    wo = owner.work_order(fg, "10", release=False)
    # 草稿不能領料
    res = owner.post(ISSUES, _from_wo(wo))
    assert error(res) == (409, "doc_status")
    assert "草稿" in res.json()["error"]["message"]
    assert owner.verb(WORK_ORDERS, wo, "release").status_code == 200
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["status_label"], doc["next_action"]) == ("released", "已下達", None)
    # 還有沒領的料：領料排在完工入庫之前
    assert doc["create_actions"] == [
        {"kind": "mfg_issue", "label": "領料"},
        {"kind": "mfg_fg_receipt", "label": "完工入庫"},
    ]
    assert [a["verb"] for a in doc["secondary_actions"]] == ["complete", "close"]
    # 下達後不能修改
    res = owner.update_doc(WORK_ORDERS, wo, {"materials": [{"item_id": x, "line_qty": "3"}]})
    assert error(res) == (409, "doc_status")
    # 第一筆領料過帳後生產中
    owner.issue(wo, [{"wo_material_id": doc["materials"][0]["id"], "qty": "5"}])
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["status_label"]) == ("in_progress", "生產中")
    assert doc["create_actions"] == [
        {"kind": "mfg_issue", "label": "領料"},
        {"kind": "mfg_fg_receipt", "label": "完工入庫"},
        {"kind": "mfg_material_return", "label": "退料"},
    ]
    # 完工數量不足而沒有原因
    res = owner.verb(WORK_ORDERS, wo, "complete")
    assert error(res) == (422, "complete_reason_required")
    res = owner.verb(WORK_ORDERS, wo, "complete", {"reason": "訂單取消"})
    assert res.status_code == 200, res.text
    doc = owner.doc(WORK_ORDERS, wo)
    today = datetime.now(TAIPEI).date().isoformat()
    assert (doc["status"], doc["completed_on"], doc["complete_reason"]) == (
        "completed",
        today,
        "訂單取消",
    )
    assert [a["verb"] for a in doc["secondary_actions"]] == ["close"]
    # 已完工仍可領料
    draft = owner.create_doc(ISSUES, _from_wo(wo))
    # 結案後領料、退料的建立與過帳都 409
    assert owner.verb(WORK_ORDERS, wo, "close").status_code == 200
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["status_label"], doc["closed_on"]) == ("closed", "已結案", today)
    assert (doc["create_actions"], doc["secondary_actions"]) == ([], [])
    for base in (ISSUES, MAT_RETURNS):
        res = owner.post(base, _from_wo(wo))
        assert error(res) == (409, "doc_status")
        assert "已結案" in res.json()["error"]["message"]
        assert doc["doc_no"] in res.json()["error"]["message"]
    # 結案時下游的草稿一併作廢（審查 M3），不留下再也不能過帳的草稿
    voided = owner.doc(ISSUES, draft)
    assert (voided["status"], voided["void_reason"]) == (
        "voided",
        f"工單 {doc['doc_no']} 結案，一併作廢",
    )
    assert error(owner.verb(ISSUES, draft, "post")) == (409, "doc_status")
    assert error(owner.verb(WORK_ORDERS, wo, "close")) == (409, "doc_status")
    rows = owner.ok(owner.get(WORK_ORDERS))["items"]
    assert [(r["status"], r["status_label"]) for r in rows] == [("closed", "已結案")]


def test_void_rules(owner: ErpUser):
    _maker(owner)
    main = owner.main_warehouse()
    fg = owner.item("成品丁", item_type="finished")
    x = owner.item("鐵片", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")
    # 已下達、沒有任何單據：可以作廢
    wo = owner.work_order(fg, "2")
    assert owner.doc(WORK_ORDERS, wo)["void"] == {
        "allowed": True,
        "reason": None,
        "alternative": None,
    }
    res = owner.verb(WORK_ORDERS, wo, "void", {"reason": "重複開單"})
    assert res.status_code == 200, res.text
    doc = owner.doc(WORK_ORDERS, wo)
    assert (doc["status"], doc["status_label"], doc["void_reason"]) == (
        "voided",
        "已作廢",
        "重複開單",
    )
    assert doc["void"]["allowed"] is False
    # 有已過帳的領料：409 doc_has_downstream，替代做法是結案
    wo2 = owner.work_order(fg, "2")
    owner.issue(wo2)
    doc = owner.doc(WORK_ORDERS, wo2)
    assert doc["void"]["allowed"] is False
    assert doc["void"]["alternative"] == {"kind": None, "verb": "close", "label": "結案"}
    res = owner.verb(WORK_ORDERS, wo2, "void", {"reason": "不做了"})
    assert error(res) == (409, "doc_has_downstream")
    detail = res.json()["error"]["detail"]
    assert detail["reason"] == "這張工單已經有領料或完工入庫，不能作廢"
    assert detail["alternative"]["verb"] == "close"
    assert detail["alternative"]["label"] == "結案"
    # 流程：工單 → 領料單
    assert [f["kind"] for f in doc["flow"]] == ["mfg_work_order", "mfg_issue"]
    # 結案（替代做法）可以執行
    assert owner.verb(WORK_ORDERS, wo2, "close").status_code == 200
    assert error(owner.verb(WORK_ORDERS, wo2, "void", {"reason": "x"})) == (409, "doc_status")
    # 作廢工單時下游的草稿一併作廢
    wo4 = owner.work_order(fg, "2")
    draft = owner.create_doc(ISSUES, _from_wo(wo4))
    assert owner.verb(WORK_ORDERS, wo4, "void", {"reason": "取消"}).status_code == 200
    doc = owner.doc(ISSUES, draft)
    assert (doc["status"], doc["void"]["allowed"]) == ("voided", False)
    assert doc["void_reason"] == f"工單 {owner.doc(WORK_ORDERS, wo4)['doc_no']} 作廢，一併作廢"
    # 草稿也可以作廢；沒有原因 422
    wo3 = owner.work_order(fg, "1", release=False)
    assert error(owner.verb(WORK_ORDERS, wo3, "void", {})) == (422, "void_reason_required")
    assert owner.verb(WORK_ORDERS, wo3, "void", {"reason": "打錯"}).status_code == 200


def test_cross_company_ids_hidden(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    _maker(owner, TAX_IDS[0])
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    _maker(other, TAX_IDS[1])
    secret = other.item("乙公司機密成品", item_type="finished")
    their_raw = other.item("乙公司原料", item_type="material")
    their_bom = other.bom(secret, [_line(their_raw)])
    their_house = other.warehouse("乙公司秘密倉")
    other.stock(their_raw, other.main_warehouse(), "10")
    their_wo = other.work_order(secret, "1")

    fg = owner.item("成品", item_type="finished")
    x = owner.item("原料", item_type="material")
    owner.bom(fg, [_line(x, backflush=False)])
    owner.stock(x, owner.main_warehouse(), "10")

    res = owner.post(WORK_ORDERS, {"item_id": secret, "planned_qty": "1"})
    assert res.status_code == 404 and "乙公司" not in res.text
    res = owner.post(WORK_ORDERS, {"item_id": fg, "planned_qty": "1", "bom_id": their_bom})
    assert res.status_code == 404 and "乙公司" not in res.text
    res = owner.post(
        WORK_ORDERS, {"item_id": fg, "planned_qty": "1", "issue_warehouse_id": their_house}
    )
    assert res.status_code == 404 and "乙公司" not in res.text
    res = owner.post(
        WORK_ORDERS,
        {"item_id": fg, "planned_qty": "1", "materials": [{"item_id": their_raw, "line_qty": "1"}]},
    )
    assert res.status_code == 404 and "乙公司" not in res.text
    assert error(owner.get(f"{WORK_ORDERS}/{their_wo}")) == (404, "doc_missing")
    # 領料單的工單是另一家公司的
    res = owner.post(ISSUES, {"work_order_id": their_wo, "lines": []})
    assert error(res) == (404, "doc_missing")
    assert error(owner.post(ISSUES, _from_wo(their_wo))) == (404, "doc_missing")
    assert error(owner.post(MAT_RETURNS, _from_wo(their_wo))) == (404, "doc_missing")
    # 用料屬於同公司的另一張工單
    wo_a = owner.work_order(fg, "1")
    wo_b = owner.work_order(fg, "1")
    other_material = _materials(owner, wo_b)[0]["id"]
    res = owner.post(
        ISSUES, {"work_order_id": wo_a, "lines": [{"wo_material_id": other_material, "qty": "1"}]}
    )
    assert error(res) == (422, "payload_invalid")
    their_material = _materials(other, their_wo)[0]["id"]
    res = owner.post(
        ISSUES, {"work_order_id": wo_a, "lines": [{"wo_material_id": their_material, "qty": "1"}]}
    )
    assert error(res) == (422, "payload_invalid")
    assert "乙公司" not in res.text
    # 倉庫清單沒有洩漏
    assert "乙公司" not in owner.get(WAREHOUSES).text
    assert owner.ok(owner.get(WORK_ORDERS))["items"][0]["id"] in (wo_a, wo_b)


def test_close_voids_draft_downstream(owner: ErpUser):
    """結案比照作廢：下游的領料、退料、完工入庫草稿一併作廢，已過帳的不動（審查 M3）。"""
    _maker(owner)
    main = owner.main_warehouse()
    fg = owner.item("成品戊", item_type="finished")
    x = owner.item("銅片", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")
    wo = owner.work_order(fg, "4")
    posted = owner.issue(wo)
    drafts = [
        (ISSUES, owner.create_doc(ISSUES, _from_wo(wo))),
        (MAT_RETURNS, owner.create_doc(MAT_RETURNS, _from_wo(wo))),
        (FG_RECEIPTS, owner.create_doc(FG_RECEIPTS, {**_from_wo(wo), "qty": "1"})),
    ]
    assert owner.verb(WORK_ORDERS, wo, "close").status_code == 200
    no = owner.doc(WORK_ORDERS, wo)["doc_no"]
    for base, doc_id in drafts:
        doc = owner.doc(base, doc_id)
        assert (doc["status"], doc["void_reason"]) == ("voided", f"工單 {no} 結案，一併作廢")
    assert owner.doc(ISSUES, posted)["status"] == "posted"
    assert owner.balances(main)[(x, main)] == "6"


def test_fk_indexes_exist(prod_engine: Engine):
    """migration 20261104000107：領料、退料明細的用料與工單的 BOM 欄位有索引（審查 M7）。"""
    with prod_engine.connect() as conn:
        names = set(
            conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
            ).scalars()
        )
    assert {
        "mfg_issue_line_material_idx",
        "mfg_material_return_line_material_idx",
        "mfg_work_order_bom_idx",
    } <= names
