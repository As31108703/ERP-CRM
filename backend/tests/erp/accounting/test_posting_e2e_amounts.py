"""端到端金額一致（細部設計 §5.18，Task 6）：以子專案 2 的 HTTP 建立單據，入帳後事件、傳票、
應收項目與發票請求的金額完全對得起來；通路訂單的應收記在通路帳號名下。"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from src.platform.events import TAIPEI
from tests.erp.accounting.helpers import AccUser, consume_all
from tests.erp.helpers import CHANNELS, SALES_ORDERS, erp_ctx


def _rows(engine: Engine, sql: str, **params: object) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _voucher_lines(engine: Engine, voucher_id: object) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT l.debit, l.credit, l.party_kind, l.party_id, l.channel_order_no,"
        " (SELECT array_agg(r.role) FROM acc_account_role r WHERE r.account_id = l.account_id)"
        " AS roles FROM acc_voucher_line l WHERE l.voucher_id = :v ORDER BY l.seq",
        v=voucher_id,
    )


def _event_voucher(engine: Engine, event_type: str, doc_id: str) -> tuple[dict, dict]:
    [event] = _rows(
        engine,
        "SELECT * FROM evt_business_event WHERE event_type = :t AND doc_id = CAST(:d AS uuid)",
        t=event_type,
        d=doc_id,
    )
    [voucher] = _rows(
        engine,
        "SELECT * FROM acc_voucher WHERE source_kind = 'business_event' AND source_id = :e",
        e=str(event["id"]),
    )
    return event, voucher


def _amount(lines: list[dict[str, Any]], role: str, side: str) -> int:
    return sum(line[side] for line in lines if role in (line["roles"] or []))


def test_shipment_event_voucher_ar_invoice_request_agree(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = owner.books()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("好客商行")
    owner.stock(item, owner.main_warehouse(), "200")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "105"}])
    assert owner.verb(SALES_ORDERS, so, "set_deposit", {"total": 1050}).status_code == 200
    [deposit] = owner.doc(SALES_ORDERS, so)["deposits"]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        today = ctx.now.astimezone(TAIPEI).date()
        sales_api.invoice_issued(ctx, deposit["request_id"], "AB12345678", today)
    shipment = owner.ship(so)
    consume_all(prod_engine, prod_settings)

    event, voucher = _event_voucher(prod_engine, "sales.shipment_posted", shipment)
    payload = event["payload"]
    assert (payload["total"], payload["deposit_applied"]) == (10500, {"net": 1000, "tax": 50})
    lines = _voucher_lines(prod_engine, voucher["id"])
    ar = _amount(lines, "ar", "debit")
    applied = _amount(lines, "advance_receipts", "debit") + _amount(lines, "output_vat", "debit")
    assert (ar, applied, ar + applied) == (9450, 1050, payload["total"])
    assert _amount(lines, "sales_revenue", "credit") == 10000
    assert _amount(lines, "output_vat", "credit") == 500
    # 應收項目
    [item_row] = _rows(
        prod_engine,
        "SELECT * FROM acc_open_item WHERE doc_kind = 'sal_shipment' AND side = 'receivable'",
    )
    assert (item_row["amount"], item_row["party_id"]) == (9450, uuid.UUID(customer))
    # 發票請求：總額減訂金扣抵
    [request] = _rows(
        prod_engine,
        "SELECT content FROM evt_invoice_request WHERE source_id = CAST(:s AS uuid)"
        " AND kind = 'sale'",
        s=shipment,
    )
    content = request["content"]
    deducted = sum(d["net"] + d["tax"] for d in content["deposit_applied"])
    assert content["total"] - deducted == ar
    # 訂金傳票的預收被出貨傳票沖掉
    _deposit_event, deposit_voucher = _event_voucher(prod_engine, "sales.deposit_invoiced", so)
    deposit_lines = _voucher_lines(prod_engine, deposit_voucher["id"])
    assert _amount(deposit_lines, "ar", "debit") == 1050
    assert _amount(deposit_lines, "advance_receipts", "credit") == 1000
    advances = _rows(
        prod_engine,
        "SELECT dc, amount, status FROM acc_open_item WHERE account_id = :a ORDER BY dc",
        a=owner.acc_account_id("advance_receipts"),
    )
    assert advances == [
        {"dc": "credit", "amount": 1000, "status": "settled"},
        {"dc": "debit", "amount": 1000, "status": "settled"},
    ]
    assert owner.posting_pending() == []


def _channel_order(
    owner: AccUser,
    engine: Engine,
    settings: Settings,
    company: str,
    channel: str,
    no: str,
    **kw: Any,
) -> str:
    order = ChannelOrder(
        channel_account_id=uuid.UUID(channel),
        channel_order_no=no,
        placed_at=datetime.now(TAIPEI),
        lines=[ChannelOrderLine(qty=Decimal(2), unit_price_minor=30000, item_code="TEA-1")],
        order_total=600,
        buyer={"name": "王小明", "phone": None, "email": None, "address": None},
        **kw,
    )
    with erp_ctx(engine, settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order)
    assert result.order_id is not None
    return str(result.order_id)


def test_channel_shipment_party_is_channel_account(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    owner = acc_owner
    company = owner.books()
    item = owner.item("茉莉綠茶", code="TEA-1", sale_price_minor=30000)
    owner.stock(item, owner.main_warehouse(), "10")
    shopee = owner.create_doc(
        CHANNELS, {"kind": "shopee", "display_name": "蝦皮主店", "external_shop_id": "12345"}
    )
    website = owner.channel("官網")
    so = _channel_order(owner, prod_engine, prod_settings, company, shopee, "SP-0001")
    shipped = owner.ship(so)
    paid = _channel_order(
        owner,
        prod_engine,
        prod_settings,
        company,
        website,
        "W-0001",
        payment_status="paid",
        payment_note="綠界 TX123",
    )
    paid_shipment = owner.ship(paid)
    consume_all(prod_engine, prod_settings)

    _event, voucher = _event_voucher(prod_engine, "sales.shipment_posted", shipped)
    assert "出貨給蝦皮主店" in voucher["summary"]
    [ar] = _rows(
        prod_engine,
        "SELECT * FROM acc_open_item WHERE doc_id = CAST(:d AS uuid) AND side = 'receivable'",
        d=shipped,
    )
    assert (ar["party_kind"], ar["party_id"], ar["channel_order_no"]) == (
        "channel",
        uuid.UUID(shopee),
        "SP-0001",
    )
    assert ar["amount"] == 600 and ar["note"] is None
    [web] = _rows(
        prod_engine,
        "SELECT * FROM acc_open_item WHERE doc_id = CAST(:d AS uuid) AND side = 'receivable'",
        d=paid_shipment,
    )
    assert (web["party_kind"], web["party_id"]) == ("channel", uuid.UUID(website))
    assert web["note"].startswith("官網已收款")
    assert web["note"] == "官網已收款（綠界 TX123），等款項入帳後沖銷"
    assert web["status"] == "open"
    # 沒有收款傳票：只有兩張出貨的自動傳票
    vouchers = _rows(prod_engine, "SELECT source_event_type FROM acc_voucher")
    assert [v["source_event_type"] for v in vouchers] == ["sales.shipment_posted"] * 2
    assert owner.posting_pending() == []
