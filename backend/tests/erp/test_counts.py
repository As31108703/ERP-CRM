"""盤點單、盤點檔匯入、批號追溯與庫存待處理清單（子專案 2 §5.4）。"""

import base64
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from src.modules.erp.inventory import counts, ledger
from tests.erp.helpers import ADJUSTMENTS, COUNTS, TRANSFERS, ErpUser, erp_ctx
from tests.prod_helpers import error

BATCHES = "/api/v1/imports/batches"


def _line(doc: dict, item: str) -> dict:
    return next(line for line in doc["lines"] if line["item_id"] == item)


def test_count_snapshot_and_diff(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    tea = owner.item("茉莉綠茶", category="飲料")
    coffee = owner.item("黑咖啡", category="飲料")
    owner.item("餅乾", category="零食")
    owner.stock(tea, main, "10")
    owner.stock(coffee, main, "4")
    day = owner.opening_date()
    count_id = owner.create_doc(COUNTS, {"doc_date": day, "warehouse_id": main, "category": "飲料"})
    doc = owner.doc(COUNTS, count_id)
    assert doc["doc_no"].startswith("CT-") and doc["moves_since_snapshot"] == 0
    assert doc["warning"] == counts.WARNING
    assert sorted(line["item_name"] for line in doc["lines"]) == ["茉莉綠茶", "黑咖啡"]
    first = _line(doc, tea)
    assert (first["snapshot_qty"], first["counted_qty"], first["warehouse_id"]) == (
        "10",
        None,
        main,
    )
    assert {"id", "item_code", "unit", "lot_no"} <= set(first)
    # 快照之後另有一筆出庫（調撥 1 件）
    owner.post_doc(
        TRANSFERS,
        {
            "doc_date": day,
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": tea, "qty": "1"}],
        },
    )
    line_id = _line(doc, tea)["id"]
    res = owner.patch(
        f"{COUNTS}/{count_id}",
        {"lines": [{"id": line_id, "counted_qty": "8"}]},
        record_version=doc["row_version"],
    )
    assert res.status_code == 200, res.text
    doc = owner.doc(COUNTS, count_id)
    assert (_line(doc, tea)["counted_qty"], _line(doc, tea)["diff_qty"]) == ("8", "-2")
    assert doc["moves_since_snapshot"] == 1
    bad = owner.patch(
        f"{COUNTS}/{count_id}",
        {"lines": [{"id": str(uuid.uuid4()), "counted_qty": "1"}]},
        record_version=doc["row_version"],
    )
    assert error(bad) == (404, "line_missing")
    assert owner.verb(COUNTS, count_id, "post").status_code == 200
    with prod_engine.connect() as conn:
        moves = conn.execute(
            text("SELECT item_id, move_kind, qty FROM inv_move WHERE doc_kind = 'inv_count'")
        ).all()
        [event] = conn.execute(
            text(
                "SELECT payload FROM evt_business_event "
                "WHERE event_type = 'inventory.adjustment_posted'"
            )
        ).scalars()
    assert [(str(i), k, q) for i, k, q in moves] == [(tea, "count_loss", Decimal(-2))]
    assert event["reason"] == "count"
    assert event["lines"] == [
        {
            "item_id": tea,
            "item_type": "goods",
            "warehouse_id": main,
            "qty": "-2",
            "reason": "count_loss",
        }
    ]
    assert owner.balances(main) == {(tea, main): "7", (coffee, main): "4"}
    doc = owner.doc(COUNTS, count_id)
    assert doc["status"] == "posted" and doc["moves_since_snapshot"] == 1
    # 作廢：反向異動與反向事件
    assert owner.verb(COUNTS, count_id, "void", {"reason": "重盤"}).status_code == 200
    assert owner.balances(main) == {(tea, main): "9", (coffee, main): "4"}


def test_count_file_import(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    tea = owner.item("茉莉綠茶", barcode="4710000000001")
    coffee = owner.item("黑咖啡", barcode="4710000000002")
    owner.stock(tea, main, "10")
    count_id = owner.create_doc(COUNTS, {"doc_date": owner.opening_date(), "warehouse_id": main})
    csv = "條碼,數量\r\n4710000000001,3\r\n4710-0000-00001,2\r\n4719999999999,1\r\n"
    params = {"count_id": count_id, "key_type": "barcode"}
    upload = {
        "file_name": "盤點.csv",
        "content_base64": base64.b64encode(csv.encode("utf-8-sig")).decode(),
        "params": params,
    }
    bad_params = {**upload, "params": {"count_id": str(uuid.uuid4()), "key_type": "barcode"}}
    assert error(owner.post("/api/v1/imports/inventory_count/upload", bad_params)) == (
        404,
        "doc_missing",
    )
    batch_id = owner.ok(owner.post("/api/v1/imports/inventory_count/upload", upload))["result"]
    batch = owner.ok(owner.get(f"{BATCHES}/{batch_id}"))
    if batch["unmapped_required"]:
        res = owner.post(
            f"{BATCHES}/{batch_id}/mapping", {"header_row": 0, "columns": {"item_key": 0, "qty": 1}}
        )
        assert res.status_code == 200, res.text
        batch = owner.ok(owner.get(f"{BATCHES}/{batch_id}"))
    errors = [r for r in batch["rows"] if r["level"] == "error"]
    assert [(r["row_no"], r["code"]) for r in errors] == [(4, "item_not_found")]
    assert error(owner.post(f"{BATCHES}/{batch_id}/confirm")) == (409, "import_unresolved")
    res = owner.post(f"{BATCHES}/{batch_id}/skip", {"rows": [4], "skip": True})
    assert res.status_code == 200, res.text
    res = owner.post(f"{BATCHES}/{batch_id}/confirm")
    assert res.status_code == 200, res.text
    assert res.json()["result"] == count_id
    doc = owner.doc(COUNTS, count_id)
    assert _line(doc, tea)["counted_qty"] == "5"
    assert _line(doc, coffee)["counted_qty"] is None


def test_lot_trace(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    milk = owner.item("鮮乳", lot_tracked=True)
    opening = owner.stock(milk, main, "5", lot_no="L1")
    day = owner.opening_date()
    transfer = owner.post_doc(
        TRANSFERS,
        {
            "doc_date": day,
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": milk, "qty": "2"}],
        },
    )
    adjust_body = {
        "doc_date": day,
        "warehouse_id": store,
        "reason": "sample",
        "lines": [{"item_id": milk, "direction": "out", "qty": "1"}],
    }
    adjust = owner.post_doc(ADJUSTMENTS, adjust_body)
    voided = owner.post_doc(ADJUSTMENTS, adjust_body)
    assert owner.verb(ADJUSTMENTS, voided, "void", {"reason": "重複"}).status_code == 200
    got = owner.ok(owner.get(f"/api/v1/inventory/lots/trace?item_id={milk}&lot_no=l1"))
    assert got["lot"]["lot_no"] == "L1"
    inbound = {(r["doc_id"], r["qty"]) for r in got["inbound"]}
    outbound = {(r["doc_id"], r["qty"]) for r in got["outbound"]}
    assert inbound == {(opening, "5"), (transfer, "2")}
    assert outbound == {(transfer, "2"), (adjust, "1")}
    assert all(r["doc_no"] for r in got["inbound"] + got["outbound"])
    missing = owner.get(f"/api/v1/inventory/lots/trace?item_id={milk}&lot_no=NOPE")
    assert error(missing) == (404, "lot_missing")


def test_pending_lists_negative_and_expiring(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    main = owner.main_warehouse()
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    milk = owner.item("鮮乳", lot_tracked=True)
    owner.stock(
        milk, main, "5", lot_no="SOON", expiry_date=(today + timedelta(days=10)).isoformat()
    )
    owner.stock(
        milk, main, "5", lot_no="LATER", expiry_date=(today + timedelta(days=90)).isoformat()
    )
    sold = owner.item("門市先賣")
    low = owner.item("快沒了", reorder_point="5")
    owner.stock(low, main, "3")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ledger.post_moves(
            ctx,
            [
                ledger.MoveIn(
                    uuid.UUID(sold),
                    uuid.UUID(main),
                    Decimal(-2),
                    "store_sale",
                    "test_doc",
                    uuid.uuid4(),
                    None,
                    date.fromisoformat(owner.opening_date()),
                )
            ],
            allow_negative=True,
        )
    got = owner.ok(owner.get("/api/v1/inventory/pending"))
    assert [(r["item_id"], r["on_hand"], r["warehouse_name"]) for r in got["negative"]] == [
        (sold, "-2", "總倉")
    ]
    assert [(r["lot_no"], r["on_hand"]) for r in got["expiring_lots"]] == [("SOON", "5")]
    assert [(r["item_id"], r["available"], r["reorder_point"]) for r in got["below_reorder"]] == [
        (low, "3", "5")
    ]


def test_count_update_audited_and_loss_message(owner: ErpUser):
    owner.ready()
    main = owner.main_warehouse()
    store = owner.warehouse("中山店", kind="store")
    tea = owner.item("茉莉綠茶", stock_unit="瓶")
    owner.stock(tea, main, "3")
    day = owner.opening_date()
    count_id = owner.create_doc(COUNTS, {"doc_date": day, "warehouse_id": main})
    doc = owner.doc(COUNTS, count_id)
    line = _line(doc, tea)
    res = owner.patch(
        f"{COUNTS}/{count_id}",
        {"lines": [{"id": line["id"], "counted_qty": "0"}]},
        record_version=doc["row_version"],
    )
    assert res.status_code == 200, res.text
    items = owner.ok(owner.get("/api/v1/company/audit?event=count.update"))["items"]
    assert items[0]["changes"] == {"counted_qty": {"from": {"1": None}, "to": {"1": "0"}}}
    # 快照之後調走 2 瓶：盤虧 3 瓶會變負數，訊息說明盤點的情況
    owner.post_doc(
        TRANSFERS,
        {
            "doc_date": day,
            "from_warehouse_id": main,
            "to_warehouse_id": store,
            "lines": [{"item_id": tea, "qty": "2"}],
        },
    )
    res = owner.verb(COUNTS, count_id, "post")
    assert error(res) == (409, "stock_insufficient")
    message = res.json()["error"]["message"]
    assert "帳上現在只剩 1 瓶" in message and "盤虧要扣 3 瓶" in message
    assert "重新建立" in message
