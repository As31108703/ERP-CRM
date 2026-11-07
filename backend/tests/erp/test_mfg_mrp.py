"""正式模式的物料需求規劃（子專案 2 §5.9）：多階展開與日期、供給與已下達工單、安全存量與組合
商品、沒有 BOM 與草稿提示、轉單、重複轉單與舊的計算、供應商必填、過期提示、跨公司的 id，
以及 `/erp/options` 的補貨方式。

共同資料：F 成品前置 2 天、S 半成品前置 3 天、X 原料前置 5 天且訂購倍數 10；
BOM F = S×1 + X×1、S = X×2；在庫 F 2、S 0、X 5；客戶訂單 F 10、交期 11/20；今天 11/5。"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.manufacturing import mrp
from tests.erp.helpers import ITEMS, ORDERS, SALES_ORDERS, WORK_ORDERS, ErpUser, add_member
from tests.prod_helpers import TAX_IDS, error

RUNS = "/api/v1/manufacturing/mrp/runs"
TODAY = date(2026, 11, 5)


@dataclass
class World:
    company: str
    main: str
    f: str
    s: str
    x: str
    customer: str
    so: str
    so_no: str


def _line(item: str, qty: str = "1") -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty}


def _world(
    owner: ErpUser, tax_id: str = TAX_IDS[0], *, company: str | None = None, **x_fields: Any
) -> World:
    """建立共同資料；`company` 已建好時沿用（例如要先建供應商給 X 當預設供應商）。"""
    company = company or owner.ready("manufacturing", tax_id)
    main = owner.main_warehouse()
    f = owner.item("成品 F", code="F", item_type="finished", stock_unit="件", lead_time_days=2)
    s = owner.item("半成品 S", code="S", item_type="semi", stock_unit="件", lead_time_days=3)
    x = owner.item(
        "原料 X",
        code="X",
        item_type="material",
        stock_unit="件",
        lead_time_days=5,
        order_multiple="10",
        **x_fields,
    )
    owner.bom(s, [_line(x, "2")])
    owner.bom(f, [_line(s), _line(x)])
    owner.stock(f, main, "2")
    owner.stock(x, main, "5")
    customer = owner.create_customer("客戶甲")
    so = owner.confirmed_order(
        customer,
        [{"item_id": f, "qty": "10", "unit_price_minor": 10000}],
        delivery_date="2026-11-20",
    )
    so_no = owner.doc(SALES_ORDERS, so)["doc_no"]
    return World(company, main, f, s, x, customer, so, so_no)


def _compute(engine: Engine, w: World) -> dict[str, mrp.PlannedLine]:
    with Session(engine) as db:
        lines = mrp.compute(db, uuid.UUID(w.company), TODAY)
    return {str(p.item_id): p for p in lines}


def _run(owner: ErpUser) -> dict[str, Any]:
    res = owner.post(RUNS, {})
    assert res.status_code == 200, res.text
    run = owner.ok(owner.get(f"{RUNS}/latest"))["run"]
    assert run["id"] == res.json()["result"]
    return run


def _by_item(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {line["item_id"]: line for line in run["lines"]}


def _count(engine: Engine, table: str, company: str) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(f"SELECT count(*) FROM {table} WHERE workspace_id = :c"), {"c": company}
        ).scalar_one()


def test_two_level_suggestions(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    got = _compute(prod_engine, w)
    assert set(got) == {w.f, w.s, w.x}
    f, s, x = got[w.f], got[w.s], got[w.x]
    assert (f.kind, f.qty, f.due_date, f.release_date, f.late) == (
        "make",
        8,
        date(2026, 11, 20),
        date(2026, 11, 18),
        False,
    )
    assert f.reason == f"訂單 {w.so_no} 需要 10 件，現有 2 件，在途 0 件"
    assert w.so_no.startswith("SO-")
    assert (s.kind, s.qty, s.due_date, s.release_date) == (
        "make",
        8,
        date(2026, 11, 18),
        date(2026, 11, 15),
    )
    assert s.reason == "建議生產「成品 F」需要 8 件，現有 0 件，在途 0 件"
    # 淨需求 8 + 16 − 5 = 19，取到 10 的倍數
    assert (x.kind, x.qty, x.due_date, x.release_date) == (
        "buy",
        20,
        date(2026, 11, 15),
        date(2026, 11, 10),
    )
    assert x.reason == (
        "建議生產「成品 F」需要 8 件、建議生產「半成品 S」需要 16 件，現有 5 件，在途 0 件"
    )
    with Session(prod_engine) as db:
        order = [p.item_id for p in mrp.compute(db, uuid.UUID(w.company), TODAY)]
    assert order == [uuid.UUID(w.f), uuid.UUID(w.s), uuid.UUID(w.x)]
    # 計算只讀取：沒有寫任何計算結果
    assert _count(prod_engine, "mfg_mrp_run", w.company) == 0
    # 晚於下單日計算：已落後
    with Session(prod_engine) as db:
        late = {
            p.item_id: p.late for p in mrp.compute(db, uuid.UUID(w.company), date(2026, 11, 16))
        }
    assert late[uuid.UUID(w.f)] is False and late[uuid.UUID(w.x)] is True


def test_supply_and_open_work_orders(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    supplier = owner.supplier("供應商甲")
    po = owner.create_doc(
        ORDERS, {"supplier_id": supplier, "lines": [{"item_id": w.x, "qty": "10"}]}
    )
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    wo = owner.work_order(w.s, "8")
    wo_no = owner.doc(WORK_ORDERS, wo)["doc_no"]
    [m] = owner.doc(WORK_ORDERS, wo)["materials"]
    assert (m["required_qty"], m["issued_qty"]) == ("16", "0")
    got = _compute(prod_engine, w)
    # S 的相依需求 8 由已下達工單 8 件補足
    assert set(got) == {w.f, w.x}
    x = got[w.x]
    # 需求 8 + 16，供給 5 + 10，淨需求 9 → 10
    assert x.qty == 10
    assert x.reason == (
        f"工單 {wo_no} 需要 16 件、建議生產「成品 F」需要 8 件，現有 5 件，在途 10 件"
    )
    # 工單沒有預計開工日：需求視為今天，今天就不足
    assert (x.due_date, x.late) == (TODAY, True)
    # 已領的部分不再算需求：領 5 件之後工單只剩 11 件
    owner.issue(wo, [{"wo_material_id": m["id"], "qty": "5"}])
    got = _compute(prod_engine, w)
    assert got[w.x].reason.startswith(f"工單 {wo_no} 需要 11 件、建議生產「成品 F」需要 8 件")


def test_safety_stock_and_bundle_demand(owner: ErpUser, prod_engine: Engine):
    company = owner.ready("manufacturing")
    g = owner.item("安全存量品", stock_unit="個", safety_stock="5", lead_time_days=1)
    a = owner.item("單品 A", stock_unit="個")
    c = owner.item("單品 C", stock_unit="個")
    box = owner.item(
        "禮盒",
        item_type="bundle",
        bundle_lines=[{"component_item_id": a, "qty": "2"}, {"component_item_id": c, "qty": "1"}],
    )
    customer = owner.create_customer("客戶甲")
    so = owner.confirmed_order(customer, [{"item_id": box, "qty": "3", "unit_price_minor": 100}])
    so_no = owner.doc(SALES_ORDERS, so)["doc_no"]
    with Session(prod_engine) as db:
        got = {str(p.item_id): p for p in mrp.compute(db, uuid.UUID(company), TODAY)}
    assert set(got) == {g, a, c}
    assert (got[g].kind, got[g].qty) == ("buy", 5)
    # 只因安全存量不足：今天下單、前置天數後到貨，不算落後
    assert (got[g].due_date, got[g].release_date, got[g].late) == (date(2026, 11, 6), TODAY, False)
    assert got[g].reason == "現有 0 個，在途 0 個，安全存量 5 個"
    # 組合商品展開成單品；沒有交期視為今天
    assert (got[a].qty, got[c].qty) == (6, 3)
    assert got[a].reason == f"訂單 {so_no} 需要 6 個，現有 0 個，在途 0 個"
    assert got[a].due_date == TODAY


def test_no_bom_and_drafts_hint(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    plain = owner.item("沒有 BOM 的成品", item_type="finished", stock_unit="件")
    owner.confirmed_order(w.customer, [{"item_id": plain, "qty": "4", "unit_price_minor": 100}])
    wo = owner.work_order(w.f, "3", release=False)
    wo_no = owner.doc(WORK_ORDERS, wo)["doc_no"]
    supplier = owner.supplier("供應商甲")
    po = owner.create_doc(
        ORDERS, {"supplier_id": supplier, "lines": [{"item_id": w.x, "qty": "7"}]}
    )
    po_no = owner.doc(ORDERS, po)["doc_no"]
    got = _compute(prod_engine, w)
    assert got[plain].kind == "make" and got[plain].qty == 4
    assert got[plain].reason.endswith("，沒有使用中的 BOM")
    # 草稿不計入：建議量照舊，只列出單號
    assert got[w.f].qty == 8
    assert got[w.f].drafts == [{"kind": "mfg_work_order", "doc_no": wo_no}]
    assert got[w.x].qty == 20
    assert got[w.x].drafts == [{"kind": "pur_order", "doc_no": po_no}]
    assert got[w.s].drafts == []


def test_convert_creates_drafts(owner: ErpUser, prod_engine: Engine):
    company = owner.ready("manufacturing")
    supplier = owner.supplier("鋼料行")
    w = _world(owner, company=company, default_supplier_id=supplier)
    run = _run(owner)
    assert run["stale"] is False and run["run_by_name"]
    lines = _by_item(run)
    assert set(lines) == {w.f, w.s, w.x}
    x = lines[w.x]
    assert {k: x[k] for k in ("kind", "kind_label", "code", "name", "unit", "qty")} == {
        "kind": "buy",
        "kind_label": "外購",
        "code": "X",
        "name": "原料 X",
        "unit": "件",
        "qty": "20",
    }
    assert (x["supplier_id"], x["supplier_name"]) == (supplier, "鋼料行")
    assert (x["drafts"], x["converted"]) == ([], None)
    assert lines[w.f]["supplier_id"] is None
    res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [ln["id"] for ln in run["lines"]]})
    assert res.status_code == 200, res.text
    first = res.json()["result"]

    after = _by_item(owner.ok(owner.get(f"{RUNS}/latest"))["run"])
    po_id = after[w.x]["converted"]["id"]
    assert first == po_id
    po = owner.doc(ORDERS, po_id)
    assert (po["status"], po["source_kind"], po["source_id"]) == ("draft", "mfg_mrp_run", run["id"])
    assert after[w.x]["converted"] == {"kind": "pur_order", "id": po_id, "doc_no": po["doc_no"]}
    [pl] = po["lines"]
    assert (pl["item_id"], pl["qty"], pl["expected_date"]) == (w.x, "20", x["due_date"])
    for item in (w.f, w.s):
        conv = after[item]["converted"]
        assert conv["kind"] == "mfg_work_order"
        wo = owner.doc(WORK_ORDERS, conv["id"])
        assert conv["doc_no"] == wo["doc_no"]
        assert (wo["status"], wo["source_kind"], wo["source_id"]) == (
            "draft",
            "mfg_mrp_run",
            run["id"],
        )
        assert (wo["item_id"], wo["planned_qty"], wo["subcontract"]) == (item, "8", False)
        assert (wo["planned_start"], wo["planned_end"]) == (
            after[item]["release_date"],
            after[item]["due_date"],
        )
    assert _count(prod_engine, "pur_order", company) == 1
    assert _count(prod_engine, "mfg_work_order", company) == 2


def test_convert_twice_and_stale_run_rejected(owner: ErpUser, prod_engine: Engine):
    company = owner.ready("manufacturing")
    supplier = owner.supplier("鋼料行")
    w = _world(owner, company=company, default_supplier_id=supplier)
    run = _run(owner)
    x_line = _by_item(run)[w.x]["id"]
    f_line = _by_item(run)[w.f]["id"]
    assert owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [x_line]}).status_code == 200
    counts = (
        _count(prod_engine, "pur_order", company),
        _count(prod_engine, "mfg_work_order", company),
    )
    assert counts == (1, 0)
    # 同一列再轉（連同還沒轉的 F）：整筆不轉
    res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [f_line, x_line]})
    assert error(res) == (409, "mrp_line_converted")
    # 再計算一次後，用舊的計算轉單
    _run(owner)
    res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [f_line]})
    assert error(res) == (409, "mrp_run_stale")
    assert (
        _count(prod_engine, "pur_order", company),
        _count(prod_engine, "mfg_work_order", company),
    ) == counts
    # 新的計算：X 的草稿採購單不計入，只列出單號
    latest = _by_item(owner.ok(owner.get(f"{RUNS}/latest"))["run"])
    assert [d["kind"] for d in latest[w.x]["drafts"]] == ["pur_order"]


def test_supplier_required(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    run = _run(owner)
    lines = _by_item(run)
    res = owner.post(
        f"{RUNS}/{run['id']}/convert", {"line_ids": [lines[w.f]["id"], lines[w.x]["id"]]}
    )
    assert error(res) == (422, "supplier_required")
    assert res.json()["error"]["detail"]["items"] == [
        {"item_id": w.x, "code": "X", "name": "原料 X"}
    ]
    assert _count(prod_engine, "pur_order", w.company) == 0
    assert _count(prod_engine, "mfg_work_order", w.company) == 0
    after = _by_item(owner.ok(owner.get(f"{RUNS}/latest"))["run"])
    assert all(line["converted"] is None for line in after.values())
    # 格式不對的 body
    assert error(owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": []})) == (
        422,
        "payload_invalid",
    )
    assert error(owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [str(uuid.uuid4())]})) == (
        404,
        "record_missing",
    )
    # 照提示補上預設供應商：不必重新計算，同一次計算就能轉單（轉單時讀商品目前的供應商）
    supplier = owner.supplier("鋼料行")
    res = owner.update_doc(ITEMS, w.x, {"default_supplier_id": supplier})
    assert res.status_code == 200, res.text
    assert owner.ok(owner.get(f"{RUNS}/latest"))["run"]["stale"] is False
    res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [lines[w.x]["id"]]})
    assert res.status_code == 200, res.text
    po = owner.doc(ORDERS, res.json()["result"])
    assert po["supplier_id"] == supplier
    after = _by_item(owner.ok(owner.get(f"{RUNS}/latest"))["run"])
    assert (after[w.x]["supplier_id"], after[w.x]["supplier_name"]) == (supplier, "鋼料行")


def test_stale_flag(owner: ErpUser):
    company = owner.ready("manufacturing")
    supplier = owner.supplier("鋼料行")
    w = _world(owner, company=company)
    assert owner.ok(owner.get(f"{RUNS}/latest")) == {"run": None}
    run = _run(owner)
    assert run["stale"] is False
    owner.receive(supplier, w.x, "1", 100)
    assert owner.ok(owner.get(f"{RUNS}/latest"))["run"]["stale"] is True


def _stale_convert_rejected(owner: ErpUser, engine: Engine, w: World, run: dict[str, Any]) -> None:
    latest = owner.ok(owner.get(f"{RUNS}/latest"))["run"]
    assert latest["id"] == run["id"] and latest["stale"] is True
    counts = (_count(engine, "pur_order", w.company), _count(engine, "mfg_work_order", w.company))
    res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [_by_item(run)[w.f]["id"]]})
    assert error(res) == (409, "mrp_run_stale")
    assert "重新計算" in res.json()["error"]["message"]
    assert (
        _count(engine, "pur_order", w.company),
        _count(engine, "mfg_work_order", w.company),
    ) == counts


def test_confirming_po_outside_mrp_makes_run_stale(owner: ErpUser, prod_engine: Engine):
    company = owner.ready("manufacturing")
    supplier = owner.supplier("鋼料行")
    w = _world(owner, company=company)
    po = owner.create_doc(
        ORDERS, {"supplier_id": supplier, "lines": [{"item_id": w.x, "qty": "20"}]}
    )
    run = _run(owner)
    assert run["stale"] is False
    # 確認採購單不寫事件，但會讓計算過時
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    _stale_convert_rejected(owner, prod_engine, w, run)


def test_releasing_wo_outside_mrp_makes_run_stale(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    wo = owner.work_order(w.s, "8", release=False)
    run = _run(owner)
    assert run["stale"] is False
    assert owner.verb(WORK_ORDERS, wo, "release").status_code == 200
    _stale_convert_rejected(owner, prod_engine, w, run)


def test_convert_lines_one_after_another(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    run = _run(owner)
    lines = _by_item(run)
    # 轉出的單據不會讓同一次計算過時：其他列可以接著轉
    for item in (w.f, w.s):
        res = owner.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [lines[item]["id"]]})
        assert res.status_code == 200, res.text
        assert owner.ok(owner.get(f"{RUNS}/latest"))["run"]["stale"] is False
    after = _by_item(owner.ok(owner.get(f"{RUNS}/latest"))["run"])
    assert {after[i]["converted"]["kind"] for i in (w.f, w.s)} == {"mfg_work_order"}
    assert after[w.x]["converted"] is None
    assert _count(prod_engine, "mfg_work_order", w.company) == 2


def test_cross_company_line_hidden(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    _world(other, TAX_IDS[1])
    their = _run(other)
    _world(owner, TAX_IDS[0])
    assert owner.ok(owner.get(f"{RUNS}/latest")) == {"run": None}
    res = owner.post(
        f"{RUNS}/{their['id']}/convert", {"line_ids": [ln["id"] for ln in their["lines"]]}
    )
    assert error(res) == (404, "record_missing")
    # 自己的計算也不能轉別家公司的列
    mine = _run(owner)
    res = owner.post(f"{RUNS}/{mine['id']}/convert", {"line_ids": [their["lines"][0]["id"]]})
    assert error(res) == (404, "record_missing")
    other_company = other.ok(other.get(f"{RUNS}/latest"))["run"]
    assert all(line["converted"] is None for line in other_company["lines"])


def test_options_replenish_kinds(owner: ErpUser):
    owner.ready("manufacturing")
    out = owner.ok(owner.get("/api/v1/erp/options"))
    assert out["replenish_kinds"] == [
        {"value": "buy", "label": "外購"},
        {"value": "make", "label": "自製"},
        {"value": "subcontract", "label": "委外加工"},
    ]
    # 每個選項都是商品接受的值
    for kind in out["replenish_kinds"]:
        res = owner.post(
            "/api/v1/inventory/items",
            {"name": f"補貨 {kind['value']}", "item_type": "material", "replenish": kind["value"]},
        )
        assert res.status_code == 200, res.text


def test_permissions(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    w = _world(owner)
    run = _run(owner)
    viewer = ErpUser(erp_app.app, prod_engine, "viewer@example.com")
    add_member(prod_engine, viewer, w.company, "accountant")
    assert viewer.ok(viewer.get(f"{RUNS}/latest"))["run"]["id"] == run["id"]
    assert error(viewer.post(RUNS, {}))[0] == 403
    res = viewer.post(f"{RUNS}/{run['id']}/convert", {"line_ids": [run["lines"][0]["id"]]})
    assert error(res)[0] == 403
