"""庫存報表（子專案 2 §5.7）：存貨明細帳的結存與金額可見性、XLSX、呆滯品、庫存現況與暫估成本。"""

import io
from datetime import datetime

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, text

from src.platform.events import TAIPEI
from tests.erp.helpers import ErpUser, add_member
from tests.prod_helpers import error

LEDGER = "/api/v1/inventory/ledger"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _month() -> str:
    return datetime.now(TAIPEI).strftime("%Y%m")


def _seller(app: TestClient, engine: Engine, company: str) -> ErpUser:
    seller = ErpUser(app.app, engine, "sales@example.com")
    add_member(engine, seller, company, "sales")
    return seller


def test_ledger_running_balance_and_cost_visibility(
    owner: ErpUser, erp_app: TestClient, prod_engine: Engine
):
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=2000)
    receipt = owner.receive(owner.supplier(), item, "10", 1000)
    customer = owner.create_customer("客戶甲")
    shipment = owner.ship(owner.confirmed_order(customer, [{"item_id": item, "qty": "3"}]))
    owner.post_doc(
        "/api/v1/inventory/adjustments",
        {
            "reason": "other",
            "lines": [{"item_id": item, "warehouse_id": main, "direction": "in", "qty": "1"}],
        },
    )
    # 另一項一般商品（依種類查詢時各自有期初）
    other = owner.item("烏龍茶")
    owner.post_doc(
        "/api/v1/inventory/adjustments",
        {
            "reason": "other",
            "lines": [{"item_id": other, "warehouse_id": main, "direction": "in", "qty": "5"}],
        },
    )
    data = owner.ok(owner.get(f"{LEDGER}?item_id={item}"))
    assert data["item"]["name"] == "茉莉綠茶" and data["opening_qty"] == "0"
    rows = data["rows"]
    assert [(r["in_qty"], r["out_qty"], r["balance_qty"]) for r in rows] == [
        ("10", None, "10"),
        (None, "3", "7"),
        ("1", None, "8"),
    ]
    assert [r["summary"] for r in rows] == ["進貨單", "出貨單", "調整單"]
    assert (rows[0]["doc_id"], rows[1]["doc_id"]) == (receipt, shipment)
    assert rows[0]["doc_no"].startswith("GR-")
    # 月份還沒結算：有成本權限也沒有金額
    assert [r["amount_minor"] for r in rows] == [None, None, None]
    assert owner.close_month(_month()).status_code == 200
    rows = owner.ok(owner.get(f"{LEDGER}?item_id={item}&warehouse_id={main}"))["rows"]
    assert [r["amount_minor"] for r in rows] == [10000, -3000, 1000]
    # 業務角色看不到金額欄
    seller = _seller(erp_app, prod_engine, company)
    rows = seller.ok(seller.get(f"{LEDGER}?item_id={item}"))["rows"]
    assert len(rows) == 3 and all("amount_minor" not in r for r in rows)
    # 依商品種類（一般商品明細帳）；日期區間之前的數量成為每項商品各自的期初，不加在一起
    later = seller.ok(seller.get(f"{LEDGER}?item_type=goods&from=2999-01-01"))
    assert later["rows"] == [] and later["opening_qty"] is None and later["item"] is None
    assert {o["item_id"]: o["opening_qty"] for o in later["openings"]} == {item: "8", other: "5"}
    one = seller.ok(seller.get(f"{LEDGER}?item_id={item}&from=2999-01-01"))
    assert one["opening_qty"] == "8"
    assert error(seller.get(LEDGER)) == (422, "query_invalid")
    # XLSX
    res = owner.get(f"{LEDGER}?item_id={item}&format=xlsx")
    assert res.status_code == 200
    assert res.headers["content-type"] == XLSX
    sheet = load_workbook(io.BytesIO(res.content)).active
    values = list(sheet.values)
    assert values[0][-1] == "金額（元）" and values[1][-1] == 100
    assert [v[7] for v in values[1:]] == [10, 7, 8]
    res = seller.get(f"{LEDGER}?item_id={item}&format=xlsx")
    assert res.headers["content-type"] == XLSX
    assert "金額（元）" not in list(load_workbook(io.BytesIO(res.content)).active.values)[0]


def test_stock_status_turnover(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):
    company = owner.ready()
    item = owner.item("茉莉綠茶", sale_price_minor=2000)
    owner.receive(owner.supplier(), item, "10", 1000)
    customer = owner.create_customer("客戶甲")
    owner.ship(owner.confirmed_order(customer, [{"item_id": item, "qty": "4"}]))
    assert owner.close_month(_month()).status_code == 200
    data = owner.ok(owner.get("/api/v1/inventory/stock-status"))
    assert data["yyyymm"] == _month()
    row = next(r for r in data["items"] if r["item_id"] == item)
    # 銷貨成本 4000 ÷ 平均存貨 (0 + 6000) ÷ 2 = 1.33
    assert (row["on_hand"], row["end_value_minor"], row["avg_unit_cost"], row["turnover"]) == (
        "6",
        6000,
        "1000",
        "1.33",
    )
    seller = _seller(erp_app, prod_engine, company)
    data = seller.ok(seller.get("/api/v1/inventory/stock-status"))
    assert "yyyymm" not in data
    row = next(r for r in data["items"] if r["item_id"] == item)
    assert "turnover" not in row and "end_value_minor" not in row
    res = owner.get("/api/v1/inventory/stock-status?format=xlsx")
    assert res.headers["content-type"] == XLSX


def test_slow_moving(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    moving = owner.item("茉莉綠茶", sale_price_minor=2000)
    idle = owner.item("烏龍茶")
    empty = owner.item("紅茶")
    owner.stock(moving, main, "5")
    owner.stock(idle, main, "5")
    customer = owner.create_customer("客戶甲")
    owner.ship(owner.confirmed_order(customer, [{"item_id": moving, "qty": "1"}]))
    data = owner.ok(owner.get("/api/v1/inventory/slow-moving?days=90"))
    assert data["days"] == 90
    assert [(r["item_id"], r["on_hand"], r["last_out_date"]) for r in data["items"]] == [
        (idle, "5", None)
    ]
    assert empty not in {r["item_id"] for r in data["items"]}
    assert error(owner.get("/api/v1/inventory/slow-moving?days=abc")) == (422, "query_invalid")


def test_estimates_source(owner: ErpUser, erp_app: TestClient, prod_engine: Engine):
    company = owner.ready()
    supplier = owner.supplier()
    tea = owner.item("茉莉綠茶")
    never = owner.item("紅茶")
    owner.receive(supplier, tea, "10", 1000)
    owner.receive(supplier, tea, "5", 1300)
    # 只有盤盈調整、沒有任何有估價取得的商品：結算的平均成本是 0
    free = owner.item("試用包")
    owner.post_doc(
        "/api/v1/inventory/adjustments",
        {
            "reason": "other",
            "lines": [
                {
                    "item_id": free,
                    "warehouse_id": owner.main_warehouse(),
                    "direction": "in",
                    "qty": "1",
                }
            ],
        },
    )
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE inv_item SET purchase_price_minor = 800 WHERE id = CAST(:i AS uuid)"),
            {"i": free},
        )
    path = f"/api/v1/costing/estimates?item_ids={tea},{never},{free}"
    got = owner.ok(owner.get(path))["estimates"]
    # 未結算：最近進價（每庫存單位）
    assert got[tea] == {"unit_cost_minor": 1300, "source": "purchase_price"}
    assert got[never] == {"unit_cost_minor": None, "source": None}
    assert owner.close_month(_month()).status_code == 200
    got = owner.ok(owner.get(path))["estimates"]
    assert got[tea] == {"unit_cost_minor": 1100, "source": "last_close"}
    # 結算的平均成本是 0：改用最近進價
    avg = "SELECT avg_unit_cost FROM cst_item_cost WHERE item_id = CAST(:i AS uuid)"
    with prod_engine.connect() as conn:
        assert conn.execute(text(avg), {"i": free}).scalar_one() == 0
    assert got[free] == {"unit_cost_minor": 800, "source": "purchase_price"}
    seller = _seller(erp_app, prod_engine, company)
    assert error(seller.get(path)) == (403, "permission_denied")
