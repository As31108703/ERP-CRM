"""銷貨退回單（子專案 2 §5.8、§5.11、§5.12）：退回入庫、報廢、純折讓、數量上限、
原出貨有發票時的 `adjustment` 請求、金額依原出貨明細比例（最後一張取餘額）。"""

import uuid

from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp.sales import api as sales_api
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_ORDERS, SALES_RETURNS, SHIPMENTS, ErpUser, erp_ctx
from tests.prod_helpers import error


def _rows(engine: Engine, sql: str, **params: object) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _moves(engine: Engine, doc_id: str) -> list[tuple[str, str, str | None]]:
    rows = _rows(
        engine,
        "SELECT move_kind, qty, reason FROM inv_move WHERE doc_id = CAST(:d AS uuid) ORDER BY id",
        d=doc_id,
    )
    return [(r["move_kind"], str(r["qty"]), r["reason"]) for r in rows]


def _event(engine: Engine, doc_id: str) -> dict:
    [row] = _rows(
        engine,
        "SELECT payload FROM evt_business_event WHERE event_type = 'sales.return_posted' "
        "AND doc_id = CAST(:d AS uuid)",
        d=doc_id,
    )
    return row["payload"]


def _new_return(owner: ErpUser, shipment: str, lines: list[dict] | None = None, **head) -> str:
    body = {"source_kind": "sal_shipment", "source_id": shipment, "shipment_id": shipment}
    rid = owner.create_doc(SALES_RETURNS, body)
    patch = dict(head)
    if lines is not None:
        patch["lines"] = lines
    if patch:
        res = owner.update_doc(SALES_RETURNS, rid, patch)
        assert res.status_code == 200, res.text
    return rid


def test_return_restock_scrap_allowance(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, main, "10")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "5"}])
    sh = owner.ship(so)
    [ship_line] = owner.doc(SHIPMENTS, sh)["lines"]
    assert owner.balances(main)[(item, main)] == "5"
    # 沒有明細時帶入出貨明細：已出貨、已退回
    restock = _new_return(owner, sh)
    doc = owner.doc(SALES_RETURNS, restock)
    assert doc["doc_no"].startswith("SR-") and doc["disposition"] == "restock"
    assert doc["shipment_id"] == sh
    [line] = doc["lines"]
    assert (line["shipment_line_id"], line["shipped_qty"], line["returned_qty"], line["qty"]) == (
        ship_line["id"],
        "5",
        "0",
        "5",
    )
    res = owner.update_doc(
        SALES_RETURNS, restock, {"lines": [{"shipment_line_id": ship_line["id"], "qty": "2"}]}
    )
    assert res.status_code == 200, res.text
    assert owner.verb(SALES_RETURNS, restock, "post").status_code == 200
    assert _moves(prod_engine, restock) == [("sales_return", "2.0000", None)]
    assert owner.balances(main)[(item, main)] == "7"
    payload = _event(prod_engine, restock)
    assert (payload["goods_net"], payload["allowance_net"], payload["tax"], payload["total"]) == (
        190,
        0,
        10,
        200,
    )
    assert payload["shipment_id"] == sh and payload["disposition"] == "restock"
    assert payload["lines"] == [
        {"item_id": item, "item_type": "goods", "qty": "2", "amount": 200, "allowance": 0}
    ]
    assert payload["order_id"] == so and payload["reversal"] is False
    # 原出貨的 sale 請求還沒開出發票：仍寫 adjustment 請求，原發票號碼為 null（子專案 4 之後處理）
    [early] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment'")
    assert str(early["source_id"]) == restock and early["content"]["original_invoice_no"] is None
    # 報廢：退回與報廢兩筆異動
    scrap = _new_return(
        owner, sh, [{"shipment_line_id": ship_line["id"], "qty": "1"}], disposition="scrap"
    )
    assert owner.verb(SALES_RETURNS, scrap, "post").status_code == 200
    assert _moves(prod_engine, scrap) == [
        ("sales_return", "1.0000", None),
        ("adjust_out", "-1.0000", "scrap"),
    ]
    assert owner.balances(main)[(item, main)] == "7"
    # 超過「已出 − 已退」
    res = owner.post(
        SALES_RETURNS,
        {"shipment_id": sh, "lines": [{"shipment_line_id": ship_line["id"], "qty": "3"}]},
    )
    assert error(res) == (422, "return_qty_exceeds")
    assert res.json()["error"]["detail"]["max_qty"] == "2"
    # 原出貨回填發票號碼後，純折讓：數量 0、填折讓金額，不寫異動，寫 adjustment 請求
    [sale] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'sale'")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        today = ctx.now.astimezone(TAIPEI).date()
        sales_api.invoice_issued(ctx, sale["id"], "AB12345678", today)
    bad = _new_return(owner, sh)
    res = owner.update_doc(
        SALES_RETURNS,
        bad,
        {"lines": [{"shipment_line_id": ship_line["id"], "qty": "0", "allowance": "1000"}]},
    )
    assert error(res) == (422, "allowance_exceeds")
    res = owner.update_doc(
        SALES_RETURNS,
        bad,
        {"lines": [{"shipment_line_id": ship_line["id"], "qty": "0"}]},
    )
    assert error(res) == (422, "allowance_required")
    allowance = _new_return(
        owner, sh, [{"shipment_line_id": ship_line["id"], "qty": "0", "allowance": "50"}]
    )
    line = owner.doc(SALES_RETURNS, allowance)["lines"][0]
    assert (line["qty"], line["allowance"], line["returned_qty"]) == ("0", "50", "3")
    assert owner.verb(SALES_RETURNS, allowance, "post").status_code == 200
    assert _moves(prod_engine, allowance) == []
    payload = _event(prod_engine, allowance)
    assert (payload["goods_net"], payload["allowance_net"], payload["tax"], payload["total"]) == (
        0,
        48,
        2,
        50,
    )
    assert payload["lines"][0]["qty"] == "0" and payload["lines"][0]["allowance"] == 50
    [adjustment] = _rows(
        prod_engine,
        "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment' "
        "AND source_id = CAST(:s AS uuid)",
        s=allowance,
    )
    assert adjustment["original_request_id"] == sale["id"]
    assert adjustment["source_kind"] == "sales_return"
    assert str(adjustment["source_id"]) == allowance
    content = adjustment["content"]
    assert content["original_invoice_no"] == "AB12345678"
    assert (content["net"], content["tax"], content["total"]) == (48, 2, 50)
    assert content["lines"][0]["qty"] == "0" and content["lines"][0]["amount"] == 50
    doc = owner.doc(SALES_RETURNS, allowance)
    assert (doc["net"], doc["tax"], doc["total"]) == ("48", "2", "50")
    # 出貨單已有退回：不能作廢
    ship = owner.doc(SHIPMENTS, sh)
    assert ship["void"]["allowed"] is False
    # 退回單作廢：反向異動（退回入庫的那張）
    assert owner.verb(SALES_RETURNS, restock, "void", {"reason": "打錯"}).status_code == 200
    assert owner.balances(main)[(item, main)] == "5"


def test_final_return_takes_remainder(owner: ErpUser, prod_engine: Engine):
    """部分退回依比例、最後一張退到全數時取「原出貨明細 − 已退」，累計恰好等於原出貨。"""
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("綠茶", sale_price_minor=3333)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, main, "10")
    so = owner.confirmed_order(
        customer, [{"item_id": item, "qty": "3", "discount_minor": 1}], order_discount=1
    )
    sh = owner.ship(so)
    [ship_line] = owner.doc(SHIPMENTS, sh)["lines"]
    [shipped] = _rows(
        prod_engine,
        "SELECT payload FROM evt_business_event WHERE event_type = 'sales.shipment_posted'",
    )
    totals = [0, 0, 0]
    for _ in range(3):
        rid = _new_return(owner, sh, [{"shipment_line_id": ship_line["id"], "qty": "1"}])
        assert owner.verb(SALES_RETURNS, rid, "post").status_code == 200
        payload = _event(prod_engine, rid)
        assert payload["goods_net"] >= 0 and payload["tax"] >= 0
        totals = [
            totals[0] + payload["goods_net"],
            totals[1] + payload["tax"],
            totals[2] + payload["total"],
        ]
    expected = shipped["payload"]
    assert totals == [sum(expected["net_by_tax"].values()), expected["tax"], expected["total"]]
    assert error(owner.post(SALES_RETURNS, {"shipment_id": sh})) == (409, "nothing_to_return")


def _shipped(owner: ErpUser, qty: str = "10", **item: object) -> tuple[str, str, str, str]:
    """建立商品並出貨（含稅 100 元一件），回傳 (公司, 總倉, 商品, 出貨單)。"""
    company = owner.ready()
    main = owner.main_warehouse()
    goods = owner.item("茉莉綠茶", sale_price_minor=10000, **item)
    customer = owner.create_customer("客戶甲")
    if not item.get("lot_tracked"):
        owner.stock(goods, main, "20")
    return company, main, goods, customer


def test_allowance_then_full_return_refunds_rest(owner: ErpUser, prod_engine: Engine):
    """先折讓 100 元、再把 10 件全數退回：退貨只退 900 元（已折讓的部分算已退）。"""
    _company, _main, item, customer = _shipped(owner)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "10"}])
    sh = owner.ship(so)
    [line] = owner.doc(SHIPMENTS, sh)["lines"]
    allowance = _new_return(
        owner, sh, [{"shipment_line_id": line["id"], "qty": "0", "allowance": "100"}]
    )
    assert owner.verb(SALES_RETURNS, allowance, "post").status_code == 200
    full = _new_return(owner, sh)
    assert owner.doc(SALES_RETURNS, full)["lines"][0]["qty"] == "10"
    assert owner.doc(SALES_RETURNS, full)["total"] == "900"
    assert owner.verb(SALES_RETURNS, full, "post").status_code == 200
    payload = _event(prod_engine, full)
    assert payload["total"] == 900 and payload["allowance_net"] == 0
    first = _event(prod_engine, allowance)
    shipped = _rows(
        prod_engine,
        "SELECT payload FROM evt_business_event WHERE event_type = 'sales.shipment_posted'",
    )[0]["payload"]
    assert first["total"] + payload["total"] == shipped["total"] == 1000
    assert first["goods_net"] + first["allowance_net"] + payload["goods_net"] + payload[
        "allowance_net"
    ] == sum(shipped["net_by_tax"].values())
    assert first["tax"] + payload["tax"] == shipped["tax"]


def test_return_lots_follow_shipment(owner: ErpUser, prod_engine: Engine):
    """先到期先出拆成 L1 3、L2 7；全數退回時回到 L1 3、L2 7；指定沒出過的批號 422。"""
    _company, main, item, customer = _shipped(owner, lot_tracked=True)
    owner.stock(item, main, "3", lot_no="L1", expiry_date="2027-01-01")
    owner.stock(item, main, "7", lot_no="L2", expiry_date="2027-06-01")
    owner.stock(item, main, "1", lot_no="L3", expiry_date="2028-01-01")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "10"}])
    sh = owner.ship(so)
    [line] = owner.doc(SHIPMENTS, sh)["lines"]
    assert line["lot_no"] == "L1、L2"
    bad = owner.post(
        SALES_RETURNS,
        {
            "shipment_id": sh,
            "lines": [{"shipment_line_id": line["id"], "qty": "1", "lot_no": "L3"}],
        },
    )
    assert error(bad) == (422, "lot_not_shipped")
    # 先指定退 L1 1 件，再全數退回剩下的 9 件：依出貨反向順序 L2 7、L1 2
    one = _new_return(owner, sh, [{"shipment_line_id": line["id"], "qty": "1", "lot_no": "L1"}])
    assert owner.verb(SALES_RETURNS, one, "post").status_code == 200
    rest = _new_return(owner, sh)
    assert owner.verb(SALES_RETURNS, rest, "post").status_code == 200
    rows = _rows(
        prod_engine,
        "SELECT l.lot_no, sum(m.qty) AS qty FROM inv_move m JOIN inv_lot l "
        "ON l.workspace_id = m.workspace_id AND l.id = m.lot_id "
        "WHERE m.doc_kind = 'sal_return' GROUP BY l.lot_no ORDER BY l.lot_no",
    )
    assert [(r["lot_no"], str(r["qty"])) for r in rows] == [("L1", "3.0000"), ("L2", "7.0000")]
    rest_moves = _rows(
        prod_engine,
        "SELECT l.lot_no, m.qty FROM inv_move m JOIN inv_lot l "
        "ON l.workspace_id = m.workspace_id AND l.id = m.lot_id "
        "WHERE m.doc_id = CAST(:d AS uuid) ORDER BY m.id",
        d=rest,
    )
    assert [(r["lot_no"], str(r["qty"])) for r in rest_moves] == [
        ("L2", "7.0000"),
        ("L1", "2.0000"),
    ]


def test_return_carries_deposit_share(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    """出貨扣抵訂金 1,050 元：退一半帶 525 元的扣抵，全數退完累計等於原扣抵。"""
    company, _main, item, customer = _shipped(owner)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "20"}])
    assert owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050}).status_code == 200
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        today = ctx.now.astimezone(TAIPEI).date()
        sales_api.invoice_issued(ctx, deposit["request_id"], "AB12345678", today)
    sh = owner.ship(so)
    with Session(prod_engine) as db:
        cid = uuid.UUID(company)
        assert sales_api.deposit_applied_total(db, cid, deposit["request_id"]) == 105000
    [line] = owner.doc(SHIPMENTS, sh)["lines"]
    shares = []
    for qty in ("10", "10"):
        rid = _new_return(owner, sh, [{"shipment_line_id": line["id"], "qty": qty}])
        assert owner.verb(SALES_RETURNS, rid, "post").status_code == 200
        [request] = _rows(
            prod_engine,
            "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment' "
            "AND source_id = CAST(:s AS uuid)",
            s=rid,
        )
        content = request["content"]
        [share] = content["deposit_applied"]
        assert share["request_id"] == deposit["request_id"]
        assert _event(prod_engine, rid)["deposit_applied"] == {
            "net": share["net"],
            "tax": share["tax"],
        }
        assert content["total"] == 1000
        shares.append((share["net"], share["tax"]))
    assert shares == [(500, 25), (500, 25)]


def _refunds(engine: Engine, shipment: str) -> list[int]:
    rows = _rows(
        engine,
        "SELECT e.payload FROM evt_business_event e JOIN sal_return r "
        "ON r.workspace_id = e.company_id AND r.id = e.doc_id "
        "WHERE e.event_type = 'sales.return_posted' AND r.shipment_id = CAST(:s AS uuid) "
        "ORDER BY e.id",
        s=shipment,
    )
    return [r["payload"]["total"] for r in rows]


def _shipment_total(engine: Engine, shipment: str) -> int:
    [row] = _rows(
        engine,
        "SELECT payload FROM evt_business_event WHERE event_type = 'sales.shipment_posted' "
        "AND doc_id = CAST(:s AS uuid)",
        s=shipment,
    )
    return row["payload"]["total"]


def test_returns_give_back_platform_discount(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """A 100＋B 900、平台 −300 全部出貨後分兩張退完：退款累計等於出貨總計 700。"""
    from tests.erp.test_shipments import _channel_order, _channel_setup

    company = _channel_setup(owner)
    so, a, b = _channel_order(owner, prod_engine, prod_settings, company)
    sh = owner.ship(so)
    assert _shipment_total(prod_engine, sh) == 700
    lines = {
        line["item_code"]: line for line in owner.doc(SHIPMENTS, sh)["lines"] if line["item_code"]
    }
    first = _new_return(owner, sh, [{"shipment_line_id": lines["B-1"]["id"], "qty": "1"}])
    doc = owner.doc(SALES_RETURNS, first)
    assert [line["line_kind"] for line in doc["lines"]] == ["item", "adjustment"]
    assert owner.verb(SALES_RETURNS, first, "post").status_code == 200
    second = _new_return(owner, sh)
    assert owner.verb(SALES_RETURNS, second, "post").status_code == 200
    refunds = _refunds(prod_engine, sh)
    assert sum(refunds) == 700 and min(refunds) >= 0
    assert 600 < refunds[0] < 900


def test_full_return_of_partial_shipment(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """先只出 A（分到一部分平台折扣）再整張退回：退款恰好等於那張出貨的總計。"""
    from tests.erp.test_shipments import _channel_order, _channel_setup

    company = _channel_setup(owner)
    so, a, _b = _channel_order(owner, prod_engine, prod_settings, company)
    sh = owner.ship(so, {a["id"]: "1"})
    rid = _new_return(owner, sh)
    assert owner.verb(SALES_RETURNS, rid, "post").status_code == 200
    assert _refunds(prod_engine, sh) == [_shipment_total(prod_engine, sh)]
    assert owner.doc(SALES_RETURNS, rid)["total"] == str(_shipment_total(prod_engine, sh))


def test_full_allowance_then_return_never_negative_tax(owner: ErpUser, prod_engine: Engine):
    """三項含稅 100 元的商品：出貨的未稅與稅額各自依列分攤，某一列的未稅＋稅額可能只有 99 元。
    折讓不能超過那一列剩下的未稅＋稅額（超過時 422 allowance_exceeds 並說出上限）；以上限全額
    折讓時未稅＋稅額恰好是上限，之後全數退回時每一列的未稅與稅額都不是負數。"""
    _company, main, first, customer = _shipped(owner)
    others = [owner.item(f"商品{n}", sale_price_minor=10000) for n in (2, 3)]
    for item in others:
        owner.stock(item, main, "5")
    goods = [first, *others]
    so = owner.confirmed_order(customer, [{"item_id": i, "qty": "1"} for i in goods])
    sh = owner.ship(so)
    lines = owner.doc(SHIPMENTS, sh)["lines"]
    shipped = {
        str(r["id"]): (r["net_amount"], r["tax_amount"])
        for r in _rows(
            prod_engine,
            "SELECT id, net_amount, tax_amount FROM sal_shipment_line "
            "WHERE doc_id = CAST(:d AS uuid)",
            d=sh,
        )
    }
    # 稅額最少的那一列全額折讓
    target = min(lines, key=lambda ln: (shipped[ln["id"]][1], ln["line_no"]))
    most = sum(shipped[target["id"]])
    allowance = owner.create_doc(
        SALES_RETURNS, {"source_kind": "sal_shipment", "source_id": sh, "shipment_id": sh}
    )

    def _allow(amount: int):
        line = {"shipment_line_id": target["id"], "qty": "0", "allowance": str(amount)}
        return owner.update_doc(SALES_RETURNS, allowance, {"lines": [line]})

    if most < 100:
        res = _allow(100)
        assert error(res) == (422, "allowance_exceeds"), res.text
        assert f"{most} 元" in res.json()["error"]["message"]
    res = _allow(most)
    assert res.status_code == 200, res.text
    assert owner.verb(SALES_RETURNS, allowance, "post").status_code == 200
    full = _new_return(owner, sh)
    assert owner.verb(SALES_RETURNS, full, "post").status_code == 200
    got = _rows(
        prod_engine,
        "SELECT shipment_line_id, net_amount, tax_amount, allowance_net, allowance_tax "
        "FROM sal_return_line",
    )
    assert all(min(r["net_amount"], r["tax_amount"]) >= 0 for r in got)
    assert all(min(r["allowance_net"] or 0, r["allowance_tax"] or 0) >= 0 for r in got)
    [given] = [
        r
        for r in got
        if str(r["shipment_line_id"]) == target["id"]
        and r["allowance_net"] is not None
        and (r["allowance_net"] or r["allowance_tax"])
    ]
    assert given["allowance_net"] + given["allowance_tax"] == most
    assert given["allowance_tax"] <= shipped[target["id"]][1]
    assert owner.doc(SALES_RETURNS, allowance)["total"] == str(most)
    for line_id, (net, tax) in shipped.items():
        mine = [r for r in got if str(r["shipment_line_id"]) == line_id]
        assert sum(r["net_amount"] + (r["allowance_net"] or 0) for r in mine) == net
        assert sum(r["tax_amount"] + (r["allowance_tax"] or 0) for r in mine) == tax
