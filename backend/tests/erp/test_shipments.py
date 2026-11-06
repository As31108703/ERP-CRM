"""出貨單（子專案 2 §5.8、§5.11、§5.12）：部分出貨與訂單狀態、組合與勞務、訂金扣抵、同時出貨、
作廢規則、`ship_order`／`set_tracking`／`order_view` 服務函式。"""

import threading
import uuid
from typing import Literal

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp import invoice_hooks
from src.modules.erp.invoice_hooks import AcceptResult
from src.modules.erp.sales import api as sales_api
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_ORDERS, SHIPMENTS, ErpUser, add_member, erp_ctx
from tests.prod_helpers import error

EVENT_KEYS = {
    "schema",
    "order_id",
    "customer_id",
    "customer_tax_id",
    "channel_account_id",
    "channel_order_no",
    "invoice_by",
    "payment_status",
    "payment_terms",
    "due_date",
    "price_includes_tax",
    "net_by_tax",
    "tax",
    "total",
    "deposit_applied",
    "lines",
    "reversal",
}


def _rows(engine: Engine, sql: str, **params: object) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _events(engine: Engine, event_type: str, doc_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM evt_business_event WHERE event_type = :t"
    if doc_id is not None:
        sql += " AND doc_id = CAST(:d AS uuid)"
    return _rows(engine, sql + " ORDER BY id", t=event_type, d=doc_id)


def _requests(engine: Engine, source_id: str, kind: str = "sale") -> list[dict]:
    return _rows(
        engine,
        "SELECT * FROM evt_invoice_request WHERE source_id = CAST(:s AS uuid) AND kind = :k "
        "ORDER BY id",
        s=source_id,
        k=kind,
    )


def _setup(owner: ErpUser, stock: str = "10") -> tuple[str, str, str, str]:
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, main, stock)
    return company, main, item, customer


def _line_id(owner: ErpUser, so: str) -> str:
    return owner.doc(SALES_ORDERS, so)["lines"][0]["id"]


def _today(ctx) -> object:  # type: ignore[no-untyped-def]
    return ctx.now.astimezone(TAIPEI).date()


def test_partial_shipments_and_flow(owner: ErpUser, prod_engine: Engine):
    _company, main, item, customer = _setup(owner)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "3"}])
    assert owner.available(item) == "7"
    # 轉出貨帶入未出貨數量與訂單明細的金額
    first = owner.create_doc(SHIPMENTS, {"source_kind": "sal_order", "source_id": so})
    doc = owner.doc(SHIPMENTS, first)
    assert doc["doc_no"].startswith("SH-") and doc["order_id"] == so
    [line] = doc["lines"]
    assert (line["qty"], line["source_line_id"], line["warehouse_id"]) == (
        "3",
        _line_id(owner, so),
        main,
    )
    assert (line["amount_minor"], line["net_minor"]) == (30000, 28600)
    res = owner.update_doc(
        SHIPMENTS,
        first,
        {"lines": [{"source_line_id": line["source_line_id"], "item_id": item, "qty": "2"}]},
    )
    assert res.status_code == 200, res.text
    assert owner.verb(SHIPMENTS, first, "post").status_code == 200
    order = owner.doc(SALES_ORDERS, so)
    assert (order["status"], order["status_label"]) == ("partially_shipped", "部分出貨")
    assert order["lines"][0]["shipped_qty"] == "2"
    stage = next(f for f in order["flow"] if f["kind"] == "sal_shipment")
    assert stage["progress"] == "2/3"
    assert owner.balances(main)[(item, main)] == "8"
    assert owner.available(item) == "7"
    # 第二張出完剩下的數量：最後一張用「訂單明細 − 已出」，累計恰好等於訂單
    second = owner.ship(so)
    order = owner.doc(SALES_ORDERS, so)
    assert (order["status"], order["status_label"]) == ("shipped", "已出貨")
    stage = next(f for f in order["flow"] if f["kind"] == "sal_shipment")
    assert stage["progress"] == "3/3" and stage["state"] == "done"
    totals = []
    for sh in (first, second):
        [event] = _events(prod_engine, "sales.shipment_posted", sh)
        [request] = _requests(prod_engine, sh)
        payload = event["payload"]
        assert set(payload) == EVENT_KEYS
        assert event["occurred_on"].isoformat() == owner.doc(SHIPMENTS, sh)["doc_date"]
        applied = payload["deposit_applied"]
        content = request["content"]
        assert content["total"] - sum(d["net"] + d["tax"] for d in content["deposit_applied"]) == (
            payload["total"] - applied["net"] - applied["tax"]
        )
        assert (content["net"], content["tax"], content["total"]) == (
            sum(payload["net_by_tax"].values()),
            payload["tax"],
            payload["total"],
        )
        totals.append((sum(payload["net_by_tax"].values()), payload["tax"], payload["total"]))
    assert totals == [(190, 10, 200), (96, 4, 100)]
    assert order["net"] == "286" and order["tax"] == "14" and order["total"] == "300"
    [first_event] = _events(prod_engine, "sales.shipment_posted", first)
    payload = first_event["payload"]
    assert payload["order_id"] == so and payload["customer_id"] == customer
    assert payload["payment_terms"] == {"kind": "cash", "terms_days": 0}
    assert payload["due_date"] == owner.doc(SHIPMENTS, first)["doc_date"]
    assert payload["deposit_applied"] == {"net": 0, "tax": 0}
    assert payload["lines"] == [
        {
            "item_id": item,
            "item_type": "goods",
            "description": "茉莉綠茶",
            "qty": "2",
            "unit_price_minor": 10000,
            "tax_type": "taxable",
            "amount": 200,
        }
    ]
    assert payload["reversal"] is False
    # 已出完的訂單不能再轉出貨
    assert error(owner.post(SHIPMENTS, {"source_kind": "sal_order", "source_id": so})) == (
        409,
        "doc_status",
    )


def test_bundle_and_service_lines(owner: ErpUser, prod_engine: Engine):
    owner.ready()
    main = owner.main_warehouse()
    a = owner.item("單品A", sale_price_minor=10000)
    b = owner.item("單品B", sale_price_minor=10000)
    bundle = owner.item(
        "AB組",
        item_type="bundle",
        sale_price_minor=25000,
        bundle_lines=[{"component_item_id": a, "qty": "2"}, {"component_item_id": b, "qty": "1"}],
    )
    service = owner.item("安裝服務", item_type="service", sale_price_minor=50000)
    customer = owner.create_customer("客戶甲")
    owner.stock(a, main, "10")
    owner.stock(b, main, "10")
    so = owner.confirmed_order(
        customer, [{"item_id": bundle, "qty": "2"}, {"item_id": service, "qty": "1"}]
    )
    sh = owner.ship(so)
    doc = owner.doc(SHIPMENTS, sh)
    bundle_line = next(line for line in doc["lines"] if line["item_id"] == bundle)
    moves = _rows(
        prod_engine,
        "SELECT item_id, qty, doc_line_id, bundle_item_id, move_kind FROM inv_move "
        "WHERE doc_id = CAST(:d AS uuid) ORDER BY item_id",
        d=sh,
    )
    got = {str(m["item_id"]): m for m in moves}
    assert set(got) == {a, b}
    assert (str(got[a]["qty"]), str(got[b]["qty"])) == ("-4.0000", "-2.0000")
    for m in moves:
        assert str(m["doc_line_id"]) == bundle_line["id"]
        assert str(m["bundle_item_id"]) == bundle and m["move_kind"] == "shipment"
    assert owner.balances(main)[(a, main)] == "6"
    [event] = _events(prod_engine, "sales.shipment_posted", sh)
    lines = {line["item_id"]: line for line in event["payload"]["lines"]}
    assert lines[bundle]["item_type"] == "bundle" and lines[bundle]["qty"] == "2"
    assert lines[service]["item_type"] == "service" and lines[service]["amount"] == 500
    [request] = _requests(prod_engine, sh)
    assert {line["item_id"] for line in request["content"]["lines"]} == {bundle, service}
    assert request["content"]["total"] == event["payload"]["total"] == 1000
    assert owner.doc(SALES_ORDERS, so)["status"] == "shipped"


def test_deposit_applied_only_issued(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company, _main, item, customer = _setup(owner, stock="30")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "20"}])
    line = _line_id(owner, so)
    assert owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050}).status_code == 200
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    # 訂金還沒開立：不扣抵
    first = owner.ship(so, {line: "5"})
    [event] = _events(prod_engine, "sales.shipment_posted", first)
    assert event["payload"]["deposit_applied"] == {"net": 0, "tax": 0}
    assert _requests(prod_engine, first)[0]["content"]["deposit_applied"] == []
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        sales_api.invoice_issued(ctx, deposit["request_id"], "AB12345678", _today(ctx))
    second = owner.ship(so, {line: "15"})
    [event] = _events(prod_engine, "sales.shipment_posted", second)
    assert event["payload"]["deposit_applied"] == {"net": 1000, "tax": 50}
    assert event["payload"]["total"] == 1500
    [request] = _requests(prod_engine, second)
    assert request["content"]["deposit_applied"] == [
        {"request_id": deposit["request_id"], "net": 1000, "tax": 50}
    ]
    doc = owner.doc(SHIPMENTS, second)
    assert (doc["deposit_net_applied"], doc["deposit_tax_applied"]) == (1000, 50)
    [applied] = _rows(prod_engine, "SELECT * FROM sal_shipment_deposit")
    assert (applied["net"], applied["tax"], applied["reversed"]) == (1000, 50, False)
    [row] = _rows(prod_engine, "SELECT applied_net, applied_tax FROM sal_deposit")
    assert (row["applied_net"], row["applied_tax"]) == (1000, 50)
    # 作廢扣抵過的出貨單：扣抵紀錄標為已沖回、訂金的已扣抵金額回復
    assert owner.verb(SHIPMENTS, second, "void", {"reason": "打錯"}).status_code == 200
    [applied] = _rows(prod_engine, "SELECT * FROM sal_shipment_deposit")
    assert applied["reversed"] is True
    [row] = _rows(prod_engine, "SELECT applied_net, applied_tax FROM sal_deposit")
    assert (row["applied_net"], row["applied_tax"]) == (0, 0)
    [_, reversal] = _events(prod_engine, "sales.shipment_posted", second)
    assert reversal["payload"]["deposit_applied"] == {"net": -1000, "tax": -50}
    assert reversal["payload"]["reversal"] is True


def test_concurrent_shipments_cannot_oversell(
    owner: ErpUser, erp_app: TestClient, prod_engine: Engine
):
    company = owner.ready()
    store = owner.warehouse("中山店", kind="store")
    item = owner.item("礦泉水", sale_price_minor=2000)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, store, "3")
    other = ErpUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, other, company, "sales")
    body = {
        "customer_id": customer,
        "lines": [{"item_id": item, "qty": "3", "warehouse_id": store}],
    }
    docs = [owner.create_doc(SHIPMENTS, body), owner.create_doc(SHIPMENTS, body)]
    versions = [owner.doc(SHIPMENTS, d)["row_version"] for d in docs]
    barrier = threading.Barrier(2)
    results: list[httpx.Response] = []

    def run(user: ErpUser, doc_id: str, version: int) -> None:
        barrier.wait()
        results.append(user.post(f"{SHIPMENTS}/{doc_id}/post", record_version=version))

    threads = [
        threading.Thread(target=run, args=(u, d, v))
        for u, d, v in zip((owner, other), docs, versions, strict=True)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"]["code"] == "stock_insufficient"
    assert owner.balances(store).get((item, store), "0") == "0"


class _TooLate:
    def accept(self, ctx, request) -> AcceptResult:  # type: ignore[no-untyped-def]
        return AcceptResult(accepted=True)

    def withdraw(self, ctx, request) -> Literal["withdrawn", "too_late"]:  # type: ignore[no-untyped-def]
        return "too_late"


def test_void_rules(owner: ErpUser, prod_engine: Engine):
    _company, main, item, customer = _setup(owner)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "3"}])
    line = _line_id(owner, so)
    # 草稿：只改狀態
    draft = owner.create_doc(SHIPMENTS, {"source_kind": "sal_order", "source_id": so})
    assert owner.doc(SHIPMENTS, draft)["void"]["allowed"] is True
    assert owner.verb(SHIPMENTS, draft, "void", {"reason": "不出了"}).status_code == 200
    assert _rows(prod_engine, "SELECT * FROM inv_move WHERE doc_kind = 'sal_shipment'") == []
    # 已有發票號碼：不能作廢，替代做法是銷貨退回單
    invoiced = owner.ship(so, {line: "1"})
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE sal_shipment SET invoice_no = 'AB12345678' WHERE id = CAST(:d AS uuid)"),
            {"d": invoiced},
        )
    doc = owner.doc(SHIPMENTS, invoiced)
    assert doc["void"]["allowed"] is False
    assert doc["void"]["alternative"] == {
        "kind": "sal_return",
        "verb": None,
        "label": "開銷貨退回單",
    }
    res = owner.verb(SHIPMENTS, invoiced, "void", {"reason": "打錯"})
    assert error(res) == (409, "doc_has_downstream")
    assert "AB12345678" in res.json()["error"]["detail"]["reason"]
    assert res.json()["error"]["detail"]["alternative"]["kind"] == "sal_return"
    # 處理器回「來不及撤回」：409 invoice_in_progress
    in_progress = owner.ship(so, {line: "1"})
    invoice_hooks.register(_TooLate())
    try:
        res = owner.verb(SHIPMENTS, in_progress, "void", {"reason": "打錯"})
        assert error(res) == (409, "invoice_in_progress")
    finally:
        invoice_hooks.clear()
    assert owner.doc(SHIPMENTS, in_progress)["status"] == "posted"
    # 可以作廢：反向異動與反向事件各一，訂單數量回復，發票請求撤回
    assert owner.verb(SHIPMENTS, in_progress, "void", {"reason": "打錯"}).status_code == 200
    reversed_moves = _rows(
        prod_engine,
        "SELECT * FROM inv_move WHERE doc_id = CAST(:d AS uuid) AND reverses_move_id IS NOT NULL",
        d=in_progress,
    )
    assert len(reversed_moves) == 1 and str(reversed_moves[0]["qty"]) == "1.0000"
    events = _events(prod_engine, "sales.shipment_posted", in_progress)
    assert len(events) == 2 and events[1]["reverses_event_id"] == events[0]["id"]
    assert events[1]["payload"]["total"] == -events[0]["payload"]["total"]
    assert events[1]["payload"]["lines"][0]["qty"] == "-1"
    order = owner.doc(SALES_ORDERS, so)
    assert order["lines"][0]["shipped_qty"] == "1" and order["status"] == "partially_shipped"
    assert [r["status"] for r in _requests(prod_engine, in_progress)] == ["withdrawn"]
    assert [r["status"] for r in _requests(prod_engine, in_progress, "withdraw")] == ["done"]
    assert owner.balances(main)[(item, main)] == "9"
    assert owner.doc(SHIPMENTS, in_progress)["void"]["allowed"] is False


def test_ship_order_and_tracking(
    owner: ErpUser, erp_app: TestClient, prod_engine: Engine, prod_settings: Settings
):
    company, main, item, customer = _setup(owner)
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "4"}])
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        sid = sales_api.ship_order(ctx, uuid.UUID(so), _today(ctx))
    assert isinstance(sid, uuid.UUID)
    doc = owner.doc(SHIPMENTS, str(sid))
    assert doc["status"] == "posted" and doc["lines"][0]["qty"] == "4"
    assert owner.doc(SALES_ORDERS, so)["status"] == "shipped"
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        sales_api.set_tracking(ctx, sid, "黑貓宅急便", "9001234567")
    doc = owner.doc(SHIPMENTS, str(sid))
    assert (doc["carrier"], doc["tracking_no"]) == ("黑貓宅急便", "9001234567")
    [event] = _events(prod_engine, "sales.tracking_set", str(sid))
    assert event["payload"] == {
        "schema": 1,
        "order_id": so,
        "shipment_id": str(sid),
        "channel_account_id": None,
        "channel_order_no": None,
        "carrier": "黑貓宅急便",
        "tracking_no": "9001234567",
    }
    # HTTP 動作 set_tracking
    res = owner.verb(
        SHIPMENTS, str(sid), "set_tracking", {"carrier": "新竹物流", "tracking_no": "A1"}
    )
    assert res.status_code == 200, res.text
    assert owner.doc(SHIPMENTS, str(sid))["tracking_no"] == "A1"
    assert len(_events(prod_engine, "sales.tracking_set", str(sid))) == 2
    with Session(prod_engine) as db:
        view = sales_api.order_view(db, uuid.UUID(company), uuid.UUID(so))
    assert view.status == "shipped" and view.lines[0].shipped_qty == "4"
    [ship_view] = view.shipments
    assert (ship_view.id, ship_view.carrier, ship_view.tracking_no) == (sid, "新竹物流", "A1")
    with Session(prod_engine) as db:
        assert sales_api.shipment_invoice_nos(db, uuid.UUID(company), [sid, uuid.uuid4()]) == {
            sid: None
        }
    # 倉管可以確認出貨，不能開出貨單
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    owner.stock(item, main, "1")
    so2 = owner.confirmed_order(customer, [{"item_id": item, "qty": "1"}])
    body = {"source_kind": "sal_order", "source_id": so2}
    assert error(keeper.post(SHIPMENTS, body)) == (403, "permission_denied")
    sh = owner.create_doc(SHIPMENTS, body)
    res = keeper.verb(SHIPMENTS, sh, "post")
    assert res.status_code == 200, res.text


def test_due_date_and_remainder_rules():
    """月結到期日 = 單據日期當月最後一天 + terms_days；部分出貨的金額不超過來源列剩下的金額。"""
    from datetime import date
    from decimal import Decimal

    from src.modules.erp.sales import invoicing

    assert invoicing.due_date(date(2026, 11, 4), "cash", 30) == date(2026, 11, 4)
    assert invoicing.due_date(date(2026, 11, 4), "monthly", 30) == date(2026, 12, 30)
    assert invoicing.due_date(date(2026, 2, 10), "monthly", 0) == date(2026, 2, 28)
    key = uuid.uuid4()
    # 來源 3 件共 1 元（含稅）：每件依比例四捨五入會超過，第三件取餘額也不會是負數
    source = {key: invoicing.Source(Decimal(3), 100, 95, 1, 0)}
    rows = [(key, Decimal(1), "taxable")] * 3
    got = invoicing.proportional(rows, source, {}, True)
    assert sum(got.net) + sum(got.tax) == 1 and min(got.net + got.tax + got.cents) >= 0
    assert sum(got.cents) == 100 and sum(got.net_cents) == 95
    # 來源 3 件共 3 元，前一張出 1 件已用掉 3 元：這張依比例算出 1 元，但剩下 0 元，取 0
    source = {key: invoicing.Source(Decimal(3), 300, 300, 3, 0)}
    done = {key: invoicing.Source(Decimal(1), 100, 100, 3, 0)}
    got = invoicing.proportional([(key, Decimal(1), "zero_rated")], source, done, True)
    assert (got.net, got.tax) == ([0], [0])


def _channel_order(owner: ErpUser, prod_engine: Engine, prod_settings: Settings, company: str):
    """A 100 元＋B 900 元、平台負擔折扣 300 元（含稅）的官網訂單，回傳 (訂單 id, A 列, B 列)。"""
    from datetime import datetime
    from decimal import Decimal

    from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine

    channel = owner.channel()
    order = ChannelOrder(
        channel_account_id=uuid.UUID(channel),
        channel_order_no=f"W-{uuid.uuid4().hex[:6]}",
        placed_at=datetime.now(TAIPEI),
        lines=[
            ChannelOrderLine(qty=Decimal(1), unit_price_minor=10000, item_code="A-1"),
            ChannelOrderLine(qty=Decimal(1), unit_price_minor=90000, item_code="B-1"),
        ],
        order_total=700,
        buyer={"name": "王小明", "phone": None, "email": None, "address": None},
        platform_discount=300,
    )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order)
    so = str(result.order_id)
    lines = owner.doc(SALES_ORDERS, so)["lines"]
    a, b = (next(line for line in lines if line["item_code"] == code) for code in ("A-1", "B-1"))
    assert any(line["line_kind"] == "adjustment" for line in lines)
    return so, a, b


def _channel_setup(owner: ErpUser) -> str:
    company = owner.ready()
    main = owner.main_warehouse()
    for code, price in (("A-1", 10000), ("B-1", 90000)):
        owner.stock(owner.item(code, code=code, sale_price_minor=price), main, "5")
    return company


def test_platform_discount_split_across_shipments(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """平台折扣依同稅別商品未稅比例分到每一張出貨單，出完最後一件的那一張取餘額；沒有負數。"""
    company = _channel_setup(owner)
    so, a, b = _channel_order(owner, prod_engine, prod_settings, company)
    first = owner.ship(so, {a["id"]: "1"})
    doc = owner.doc(SHIPMENTS, first)
    assert [line["line_kind"] for line in doc["lines"]] == ["item", "adjustment"]
    assert owner.doc(SALES_ORDERS, so)["status"] == "partially_shipped"
    second = owner.ship(so, {b["id"]: "1"})
    totals = []
    for sh in (first, second):
        [event] = _events(prod_engine, "sales.shipment_posted", sh)
        totals.append(event["payload"]["total"])
    # 第一張約分到 10% 的折扣（各欄依未稅比例四捨五入），第二張取餘額；合計等於訂單
    assert sum(totals) == 700 and min(totals) >= 0 and 60 < totals[0] < 100
    assert owner.doc(SALES_ORDERS, so)["status"] == "shipped"


def test_platform_discount_cannot_be_dropped(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """`ship_order(lines=[只有商品列])` 仍整筆帶上平台折扣。"""
    company = _channel_setup(owner)
    so, a, b = _channel_order(owner, prod_engine, prod_settings, company)
    lines = [{"source_line_id": x["id"], "item_id": x["item_id"], "qty": "1"} for x in (a, b)]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        sid = sales_api.ship_order(ctx, uuid.UUID(so), _today(ctx), lines=lines)
    [event] = _events(prod_engine, "sales.shipment_posted", str(sid))
    assert event["payload"]["total"] == 700
    assert owner.doc(SALES_ORDERS, so)["status"] == "shipped"


def test_no_zero_adjustment_line_for_missing_tax_type(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """免稅書＋應稅茶、平台折扣分成兩個稅別的調整列：只出免稅書的出貨單只帶免稅的調整列，
    不加金額 0 的應稅調整列；退貨同理。最後一張出貨仍帶上應稅的調整列。"""
    from datetime import datetime
    from decimal import Decimal

    from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
    from tests.erp.helpers import SALES_RETURNS

    company = owner.ready()
    main = owner.main_warehouse()
    book = owner.item("免稅書", code="BOOK", tax_type="exempt", sale_price_minor=50000)
    tea = owner.item("茶", code="TEA", sale_price_minor=50000)
    for item in (book, tea):
        owner.stock(item, main, "5")
    channel = owner.channel()

    def _order(no: str) -> str:
        order = ChannelOrder(
            channel_account_id=uuid.UUID(channel),
            channel_order_no=no,
            placed_at=datetime.now(TAIPEI),
            lines=[
                ChannelOrderLine(qty=Decimal(1), unit_price_minor=50000, item_code="BOOK"),
                ChannelOrderLine(qty=Decimal(1), unit_price_minor=50000, item_code="TEA"),
            ],
            order_total=900,
            buyer={"name": "王小明", "phone": None, "email": None, "address": None},
            platform_discount=100,
        )
        with erp_ctx(prod_engine, prod_settings, company) as ctx:
            return str(sales_api.create_channel_order(ctx, order).order_id)

    def _kinds(base: str, doc_id: str) -> list[tuple[str, str]]:
        return [(ln["line_kind"], ln["tax_type"]) for ln in owner.doc(base, doc_id)["lines"]]

    so = _order("W-MIX")
    lines = owner.doc(SALES_ORDERS, so)["lines"]
    assert sorted(ln["tax_type"] for ln in lines if ln["line_kind"] == "adjustment") == [
        "exempt",
        "taxable",
    ]
    book_line = next(ln for ln in lines if ln["item_id"] == book)
    tea_line = next(ln for ln in lines if ln["item_id"] == tea)
    first = owner.ship(so, {book_line["id"]: "1"})
    assert _kinds(SHIPMENTS, first) == [("item", "exempt"), ("adjustment", "exempt")]
    second = owner.ship(so, {tea_line["id"]: "1"})
    assert _kinds(SHIPMENTS, second) == [("item", "taxable"), ("adjustment", "taxable")]
    # 退貨：一起出貨的兩項只退免稅書，只帶免稅的調整列
    both = owner.ship(_order("W-MIX2"))
    book_ship = next(ln for ln in owner.doc(SHIPMENTS, both)["lines"] if ln["item_id"] == book)
    ret = owner.create_doc(
        SALES_RETURNS,
        {"shipment_id": both, "lines": [{"shipment_line_id": book_ship["id"], "qty": "1"}]},
    )
    assert _kinds(SALES_RETURNS, ret) == [("item", "exempt"), ("adjustment", "exempt")]
