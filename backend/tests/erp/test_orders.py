"""訂單（子專案 2 §5.8、§5.13）：確認與缺貨、訂金與作廢撤回、載具加密、跨公司來源、服務函式。"""

import uuid
from datetime import date
from typing import Literal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp import invoice_hooks
from src.modules.erp.invoice_hooks import AcceptResult
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.entity import SalesOrderRow
from src.platform import secretbox
from src.platform.events import TAIPEI
from tests.erp.helpers import QUOTES, SALES_ORDERS, ErpUser, add_member, erp_ctx
from tests.prod_helpers import TAX_IDS, error


def _rows(engine: Engine, sql: str, **params: object) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _setup(owner: ErpUser) -> tuple[str, str, str]:
    owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    return main, item, customer


def _order(owner: ErpUser, customer: str, item: str, qty: str = "5", **fields: object) -> str:
    body = {
        "customer_id": customer,
        "lines": [{"item_id": item, "qty": qty, "unit_price_minor": 10000}],
        **fields,
    }
    return owner.create_doc(SALES_ORDERS, body)


def test_confirm_shortage_does_not_block(owner: ErpUser, prod_engine: Engine):
    main, item, customer = _setup(owner)
    owner.stock(item, main, "2")
    so = _order(owner, customer, item)
    doc = owner.doc(SALES_ORDERS, so)
    assert doc["doc_no"].startswith("SO-") and doc["warehouse_id"] == main
    assert doc["next_action"]["verb"] == "confirm" and doc["shortages"] == []
    res = owner.verb(SALES_ORDERS, so, "confirm")
    assert res.status_code == 200, res.text
    assert res.json()["result"] == so
    doc = owner.doc(SALES_ORDERS, so)
    assert (doc["status"], doc["status_label"]) == ("confirmed", "已確認")
    assert doc["shortages"] == [
        {
            "item_id": item,
            "item_name": "茉莉綠茶",
            "warehouse_id": main,
            "warehouse_name": "總倉",
            "shortfall": "3",
        }
    ]
    assert owner.available(item) == "-3"
    events = _rows(
        prod_engine,
        "SELECT * FROM evt_business_event WHERE event_type = 'inventory.available_changed' "
        "AND doc_kind = 'sal_order'",
    )
    assert len(events) == 1 and events[0]["payload"]["item_ids"] == [item]
    # 結案後釋放已承諾量
    assert owner.verb(SALES_ORDERS, so, "close").status_code == 200
    assert owner.available(item) == "2"
    assert owner.doc(SALES_ORDERS, so)["status_label"] == "已結案"


def test_shortage_per_warehouse(owner: ErpUser):
    """缺貨依（商品, 出貨倉）各自計算：總倉夠、中山店不夠時只列中山店。"""
    main, item, customer = _setup(owner)
    store = owner.warehouse("中山店", kind="store")
    owner.stock(item, main, "5")
    so = owner.create_doc(
        SALES_ORDERS,
        {
            "customer_id": customer,
            "lines": [
                {"item_id": item, "qty": "3", "warehouse_id": main},
                {"item_id": item, "qty": "2", "warehouse_id": store},
            ],
        },
    )
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
    [short] = owner.doc(SALES_ORDERS, so)["shortages"]
    assert (short["warehouse_id"], short["warehouse_name"], short["shortfall"]) == (
        store,
        "中山店",
        "2",
    )


def test_service_lines_skip_shortage(owner: ErpUser):
    _main, _item, customer = _setup(owner)
    service = owner.item("安裝服務", item_type="service", sale_price_minor=50000)
    so = _order(owner, customer, service, qty="1")
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
    assert owner.doc(SALES_ORDERS, so)["shortages"] == []


class _TooLate:
    def accept(self, ctx, request) -> AcceptResult:  # type: ignore[no-untyped-def]
        return AcceptResult(accepted=False)

    def withdraw(self, ctx, request) -> Literal["withdrawn", "too_late"]:  # type: ignore[no-untyped-def]
        return "too_late"


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_deposit_request_and_void_withdraw(owner: ErpUser, prod_engine: Engine):
    main, item, customer = _setup(owner)
    owner.stock(item, main, "30")
    so = _order(owner, customer, item, qty="20")
    assert error(owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050})) == (
        422,
        "deposit_invalid",
    )
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
    assert error(owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 0})) == (
        422,
        "deposit_invalid",
    )
    # 訂金合計不能超過訂單金額（2000 元）
    assert error(owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 2001})) == (
        422,
        "deposit_invalid",
    )
    res = owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050})
    assert res.status_code == 200, res.text
    [deposit] = _rows(prod_engine, "SELECT * FROM sal_deposit")
    assert (deposit["net"], deposit["tax"], deposit["total"]) == (1000, 50, 1050)
    [request] = _rows(prod_engine, "SELECT * FROM evt_invoice_request")
    assert (request["kind"], request["status"], request["source_kind"]) == (
        "deposit",
        "pending",
        "sales_order",
    )
    assert (request["content"]["net"], request["content"]["tax"]) == (1000, 50)
    assert request["id"] == deposit["request_id"]
    assert owner.doc(SALES_ORDERS, so)["deposits"][0]["total"] == 1050
    # 處理器回「來不及撤回」：作廢失敗，訂單仍是已確認
    invoice_hooks.register(_TooLate())
    try:
        res = owner.verb(SALES_ORDERS, so, "void", {"reason": "客戶取消"})
        assert error(res) == (409, "invoice_in_progress")
    finally:
        invoice_hooks.clear()
    assert owner.doc(SALES_ORDERS, so)["status"] == "confirmed"
    assert owner.available(item) == "10"
    res = owner.verb(SALES_ORDERS, so, "void", {"reason": "客戶取消"})
    assert res.status_code == 200, res.text
    requests = _rows(prod_engine, "SELECT * FROM evt_invoice_request ORDER BY id")
    assert [(r["kind"], r["status"]) for r in requests] == [
        ("deposit", "withdrawn"),
        ("withdraw", "done"),
    ]
    [voided] = _rows(
        prod_engine, "SELECT * FROM evt_business_event WHERE event_type = 'sales.order_voided'"
    )
    assert voided["payload"] == {
        "schema": 1,
        "order_id": so,
        "channel_account_id": None,
        "channel_order_no": None,
        "reason": "客戶取消",
    }
    assert owner.available(item) == "30"
    assert _rows(prod_engine, "SELECT status FROM sal_deposit")[0]["status"] == "withdrawn"


def test_void_blocked_after_shipment(owner: ErpUser, prod_engine: Engine):
    main, item, customer = _setup(owner)
    owner.stock(item, main, "20")
    so = _order(owner, customer, item)
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE sal_order_line SET shipped_qty = 1"))
        conn.execute(text("UPDATE sal_order SET status = 'partially_shipped'"))
    doc = owner.doc(SALES_ORDERS, so)
    assert doc["void"]["allowed"] is False
    assert doc["void"]["alternative"] == {"kind": None, "verb": "close", "label": "結案"}
    res = owner.verb(SALES_ORDERS, so, "void", {"reason": "取消"})
    assert error(res) == (409, "doc_has_downstream")
    # 已出 1，剩 4 仍計入已承諾量
    assert owner.available(item) == "16"


def test_actions_follow_permissions_and_status_labels(
    erp_app: TestClient, prod_engine: Engine, owner: ErpUser
):
    """單據輸出只帶目前身分能執行的動作；清單與明細都有 `status_label`。"""
    main, item, customer = _setup(owner)
    company = owner.company_id
    assert company is not None
    owner.stock(item, main, "20")
    draft = _order(owner, customer, item)
    so = _order(owner, customer, item)
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE sal_order_line SET shipped_qty = 1 WHERE doc_id = CAST(:d AS uuid)"),
            {"d": so},
        )
        conn.execute(
            text("UPDATE sal_order SET status = 'partially_shipped' WHERE id = CAST(:d AS uuid)"),
            {"d": so},
        )
    # 老闆：草稿有「確認訂單」、可作廢；部分出貨有「結案」與替代做法
    got = owner.doc(SALES_ORDERS, draft)
    assert got["next_action"] == {"verb": "confirm", "label": "確認訂單"}
    assert got["void"]["allowed"] is True and got["secondary_actions"] == []
    assert got["status_label"] == "草稿"
    got = owner.doc(SALES_ORDERS, so)
    assert got["secondary_actions"] == [{"verb": "close", "label": "結案"}]
    assert got["void"]["alternative"] == {"kind": None, "verb": "close", "label": "結案"}
    assert got["status_label"] == "部分出貨"
    # 倉管（只有 sales:read 與 sales:ship）：看得到單據，但沒有任何寫入動作
    keeper = ErpUser(erp_app.app, prod_engine, "keeper@example.com")
    add_member(prod_engine, keeper, company, "warehouse")
    got = keeper.doc(SALES_ORDERS, draft)
    assert got["next_action"] is None and got["void"]["allowed"] is False
    got = keeper.doc(SALES_ORDERS, so)
    assert got["secondary_actions"] == [] and got["void"]["alternative"] is None
    # 清單每列都有狀態名稱（來自單據表登記的狀態定義）
    items = keeper.ok(keeper.get(SALES_ORDERS))["items"]
    assert {r["id"]: r["status_label"] for r in items} == {draft: "草稿", so: "部分出貨"}


def test_draft_order_voidable_without_customer(owner: ErpUser, prod_engine: Engine):
    _main, item, _customer = _setup(owner)
    so = owner.create_doc(SALES_ORDERS, {"lines": [{"item_id": item, "qty": "1"}]})
    doc = owner.doc(SALES_ORDERS, so)
    assert (doc["customer_id"], doc["void"]["allowed"]) == (None, True)
    assert error(owner.verb(SALES_ORDERS, so, "confirm")) == (422, "customer_required")
    assert owner.verb(SALES_ORDERS, so, "void", {"reason": "打錯"}).status_code == 200
    assert _rows(prod_engine, "SELECT * FROM evt_business_event WHERE doc_kind = 'sal_order'") == []


def test_carrier_encrypted_and_masked(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    _main, item, customer = _setup(owner)
    bad = owner.post(
        SALES_ORDERS,
        {
            "customer_id": customer,
            "carrier_type": "phone",
            "carrier_id": "/ABC1234",
            "lines": [{"item_id": item, "qty": "1"}],
        },
    )
    assert error(bad) == (422, "carrier_type_invalid")
    so = _order(
        owner,
        customer,
        item,
        qty="1",
        carrier_type="3J0002",
        carrier_id="/ABC1234",
        buyer={"name": "王小明", "phone": "0912345678"},
    )
    [row] = _rows(prod_engine, "SELECT carrier_id_enc, carrier_type FROM sal_order")
    assert "ABC1234" not in row["carrier_id_enc"] and row["carrier_type"] == "3J0002"
    plain = secretbox.decrypt_text(prod_settings, b"erpcrm carrier id", row["carrier_id_enc"])
    assert plain == "/ABC1234"
    doc = owner.doc(SALES_ORDERS, so)
    assert doc["carrier_id_masked"] == "****1234" and "carrier_id_enc" not in doc
    assert "ABC1234" not in str(doc)
    [entry] = owner.ok(owner.get("/api/v1/company/audit?event=sales_order.create"))["items"]
    assert entry["changes"]["carrier_id_enc"] == {"changed": True}
    assert entry["changes"]["buyer"] == {"changed": True}
    assert "ABC1234" not in str(entry)
    # 空字串視為沒有載具
    res = owner.patch(
        f"{SALES_ORDERS}/{so}",
        {"carrier_type": "", "carrier_id": ""},
        record_version=doc["row_version"],
    )
    assert res.status_code == 200, res.text
    assert owner.doc(SALES_ORDERS, so)["carrier_id_masked"] is None


def test_cross_company_source_hidden(erp_app: TestClient, prod_engine: Engine, owner: ErpUser):
    _main, item, customer = _setup(owner)
    other = ErpUser(erp_app.app, prod_engine, "other@example.com")
    other.ready(tax_id=TAX_IDS[1])
    their_item = other.item("乙公司的商品")
    their_customer = other.create_customer("乙公司的客戶")
    their_quote = other.create_doc(
        QUOTES, {"customer_id": their_customer, "lines": [{"item_id": their_item, "qty": "1"}]}
    )
    assert other.verb(QUOTES, their_quote, "send").status_code == 200
    assert other.verb(QUOTES, their_quote, "accept").status_code == 200
    cases = [
        (owner.post(f"{QUOTES}/{their_quote}/to_order", record_version=3), "doc_missing"),
        (
            owner.post(SALES_ORDERS, {"source_kind": "sal_quote", "source_id": their_quote}),
            "doc_missing",
        ),
        (
            owner.post(
                SALES_ORDERS,
                {"customer_id": their_customer, "lines": [{"item_id": item, "qty": "1"}]},
            ),
            "record_missing",
        ),
        (
            owner.post(
                SALES_ORDERS,
                {"customer_id": customer, "lines": [{"item_id": their_item, "qty": "1"}]},
            ),
            "item_missing",
        ),
    ]
    for res, code in cases:
        assert error(res) == (404, code)
        assert "乙公司" not in res.text


def test_order_from_quote_source(owner: ErpUser):
    _main, item, customer = _setup(owner)
    qid = owner.create_doc(
        QUOTES, {"customer_id": customer, "lines": [{"item_id": item, "qty": "3"}]}
    )
    body = {"source_kind": "sal_quote", "source_id": qid}
    assert error(owner.post(SALES_ORDERS, body)) == (409, "doc_status")
    assert owner.verb(QUOTES, qid, "send").status_code == 200
    assert owner.verb(QUOTES, qid, "accept").status_code == 200
    so = owner.create_doc(SALES_ORDERS, body)
    assert owner.doc(SALES_ORDERS, so)["lines"][0]["qty"] == "3"
    assert owner.doc(QUOTES, qid)["order_id"] == so


def test_create_order_service_under_system(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """子專案 6 以系統身分呼叫 `sales.api.create_order`（HTTP 也用同一套邏輯）。"""
    company = owner.ready()
    item = owner.item("訂閱費", item_type="service", sale_price_minor=99900)
    customer = owner.create_customer("訂閱客戶")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        ctx.actor_kind = "system"
        ctx.on_behalf_of_account_id = owner.account_id
        order_id = sales_api.create_order(
            ctx,
            customer_id=uuid.UUID(customer),
            doc_date=ctx.now.astimezone(TAIPEI).date(),
            lines=[{"item_id": item, "qty": "1"}],
            price_includes_tax=True,
        )
    assert isinstance(order_id, uuid.UUID)
    with Session(prod_engine) as db:
        row = db.get(SalesOrderRow, {"workspace_id": uuid.UUID(company), "id": order_id})
        assert row is not None
        assert (row.status, row.created_by, row.price_includes_tax) == (
            "confirmed",
            owner.account_id,
            True,
        )
        assert isinstance(row.doc_date, date)
    doc = owner.doc(SALES_ORDERS, str(order_id))
    assert doc["total"] == "999" and doc["lines"][0]["unit_price_minor"] == 99900


def test_buyer_becomes_customer(owner: ErpUser):
    _main, item, _customer = _setup(owner)
    so = owner.create_doc(
        SALES_ORDERS,
        {
            "buyer": {"name": "王小明", "phone": "0912345678", "address": "台北市信義路 1 號"},
            "buyer_tax_id": TAX_IDS[2],
            "invoice_title": "小明商行",
            "lines": [{"item_id": item, "qty": "1"}],
        },
    )
    res = owner.verb(SALES_ORDERS, so, "create_customer")
    assert res.status_code == 200, res.text
    doc = owner.doc(SALES_ORDERS, so)
    assert doc["customer_name"] == "小明商行" and doc["customer_id"]
    profile = owner.ok(owner.get(f"/api/v1/crm/customers/{doc['customer_id']}/profile"))
    assert (profile["tax_id"], profile["invoice_title"], profile["billing_address"]) == (
        TAX_IDS[2],
        "小明商行",
        "台北市信義路 1 號",
    )
    assert error(owner.verb(SALES_ORDERS, so, "create_customer")) == (409, "doc_status")
    assert owner.verb(SALES_ORDERS, so, "confirm").status_code == 200
