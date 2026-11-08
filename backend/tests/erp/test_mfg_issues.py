"""正式模式的領料單與退料單（子專案 2 §5.9）：帶入數量與超領原因、先到期先出與庫存不足、
退料上限與作廢、只寫可售量事件、權限。"""

from typing import Any

from sqlalchemy import Engine, text
from sqlmodel import Session

from tests.erp.conftest import mfg_mismatches
from tests.erp.helpers import (
    FG_RECEIPTS,
    ISSUES,
    MAT_RETURNS,
    TRANSFERS,
    WORK_ORDERS,
    ErpUser,
    add_member,
)
from tests.prod_helpers import error

SOURCE = "mfg_work_order"


def _line(item: str, qty: str = "1", **fields: Any) -> dict[str, Any]:
    return {"component_item_id": item, "qty": qty, **fields}


def _from_wo(wo: str, **fields: Any) -> dict[str, Any]:
    return {"source_kind": SOURCE, "source_id": wo, **fields}


def _material(user: ErpUser, wo: str, item: str) -> dict[str, Any]:
    return next(m for m in user.doc(WORK_ORDERS, wo)["materials"] if m["item_id"] == item)


def _moves(engine: Engine, doc_id: str) -> list[tuple[str, str, str | None]]:
    """單據的異動：(異動種類, 數量, 批號)，依 id。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.move_kind, m.qty, l.lot_no FROM inv_move m "
                "LEFT JOIN inv_lot l ON l.workspace_id = m.workspace_id AND l.id = m.lot_id "
                "WHERE m.doc_id = :d ORDER BY m.id"
            ),
            {"d": doc_id},
        ).all()
    return [(k, f"{q.normalize():f}", lot) for k, q, lot in rows]


def _event_types(engine: Engine, after: int = 0) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT event_type FROM evt_business_event WHERE id > :a ORDER BY id"),
            {"a": after},
        ).all()
    return [r[0] for r in rows]


def _last_event(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(text("SELECT COALESCE(max(id), 0) FROM evt_business_event")).scalar_one()
        )


def test_issue_prefill_and_over_issue_reason(owner: ErpUser):
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    x = owner.item("鋼板", code="X1", item_type="material", stock_unit="片")
    y = owner.item("螺絲", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False), _line(y, "2")])
    owner.stock(x, main, "50")
    wo = owner.work_order(fg, "10")
    doc_id = owner.create_doc(ISSUES, _from_wo(wo))
    doc = owner.doc(ISSUES, doc_id)
    assert doc["doc_no"].startswith("MI-")
    assert (doc["status"], doc["status_label"]) == ("draft", "草稿")
    assert (doc["work_order_id"], doc["warehouse_id"], doc["warehouse_name"]) == (wo, main, "總倉")
    assert doc["work_order_no"] == owner.doc(WORK_ORDERS, wo)["doc_no"]
    assert (doc["source_kind"], doc["source_id"]) == (SOURCE, wo)
    # 倒扣料 Y 不帶入
    [line] = doc["lines"]
    assert (line["item_id"], line["item_code"], line["unit"], line["qty"]) == (x, "X1", "片", "10")
    assert line["wo_material_id"] == _material(owner, wo, x)["id"]
    # 超領 2 片沒有原因
    res = owner.update_doc(
        ISSUES, doc_id, {"lines": [{"wo_material_id": line["wo_material_id"], "qty": "12"}]}
    )
    assert res.status_code == 200, res.text
    res = owner.verb(ISSUES, doc_id, "post")
    assert error(res) == (422, "issue_reason_required")
    assert res.json()["error"]["message"] == (
        "這張領料單會超領 鋼板 2 片，請填寫超領原因，例如報廢或試做"
    )
    assert _material(owner, wo, x)["issued_qty"] == "0"
    res = owner.update_doc(ISSUES, doc_id, {"over_issue_reason": "試做報廢"})
    assert res.status_code == 200, res.text
    assert owner.verb(ISSUES, doc_id, "post").status_code == 200
    doc = owner.doc(ISSUES, doc_id)
    assert (doc["status"], doc["over_issue_reason"], doc["next_action"]) == (
        "posted",
        "試做報廢",
        None,
    )
    assert _material(owner, wo, x)["issued_qty"] == "12"
    assert owner.balances(main)[(x, main)] == "38"
    # 清單
    [row] = owner.ok(owner.get(ISSUES))["items"]
    assert (row["status_label"], row["work_order_id"]) == ("已過帳", wo)


def test_issue_again_after_fully_issued(owner: ErpUser):
    """已領足（例如報廢後要補領）：由工單建立仍得到帶入應領量的草稿，過帳要填超領原因。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    x = owner.item("鋼板", item_type="material", stock_unit="片")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "50")
    wo = owner.work_order(fg, "10")
    owner.issue(wo)
    assert _material(owner, wo, x)["issued_qty"] == "10"
    again = owner.create_doc(ISSUES, _from_wo(wo))
    [line] = owner.doc(ISSUES, again)["lines"]
    assert (line["item_id"], line["qty"]) == (x, "10")
    res = owner.update_doc(
        ISSUES, again, {"lines": [{"wo_material_id": line["wo_material_id"], "qty": "2"}]}
    )
    assert res.status_code == 200, res.text
    res = owner.verb(ISSUES, again, "post")
    assert error(res) == (422, "issue_reason_required")
    assert "超領 鋼板 2 片" in res.json()["error"]["message"]
    assert owner.update_doc(ISSUES, again, {"over_issue_reason": "報廢補領"}).status_code == 200
    assert owner.verb(ISSUES, again, "post").status_code == 200
    assert _material(owner, wo, x)["issued_qty"] == "12"
    assert owner.balances(main)[(x, main)] == "38"


def test_issue_fefo_and_insufficient(owner: ErpUser, prod_engine: Engine):
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    year = owner.opening_date()[:4]
    fg = owner.item("成品", item_type="finished")
    glue = owner.item("膠水", item_type="material", lot_tracked=True)
    owner.bom(fg, [_line(glue, "1", backflush=False)])
    owner.stock(glue, main, "5", lot_no="LATE", expiry_date=f"{year}-12-31")
    owner.stock(glue, main, "5", lot_no="EARLY", expiry_date=f"{year}-11-20")
    wo = owner.work_order(fg, "6")
    doc_id = owner.issue(wo)
    assert _moves(prod_engine, doc_id) == [("issue", "-5", "EARLY"), ("issue", "-1", "LATE")]
    # 指定批號
    wo2 = owner.work_order(fg, "2")
    material = _material(owner, wo2, glue)["id"]
    doc2 = owner.issue(wo2, [{"wo_material_id": material, "qty": "2", "lot_no": "late"}])
    assert _moves(prod_engine, doc2) == [("issue", "-2", "LATE")]
    assert owner.doc(ISSUES, doc2)["lines"][0]["lot_no"] == "LATE"

    # 非批號材料只有 3，領 5：409，整筆回滾
    nut = owner.item("螺帽", item_type="material")
    fg2 = owner.item("成品二", item_type="finished")
    owner.bom(fg2, [_line(nut, "1", backflush=False), _line(glue, "1", backflush=False)])
    owner.stock(nut, main, "3")
    wo3 = owner.work_order(fg2, "5")
    short = owner.create_doc(ISSUES, _from_wo(wo3))
    res = owner.verb(ISSUES, short, "post")
    assert error(res) == (409, "stock_insufficient")
    assert _moves(prod_engine, short) == []
    assert owner.doc(ISSUES, short)["status"] == "draft"
    assert owner.doc(WORK_ORDERS, wo3)["status"] == "released"
    assert all(m["issued_qty"] == "0" for m in owner.doc(WORK_ORDERS, wo3)["materials"])
    assert owner.balances(main)[(nut, main)] == "3"


def test_return_limits_and_void(owner: ErpUser, prod_engine: Engine):
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    side = owner.warehouse("二倉")
    fg = owner.item("成品", item_type="finished")
    x = owner.item("鋼管", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")
    wo = owner.work_order(fg, "5")
    issue = owner.issue(wo)
    material = _material(owner, wo, x)["id"]
    assert owner.balances(main)[(x, main)] == "5"
    # 帶入已領未退的量
    prefilled = owner.create_doc(MAT_RETURNS, _from_wo(wo))
    doc = owner.doc(MAT_RETURNS, prefilled)
    assert doc["doc_no"].startswith("MR-")
    assert [(r["wo_material_id"], r["qty"]) for r in doc["lines"]] == [(material, "5")]
    assert owner.verb(MAT_RETURNS, prefilled, "void", {"reason": "改用另一張"}).status_code == 200
    # 退料超過已領 − 已退
    res = owner.post(
        MAT_RETURNS, {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "6"}]}
    )
    assert error(res) == (422, "return_qty_exceeds")
    # 退 2：寫 material_return 異動、庫存增加
    ret = owner.post_doc(
        MAT_RETURNS, {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "2"}]}
    )
    assert _moves(prod_engine, ret) == [("material_return", "2", None)]
    assert owner.balances(main)[(x, main)] == "7"
    m = _material(owner, wo, x)
    assert (m["issued_qty"], m["returned_qty"]) == ("5", "2")
    assert owner.doc(WORK_ORDERS, wo)["create_actions"][-1] == {
        "kind": "mfg_material_return",
        "label": "退料",
    }
    # 已退料時不能作廢領料單：畫面上的 void 與命令的 409 一致
    blocked = "這張領料單的材料已經有退料，請先作廢退料單再作廢領料單"
    assert owner.doc(ISSUES, issue)["void"] == {
        "allowed": False,
        "reason": blocked,
        "alternative": None,
    }
    res = owner.verb(ISSUES, issue, "void", {"reason": "領錯"})
    assert error(res) == (409, "doc_has_downstream")
    assert res.json()["error"]["detail"] == {"reason": blocked, "alternative": None}
    # 作廢退料單後 returned_qty 回復
    assert owner.verb(MAT_RETURNS, ret, "void", {"reason": "退錯"}).status_code == 200
    m = _material(owner, wo, x)
    assert (m["issued_qty"], m["returned_qty"]) == ("5", "0")
    assert owner.balances(main)[(x, main)] == "5"
    # 退回的材料已被調走：作廢退料單會造成負庫存，409
    ret2 = owner.post_doc(
        MAT_RETURNS, {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "3"}]}
    )
    owner.post_doc(
        TRANSFERS,
        {
            "from_warehouse_id": main,
            "to_warehouse_id": side,
            "lines": [{"item_id": x, "qty": "8"}],
        },
    )
    res = owner.verb(MAT_RETURNS, ret2, "void", {"reason": "退錯"})
    assert error(res) == (409, "stock_insufficient")
    assert _material(owner, wo, x)["returned_qty"] == "3"
    # 作廢領料單：先作廢退料單才可以
    assert owner.doc(ISSUES, issue)["void"]["allowed"] is False
    owner.post_doc(
        TRANSFERS,
        {"from_warehouse_id": side, "to_warehouse_id": main, "lines": [{"item_id": x, "qty": "8"}]},
    )
    assert owner.verb(MAT_RETURNS, ret2, "void", {"reason": "退錯"}).status_code == 200
    assert owner.verb(ISSUES, issue, "void", {"reason": "領錯"}).status_code == 200
    m = _material(owner, wo, x)
    assert (m["issued_qty"], m["returned_qty"]) == ("0", "0")
    assert owner.balances(main)[(x, main)] == "10"
    assert owner.doc(ISSUES, issue)["status"] == "voided"


def test_no_business_events_except_available_changed(owner: ErpUser, prod_engine: Engine):
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    x = owner.item("木板", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")
    before = _last_event(prod_engine)
    wo = owner.work_order(fg, "4")
    assert _event_types(prod_engine, before) == []
    issue = owner.issue(wo)
    material = _material(owner, wo, x)["id"]
    ret = owner.post_doc(
        MAT_RETURNS, {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "1"}]}
    )
    owner.verb(MAT_RETURNS, ret, "void", {"reason": "退錯"})
    owner.verb(ISSUES, issue, "void", {"reason": "領錯"})
    types = _event_types(prod_engine, before)
    assert types == ["inventory.available_changed"] * 4
    with prod_engine.connect() as conn:
        days = conn.execute(
            text("SELECT DISTINCT occurred_on IS NOT NULL FROM evt_business_event WHERE id > :a"),
            {"a": before},
        ).all()
    assert days == [(True,)]


def test_permissions(make_prod_client, prod_engine: Engine):
    """自架版（可以直接指派記帳士）：業務不能建立工單，倉管可以，記帳士只能讀。"""
    app = make_prod_client()
    owner = ErpUser(app.app, prod_engine, "owner@example.com")
    company = owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    x = owner.item("原料", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")

    sales = ErpUser(app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert sales.post(WORK_ORDERS, {"item_id": fg, "planned_qty": "1"}).status_code == 403
    assert sales.get(WORK_ORDERS).status_code == 403

    keeper = ErpUser(app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    wo = keeper.work_order(fg, "2")
    issue = keeper.issue(wo)
    doc = keeper.doc(WORK_ORDERS, wo)
    # 已領足：完工入庫排第一
    assert [a["kind"] for a in doc["create_actions"]] == [
        "mfg_fg_receipt",
        "mfg_issue",
        "mfg_material_return",
    ]
    assert [a["verb"] for a in doc["secondary_actions"]] == ["complete", "close"]

    bookkeeper = ErpUser(app.app, prod_engine, "bk@example.com")
    add_member(prod_engine, bookkeeper, company, "bookkeeper")
    doc = bookkeeper.doc(WORK_ORDERS, wo)
    # 動作依身分過濾：記帳士沒有 manufacturing:write
    assert (doc["next_action"], doc["secondary_actions"], doc["create_actions"]) == (None, [], [])
    assert doc["void"]["alternative"] is None
    assert [r["id"] for r in bookkeeper.ok(bookkeeper.get(WORK_ORDERS))["items"]] == [wo]
    assert bookkeeper.doc(ISSUES, issue)["void"]["allowed"] is False
    assert bookkeeper.post(WORK_ORDERS, {"item_id": fg, "planned_qty": "1"}).status_code == 403
    assert bookkeeper.post(ISSUES, _from_wo(wo)).status_code == 403
    res = bookkeeper.post(f"{WORK_ORDERS}/{wo}/close", {}, record_version=doc["row_version"])
    assert res.status_code == 403


def test_return_lot_must_be_issued(owner: ErpUser, prod_engine: Engine):
    """批號材料退料：只能退回這張工單領出過的既有批號，打錯的批號不會變成新批號。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    year = owner.opening_date()[:4]
    fg = owner.item("成品", item_type="finished")
    glue = owner.item("膠水", item_type="material", lot_tracked=True)
    owner.bom(fg, [_line(glue, "1", backflush=False)])
    owner.stock(glue, main, "5", lot_no="EARLY", expiry_date=f"{year}-11-20")
    owner.stock(glue, main, "5", lot_no="LATE", expiry_date=f"{year}-12-31")
    wo = owner.work_order(fg, "3")
    owner.issue(wo)
    material = _material(owner, wo, glue)["id"]

    def body(lot_no: str | None) -> dict[str, Any]:
        line: dict[str, Any] = {"wo_material_id": material, "qty": "1"}
        if lot_no is not None:
            line["lot_no"] = lot_no
        return {"work_order_id": wo, "lines": [line]}

    assert error(owner.post(MAT_RETURNS, body(None))) == (422, "lot_required")
    # 打錯的批號、這張工單沒領過的批號：404，不建立批號
    assert error(owner.post(MAT_RETURNS, body("EARLX"))) == (404, "lot_missing")
    assert error(owner.post(MAT_RETURNS, body("LATE"))) == (404, "lot_missing")
    ret = owner.post_doc(MAT_RETURNS, body(" early "))
    assert _moves(prod_engine, ret) == [("material_return", "1", "EARLY")]
    assert owner.doc(MAT_RETURNS, ret)["lines"][0]["lot_no"] == "EARLY"
    with prod_engine.connect() as conn:
        lots = conn.execute(text("SELECT lot_no FROM inv_lot ORDER BY lot_no")).scalars().all()
    assert lots == ["EARLY", "LATE"]


USED = "完工入庫已用到這些材料，請先作廢完工入庫單"


def test_void_issue_used_by_fg_receipt_blocked(owner: ErpUser):
    """倒扣料 S 手動領 6 → 完工 4（已領足，不倒扣）：作廢領料單會讓已過帳完工入庫的耗用消失，
    擋下（409 doc_has_downstream），單據的 void 顯示同一個原因；作廢完工入庫後就可以（審查 M2）。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    s = owner.item("螺絲", item_type="material")
    owner.bom(fg, [_line(s, "1")])
    owner.stock(s, main, "10")
    wo = owner.work_order(fg, "10")
    material = _material(owner, wo, s)["id"]
    issue = owner.post_doc(
        ISSUES, {"work_order_id": wo, "lines": [{"wo_material_id": material, "qty": "6"}]}
    )
    receipt = owner.fg_receipt(wo, "4")
    assert _material(owner, wo, s)["issued_qty"] == "6"  # 已領足，沒有倒扣
    void = owner.doc(ISSUES, issue)["void"]
    assert (void["allowed"], void["reason"]) == (False, USED)
    res = owner.verb(ISSUES, issue, "void", {"reason": "x"})
    assert error(res) == (409, "doc_has_downstream")
    assert res.json()["error"]["detail"]["reason"] == USED
    assert owner.doc(ISSUES, issue)["status"] == "posted"
    # 完工入庫沒用到的部分不受影響：多領的 2 不擋（另一張單）
    extra = owner.post_doc(
        ISSUES,
        {
            "work_order_id": wo,
            "over_issue_reason": "試做",
            "lines": [{"wo_material_id": material, "qty": "2"}],
        },
    )
    assert owner.doc(ISSUES, extra)["void"]["allowed"] is True
    assert owner.verb(ISSUES, extra, "void", {"reason": "x"}).status_code == 200
    assert owner.verb(FG_RECEIPTS, receipt, "void", {"reason": "x"}).status_code == 200
    assert owner.doc(ISSUES, issue)["void"]["allowed"] is True
    assert owner.verb(ISSUES, issue, "void", {"reason": "x"}).status_code == 200
    assert _material(owner, wo, s)["issued_qty"] == "0"


def test_counter_reconciliation_detects_drift(owner: ErpUser, prod_engine: Engine):
    """erp conftest 的製造對帳：用料的已領與工單完工數量和異動不一致時列出（審查 M6）。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    fg = owner.item("成品", item_type="finished")
    x = owner.item("鋼管", item_type="material")
    owner.bom(fg, [_line(x, "1", backflush=False)])
    owner.stock(x, main, "10")
    wo = owner.work_order(fg, "5")
    owner.issue(wo)
    owner.fg_receipt(wo, "2")
    with Session(prod_engine) as db:
        assert mfg_mismatches(db) == []
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE mfg_wo_material SET issued_qty = issued_qty + 1"))
        conn.execute(text("UPDATE mfg_work_order SET completed_qty = completed_qty + 1"))
    with Session(prod_engine) as db:
        assert len(mfg_mismatches(db)) == 2
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE mfg_wo_material SET issued_qty = issued_qty - 1"))
        conn.execute(text("UPDATE mfg_work_order SET completed_qty = completed_qty - 1"))


def test_returnable_lots(owner: ErpUser):
    """工單輸出每項用料的 `returnable_lots`：這張工單領料與倒扣領出、扣掉已退的批號（大於 0 的）；
    不是批號商品的是空清單。完工入庫倒扣的批號也可以退。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    year = owner.opening_date()[:4]
    fg = owner.item("成品", item_type="finished")
    glue = owner.item("膠水", item_type="material", lot_tracked=True)
    paint = owner.item("漆", item_type="material", lot_tracked=True)
    pipe = owner.item("鋼管", item_type="material")
    owner.bom(
        fg,
        [_line(glue, "1", backflush=False), _line(paint, "1"), _line(pipe, "1", backflush=False)],
    )
    owner.stock(glue, main, "2", lot_no="EARLY", expiry_date=f"{year}-11-20")
    owner.stock(glue, main, "5", lot_no="LATE", expiry_date=f"{year}-12-31")
    owner.stock(paint, main, "5", lot_no="P1", expiry_date=f"{year}-12-31")
    owner.stock(pipe, main, "5")
    wo = owner.work_order(fg, "3")

    def lots() -> dict[str, list[dict[str, str]]]:
        return {m["item_id"]: m["returnable_lots"] for m in owner.doc(WORK_ORDERS, wo)["materials"]}

    assert lots() == {glue: [], paint: [], pipe: []}
    owner.issue(wo)  # 膠水 FEFO：EARLY 2、LATE 1；鋼管 3
    owner.fg_receipt(wo, "2")  # 倒扣漆 P1 2
    assert lots() == {
        glue: [{"lot_no": "EARLY", "qty": "2"}, {"lot_no": "LATE", "qty": "1"}],
        paint: [{"lot_no": "P1", "qty": "2"}],
        pipe: [],
    }
    glue_id = _material(owner, wo, glue)["id"]
    paint_id = _material(owner, wo, paint)["id"]
    owner.post_doc(
        MAT_RETURNS,
        {
            "work_order_id": wo,
            "lines": [
                {"wo_material_id": glue_id, "qty": "2", "lot_no": "EARLY"},
                {"wo_material_id": paint_id, "qty": "1", "lot_no": "P1"},
            ],
        },
    )
    assert lots() == {
        glue: [{"lot_no": "LATE", "qty": "1"}],
        paint: [{"lot_no": "P1", "qty": "1"}],
        pipe: [],
    }
    # 已退完的批號不能再退
    res = owner.post(
        MAT_RETURNS,
        {
            "work_order_id": wo,
            "lines": [{"wo_material_id": glue_id, "qty": "1", "lot_no": "EARLY"}],
        },
    )
    assert error(res) == (404, "lot_missing")


def test_return_lot_cannot_exceed_issued_from_that_lot(owner: ErpUser):
    """批號材料退料：同一個批號退回的量不能超過這張工單從該批號領出未退的量（即使材料總量還夠）。"""
    owner.ready("manufacturing")
    main = owner.main_warehouse()
    year = owner.opening_date()[:4]
    fg = owner.item("成品", item_type="finished")
    glue = owner.item("膠水", item_type="material", lot_tracked=True)
    owner.bom(fg, [_line(glue, "1", backflush=False)])
    owner.stock(glue, main, "2", lot_no="EARLY", expiry_date=f"{year}-11-20")
    owner.stock(glue, main, "5", lot_no="LATE", expiry_date=f"{year}-12-31")
    wo = owner.work_order(fg, "3")
    owner.issue(wo)  # FEFO：EARLY 2、LATE 1
    glue_id = _material(owner, wo, glue)["id"]
    res = owner.post(
        MAT_RETURNS,
        {"work_order_id": wo, "lines": [{"wo_material_id": glue_id, "qty": "2", "lot_no": "LATE"}]},
    )
    assert error(res) == (422, "return_qty_exceeds"), res.text
    assert res.json()["error"]["detail"]["lot_no"] == "LATE"
    assert res.json()["error"]["detail"]["returnable"] == "1"
