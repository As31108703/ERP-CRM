"""給其他子專案的唯讀介面（Task 3）：`invoice_ref`、`status_for` 與 HTTP 狀態查詢。

「註銷重開的新發票帶著原發票的通路欄位」移到 Task 5（裁定 R-22）。"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.einvoice import api
from src.modules.einvoice.api import InvoiceRef
from src.modules.einvoice.periods import TAIPEI
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import erp_ctx
from tests.prod_helpers import TAX_IDS, error


def _channel_sale(o: EinvUser, engine: Engine, settings: Settings, company: str) -> int:
    """通路訂單 SP-0001（含稅 10,500）出貨，回傳開立請求 id。"""
    item = o.item("茉莉綠茶", code="TEA-1", sale_price_minor=1050000)
    channel = o.channel()
    o.stock(item, o.main_warehouse(), "5")
    order = ChannelOrder(
        channel_account_id=uuid.UUID(channel),
        channel_order_no="SP-0001",
        placed_at=datetime.now(TAIPEI),
        lines=[ChannelOrderLine(qty=Decimal(1), unit_price_minor=1050000, item_code="TEA-1")],
        order_total=10500,
        buyer={"name": "王小明", "phone": None, "email": "wang@example.com", "address": None},
    )
    with erp_ctx(engine, settings, company) as ctx:
        created = sales_api.create_channel_order(ctx, order)
        assert created.order_id is not None
        shipment = sales_api.ship_order(ctx, created.order_id, datetime.now(TAIPEI).date())
    [row] = o.rows("SELECT sale_request_id FROM sal_shipment WHERE id = :s", s=str(shipment))
    return int(row["sale_request_id"])


def test_invoice_ref(einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings):
    o = einv_owner
    company = o.ready_einvoice()
    cid = uuid.UUID(company)
    channel_rid = _channel_sale(o, prod_engine, prod_settings, company)
    _sh, plain_rid = o.sell()
    o.run_jobs()
    channel_inv = o.invoice_of(channel_rid)
    plain_inv = o.invoice_of(plain_rid)
    issued_on = channel_inv["issued_at"].astimezone(TAIPEI).date()
    [channel] = o.rows("SELECT id FROM sal_channel_account")
    expected = InvoiceRef(
        number="ZZ00000000",
        issued_on=issued_on,
        total_amount=10500,
        channel_account_id=channel["id"],
        channel_order_no="SP-0001",
    )
    with Session(prod_engine) as db:
        assert api.invoice_ref(db, cid, channel_inv["id"]) == expected
        plain = api.invoice_ref(db, cid, plain_inv["id"])
        assert plain is not None and plain.number == "ZZ00000001"
        assert (plain.channel_account_id, plain.channel_order_no) == (None, None)
        assert api.invoice_ref(db, cid, uuid.uuid4()) is None
    # 還沒有號碼（等待送出）
    _sh, queued_rid = o.sell()
    queued = o.invoice_of(queued_rid)
    with Session(prod_engine) as db:
        assert api.invoice_ref(db, cid, queued["id"]) is None
    # 作廢後仍回傳同一組值（作廢流程在 Task 5；這裡直接改狀態）
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE einvoice SET status = 'voided' WHERE id = :i"), {"i": channel_inv["id"]}
        )
    with Session(prod_engine) as db:
        assert api.invoice_ref(db, cid, channel_inv["id"]) == expected
    # 試開發票只在 einvoice_trial，永遠查不到
    trial = uuid.uuid4()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO einvoice_trial (id, company_id, kind, number, status, created_at) "
                "VALUES (:i, :c, 'b2c', 'ZZ00000099', 'issued', now())"
            ),
            {"i": trial, "c": company},
        )
    with Session(prod_engine) as db:
        assert api.invoice_ref(db, cid, trial) is None
    # 另一家公司查 A 的發票：None，不拋錯
    other = uuid.UUID(o.ready(tax_id=TAX_IDS[1]))
    with Session(prod_engine) as db:
        assert api.invoice_ref(db, other, channel_inv["id"]) is None
        assert api.status_for(db, other, channel_rid) is None


def test_status_endpoints(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell()
    view = o.ok(o.get(f"/api/v1/einvoice/requests/{rid}/status"))
    inv = o.invoice_of(rid)
    assert view == {
        "invoice_id": str(inv["id"]),
        "number": None,
        "status": "queued",
        "status_label": "等待送出",
        "issued_on": None,
    }
    o.run_jobs()
    view = o.ok(o.get(f"/api/v1/einvoice/requests/{rid}/status"))
    assert (view["status"], view["status_label"], view["number"]) == (
        "issued",
        "已開立",
        "ZZ00000000",
    )
    assert view["issued_on"] is not None
    items = o.ok(o.get(f"/api/v1/einvoice/by-source?source_kind=shipment&source_id={shipment}"))
    assert items["items"] == [view]
    missing = o.get("/api/v1/einvoice/requests/999999/status")
    assert missing.status_code == 200 and missing.json() is None
    assert error(o.get("/api/v1/einvoice/requests/abc/status")) == (422, "query_invalid")
    assert error(o.get("/api/v1/einvoice/by-source?source_kind=shipment&source_id=x")) == (
        422,
        "query_invalid",
    )
