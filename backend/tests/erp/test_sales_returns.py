"""銷貨退回單（子專案 2 §5.8、§5.11、§5.12）：退回入庫、報廢、純折讓、數量上限、
原出貨有發票時的 `adjustment` 請求、金額依原出貨明細比例（最後一張取餘額）。"""

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.sales import api as sales_api
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_RETURNS, SHIPMENTS, ErpUser, erp_ctx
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
    # 原出貨沒有發票：沒有 adjustment 請求
    assert _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment'") == []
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
    [adjustment] = _rows(prod_engine, "SELECT * FROM evt_invoice_request WHERE kind = 'adjustment'")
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
