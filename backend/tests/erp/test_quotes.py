"""報價單（子專案 2 §5.8）：送出、另存新版、接受與商機成交、拒絕提示、過期、轉訂單與權限。"""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.platform.events import TAIPEI
from tests.erp.helpers import QUOTES, SALES_ORDERS, ErpUser, add_member
from tests.prod_helpers import error


def _day(offset: int) -> str:
    return (clock.utcnow().astimezone(TAIPEI).date() + timedelta(days=offset)).isoformat()


def _setup(owner: ErpUser) -> tuple[str, str]:
    owner.ready()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    return item, customer


def _quote(owner: ErpUser, customer: str, item: str, **fields: object) -> str:
    body = {
        "customer_id": customer,
        "valid_until": _day(30),
        "lines": [{"item_id": item, "qty": "2", "unit_price_minor": 12000}],
        **fields,
    }
    return owner.create_doc(QUOTES, body)


def test_quote_lifecycle_and_revision(owner: ErpUser):
    item, customer = _setup(owner)
    deal = owner.deal(customer)
    qid = _quote(owner, customer, item, deal_id=deal)
    doc = owner.doc(QUOTES, qid)
    assert doc["doc_no"].startswith("QT-") and doc["status"] == "draft"
    assert (doc["customer_name"], doc["deal_id"], doc["deal_row_version"]) == ("客戶甲", deal, 1)
    # 客戶交易資料預設含稅：240 元拆成未稅 229、稅 11
    assert (doc["net"], doc["tax"], doc["total"]) == ("229", "11", "240")
    assert doc["next_action"]["verb"] == "send" and "status_label" not in doc
    line = doc["lines"][0]
    assert (line["item_id"], line["qty"], line["unit_price_minor"], line["tax_type"]) == (
        item,
        "2",
        12000,
        "taxable",
    )
    assert owner.verb(QUOTES, qid, "send").status_code == 200
    doc = owner.doc(QUOTES, qid)
    assert (doc["status"], doc["status_label"]) == ("sent", "已送出")
    res = owner.patch(f"{QUOTES}/{qid}", {"notes": "改一下"}, record_version=doc["row_version"])
    assert error(res) == (409, "doc_status")
    # 另存新版：原單號加 -R2，舊版改為已有新版
    res = owner.verb(QUOTES, qid, "revise")
    assert res.status_code == 200, res.text
    rid = res.json()["result"]
    new = owner.doc(QUOTES, rid)
    assert (new["doc_no"], new["revision"], new["status"]) == (f"{doc['doc_no']}-R2", 2, "draft")
    assert new["lines"][0]["unit_price_minor"] == 12000 and new["deal_id"] == deal
    assert owner.doc(QUOTES, qid)["status"] == "superseded"
    assert owner.verb(QUOTES, rid, "send").status_code == 200
    assert owner.verb(QUOTES, rid, "accept").status_code == 200
    assert owner.deal_item(deal)["status"] == "won"
    accepted = owner.doc(QUOTES, rid)
    assert (accepted["status"], accepted["deal_row_version"]) == ("accepted", 2)
    assert accepted["next_action"]["verb"] == "to_order"
    # 轉訂單：帶入明細與價格，回傳新的訂單 id
    res = owner.verb(QUOTES, rid, "to_order")
    assert res.status_code == 200, res.text
    order_id = res.json()["result"]
    order = owner.doc(SALES_ORDERS, order_id)
    assert (order["status"], order["source_kind"], order["source_id"]) == (
        "draft",
        "sal_quote",
        rid,
    )
    assert order["customer_id"] == customer
    [oline] = order["lines"]
    assert (oline["item_id"], oline["qty"], oline["unit_price_minor"]) == (item, "2", 12000)
    assert oline["source_line_id"] == new["lines"][0]["id"]
    assert owner.doc(QUOTES, rid)["order_id"] == order_id
    # 已轉訂單：不能再轉，也不能作廢
    assert error(owner.verb(QUOTES, rid, "to_order")) == (409, "doc_status")
    voided = owner.doc(QUOTES, rid)["void"]
    assert voided["allowed"] is False
    items = owner.ok(owner.get("/api/v1/company/audit?event=sales_quote.accept"))["items"]
    assert (items[0]["event_label"], items[0]["target_label"]) == ("客戶接受報價", "報價單")


def test_suggest_deal_lost(owner: ErpUser):
    item, customer = _setup(owner)
    deal = owner.deal(customer)
    qid = _quote(owner, customer, item, deal_id=deal)
    assert owner.doc(QUOTES, qid)["suggest_deal_lost"] is False
    assert owner.verb(QUOTES, qid, "send").status_code == 200
    assert owner.verb(QUOTES, qid, "decline").status_code == 200
    doc = owner.doc(QUOTES, qid)
    assert (doc["status"], doc["status_label"], doc["suggest_deal_lost"]) == (
        "declined",
        "客戶已拒絕",
        True,
    )
    item_out = owner.deal_item(deal)
    assert (item_out["status"], item_out["suggest_deal_lost"]) == ("new", True)


def test_quote_expired(owner: ErpUser):
    item, customer = _setup(owner)
    qid = _quote(owner, customer, item, valid_until=_day(-1))
    assert owner.verb(QUOTES, qid, "send").status_code == 200
    doc = owner.doc(QUOTES, qid)
    assert (doc["status"], doc["status_label"]) == ("expired", "已過期")
    assert doc["next_action"]["verb"] == "revise"
    assert error(owner.verb(QUOTES, qid, "accept")) == (409, "quote_expired")
    summary = owner.ok(owner.get(QUOTES))["items"][0]
    assert (summary["status"], summary["party_name"], summary["total"]) == (
        "expired",
        "客戶甲",
        "240",
    )


def test_quote_drafts_voidable_and_rules(owner: ErpUser):
    item, customer = _setup(owner)
    qid = _quote(owner, customer, item)
    assert owner.doc(QUOTES, qid)["void"]["allowed"] is True
    assert error(owner.verb(QUOTES, qid, "void", {})) == (422, "void_reason_required")
    assert owner.verb(QUOTES, qid, "void", {"reason": "客戶不要了"}).status_code == 200
    assert owner.doc(QUOTES, qid)["status"] == "voided"
    # 客戶必填；未稅報價依明細稅別加稅
    assert error(owner.post(QUOTES, {"lines": [{"item_id": item, "qty": "1"}]})) == (
        422,
        "customer_required",
    )
    qid = _quote(owner, customer, item, price_includes_tax=False)
    doc = owner.doc(QUOTES, qid)
    assert (doc["price_includes_tax"], doc["net"], doc["tax"], doc["total"]) == (
        False,
        "240",
        "12",
        "252",
    )
    # 沒填單價時帶入商品售價
    qid = owner.create_doc(
        QUOTES, {"customer_id": customer, "lines": [{"item_id": item, "qty": "1"}]}
    )
    assert owner.doc(QUOTES, qid)["lines"][0]["unit_price_minor"] == 10000


def test_warehouse_cannot_quote(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    item, customer = _setup(owner)
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, owner.company_id or "", "warehouse")
    body = {"customer_id": customer, "lines": [{"item_id": item, "qty": "1"}]}
    assert error(keeper.post(QUOTES, body)) == (403, "permission_denied")
    assert keeper.get(QUOTES).status_code == 200
