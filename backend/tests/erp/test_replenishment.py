"""補貨建議（子專案 2 §5.5）：建議量的算法與依供應商分組轉採購單草稿。"""

import uuid
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.purchasing import replenishment
from tests.erp.helpers import ORDERS, RECEIPTS, REPLENISHMENT, ErpUser, add_member
from tests.prod_helpers import error


def test_suggestion_math(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):
    company = owner.ready()
    main = owner.main_warehouse()
    first = owner.supplier("甲商行")
    second = owner.supplier("乙商行")
    plan = {"reorder_point": "5", "safety_stock": "3", "min_order_qty": "10"}
    milk = owner.item("鮮奶", order_multiple="6", default_supplier_id=first, **plan)
    # 進貨 2 瓶（同時更新最近進價），再下一張還沒到貨的採購單 1 瓶
    owner.post_doc(
        RECEIPTS,
        {
            "supplier_id": first,
            "doc_date": owner.opening_date(),
            "price_includes_tax": False,
            "lines": [{"item_id": milk, "qty": "2", "unit_price_minor": 4000}],
        },
    )
    po = owner.create_doc(
        ORDERS,
        {
            "supplier_id": first,
            "doc_date": owner.opening_date(),
            "lines": [{"item_id": milk, "qty": "1", "unit_price_minor": 4000}],
        },
    )
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    bread = owner.item("吐司", reorder_point="2", default_supplier_id=second)
    enough = owner.item("足量的商品", reorder_point="1")
    owner.stock(enough, main, "5")
    owner.item("自製品", item_type="finished", reorder_point="9")

    with Session(prod_engine) as db:
        got = {s.item_id: s for s in replenishment.suggestions(db, uuid.UUID(company))}
    assert set(got) == {uuid.UUID(milk), uuid.UUID(bread)}
    assert got[uuid.UUID(milk)].qty == Decimal(12)
    assert got[uuid.UUID(milk)].supplier_id == uuid.UUID(first)
    assert got[uuid.UUID(milk)].estimated_minor == 12 * 4000
    assert got[uuid.UUID(bread)].qty == Decimal(2)

    items = owner.ok(owner.get(REPLENISHMENT))["items"]
    row = next(r for r in items if r["item_id"] == milk)
    assert (row["qty"], row["supplier_id"], row["supplier_name"]) == ("12", first, "甲商行")
    assert row["item_name"] == "鮮奶" and row["reason"]

    # 倉管看得到建議但看不到預估金額（沒有 cost:read）；業務沒有採購權限
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    rows = keeper.ok(keeper.get(REPLENISHMENT))["items"]
    assert rows and all(r["estimated_minor"] is None for r in rows)
    seller = ErpUser(erp_app.app, prod_engine, "seller@example.com")
    add_member(prod_engine, seller, company, "sales")
    assert error(seller.get(REPLENISHMENT)) == (403, "permission_denied")

    res = owner.post(
        f"{REPLENISHMENT}/create_orders",
        {
            "lines": [
                {"item_id": milk, "supplier_id": first, "qty": "12"},
                {"item_id": bread, "supplier_id": second, "qty": "2"},
            ]
        },
    )
    first_po = owner.ok(res)["result"]
    doc = owner.doc(ORDERS, first_po)
    assert (doc["status"], doc["supplier_id"]) == ("draft", first)
    assert [(line["item_id"], line["qty"]) for line in doc["lines"]] == [(milk, "12")]
    with prod_engine.connect() as conn:
        drafts = conn.execute(
            text("SELECT supplier_id FROM pur_order WHERE status = 'draft' ORDER BY seq")
        ).scalars()
        assert list(drafts) == [uuid.UUID(first), uuid.UUID(second)]
    audit = owner.ok(owner.get("/api/v1/company/audit?event=replenish.create_orders"))
    assert audit["items"][0]["event_label"] == "補貨建議轉採購單"

    # 轉成草稿後算進未到貨，建議消失（不會重複建單）
    assert owner.ok(owner.get(REPLENISHMENT))["items"] == []


# --- 修正回合 1：多倉公司轉單、未到貨只算 nettable 倉、理由分出草稿 ---------------------------


def test_create_orders_multi_warehouse(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("門市", kind="store")
    supplier = owner.supplier("沒有預設倉庫的供應商")
    oil = owner.item("沙拉油", reorder_point="3", default_supplier_id=supplier)
    line = {"item_id": oil, "supplier_id": supplier, "qty": "3"}
    # 沒給倉庫：採購單明細的倉庫留空，確認仍可以
    po = owner.ok(owner.post(f"{REPLENISHMENT}/create_orders", {"lines": [line]}))["result"]
    doc = owner.doc(ORDERS, po)
    assert (doc["warehouse_id"], doc["lines"][0]["warehouse_id"]) == (None, None)
    assert owner.verb(ORDERS, po, "confirm").status_code == 200
    # 進貨時決定倉庫：沒有表頭倉庫 422，有表頭倉庫就用它
    res = owner.post(RECEIPTS, {"source_kind": "pur_order", "source_id": po})
    assert error(res) == (422, "warehouse_required")
    receipt = owner.create_doc(
        RECEIPTS, {"source_kind": "pur_order", "source_id": po, "warehouse_id": store}
    )
    assert owner.doc(RECEIPTS, receipt)["lines"][0]["warehouse_id"] == store
    # 給倉庫：成為採購單的表頭倉庫，明細跟著用
    body = {"warehouse_id": main, "lines": [line]}
    po2 = owner.ok(owner.post(f"{REPLENISHMENT}/create_orders", body))["result"]
    doc = owner.doc(ORDERS, po2)
    assert (doc["warehouse_id"], doc["lines"][0]["warehouse_id"]) == (main, main)


def test_on_order_nettable_and_draft_reason(owner: ErpUser, prod_engine: Engine):
    company = owner.ready()
    owner.main_warehouse()
    hold = owner.warehouse("待驗倉", nettable=False)
    supplier = owner.supplier()
    soy = owner.item("豆漿", reorder_point="5", default_supplier_id=supplier)
    # 不可售倉的採購不算在途；可售倉的草稿算在途，理由寫出其中草稿
    owner.create_doc(
        ORDERS,
        {"supplier_id": supplier, "lines": [{"item_id": soy, "qty": "4", "warehouse_id": hold}]},
    )
    main = owner.main_warehouse()
    owner.create_doc(
        ORDERS,
        {"supplier_id": supplier, "lines": [{"item_id": soy, "qty": "2", "warehouse_id": main}]},
    )
    with Session(prod_engine) as db:
        [s] = replenishment.suggestions(db, uuid.UUID(company))
    assert s.qty == Decimal(3)
    assert "在途 2（其中草稿 2）" in s.reason
