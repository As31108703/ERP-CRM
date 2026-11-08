"""正式模式的完工入庫單（子專案 2 §5.9）：倒扣料（累計尾差、不重複扣）、庫存不足整筆回滾、
批號與超過計畫數量、作廢回復工單狀態、工時檢查、已結案或作廢的工單、只寫可售量事件。"""

from datetime import date, timedelta
from typing import Any

from sqlalchemy import Engine, text

from tests.erp.helpers import (
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    TRANSFERS,
    WORK_ORDERS,
    ErpUser,
)
from tests.prod_helpers import error

SOURCE = "mfg_work_order"


def _line(item: str, qty: str = "1", **fields: Any) -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty, **fields}


def _from_wo(wo: str, **fields: Any) -> dict[str, Any]:
    return {"source_kind": SOURCE, "source_id": wo, **fields}


def _material(user: ErpUser, wo: str, item: str) -> dict[str, Any]:
    return next(m for m in user.doc(WORK_ORDERS, wo)["materials"] if m["item_id"] == item)


def _moves(engine: Engine, doc_id: str) -> list[tuple[str, str, str, str | None]]:
    """單據的原異動：(異動種類, 商品 id, 數量, 批號)，依 id。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.move_kind, m.item_id, m.qty, l.lot_no FROM inv_move m "
                "LEFT JOIN inv_lot l ON l.workspace_id = m.workspace_id AND l.id = m.lot_id "
                "WHERE m.doc_id = :d AND m.reverses_move_id IS NULL ORDER BY m.id"
            ),
            {"d": doc_id},
        ).all()
    return [(k, str(i), f"{q.normalize():f}", lot) for k, i, q, lot in rows]


def _setup(owner: ErpUser, *, x_stock: str = "20", s_stock: str = "20") -> dict[str, str]:
    """製成品 F = 半成品 S × 1 個 + 鋼料 X × 1 公斤，全部倒扣。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    f = owner.item("成品", code="F1", item_type="finished")
    s = owner.item("半成品", code="S1", item_type="semi", stock_unit="個")
    x = owner.item("鋼料", code="X1", item_type="material", stock_unit="公斤")
    owner.bom(f, [_line(s, "1"), _line(x, "1")])
    owner.stock(s, main, s_stock)
    owner.stock(x, main, x_stock)
    return {"main": main, "f": f, "s": s, "x": x}


def test_backflush_two_level(owner: ErpUser, prod_engine: Engine):
    ids = _setup(owner)
    main, f, s, x = ids["main"], ids["f"], ids["s"], ids["x"]
    wo = owner.work_order(f, "10")
    # 由工單建立：帶入 計畫 − 已完工
    draft = owner.create_doc(FG_RECEIPTS, _from_wo(wo))
    doc = owner.doc(FG_RECEIPTS, draft)
    assert doc["doc_no"].startswith("FG-")
    assert (doc["status"], doc["status_label"], doc["qty"]) == ("draft", "草稿", "10")
    assert (doc["work_order_id"], doc["warehouse_id"], doc["item_id"]) == (wo, main, f)
    assert (doc["item_code"], doc["item_name"]) == ("F1", "成品")
    assert doc["next_action"] == {"verb": "post", "label": "確認完工入庫"}
    assert (doc["lines"], doc["warnings"], doc["secondary_actions"]) == ([], [], [])
    assert doc["fee_net"] is None and doc["labor_hours"] is None
    assert owner.verb(FG_RECEIPTS, draft, "void", {"reason": "改數量"}).status_code == 200

    first = owner.fg_receipt(wo, "4", hours="2.5")
    assert _moves(prod_engine, first) == [
        ("fg_receipt", f, "4", None),
        ("issue", s, "-4", None),
        ("issue", x, "-4", None),
    ]
    doc = owner.doc(FG_RECEIPTS, first)
    assert (doc["status_label"], doc["labor_hours"], doc["next_action"]) == ("已過帳", "2.5", None)
    assert doc["lines"] == [
        {"item_id": s, "code": "S1", "name": "半成品", "qty": "4", "unit": "個", "lot_no": None},
        {"item_id": x, "code": "X1", "name": "鋼料", "qty": "4", "unit": "公斤", "lot_no": None},
    ]
    assert [f["kind"] for f in doc["flow"]] == [SOURCE, "mfg_fg_receipt"]
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_qty"], order["completed_on"]) == (
        "in_progress",
        "4",
        None,
    )
    assert _material(owner, wo, s)["issued_qty"] == "4"
    assert "mfg_fg_receipt" in [a["kind"] for a in order["create_actions"]]
    assert [r["kind"] for r in order["flow"]][-1] == "mfg_fg_receipt"

    second = owner.fg_receipt(wo, "6")
    order = owner.doc(WORK_ORDERS, wo)
    day = owner.doc(FG_RECEIPTS, second)["doc_date"]
    assert (order["status"], order["completed_qty"], order["completed_on"]) == (
        "completed",
        "10",
        day,
    )
    assert order["complete_reason"] is None
    balances = owner.balances(main)
    assert (balances[(f, main)], balances[(s, main)], balances[(x, main)]) == ("10", "10", "10")
    # 清單
    rows = owner.ok(owner.get(FG_RECEIPTS))["items"]
    assert [(r["id"], r["status_label"], r["qty"]) for r in rows][:2] == [
        (second, "已過帳", "6"),
        (first, "已過帳", "4"),
    ]
    assert rows[0]["work_order_id"] == wo


def test_backflush_cumulative_rounding(owner: ErpUser, prod_engine: Engine):
    """每件 0.5 個螺絲（BOM 基準 2、用量 1、不允許小數）：三次各完工 1 件扣 1、0、1 個。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    f = owner.item("成品", item_type="finished")
    screw = owner.item("螺絲", item_type="material")
    owner.bom(f, [_line(screw, "1")], base_qty="2")
    owner.stock(screw, main, "10")
    wo = owner.work_order(f, "3")
    taken = []
    for _ in range(3):
        doc_id = owner.fg_receipt(wo, "1")
        taken.append([q for k, _i, q, _l in _moves(prod_engine, doc_id) if k == "issue"])
    assert taken == [["-1"], [], ["-1"]]
    assert _material(owner, wo, screw)["issued_qty"] == "2"
    assert owner.balances(main)[(screw, main)] == "8"


def test_backflush_skips_already_issued(owner: ErpUser, prod_engine: Engine):
    ids = _setup(owner)
    f, s, x = ids["f"], ids["s"], ids["x"]
    wo = owner.work_order(f, "10")
    material = _material(owner, wo, s)["id"]
    owner.issue(wo, [{"wo_material_id": material, "qty": "6"}])
    doc_id = owner.fg_receipt(wo, "4")
    assert _moves(prod_engine, doc_id) == [("fg_receipt", f, "4", None), ("issue", x, "-4", None)]
    assert _material(owner, wo, s)["issued_qty"] == "6"
    assert _material(owner, wo, x)["issued_qty"] == "4"
    # 再完工 4（累計 8）：S 補扣 2
    again = owner.fg_receipt(wo, "4")
    assert [(k, i, q) for k, i, q, _l in _moves(prod_engine, again) if k == "issue"] == [
        ("issue", s, "-2"),
        ("issue", x, "-4"),
    ]


def test_backflush_insufficient_rolls_back(owner: ErpUser, prod_engine: Engine):
    ids = _setup(owner, x_stock="2")
    main, f, s, x = ids["main"], ids["f"], ids["s"], ids["x"]
    wo = owner.work_order(f, "10")
    doc_id = owner.create_doc(FG_RECEIPTS, _from_wo(wo, qty="4"))
    res = owner.verb(FG_RECEIPTS, doc_id, "post")
    assert error(res) == (409, "stock_insufficient")
    assert "鋼料" in res.json()["error"]["message"]
    assert _moves(prod_engine, doc_id) == []
    assert owner.doc(FG_RECEIPTS, doc_id)["status"] == "draft"
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_qty"]) == ("released", "0")
    assert all(m["issued_qty"] == "0" for m in order["materials"])
    balances = owner.balances(main)
    assert (balances[(s, main)], balances[(x, main)]) == ("20", "2")
    assert (f, main) not in balances


def test_lot_and_over_completion(owner: ErpUser, prod_engine: Engine):
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    f = owner.item("成品", item_type="finished", lot_tracked=True)
    x = owner.item("原料", item_type="material")
    owner.bom(f, [_line(x, "1")])
    owner.stock(x, main, "20")
    wo = owner.work_order(f, "2")
    doc_id = owner.create_doc(FG_RECEIPTS, _from_wo(wo))
    res = owner.verb(FG_RECEIPTS, doc_id, "post")
    assert error(res) == (422, "lot_required")
    assert owner.update_doc(FG_RECEIPTS, doc_id, {"qty": "3", "lot_no": " b1 "}).status_code == 200
    doc = owner.doc(FG_RECEIPTS, doc_id)
    assert doc["lot_no"] == "b1"
    # 草稿的輸出就提醒會超過計畫數量
    assert [w["code"] for w in doc["warnings"]] == ["over_completion"]
    res = owner.verb(FG_RECEIPTS, doc_id, "post")
    assert res.status_code == 200, res.text
    warnings = res.json()["warnings"]
    assert [w["code"] for w in warnings] == ["over_completion"]
    assert "超過計畫數量 2" in warnings[0]["label"]
    assert _moves(prod_engine, doc_id)[0] == ("fg_receipt", f, "3", "b1")
    doc = owner.doc(FG_RECEIPTS, doc_id)
    assert (doc["lot_no"], doc["warnings"]) == ("b1", [])
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_qty"]) == ("completed", "3")
    # 同一批號（不分大小寫）再入庫沿用既有批號
    owner.fg_receipt(wo, "1", lot_no="B1")
    with prod_engine.connect() as conn:
        lots = conn.execute(text("SELECT lot_no FROM inv_lot")).scalars().all()
    assert lots == ["b1"]


def test_void_reverses_and_reopens_status(owner: ErpUser, prod_engine: Engine):
    ids = _setup(owner)
    main, f, s, x = ids["main"], ids["f"], ids["s"], ids["x"]
    side = owner.warehouse("二倉")
    wo = owner.work_order(f, "10")
    first = owner.fg_receipt(wo, "4")
    second = owner.fg_receipt(wo, "6")
    assert owner.doc(WORK_ORDERS, wo)["status"] == "completed"
    assert owner.verb(FG_RECEIPTS, second, "void", {"reason": "數量填錯"}).status_code == 200
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_qty"], order["completed_on"]) == (
        "in_progress",
        "4",
        None,
    )
    assert _material(owner, wo, s)["issued_qty"] == "4"
    assert _material(owner, wo, x)["issued_qty"] == "4"
    balances = owner.balances(main)
    assert (balances[(f, main)], balances[(s, main)], balances[(x, main)]) == ("4", "16", "16")
    doc = owner.doc(FG_RECEIPTS, second)
    assert (doc["status"], doc["void"]["allowed"]) == ("voided", False)
    # 成品已經調走用掉：作廢會造成負庫存，409，什麼都不變
    owner.post_doc(
        TRANSFERS,
        {"from_warehouse_id": main, "to_warehouse_id": side, "lines": [{"item_id": f, "qty": "3"}]},
    )
    res = owner.verb(FG_RECEIPTS, first, "void", {"reason": "數量填錯"})
    assert error(res) == (409, "stock_insufficient")
    assert owner.doc(WORK_ORDERS, wo)["completed_qty"] == "4"
    assert _material(owner, wo, s)["issued_qty"] == "4"
    assert owner.doc(FG_RECEIPTS, first)["status"] == "posted"


def test_void_blocked_by_returns(owner: ErpUser):
    """倒扣的材料之後已退料：扣回會讓已領少於已退，不能作廢（畫面與命令一致）。"""
    ids = _setup(owner)
    f, x = ids["f"], ids["x"]
    wo = owner.work_order(f, "10")
    doc_id = owner.fg_receipt(wo, "4")
    material = _material(owner, wo, x)["id"]
    owner.post_doc(
        "/api/v1/manufacturing/returns",
        {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "1"}]},
    )
    blocked = "這張完工入庫單的材料已經有退料，請先作廢退料單再作廢完工入庫單"
    assert owner.doc(FG_RECEIPTS, doc_id)["void"] == {
        "allowed": False,
        "reason": blocked,
        "alternative": None,
    }
    res = owner.verb(FG_RECEIPTS, doc_id, "void", {"reason": "填錯"})
    assert error(res) == (409, "doc_has_downstream")


def test_hours_validation(owner: ErpUser):
    ids = _setup(owner)
    wo = owner.work_order(ids["f"], "10")
    res = owner.post(FG_RECEIPTS, _from_wo(wo, labor_hours="1.555"))
    assert error(res) == (422, "quantity_invalid")
    assert res.json()["error"]["detail"] == {"field": "labor_hours"}
    assert error(owner.post(FG_RECEIPTS, _from_wo(wo, labor_hours="-1"))) == (
        422,
        "quantity_invalid",
    )
    doc_id = owner.create_doc(FG_RECEIPTS, _from_wo(wo, labor_hours="1.25"))
    assert owner.doc(FG_RECEIPTS, doc_id)["labor_hours"] == "1.25"
    res = owner.update_doc(FG_RECEIPTS, doc_id, {"labor_hours": "0.001"})
    assert error(res) == (422, "quantity_invalid")
    assert owner.update_doc(FG_RECEIPTS, doc_id, {"labor_hours": None}).status_code == 200
    assert owner.doc(FG_RECEIPTS, doc_id)["labor_hours"] is None


def test_closed_or_voided_work_order_blocks(owner: ErpUser):
    ids = _setup(owner)
    f = ids["f"]
    wo = owner.work_order(f, "10")
    posted = owner.fg_receipt(wo, "2")
    draft = owner.create_doc(FG_RECEIPTS, _from_wo(wo, qty="1"))
    assert owner.verb(WORK_ORDERS, wo, "close").status_code == 200
    for res in (
        owner.post(FG_RECEIPTS, _from_wo(wo)),
        owner.verb(FG_RECEIPTS, posted, "void", {"reason": "填錯"}),
    ):
        assert error(res) == (409, "doc_status")
        assert "已結案" in res.json()["error"]["message"]
    # 結案時草稿一併作廢
    assert owner.doc(FG_RECEIPTS, draft)["status"] == "voided"
    assert error(owner.verb(FG_RECEIPTS, draft, "post")) == (409, "doc_status")
    assert owner.doc(FG_RECEIPTS, posted)["void"]["allowed"] is False
    # 作廢的工單：建立 409；工單作廢時草稿一併作廢
    wo2 = owner.work_order(f, "5")
    draft2 = owner.create_doc(FG_RECEIPTS, _from_wo(wo2))
    assert owner.verb(WORK_ORDERS, wo2, "void", {"reason": "取消"}).status_code == 200
    res = owner.post(FG_RECEIPTS, _from_wo(wo2))
    assert error(res) == (409, "doc_status")
    assert "已作廢" in res.json()["error"]["message"]
    assert owner.doc(FG_RECEIPTS, draft2)["status"] == "voided"
    assert error(owner.verb(FG_RECEIPTS, draft2, "post")) == (409, "doc_status")


def test_no_business_events_and_issue_not_affected(owner: ErpUser, prod_engine: Engine):
    ids = _setup(owner)
    with prod_engine.connect() as conn:
        before = int(
            conn.execute(text("SELECT COALESCE(max(id), 0) FROM evt_business_event")).scalar_one()
        )
    wo = owner.work_order(ids["f"], "10")
    doc_id = owner.fg_receipt(wo, "4")
    owner.verb(FG_RECEIPTS, doc_id, "void", {"reason": "填錯"})
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT event_type, occurred_on IS NOT NULL FROM evt_business_event "
                "WHERE id > :a ORDER BY id"
            ),
            {"a": before},
        ).all()
    assert rows == [("inventory.available_changed", True)] * 2
    # 倒扣料不影響領料單的帶入：非倒扣料沒有時帶入全部用料
    assert owner.create_doc(ISSUES, _from_wo(wo))


def test_void_earlier_receipt_reopens_auto_completed(owner: ErpUser):
    """作廢的不是讓工單完工的那一張：自動完工（沒有原因）而累計不足時一樣改回生產中。"""
    ids = _setup(owner)
    opening = date.fromisoformat(owner.opening_date())
    day_a, day_b = opening + timedelta(days=2), opening + timedelta(days=4)
    wo = owner.work_order(ids["f"], "10")
    first = owner.fg_receipt(wo, "6", doc_date=day_a.isoformat())
    owner.fg_receipt(wo, "4", doc_date=day_b.isoformat())
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_on"]) == ("completed", day_b.isoformat())
    assert owner.verb(FG_RECEIPTS, first, "void", {"reason": "填錯"}).status_code == 200
    order = owner.doc(WORK_ORDERS, wo)
    assert (order["status"], order["completed_qty"], order["completed_on"]) == (
        "in_progress",
        "4",
        None,
    )


def test_backflush_lot_tracked_fefo(owner: ErpUser, prod_engine: Engine):
    """批號材料倒扣依先到期先出跨兩個批號；明細列出批號；作廢兩個批號都回復。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    year = owner.opening_date()[:4]
    f = owner.item("成品", item_type="finished")
    glue = owner.item("膠水", code="G1", item_type="material", lot_tracked=True, stock_unit="瓶")
    owner.bom(f, [_line(glue, "1")])
    owner.stock(glue, main, "5", lot_no="L2", expiry_date=f"{year}-12-31")
    owner.stock(glue, main, "2", lot_no="L1", expiry_date=f"{year}-11-20")
    wo = owner.work_order(f, "10")
    doc_id = owner.fg_receipt(wo, "4")
    assert _moves(prod_engine, doc_id)[1:] == [
        ("issue", glue, "-2", "L1"),
        ("issue", glue, "-2", "L2"),
    ]
    assert owner.doc(FG_RECEIPTS, doc_id)["lines"] == [
        {"item_id": glue, "code": "G1", "name": "膠水", "qty": "2", "unit": "瓶", "lot_no": "L1"},
        {"item_id": glue, "code": "G1", "name": "膠水", "qty": "2", "unit": "瓶", "lot_no": "L2"},
    ]
    assert owner.verb(FG_RECEIPTS, doc_id, "void", {"reason": "填錯"}).status_code == 200
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT l.lot_no, b.qty FROM inv_balance b JOIN inv_lot l "
                "ON l.workspace_id = b.workspace_id AND l.id::text = b.lot_key "
                "WHERE b.item_id = :i ORDER BY l.lot_no"
            ),
            {"i": glue},
        ).all()
    assert [(n, f"{q.normalize():f}") for n, q in rows] == [("L1", "2"), ("L2", "5")]
    assert _material(owner, wo, glue)["issued_qty"] == "0"


def test_return_then_complete_backflushes_returned_again(owner: ErpUser):
    """一般工單維持累計淨額公式：完工 5 → 退回 1 公斤倒扣料 → 再完工 5，倒扣
    `need(10) − (5 − 1) = 6`，退回的量沒有被耗用，之後的完工入庫把它扣回（審查 I2 裁決）。"""
    w = _setup(owner)
    wo = owner.work_order(w["f"], "10")
    owner.fg_receipt(wo, "5")
    x = _material(owner, wo, w["x"])
    assert (x["issued_qty"], x["returned_qty"]) == ("5", "0")
    owner.post_doc(
        MAT_RETURNS, {"work_order_id": wo, "lines": [{"wo_material_id": x["id"], "qty": "1"}]}
    )
    assert owner.balances(w["main"])[(w["x"], w["main"])] == "16"
    second = owner.fg_receipt(wo, "5")
    assert [(k, q) for k, i, q, _lot in _moves(owner.engine, second) if i == w["x"]] == [
        ("issue", "-6")
    ]
    x = _material(owner, wo, w["x"])
    assert (x["issued_qty"], x["returned_qty"]) == ("11", "1")
    assert _material(owner, wo, w["s"])["issued_qty"] == "10"
    assert owner.balances(w["main"])[(w["x"], w["main"])] == "10"
    assert "mfg_material_return" in [
        a["kind"] for a in owner.doc(WORK_ORDERS, wo)["create_actions"]
    ]
