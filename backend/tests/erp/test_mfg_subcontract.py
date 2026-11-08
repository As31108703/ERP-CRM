"""正式模式的委外加工精簡版（子專案 2 §5.9）：協力廠倉、發料到協力廠、委外完工入庫與加工費事件、
補填加工費、作廢的反向事件、跨公司的供應商與 MRP 委外建議。

共同資料：供應商「精工電鍍」、委外半成品 P（補貨方式委外加工、預設供應商精工電鍍），
BOM P = X×1 公斤，委外單價 12500 分；總倉 X 10 公斤。"""

import io
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.manufacturing import subcontract
from src.platform.permissions import ROLE_PERMISSIONS
from tests.erp.helpers import (
    DAILY_REPORT,
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    WAREHOUSES,
    WORK_ORDERS,
    ErpUser,
    add_member,
)
from tests.prod_helpers import TAX_IDS, error

SOURCE = "mfg_work_order"
FEE_EVENT = "purchasing.subcontract_fee_posted"
SUPPLIER = "精工電鍍"
HOUSE = "精工電鍍（委外）"
CONSUMED = "協力廠倉的材料已被完工入庫倒扣或調出，請先作廢那張完工入庫單或把材料調回協力廠倉"


@dataclass
class World:
    company: str
    main: str
    supplier: str
    p: str
    x: str


def _world(owner: ErpUser, tax_id: str = TAX_IDS[0]) -> World:
    company = owner.ready("manufacturing", tax_id)
    main = owner.main_warehouse()
    supplier = owner.supplier(SUPPLIER, tax_id=TAX_IDS[2], payment_terms="monthly", terms_days=30)
    p = owner.item(
        "電鍍件 P",
        code="P",
        item_type="semi",
        stock_unit="個",
        replenish="subcontract",
        default_supplier_id=supplier,
    )
    x = owner.item("鋼料 X", code="X", item_type="material", stock_unit="公斤")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    owner.stock(x, main, "10")
    return World(company, main, supplier, p, x)


def _wo(owner: ErpUser, w: World, qty: str = "4", **fields: Any) -> str:
    return owner.work_order(
        w.p,
        qty,
        subcontract=True,
        supplier_id=w.supplier,
        subcontract_unit_price_minor=12500,
        **fields,
    )


def _houses(owner: ErpUser) -> list[dict[str, Any]]:
    return [h for h in owner.ok(owner.get(WAREHOUSES))["items"] if h["kind"] == "subcontractor"]


def _sub_house(owner: ErpUser) -> str:
    [house] = _houses(owner)
    return house["id"]


def _on_hand(owner: ErpUser, item: str, house: str) -> str:
    return owner.balances().get((item, house), "0")


def _material(owner: ErpUser, wo: str, item: str) -> dict[str, Any]:
    return next(m for m in owner.doc(WORK_ORDERS, wo)["materials"] if m["item_id"] == item)


def _send(owner: ErpUser, wo: str, lines: list[dict[str, Any]] | None = None) -> str:
    return owner.issue(wo, lines)


def _receipt(owner: ErpUser, wo: str, qty: str, **fields: Any) -> str:
    body = {"source_kind": SOURCE, "source_id": wo, "qty": qty, **fields}
    return owner.create_doc(FG_RECEIPTS, body)


def _events(engine: Engine, event_type: str = FEE_EVENT) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, occurred_on, doc_id, reverses_event_id, payload "
                "FROM evt_business_event WHERE event_type = :t ORDER BY id"
            ),
            {"t": event_type},
        ).all()
    return [
        {"id": i, "occurred_on": d, "doc_id": str(doc), "reverses": r, "payload": p}
        for i, d, doc, r, p in rows
    ]


def _yyyymm(day: str) -> str:
    return day[:4] + day[5:7]


def test_release_creates_subcontractor_warehouse_once(owner: ErpUser):
    w = _world(owner)
    draft = _wo(owner, w, release=False)
    assert _houses(owner) == []  # 草稿不建立
    assert owner.verb(WORK_ORDERS, draft, "release").status_code == 200
    [house] = _houses(owner)
    assert (house["name"], house["nettable"]) == (HOUSE, False)
    second = _wo(owner, w, "2")
    assert [h["id"] for h in _houses(owner)] == [house["id"]]
    assert owner.doc(WORK_ORDERS, second)["status"] == "released"

    # 發到協力廠的材料不計入可售量
    assert owner.available(w.x) == "10"
    _send(owner, draft)
    assert _on_hand(owner, w.x, house["id"]) == "4"
    assert owner.available(w.x) == "6"


def test_send_then_receive_with_fee(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    wo = _wo(owner, w)
    doc = owner.doc(WORK_ORDERS, wo)
    assert [a["label"] for a in doc["create_actions"]][0] == "發料到協力廠"
    issue = owner.create_doc(ISSUES, {"source_kind": SOURCE, "source_id": wo})
    draft = owner.doc(ISSUES, issue)
    assert [(ln["item_id"], ln["qty"]) for ln in draft["lines"]] == [(w.x, "4")]
    assert draft["next_action"]["label"] == "確認發料到協力廠"
    assert owner.verb(ISSUES, issue, "post").status_code == 200
    house = _sub_house(owner)
    assert _on_hand(owner, w.x, w.main) == "6"
    assert _on_hand(owner, w.x, house) == "4"
    m = _material(owner, wo, w.x)
    assert (m["sent_qty"], m["issued_qty"]) == ("4", "0")
    with prod_engine.connect() as conn:
        kinds = conn.execute(
            text("SELECT move_kind, qty FROM inv_move WHERE doc_id = :d ORDER BY id"),
            {"d": issue},
        ).all()
    assert [(k, f"{q.normalize():f}") for k, q in kinds] == [
        ("subcontract_out", "-4"),
        ("subcontract_in", "4"),
    ]

    fg = _receipt(owner, wo, "4", fee_net=500, fee_tax_type="taxable")
    res = owner.verb(FG_RECEIPTS, fg, "post")
    assert res.status_code == 200, res.text
    assert _on_hand(owner, w.x, house) == "0"
    assert _on_hand(owner, w.p, w.main) == "4"
    m = _material(owner, wo, w.x)
    assert (m["sent_qty"], m["issued_qty"]) == ("4", "4")
    out = owner.doc(FG_RECEIPTS, fg)
    assert (out["fee_net"], out["fee_tax"], out["fee_total"]) == (500, 25, 525)
    assert out["secondary_actions"] == []
    [event] = _events(prod_engine)
    p = event["payload"]
    assert (p["net"], p["tax"], p["total"], p["tax_type"]) == (500, 25, 525, "taxable")
    assert p["work_order_no"] == doc["doc_no"]
    assert (p["work_order_id"], p["fg_receipt_id"], p["item_id"], p["qty"]) == (wo, fg, w.p, "4")
    assert (p["supplier_id"], p["supplier_tax_id"]) == (w.supplier, TAX_IDS[2])
    assert p["payment_terms"] == {"kind": "monthly", "terms_days": 30}
    assert (p["reversal"], p["schema"]) == (False, 1)
    assert event["occurred_on"].isoformat() == out["doc_date"]
    assert event["doc_id"] == fg

    # 生產日報表：發料另列「發料到協力廠」，倒扣算在領料
    day = out["doc_date"]
    report = owner.ok(owner.get(f"{DAILY_REPORT}?from={day}&to={day}"))
    [row] = report["days"][0]["rows"]
    assert [(r["item_id"], r["qty"]) for r in row["sent"]] == [(w.x, "4")]
    assert [(r["item_id"], r["qty"]) for r in row["issued"]] == [(w.x, "4")]
    res = owner.get(f"{DAILY_REPORT}?from={day}&to={day}&format=xlsx")
    assert res.status_code == 200
    sheet = load_workbook(io.BytesIO(res.content)).active
    cells = [[c for c in row if c is not None] for row in sheet.iter_rows(values_only=True)]
    headers = ["工單", "主件", "領料（含倒扣）", "發料到協力廠", "退料", "完工數量", "工時（小時）"]
    assert headers in cells
    assert [doc["doc_no"], "電鍍件 P", "鋼料 X 4 公斤", "鋼料 X 4 公斤", 4] in cells


def test_receive_without_send_fails(owner: ErpUser):
    w = _world(owner)
    wo = _wo(owner, w)
    fg = _receipt(owner, wo, "1")
    res = owner.verb(FG_RECEIPTS, fg, "post")
    assert error(res) == (409, "stock_insufficient")
    message = res.json()["error"]["message"]
    assert HOUSE in message and "請先把材料發到協力廠" in message
    assert _on_hand(owner, w.x, w.main) == "10"
    assert owner.doc(FG_RECEIPTS, fg)["status"] == "draft"


def test_fee_later_once(erp_app: TestClient, owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    wo = _wo(owner, w)
    _send(owner, wo)
    first = _receipt(owner, wo, "2")
    second = _receipt(owner, wo, "2")
    # 草稿不能補填（要在單據上直接填）
    res = owner.verb(FG_RECEIPTS, first, "set_subcontract_fee", {"fee_net": 100})
    assert error(res) == (409, "doc_status")
    for fg in (first, second):
        assert owner.verb(FG_RECEIPTS, fg, "post").status_code == 200
    doc = owner.doc(FG_RECEIPTS, first)
    assert doc["secondary_actions"] == [{"verb": "set_subcontract_fee", "label": "填寫委外加工費"}]
    month = _yyyymm(doc["doc_date"])
    with Session(prod_engine) as db:
        missing = subcontract.missing_fees(db, uuid.UUID(w.company), month)
    wo_no = owner.doc(WORK_ORDERS, wo)["doc_no"]
    assert missing == [
        {"fg_receipt_id": i, "doc_no": owner.doc(FG_RECEIPTS, i)["doc_no"], "work_order_no": wo_no}
        for i in (first, second)
    ]
    assert _events(prod_engine) == []

    sales = ErpUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, w.company, "sales")
    version = doc["row_version"]
    res = sales.post(
        f"{FG_RECEIPTS}/{first}/set_subcontract_fee", {"fee_net": 100}, record_version=version
    )
    assert res.status_code == 403

    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, w.company, "warehouse")
    bad = {"fee_net": 100, "fee_tax_type": "taxable", "supplier_invoice_no": "ab123"}
    res = keeper.verb(FG_RECEIPTS, first, "set_subcontract_fee", bad)
    assert error(res) == (422, "invoice_no_invalid")
    body = {
        "fee_net": 250,
        "fee_tax_type": "taxable",
        "supplier_invoice_no": " ab12345678 ",
        "supplier_invoice_date": doc["doc_date"],
    }
    res = keeper.verb(FG_RECEIPTS, first, "set_subcontract_fee", body)
    assert res.status_code == 200, res.text
    [event] = _events(prod_engine)
    assert event["doc_id"] == first
    assert event["occurred_on"].isoformat() == doc["doc_date"]
    assert (event["payload"]["net"], event["payload"]["tax"]) == (250, 13)
    assert event["payload"]["supplier_invoice_no"] == "AB12345678"
    assert keeper.doc(FG_RECEIPTS, first)["secondary_actions"] == []
    res = keeper.verb(FG_RECEIPTS, first, "set_subcontract_fee", {"fee_net": 1})
    assert error(res) == (409, "doc_status")
    assert len(_events(prod_engine)) == 1

    accountant = ErpUser(erp_app.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, w.company, "accountant")
    assert accountant.doc(FG_RECEIPTS, second)["secondary_actions"][0]["verb"] == (
        "set_subcontract_fee"
    )
    body = {"fee_net": 300, "fee_tax_type": "exempt"}
    res = accountant.verb(FG_RECEIPTS, second, "set_subcontract_fee", body)
    assert res.status_code == 200, res.text
    assert [e["payload"]["total"] for e in _events(prod_engine)] == [263, 300]
    with Session(prod_engine) as db:
        assert subcontract.missing_fees(db, uuid.UUID(w.company), month) == []
        fees = subcontract.fees_by_receipt(db, uuid.UUID(w.company), month)
    assert fees == {uuid.UUID(first): 25000, uuid.UUID(second): 30000}


def test_fee_rejected_for_normal_work_order(owner: ErpUser):
    w = _world(owner)
    normal = owner.work_order(w.p, "1", subcontract=False)
    owner.issue(normal)
    body = {"source_kind": SOURCE, "source_id": normal, "qty": "1", "fee_net": 100}
    assert error(owner.post(FG_RECEIPTS, body)) == (422, "payload_invalid")
    fg = owner.fg_receipt(normal, "1")
    assert owner.doc(FG_RECEIPTS, fg)["secondary_actions"] == []
    res = owner.verb(FG_RECEIPTS, fg, "set_subcontract_fee", {"fee_net": 100})
    assert error(res) == (422, "payload_invalid")
    # 加工費必須是 0 以上的整數
    sub = _wo(owner, w, "1")
    for bad in (-1, "12", 1.5):
        res = owner.post(
            FG_RECEIPTS, {"source_kind": SOURCE, "source_id": sub, "qty": "1", "fee_net": bad}
        )
        assert error(res) == (422, "payload_invalid")


def test_void_writes_reversal_event(owner: ErpUser, prod_engine: Engine):
    w = _world(owner)
    wo = _wo(owner, w)
    _send(owner, wo)
    house = _sub_house(owner)
    fg = _receipt(owner, wo, "4", fee_net=500, fee_tax_type="taxable")
    assert owner.verb(FG_RECEIPTS, fg, "post").status_code == 200
    assert _on_hand(owner, w.x, house) == "0"
    res = owner.verb(FG_RECEIPTS, fg, "void", {"reason": "數量填錯"})
    assert res.status_code == 200, res.text
    original, reverse = _events(prod_engine)
    assert reverse["reverses"] == original["id"]
    p = reverse["payload"]
    assert (p["net"], p["tax"], p["total"], p["reversal"]) == (-500, -25, -525, True)
    assert reverse["occurred_on"] == original["occurred_on"]
    assert _on_hand(owner, w.x, house) == "4"
    assert _on_hand(owner, w.p, w.main) == "0"
    m = _material(owner, wo, w.x)
    assert (m["sent_qty"], m["issued_qty"]) == ("4", "0")
    month = _yyyymm(original["occurred_on"].isoformat())
    with Session(prod_engine) as db:
        assert subcontract.fees_by_receipt(db, uuid.UUID(w.company), month) == {}

    # 已倒扣的發料不能作廢（協力廠倉的材料已用掉）：單據的 void 與 409 同一個原因；倒扣作廢後就可以
    [issue] = [d["id"] for d in owner.ok(owner.get(ISSUES))["items"] if d["status"] == "posted"]
    assert owner.doc(ISSUES, issue)["void"]["allowed"] is True
    fg2 = _receipt(owner, wo, "3")
    assert owner.verb(FG_RECEIPTS, fg2, "post").status_code == 200
    void = owner.doc(ISSUES, issue)["void"]
    assert (void["allowed"], void["reason"]) == (False, CONSUMED)
    res = owner.verb(ISSUES, issue, "void", {"reason": "x"})
    assert error(res) == (409, "doc_has_downstream")
    assert res.json()["error"]["detail"]["reason"] == CONSUMED
    assert _on_hand(owner, w.x, house) == "1"
    assert owner.verb(FG_RECEIPTS, fg2, "void", {"reason": "x"}).status_code == 200
    assert owner.doc(ISSUES, issue)["void"]["allowed"] is True
    assert len(_events(prod_engine)) == 2  # 沒有加工費的單據作廢不寫事件
    assert owner.verb(ISSUES, issue, "void", {"reason": "x"}).status_code == 200
    assert (_on_hand(owner, w.x, house), _on_hand(owner, w.x, w.main)) == ("0", "10")
    assert _material(owner, wo, w.x)["sent_qty"] == "0"


def test_cross_company_supplier_hidden(owner: ErpUser):
    w = _world(owner)
    owner.ready("manufacturing", TAX_IDS[1])
    p = owner.item("電鍍件 P", code="P", item_type="semi", replenish="subcontract")
    x = owner.item("鋼料 X", code="X", item_type="material")
    owner.bom(p, [{"component_item_id": x, "qty": "1"}])
    body = {"item_id": p, "planned_qty": "1", "subcontract": True, "supplier_id": w.supplier}
    res = owner.post(WORK_ORDERS, body)
    assert error(res) == (404, "record_missing")
    assert SUPPLIER not in res.text
    customer = owner.create_customer("客戶乙")
    res = owner.post(WORK_ORDERS, {**body, "supplier_id": customer})
    assert error(res) == (404, "record_missing")
    assert _houses(owner) == []


def test_mrp_subcontract_converts_to_subcontract_wo(owner: ErpUser):
    w = _world(owner)
    res = owner.patch(
        f"/api/v1/inventory/items/{w.p}",
        {"safety_stock": "5"},
        record_version=owner.ok(owner.get(f"/api/v1/inventory/items/{w.p}"))["row_version"],
    )
    assert res.status_code == 200, res.text
    runs = "/api/v1/manufacturing/mrp/runs"
    assert owner.post(runs, {}).status_code == 200
    run = owner.ok(owner.get(f"{runs}/latest"))["run"]
    line = next(ln for ln in run["lines"] if ln["item_id"] == w.p)
    assert (line["kind"], line["supplier_id"]) == ("subcontract", w.supplier)
    res = owner.post(f"{runs}/{run['id']}/convert", {"line_ids": [line["id"]]})
    assert res.status_code == 200, res.text
    wo = owner.doc(WORK_ORDERS, res.json()["result"])
    assert (wo["status"], wo["subcontract"], wo["supplier_id"]) == ("draft", True, w.supplier)
    assert wo["supplier_name"] == SUPPLIER
    assert _houses(owner) == []
    assert owner.verb(WORK_ORDERS, wo["id"], "release").status_code == 200
    assert [h["name"] for h in _houses(owner)] == [HOUSE]


def test_send_from_subcontractor_warehouse_rejected(owner: ErpUser):
    """發料倉是協力廠倉時一出一入會互相抵銷，帳上記了已發卻沒有材料移動：建立、修改都拒絕。"""
    w = _world(owner)
    wo = _wo(owner, w)
    house = _sub_house(owner)
    body = {"source_kind": SOURCE, "source_id": wo, "warehouse_id": house}
    res = owner.post(ISSUES, body)
    assert error(res) == (422, "payload_invalid")
    assert HOUSE in res.json()["error"]["message"]
    other = owner.warehouse("手動協力廠", kind="subcontractor")
    assert error(owner.post(ISSUES, {**body, "warehouse_id": other})) == (422, "payload_invalid")
    issue = owner.create_doc(ISSUES, {"source_kind": SOURCE, "source_id": wo})
    res = owner.update_doc(ISSUES, issue, {"warehouse_id": house})
    assert error(res) == (422, "payload_invalid")
    assert owner.doc(ISSUES, issue)["warehouse_id"] == w.main
    # 一般工單不受影響：可以從任何倉庫領料
    normal = owner.work_order(w.p, "1", subcontract=False)
    owner.stock(w.x, other, "1")
    line = {"wo_material_id": _material(owner, normal, w.x)["id"], "qty": "1"}
    owner.post_doc(ISSUES, {"work_order_id": normal, "warehouse_id": other, "lines": [line]})
    assert _material(owner, wo, w.x)["sent_qty"] == "0"


def test_fee_requires_purchasing_write(
    erp_app: TestClient, owner: ErpUser, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """只有生產權限（manufacturing:write、沒有 purchasing:write）的身分不能填加工費，也不能把
    別人填好加工費的單據過帳；不帶加工費的建立與過帳照常。"""
    w = _world(owner)
    wo = _wo(owner, w)
    _send(owner, wo)
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, w.company, "warehouse")
    production_only = ROLE_PERMISSIONS["warehouse"] - {"purchasing:write"}
    monkeypatch.setitem(ROLE_PERMISSIONS, "warehouse", production_only)

    with_fee = {"source_kind": SOURCE, "source_id": wo, "qty": "1", "fee_net": 100}
    assert error(keeper.post(FG_RECEIPTS, with_fee)) == (403, "permission_denied")
    fg = keeper.create_doc(FG_RECEIPTS, {"source_kind": SOURCE, "source_id": wo, "qty": "1"})
    res = keeper.update_doc(FG_RECEIPTS, fg, {"fee_net": 100, "fee_tax_type": "taxable"})
    assert error(res) == (403, "permission_denied")
    # 清空不算填值
    assert keeper.update_doc(FG_RECEIPTS, fg, {"fee_net": None}).status_code == 200
    assert owner.update_doc(FG_RECEIPTS, fg, {"fee_net": 100}).status_code == 200
    assert error(keeper.verb(FG_RECEIPTS, fg, "post")) == (403, "permission_denied")
    assert _events(prod_engine) == []
    assert owner.verb(FG_RECEIPTS, fg, "post").status_code == 200
    assert len(_events(prod_engine)) == 1

    # 沒有加工費的照常過帳；補填要 purchasing:write
    fg2 = keeper.create_doc(FG_RECEIPTS, {"source_kind": SOURCE, "source_id": wo, "qty": "1"})
    assert keeper.verb(FG_RECEIPTS, fg2, "post").status_code == 200
    assert keeper.doc(FG_RECEIPTS, fg2)["secondary_actions"] == []
    res = keeper.verb(FG_RECEIPTS, fg2, "set_subcontract_fee", {"fee_net": 100})
    assert error(res) == (403, "permission_denied")


def _mrp_lines(owner: ErpUser) -> dict[str, dict[str, Any]]:
    runs = "/api/v1/manufacturing/mrp/runs"
    assert owner.post(runs, {}).status_code == 200
    run = owner.ok(owner.get(f"{runs}/latest"))["run"]
    return {ln["item_id"]: ln for ln in run["lines"]}


def test_mrp_does_not_rebuy_sent_material(owner: ErpUser):
    """委外工單發料之後，發出去的材料已在協力廠倉（不計入），剩餘需求是還沒發的量：
    發 10 → MRP 不建議買 X；部分完工之後也一樣（審查 I1）。"""
    w = _world(owner)
    wo = _wo(owner, w, "10")
    assert w.x not in _mrp_lines(owner)  # 需要 10、現有 10
    _send(owner, wo)
    assert _material(owner, wo, w.x)["sent_qty"] == "10"
    assert w.x not in _mrp_lines(owner)
    assert owner.verb(FG_RECEIPTS, _receipt(owner, wo, "5"), "post").status_code == 200
    assert (_material(owner, wo, w.x)["issued_qty"], _material(owner, wo, w.x)["sent_qty"]) == (
        "5",
        "10",
    )
    assert w.x not in _mrp_lines(owner)


RETURN_REJECTED = f"協力廠的剩料請用調撥單從「{HOUSE}」倉調回"


def test_subcontract_work_order_has_no_material_return(owner: ErpUser):
    """委外工單不能退料（422 payload_invalid，請用調撥單），工單也不提供「退料」（審查 I2）。"""
    w = _world(owner)
    wo = _wo(owner, w)
    _send(owner, wo)
    assert owner.verb(FG_RECEIPTS, _receipt(owner, wo, "2"), "post").status_code == 200
    m = _material(owner, wo, w.x)
    assert (m["issued_qty"], m["sent_qty"]) == ("2", "4")
    kinds = [a["kind"] for a in owner.doc(WORK_ORDERS, wo)["create_actions"]]
    assert "mfg_material_return" not in kinds
    for body in (
        {"source_kind": SOURCE, "source_id": wo},
        {"work_order_id": wo, "lines": [{"wo_material_id": m["id"], "qty": "1"}]},
    ):
        res = owner.post(MAT_RETURNS, body)
        assert error(res) == (422, "payload_invalid")
        assert res.json()["error"]["message"] == RETURN_REJECTED
    assert owner.ok(owner.get(MAT_RETURNS))["items"] == []
    # 剩料留在協力廠倉，由調撥單調回
    assert _on_hand(owner, w.x, _sub_house(owner)) == "2"


def test_zero_fee_filled_without_event(owner: ErpUser, prod_engine: Engine):
    """加工費 0 元：視為已填（不再出現補填、不擋成本結算），但不寫加工費事件，作廢也不寫反向事件
    （審查 M4）。"""
    w = _world(owner)
    wo = _wo(owner, w)
    _send(owner, wo)
    fg = _receipt(owner, wo, "2", fee_net=0, fee_tax_type="taxable")
    assert owner.verb(FG_RECEIPTS, fg, "post").status_code == 200
    out = owner.doc(FG_RECEIPTS, fg)
    assert (out["fee_net"], out["fee_tax"], out["fee_total"]) == (0, 0, 0)
    assert out["secondary_actions"] == []
    assert _events(prod_engine) == []
    month = _yyyymm(out["doc_date"])
    with Session(prod_engine) as db:
        assert subcontract.missing_fees(db, uuid.UUID(w.company), month) == []
    # 過帳後補填 0 元同樣不寫事件
    later = _receipt(owner, wo, "2")
    assert owner.verb(FG_RECEIPTS, later, "post").status_code == 200
    res = owner.verb(
        FG_RECEIPTS, later, "set_subcontract_fee", {"fee_net": 0, "fee_tax_type": "taxable"}
    )
    assert res.status_code == 200, res.text
    assert owner.doc(FG_RECEIPTS, later)["secondary_actions"] == []
    assert _events(prod_engine) == []
    assert owner.verb(FG_RECEIPTS, fg, "void", {"reason": "x"}).status_code == 200
    assert _events(prod_engine) == []
