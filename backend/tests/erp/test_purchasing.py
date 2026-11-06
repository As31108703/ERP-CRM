"""採購（子專案 2 §5.5）：採購單、進貨（含批號、單位換算、金額）、進貨退出、作廢與補填發票。"""

import uuid
from datetime import date, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.inventory import ledger
from tests.erp.helpers import ADJUSTMENTS, ORDERS, RECEIPTS, RETURNS, ErpUser, add_member
from tests.prod_helpers import error


def _events(engine: Engine, event_type: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM evt_business_event WHERE event_type = :t ORDER BY id"),
            {"t": event_type},
        )
        return [dict(r._mapping) for r in rows]


def _scalar(engine: Engine, sql: str, **params: object) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar_one()


def _po(owner: ErpUser, supplier: str, item: str, qty: str, price: int, **extra: Any) -> str:
    body = {
        "supplier_id": supplier,
        "doc_date": owner.opening_date(),
        "lines": [{"item_id": item, "qty": qty, "unit_price_minor": price}],
        **extra,
    }
    doc_id = owner.create_doc(ORDERS, body)
    assert owner.verb(ORDERS, doc_id, "confirm").status_code == 200
    return doc_id


def _receipt(owner: ErpUser, supplier: str, lines: list[dict[str, Any]], **extra: Any) -> str:
    body = {"supplier_id": supplier, "doc_date": owner.opening_date(), "lines": lines, **extra}
    return owner.post_doc(RECEIPTS, body)


def test_po_two_receipts_with_lot(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier("鮮乳坊")
    item = owner.item("優格", lot_tracked=True, shelf_life_days=14)
    day = owner.opening_date()
    po = owner.create_doc(
        ORDERS,
        {
            "supplier_id": supplier,
            "doc_date": day,
            "lines": [{"item_id": item, "qty": "10", "unit_price_minor": 5000}],
        },
    )
    doc = owner.doc(ORDERS, po)
    assert (doc["status"], doc["next_action"]["verb"]) == ("draft", "confirm")
    assert doc["doc_no"].startswith("PO-") and doc["supplier_name"] == "鮮乳坊"
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    doc = owner.doc(ORDERS, po)
    assert (doc["status"], doc["status_label"]) == ("confirmed", "已確認")
    # 確認後不能改
    assert error(owner.update_doc(ORDERS, po, {"notes": "改"})) == (409, "doc_status")

    first = owner.create_doc(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    got = owner.doc(RECEIPTS, first)
    assert got["supplier_id"] == supplier and got["source_id"] == po
    [line] = got["lines"]
    assert line["qty"] == "10" and line["source_line_id"] == doc["lines"][0]["id"]
    body_line = {
        "item_id": item,
        "qty": "6",
        "unit_price_minor": 5000,
        "source_line_id": line["source_line_id"],
        "lot_no": "L1",
        "expiry_date": "2099-01-31",
    }
    assert owner.update_doc(RECEIPTS, first, {"lines": [body_line]}).status_code == 200
    assert owner.verb(RECEIPTS, first, "post").status_code == 200
    doc = owner.doc(ORDERS, po)
    assert (doc["status"], doc["lines"][0]["received_qty"]) == ("partially_received", "6")

    second = owner.create_doc(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    [line] = owner.doc(RECEIPTS, second)["lines"]
    assert line["qty"] == "4"
    # 批號商品沒填批號不能過帳
    assert error(owner.verb(RECEIPTS, second, "post")) == (422, "lot_required")
    body_line = {**body_line, "qty": "4", "lot_no": "L2", "expiry_date": ""}
    assert owner.update_doc(RECEIPTS, second, {"lines": [body_line]}).status_code == 200
    assert owner.verb(RECEIPTS, second, "post").status_code == 200
    doc = owner.doc(ORDERS, po)
    assert (doc["status"], doc["lines"][0]["received_qty"]) == ("received", "10")
    assert owner.balances() == {(item, main): "10"}

    events = _events(prod_engine, "purchasing.receipt_posted")
    assert [e["doc_id"] for e in events] == [uuid.UUID(first), uuid.UUID(second)]
    assert [e["payload"]["lines"][0]["qty"] for e in events] == ["6", "4"]
    dates = [owner.doc(RECEIPTS, d)["doc_date"] for d in (first, second)]
    assert [e["occurred_on"].isoformat() for e in events] == dates
    with prod_engine.connect() as conn:
        lots = dict(conn.execute(text("SELECT lot_no, expiry_date FROM inv_lot")).all())
    assert lots["L1"] == date(2099, 1, 31)
    assert lots["L2"] == date.fromisoformat(dates[1]) + timedelta(days=14)

    # 已有進貨的採購單不能作廢，替代做法是結案
    res = owner.verb(ORDERS, po, "void", {"reason": "不要了"})
    assert error(res) == (409, "doc_has_downstream")
    assert res.json()["error"]["detail"]["alternative"] == {
        "kind": None,
        "verb": "close",
        "label": "結案",
    }
    assert owner.doc(ORDERS, po)["void"]["alternative"]["verb"] == "close"
    assert owner.verb(ORDERS, po, "close").status_code == 200
    assert owner.doc(ORDERS, po)["status"] == "closed"


def test_receipt_value_equals_net(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    supplier = owner.supplier("含稅供應商", price_includes_tax=True, tax_id="53100003")
    tea = owner.item("烏龍茶")
    cup = owner.item("紙杯")
    rice = owner.item("白米", tax_type="zero_rated")
    lines = [
        {"item_id": tea, "qty": "3", "unit_price_minor": 10500},
        {"item_id": cup, "qty": "7", "unit_price_minor": 333, "discount_pct": "10"},
        {"item_id": rice, "qty": "2", "unit_price_minor": 1999},
    ]
    doc_id = owner.create_doc(
        RECEIPTS,
        {
            "supplier_id": supplier,
            "doc_date": owner.opening_date(),
            "lines": lines,
            "order_discount": 7,
        },
    )
    draft = owner.doc(RECEIPTS, doc_id)
    assert draft["price_includes_tax"] is True and draft["order_discount"] == 7
    assert owner.verb(RECEIPTS, doc_id, "post").status_code == 200
    doc = owner.doc(RECEIPTS, doc_id)
    [event] = _events(prod_engine, "purchasing.receipt_posted")
    payload = event["payload"]
    net = sum(payload["net_by_tax"].values())
    assert set(payload["net_by_tax"]) == {"taxable", "zero_rated", "exempt"}
    inflow = _scalar(
        prod_engine,
        "SELECT sum(inflow_value_minor) FROM inv_move WHERE doc_id = :d",
        d=uuid.UUID(doc_id),
    )
    assert inflow == net * 100
    assert payload["total"] == net + payload["tax"]
    assert sum(line["net"] for line in payload["lines"]) == net
    assert (doc["net"], doc["tax"], doc["total"]) == (
        str(net),
        str(payload["tax"]),
        str(payload["total"]),
    )
    assert payload["supplier_tax_id"] == "53100003" and payload["price_includes_tax"] is True
    assert payload["payment_terms"] == {"kind": "cash", "terms_days": 0}
    assert payload["reversal"] is False and payload["supplier_invoice_no"] is None
    assert {line["item_type"] for line in payload["lines"]} == {"goods"}


def test_purchase_unit_conversion(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier()
    item = owner.item("礦泉水", stock_unit="個", purchase_unit="箱", purchase_factor=24)
    doc_id = _receipt(
        owner,
        supplier,
        [{"item_id": item, "qty": "2", "unit": "purchase", "unit_price_minor": 2400}],
        price_includes_tax=False,
    )
    [line] = owner.doc(RECEIPTS, doc_id)["lines"]
    assert (line["qty"], line["unit"], line["stock_qty"]) == ("2", "purchase", "48")
    assert (line["purchase_unit"], line["stock_unit"], line["purchase_factor"]) == ("箱", "個", 24)
    assert line["unit_price_minor"] == 2400
    assert owner.balances() == {(item, main): "48"}
    got = owner.ok(owner.get(f"/api/v1/inventory/items/{item}"))
    assert got["purchase_price_minor"] == 100


def test_return_limits_and_cost(owner: ErpUser, prod_engine: Engine):
    company = owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier()
    item = owner.item("醬油")
    receipt = _receipt(
        owner,
        supplier,
        [{"item_id": item, "qty": "5", "unit_price_minor": 1000}],
        price_includes_tax=False,
    )
    ret = owner.create_doc(
        RETURNS, {"source_kind": "pur_receipt", "source_id": receipt, "receipt_id": receipt}
    )
    doc = owner.doc(RETURNS, ret)
    assert doc["doc_no"].startswith("PR-") and doc["receipt_id"] == receipt
    [line] = doc["lines"]
    assert (line["received_qty"], line["returned_qty"], line["qty"]) == ("5", "0", "5")
    receipt_line = line["receipt_line_id"]
    too_many = {"lines": [{"receipt_line_id": receipt_line, "qty": "6"}]}
    assert error(owner.update_doc(RETURNS, ret, too_many)) == (422, "return_qty_exceeds")
    two = {"lines": [{"receipt_line_id": receipt_line, "item_id": item, "qty": "2"}]}
    assert owner.update_doc(RETURNS, ret, two).status_code == 200
    assert owner.verb(RETURNS, ret, "post").status_code == 200
    inflow = _scalar(
        prod_engine,
        "SELECT inflow_value_minor FROM inv_move WHERE doc_id = :d",
        d=uuid.UUID(ret),
    )
    assert inflow == -2000
    with Session(prod_engine) as db:
        assert ledger.on_hand(db, uuid.UUID(company), uuid.UUID(item), uuid.UUID(main)) == 3
    [event] = _events(prod_engine, "purchasing.return_posted")
    payload = event["payload"]
    assert payload["receipt_id"] == receipt
    assert (payload["net_by_tax"]["taxable"], payload["tax"], payload["total"]) == (20, 1, 21)
    assert payload["lines"] == [{"item_id": item, "item_type": "goods", "qty": "2", "net": 20}]
    # 已退 2，最多再退 3
    res = owner.post(
        RETURNS,
        {"receipt_id": receipt, "lines": [{"receipt_line_id": receipt_line, "qty": "4"}]},
    )
    assert error(res) == (422, "return_qty_exceeds")
    # 進貨單有已過帳的退出單：不能作廢，替代做法是開進貨退出單
    res = owner.verb(RECEIPTS, receipt, "void", {"reason": "打錯"})
    assert error(res) == (409, "doc_has_downstream")
    alternative = res.json()["error"]["detail"]["alternative"]
    assert (alternative["kind"], alternative["verb"]) == ("pur_return", None)
    assert owner.doc(RECEIPTS, receipt)["void"]["alternative"]["kind"] == "pur_return"


def test_void_receipt_reverses(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier()
    item = owner.item("麵粉")
    po = _po(owner, supplier, item, "5", 800)
    receipt = owner.create_doc(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    assert owner.doc(ORDERS, po)["status"] == "received"
    assert owner.verb(RECEIPTS, receipt, "void", {"reason": "重複登記"}).status_code == 200
    assert owner.balances() == {}
    events = _events(prod_engine, "purchasing.receipt_posted")
    assert len(events) == 2
    original, reversal = events
    assert reversal["reverses_event_id"] == original["id"]
    assert reversal["payload"]["reversal"] is True
    assert reversal["payload"]["total"] == -original["payload"]["total"]
    assert reversal["payload"]["lines"][0]["qty"] == "-5"
    doc = owner.doc(ORDERS, po)
    assert (doc["status"], doc["lines"][0]["received_qty"]) == ("confirmed", "0")
    # 進貨後已經被用掉：作廢會變成負庫存，409
    other = _receipt(owner, supplier, [{"item_id": item, "qty": "3", "unit_price_minor": 800}])
    owner.post_doc(
        ADJUSTMENTS,
        {
            "doc_date": owner.opening_date(),
            "reason": "scrap",
            "lines": [{"item_id": item, "direction": "out", "qty": "2"}],
        },
    )
    assert error(owner.verb(RECEIPTS, other, "void", {"reason": "打錯"})) == (
        409,
        "stock_insufficient",
    )
    assert owner.balances() == {(item, main): "1"}


def test_supplier_invoice_set_later(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier()
    item = owner.item("砂糖")
    receipt = _receipt(owner, supplier, [{"item_id": item, "qty": "2", "unit_price_minor": 100}])
    bad = {"invoice_no": "ab1234567", "invoice_date": owner.opening_date()}
    assert error(owner.verb(RECEIPTS, receipt, "set_supplier_invoice", bad)) == (
        422,
        "invoice_no_invalid",
    )
    good = {"invoice_no": "AB12345678", "invoice_date": owner.opening_date()}
    assert owner.verb(RECEIPTS, receipt, "set_supplier_invoice", good).status_code == 200
    [event] = _events(prod_engine, "purchasing.supplier_invoice_set")
    assert event["payload"] == {"schema": 1, "receipt_id": receipt, **good}
    doc = owner.doc(RECEIPTS, receipt)
    assert (doc["supplier_invoice_no"], doc["supplier_invoice_date"]) == (
        "AB12345678",
        owner.opening_date(),
    )
    assert owner.balances() == {(item, main): "2"}
    assert len(_events(prod_engine, "purchasing.receipt_posted")) == 1
    items = owner.ok(owner.get("/api/v1/company/audit?event=receipt.set_supplier_invoice"))
    assert (items["items"][0]["event_label"], items["items"][0]["target_label"]) == (
        "補填供應商發票",
        "進貨單",
    )


def test_permissions(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):
    company = owner.ready()
    supplier = owner.supplier()
    item = owner.item("醋")
    body = {"supplier_id": supplier, "lines": [{"item_id": item, "qty": "1"}]}
    seller = ErpUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    assert error(seller.post(ORDERS, body)) == (403, "permission_denied")
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    po = keeper.create_doc(ORDERS, body)
    assert keeper.doc(ORDERS, po)["status"] == "draft"


# --- 契約：草稿作廢、超收提示、組合商品、勞務明細 --------------------------------------------


def test_drafts_void_and_over_receipt(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    supplier = owner.supplier()
    item = owner.item("鹽")
    draft = owner.create_doc(
        ORDERS, {"supplier_id": supplier, "lines": [{"item_id": item, "qty": "1"}]}
    )
    assert owner.doc(ORDERS, draft)["void"]["allowed"] is True
    assert owner.verb(ORDERS, draft, "void", {"reason": "不用了"}).status_code == 200
    assert owner.doc(ORDERS, draft)["status"] == "voided"
    po = _po(owner, supplier, item, "2", 500)
    receipt = owner.create_doc(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    line = owner.doc(RECEIPTS, receipt)["lines"][0]
    more = {"item_id": item, "qty": "3", "source_line_id": line["source_line_id"]}
    assert owner.update_doc(RECEIPTS, receipt, {"lines": [more]}).status_code == 200
    assert owner.doc(RECEIPTS, receipt)["warnings"] == [
        {"code": "over_receipt", "label": "這次進貨的數量超過採購量，仍可過帳。"}
    ]
    # 預設單價：沒填時沿用採購單的單價
    assert owner.doc(RECEIPTS, receipt)["lines"][0]["unit_price_minor"] == 500
    assert owner.verb(RECEIPTS, receipt, "post").status_code == 200
    assert owner.doc(ORDERS, po)["status"] == "received"
    # 草稿進貨單可以作廢（沒有異動）
    other = owner.create_doc(
        RECEIPTS, {"supplier_id": supplier, "lines": [{"item_id": item, "qty": "1"}]}
    )
    assert owner.verb(RECEIPTS, other, "void", {"reason": "打錯"}).status_code == 200
    assert (
        _scalar(prod_engine, "SELECT count(*) FROM inv_move WHERE doc_id = :d", d=uuid.UUID(other))
        == 0
    )


def test_bundle_and_service_lines(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier()
    item = owner.item("咖啡豆")
    freight = owner.item("運費", item_type="service")
    bundle = owner.item(
        "禮盒", item_type="bundle", bundle_lines=[{"component_item_id": item, "qty": "2"}]
    )
    res = owner.post(
        RECEIPTS, {"supplier_id": supplier, "lines": [{"item_id": bundle, "qty": "1"}]}
    )
    assert error(res) == (409, "bundle_not_stocked")
    assert error(
        owner.post(ORDERS, {"supplier_id": supplier, "lines": [{"item_id": bundle, "qty": "1"}]})
    ) == (409, "bundle_not_stocked")
    receipt = _receipt(
        owner,
        supplier,
        [
            {"item_id": item, "qty": "1", "unit_price_minor": 30000, "lot_no": ""},
            {"item_id": freight, "qty": "1", "unit_price_minor": 10000},
        ],
        price_includes_tax=False,
    )
    # 勞務明細不寫異動、不分攤進存貨成本
    assert (
        _scalar(
            prod_engine,
            "SELECT sum(inflow_value_minor) FROM inv_move WHERE doc_id = :d",
            d=uuid.UUID(receipt),
        )
        == 30000
    )
    assert owner.balances() == {(item, main): "1"}
    assert error(owner.post(ORDERS, {"supplier_id": supplier, "lines": []})) == (
        422,
        "payload_invalid",
    )
    missing = {"supplier_id": str(uuid.uuid4()), "lines": [{"item_id": item, "qty": "1"}]}
    assert error(owner.post(ORDERS, missing)) == (404, "record_missing")


# --- 修正回合 1：最後一次退出補足尾差、單價 0 不覆蓋最近進價、草稿作廢不寫可售量事件 ----------


def _return_all(owner: ErpUser, receipt: str, qtys: list[str]) -> list[dict[str, Any]]:
    """依序開並過帳退出單，回傳每張的 return_posted payload。"""
    line_id = owner.doc(RECEIPTS, receipt)["lines"][0]["id"]
    out = []
    for qty in qtys:
        ret = owner.post_doc(
            RETURNS, {"receipt_id": receipt, "lines": [{"receipt_line_id": line_id, "qty": qty}]}
        )
        out.append(owner.doc(RETURNS, ret))
    return out


def test_final_return_matches_receipt(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    supplier = owner.supplier(price_includes_tax=True)
    small = owner.item("小包裝")
    big = owner.item("大包裝")
    # 含稅合計 10 元（3 × 3.33 元）：未稅 10、稅 0；每次退 1，比例計算每次只有 3 元
    first = _receipt(owner, supplier, [{"item_id": small, "qty": "3", "unit_price_minor": 333}])
    got = owner.doc(RECEIPTS, first)
    assert (got["net"], got["tax"], got["total"]) == ("10", "0", "10")
    docs3 = _return_all(owner, first, ["1", "1", "1"])
    assert [d["total"] for d in docs3] == ["3", "3", "4"]
    assert sum(int(d["net"]) for d in docs3) == 10 and sum(int(d["tax"]) for d in docs3) == 0
    # 含稅 105 元：未稅 100、稅 5；退到全數時未稅與稅額都是「原進貨 − 已退」
    second = _receipt(owner, supplier, [{"item_id": big, "qty": "3", "unit_price_minor": 3500}])
    got = owner.doc(RECEIPTS, second)
    assert (got["net"], got["tax"]) == ("100", "5")
    docs3 = _return_all(owner, second, ["1", "1", "1"])
    assert sum(int(d["net"]) for d in docs3) == 100
    assert sum(int(d["tax"]) for d in docs3) == 5
    events = _events(prod_engine, "purchasing.return_posted")
    assert sum(e["payload"]["total"] for e in events) == 10 + 105
    inflow = _scalar(
        prod_engine,
        "SELECT sum(inflow_value_minor) FROM inv_move WHERE move_kind = 'purchase_return'",
    )
    assert inflow == -(1000 + 10000)
    # 已過帳退出單的金額固定（之後的退出單不改變它）
    assert owner.doc(RETURNS, docs3[0]["id"])["total"] == docs3[0]["total"]


def test_partial_return_cents_match_event_dollars(owner: ErpUser, prod_engine: Engine):
    """部分退出的存貨金額（分）= 事件的未稅元 × 100（同進貨單的分攤方式）。"""
    owner.ready()
    supplier = owner.supplier()
    item = owner.item("禮盒")
    # 未稅 3 件共 100 元，退 1 件：比例 3333.33 分，未稅取整 33 元 → 存貨減 3300 分
    receipt = _receipt(
        owner,
        supplier,
        [{"item_id": item, "qty": "3", "unit_price_minor": 3333}],
        price_includes_tax=False,
    )
    got = owner.doc(RECEIPTS, receipt)
    assert got["net"] == "100", got
    line_id = got["lines"][0]["id"]
    ret = owner.post_doc(
        RETURNS, {"receipt_id": receipt, "lines": [{"receipt_line_id": line_id, "qty": "1"}]}
    )
    [event] = _events(prod_engine, "purchasing.return_posted")
    sql = "SELECT inflow_value_minor FROM inv_move WHERE doc_id = CAST(:d AS uuid)"
    net = sum(event["payload"]["net_by_tax"].values())
    assert _scalar(prod_engine, sql, d=ret) == -net * 100 == -3300
    # 退完剩下的 2 件：累計恰好等於原進貨的 10000 分
    owner.post_doc(
        RETURNS, {"receipt_id": receipt, "lines": [{"receipt_line_id": line_id, "qty": "2"}]}
    )
    total = _scalar(
        prod_engine,
        "SELECT sum(inflow_value_minor) FROM inv_move WHERE move_kind = 'purchase_return'",
    )
    assert total == -10000


def test_partial_returns_capped_at_line_remainder(owner: ErpUser, prod_engine: Engine):
    """未稅 5 件共 3 元，每次退 1 件：比例每次 0.6 元四捨五入成 1 元，第 4 張起不能再超過
    原明細剩下的金額，退到全數的那一張不是負數；累計恰好等於原進貨。"""
    owner.ready()
    supplier = owner.supplier()
    item = owner.item("小零件")
    receipt = _receipt(
        owner,
        supplier,
        [{"item_id": item, "qty": "5", "unit_price_minor": 60}],
        price_includes_tax=False,
    )
    assert owner.doc(RECEIPTS, receipt)["net"] == "3"
    docs5 = _return_all(owner, receipt, ["1"] * 5)
    nets = [int(d["net"]) for d in docs5]
    assert all(n >= 0 for n in nets) and sum(nets) == 3
    assert all(int(d["tax"]) >= 0 for d in docs5)
    inflow = _scalar(
        prod_engine,
        "SELECT sum(inflow_value_minor) FROM inv_move WHERE move_kind = 'purchase_return'",
    )
    assert inflow == -300
    values = _scalar(
        prod_engine,
        "SELECT min(inflow_value_minor) FROM inv_move WHERE move_kind = 'purchase_return'",
    )
    assert values >= -100


def test_zero_price_keeps_last_price_and_draft_void_quiet(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    supplier = owner.supplier()
    item = owner.item("試用品")
    untaxed = {"price_includes_tax": False}
    _receipt(owner, supplier, [{"item_id": item, "qty": "2", "unit_price_minor": 700}], **untaxed)
    _receipt(owner, supplier, [{"item_id": item, "qty": "1", "unit_price_minor": 0}], **untaxed)
    got = owner.ok(owner.get(f"/api/v1/inventory/items/{item}"))
    assert got["purchase_price_minor"] == 700
    before = len(_events(prod_engine, "inventory.available_changed"))
    draft = owner.create_doc(
        RECEIPTS, {"supplier_id": supplier, "lines": [{"item_id": item, "qty": "1"}]}
    )
    assert owner.verb(RECEIPTS, draft, "void", {"reason": "不用了"}).status_code == 200
    assert len(_events(prod_engine, "inventory.available_changed")) == before
