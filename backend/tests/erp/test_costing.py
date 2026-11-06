"""月加權平均成本結算（子專案 2 §5.6、§5.17 手算範例）：平均成本、每筆異動的成本、期末尾差、
`cost.period_closed` 的 payload、組合商品，以及單據上的成本欄位。"""

import csv
import io
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, text

from src.platform.events import TAIPEI
from tests.erp.helpers import (
    ITEMS,
    SALES_RETURNS,
    SHIPMENTS,
    STORE_SALES,
    ErpUser,
)


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _month() -> str:
    return datetime.now(TAIPEI).strftime("%Y%m")


def _today() -> str:
    return datetime.now(TAIPEI).date().isoformat()


def _costs(engine: Engine, doc_id: str) -> list[tuple[str, str, int | None]]:
    rows = _rows(
        engine,
        "SELECT move_kind, qty, cost_minor FROM inv_move WHERE doc_id = CAST(:d AS uuid) "
        "ORDER BY id",
        d=doc_id,
    )
    return [(r["move_kind"], str(r["qty"]), r["cost_minor"]) for r in rows]


def _item_cost(engine: Engine, item: str) -> dict[str, Any]:
    [row] = _rows(engine, "SELECT * FROM cst_item_cost WHERE item_id = CAST(:i AS uuid)", i=item)
    return row


def _events(engine: Engine, kind: str) -> list[dict[str, Any]]:
    return _rows(
        engine, "SELECT * FROM evt_business_event WHERE event_type = :k ORDER BY id", k=kind
    )


def _setup(owner: ErpUser) -> tuple[str, str, str, str]:
    owner.ready()
    main = owner.main_warehouse()
    supplier = owner.supplier("茶葉行")
    item = owner.item("茉莉綠茶", sale_price_minor=2000)
    customer = owner.create_customer("客戶甲")
    return main, supplier, item, customer


def test_hand_computed_month(owner: ErpUser, prod_engine: Engine):
    main, supplier, item, customer = _setup(owner)
    owner.receive(supplier, item, "10", 1000)
    owner.receive(supplier, item, "5", 1300)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "4"}])
    sh = owner.ship(so)
    ret = owner.return_shipment(sh, "1")
    loss = owner.count_diff(main, item, -2)
    gain = owner.count_diff(main, item, 1)
    # 結算前：成本都還是空的，單據的成本欄位是 null
    assert _costs(prod_engine, sh) == [("shipment", "-4.0000", None)]
    doc = owner.doc(SHIPMENTS, sh)
    assert doc["total_cost_minor"] is None and doc["gross_margin_minor"] is None
    res = owner.close_month(_month())
    assert res.status_code == 200, res.text
    # avg = 16500 ÷ 15 = 1100
    assert _costs(prod_engine, sh) == [("shipment", "-4.0000", 4400)]
    assert _costs(prod_engine, ret) == [("sales_return", "1.0000", 1100)]
    assert _costs(prod_engine, loss) == [("count_loss", "-2.0000", 2200)]
    assert _costs(prod_engine, gain) == [("count_gain", "1.0000", 1100)]
    row = _item_cost(prod_engine, item)
    assert (row["end_qty"], row["end_value"]) == (11, 12100)
    assert (row["open_qty"], row["open_value"]) == (0, 0)
    assert (row["in_valued_qty"], row["in_valued_value"]) == (15, 16500)
    assert (row["in_avg_qty"], row["in_avg_value"]) == (2, 2200)
    assert (row["out_qty"], row["out_value"]) == (6, 6600)
    assert row["avg_unit_cost"] == 1100
    assert row["sources"]["receipt"] == {"qty": "15", "value": 16500}
    assert row["sources"]["shipment"] == {"qty": "-4", "value": -4400}
    # 單據的成本欄位（有 cost:read）：出貨單 4400、毛利 = 未稅 − 成本；銷貨退回 1100
    doc = owner.doc(SHIPMENTS, sh)
    assert doc["total_cost_minor"] == 4400 and doc["lines"][0]["cost_minor"] == 4400
    assert doc["gross_margin_minor"] == doc["lines"][0]["net_minor"] - 4400
    back = owner.doc(SALES_RETURNS, ret)
    assert back["total_cost_minor"] == 1100
    assert [line["cost_minor"] for line in back["lines"] if line["item_id"]] == [1100]
    # 預覽與鑽取：金額為分，平均成本是分的數字字串
    preview = owner.ok(owner.get(f"/api/v1/costing/periods/{_month()}/preview"))
    [p] = preview["items"]
    assert (p["avg_unit_cost"], p["end_qty"], p["end_value"], p["warning"]) == (
        "1100",
        "11",
        12100,
        None,
    )
    drill = owner.ok(owner.get(f"/api/v1/costing/periods/{_month()}/items/{item}"))
    by_kind = {(m["move_kind"], m["value_minor"]) for m in drill["moves"]}
    assert ("shipment", -4400) in by_kind and ("receipt", 10000) in by_kind
    assert all(m["doc_no"] for m in drill["moves"])


def test_purchase_return_changes_average(owner: ErpUser, prod_engine: Engine):
    from tests.erp.helpers import RETURNS

    _main, supplier, item, customer = _setup(owner)
    owner.receive(supplier, item, "10", 1000)
    second = owner.receive(supplier, item, "5", 1300)
    ret = owner.create_doc(
        RETURNS, {"source_kind": "pur_receipt", "source_id": second, "receipt_id": second}
    )
    [line] = owner.doc(RETURNS, ret)["lines"]
    one = {"lines": [{"receipt_line_id": line["receipt_line_id"], "item_id": item, "qty": "1"}]}
    assert owner.update_doc(RETURNS, ret, one).status_code == 200
    assert owner.verb(RETURNS, ret, "post").status_code == 200
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "4"}])
    sh = owner.ship(so)
    assert owner.close_month(_month()).status_code == 200
    # avg = 15200 ÷ 14 = 1085.714…；4 件 = 4342.857… → 4343
    assert _costs(prod_engine, sh) == [("shipment", "-4.0000", 4343)]
    row = _item_cost(prod_engine, item)
    assert (row["in_valued_qty"], row["in_valued_value"]) == (14, 15200)
    assert str(row["avg_unit_cost"]) == "1085.7142857143"
    assert (row["end_qty"], row["end_value"]) == (10, 15200 - 4343)


def test_zero_end_qty_residual(owner: ErpUser, prod_engine: Engine):
    _main, supplier, item, customer = _setup(owner)
    owner.receive(supplier, item, "1", 1000)
    owner.receive(supplier, item, "2", 1100)
    # avg = 3200 ÷ 3 = 1066.666…，每件 1067；三件全出之後期末金額 3200 − 3201 = −1
    ids = [
        owner.ship(owner.confirmed_order(customer, [{"item_id": item, "qty": "1"}]))
        for _ in range(3)
    ]
    assert owner.close_month(_month()).status_code == 200
    row = _item_cost(prod_engine, item)
    assert (row["end_qty"], row["end_value"]) == (0, 0)
    # 尾差在最後一筆出庫
    assert [_costs(prod_engine, d)[0][2] for d in ids] == [1067, 1067, 1066]
    assert row["out_value"] == 3200


def _store_csv(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerows([["日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式"], *rows])
    return buf.getvalue().encode("utf-8-sig")


def _store_sale(owner: ErpUser, store: str, rows: list[list[str]]) -> str:
    batch = owner.upload_import(
        "store_sale", _store_csv(rows), {"warehouse_id": store, "key_type": "barcode"}
    )
    res = owner.import_verb(batch, "confirm")
    assert res.status_code == 200, res.text
    [sale_id] = owner.import_batch(batch)["result"]["store_sale_ids"]
    return sale_id


def test_period_closed_event_payload(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    supplier = owner.supplier("茶葉行")
    tea = owner.item("茉莉綠茶", barcode="4710000000017", sale_price_minor=5000)
    flour = owner.item("麵粉", item_type="material")
    owner.receive(supplier, tea, "10", 1000, warehouse=main)
    owner.receive(supplier, flour, "4", 250, warehouse=main)
    owner.post_doc(
        "/api/v1/inventory/transfers",
        {
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": tea, "qty": "6"}],
        },
    )
    # 門市賣 3 瓶、退 1 瓶（淨 2 瓶）
    sale = _store_sale(
        owner,
        store,
        [
            [_today(), "4710000000017", "3", "150", "CD-00000001", "cash"],
            [_today(), "4710000000017", "-1", "-50", "CD-00000002", "cash"],
        ],
    )
    owner.count_diff(main, tea, -1)
    owner.post_doc(
        "/api/v1/inventory/adjustments",
        {
            "reason": "other",
            "lines": [{"item_id": flour, "warehouse_id": main, "direction": "out", "qty": "1"}],
        },
    )
    owner.post_doc(
        "/api/v1/inventory/adjustments",
        {
            "reason": "scrap",
            "lines": [{"item_id": flour, "warehouse_id": main, "direction": "out", "qty": "1"}],
        },
    )
    assert owner.close_month(_month()).status_code == 200
    [event] = _events(prod_engine, "cost.period_closed")
    payload = event["payload"]
    assert event["occurred_on"].strftime("%Y%m") == _month()
    assert payload["schema"] == 1 and payload["yyyymm"] == _month()
    # 門市銷售成本是扣掉門市退貨的淨額（R-F13）：3 − 1 = 2 瓶 × 1000
    assert payload["cogs"]["store_sale"] == {"goods": 2000, "material": 0, "semi": 0, "finished": 0}
    assert payload["cogs"]["shipment"]["goods"] == 0
    assert payload["adjustments"]["count_loss"]["goods"] == 1000
    assert payload["adjustments"]["scrap"]["material"] == 250
    # 調整（其他原因）是帶正負號的淨額，存貨減少為負
    assert payload["adjustments"]["other"]["material"] == -250
    assert payload["sales_returns"]["goods"] == 0
    # 期末：總倉茶 3 瓶、門市茶 4 瓶、麵粉 2 公斤
    assert payload["ending_inventory"]["goods"] == {
        "warehouse": 3000,
        "store": 4000,
        "subcontractor": 0,
    }
    assert payload["ending_inventory"]["material"]["warehouse"] == 500
    for key in (
        "issue_minor",
        "fg_receipt_minor",
        "subcontract_minor",
        "production_loss_minor",
        "wip_ending_minor",
        "labor_minor",
        "overhead_minor",
    ):
        assert payload[key] == 0
    # 門市銷售單的成本欄位：賣出列為正、退貨列為負
    doc = owner.doc(STORE_SALES, sale)
    assert [line["cost_minor"] for line in doc["lines"]] == [3000, -1000]
    assert doc["total_cost_minor"] == 2000
    assert doc["gross_margin_minor"] == int(doc["net"]) * 100 - 2000


def test_bundle_cost_from_components(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    supplier = owner.supplier("茶葉行")
    tea = owner.item("茉莉綠茶")
    flour = owner.item("麵粉", item_type="material")
    gift = owner.create_doc(
        ITEMS,
        {
            "name": "禮盒",
            "item_type": "bundle",
            "sale_price_minor": 10000,
            "bundle_lines": [
                {"component_item_id": tea, "qty": "2"},
                {"component_item_id": flour, "qty": "1"},
            ],
        },
    )
    owner.receive(supplier, tea, "10", 1000)
    owner.receive(supplier, flour, "10", 300)
    customer = owner.create_customer("客戶甲")
    so = owner.confirmed_order(customer, [{"item_id": gift, "qty": "3"}])
    sh = owner.ship(so)
    assert owner.close_month(_month()).status_code == 200
    [event] = _events(prod_engine, "cost.period_closed")
    cogs = event["payload"]["cogs"]["shipment"]
    assert (cogs["goods"], cogs["material"]) == (6000, 900)
    # 組合商品沒有自己的平均成本
    assert (
        _rows(prod_engine, "SELECT 1 FROM cst_item_cost WHERE item_id = CAST(:i AS uuid)", i=gift)
        == []
    )
    doc = owner.doc(SHIPMENTS, sh)
    assert doc["lines"][0]["cost_minor"] == 6900 and doc["total_cost_minor"] == 6900
    assert uuid.UUID(gift)


def test_preview_warnings_have_code_and_label():
    """預覽的提醒是 `{code, label}`：平均成本為負數、沒有成本資料。"""
    from decimal import Decimal

    from src.modules.erp.common import notices
    from src.modules.erp.costing import compute

    cost = compute.ItemCost(uuid.uuid4(), "A", "甲", "goods")
    cost.open_qty, cost.open_value = Decimal(-2), -2000
    cost.in_valued_qty, cost.in_valued_value = Decimal(3), 300
    assert compute._average(cost, None, True) < 0
    assert cost.warning == notices.NEGATIVE_AVG_COST
    empty = compute.ItemCost(uuid.uuid4(), "B", "乙", "goods")
    assert compute._average(empty, None, True) == 0
    assert notices.warning(empty.warning or "") == {
        "code": "no_cost_data",
        "label": notices.LABELS["no_cost_data"],
    }
