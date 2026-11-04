"""通路訂單（子專案 2 §5.13）：冪等、找不到的商品、金額驗算、組合商品與取消。"""

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_ORDERS, ErpUser, erp_ctx


def _count(engine: Engine, sql: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql)).scalar_one())


def _order(channel: str, no: str, lines: list[ChannelOrderLine], total: int, **kw: object):
    return ChannelOrder(
        channel_account_id=uuid.UUID(channel),
        channel_order_no=no,
        placed_at=datetime.now(TAIPEI),
        lines=lines,
        order_total=total,
        buyer={"name": "王小明", "phone": "0912345678", "email": None, "address": "台北市"},
        **kw,  # type: ignore[arg-type]
    )


def test_idempotent_and_missing(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    owner.item("茉莉綠茶", code="TEA-1", barcode="4710000000017", sale_price_minor=30000)
    channel = owner.channel()
    missing = _order(
        channel,
        "W-001",
        [
            ChannelOrderLine(qty=Decimal(1), unit_price_minor=30000, item_code="tea-1"),
            ChannelOrderLine(qty=Decimal(1), unit_price_minor=30000, item_code="X-9"),
        ],
        600,
    )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, missing)
    assert result.order_id is None and result.created is False
    assert result.missing == [{"line_no": 2, "key": "X-9"}]
    assert _count(prod_engine, "SELECT count(*) FROM sal_order") == 0
    good = _order(
        channel,
        "W-001",
        [ChannelOrderLine(qty=Decimal(2), unit_price_minor=30000, barcode="4710000000017")],
        600,
        payment_status="paid",
    )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        first = sales_api.create_channel_order(ctx, good)
    assert first.created is True and first.order_id is not None
    assert first.shortages == [{"item_id": first.shortages[0]["item_id"], "shortfall": "2"}]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        again = sales_api.create_channel_order(ctx, good)
    assert (again.order_id, again.created) == (first.order_id, False)
    assert _count(prod_engine, "SELECT count(*) FROM sal_order") == 1
    doc = owner.doc(SALES_ORDERS, str(first.order_id))
    assert (doc["status"], doc["channel_order_no"], doc["channel_account_id"]) == (
        "confirmed",
        "W-001",
        channel,
    )
    assert (doc["customer_id"], doc["invoice_by"], doc["payment_status"]) == (
        None,
        "merchant",
        "paid",
    )
    assert doc["buyer"]["name"] == "王小明" and doc["price_includes_tax"] is True


def test_amount_rules(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    owner.item("茉莉綠茶", code="TEA-1")
    owner.item("烏龍茶", code="TEA-2")
    channel = owner.channel()
    lines = [
        ChannelOrderLine(qty=Decimal(2), unit_price_minor=30000, item_code="TEA-1"),
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=40000, item_code="TEA-2"),
    ]
    amounts = {"shipping_fee": 60, "order_discount": 50, "platform_discount": 100}
    wrong = _order(channel, "W-002", lines, 900, **amounts)
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        with pytest.raises(Problem) as exc:
            sales_api.create_channel_order(ctx, wrong)
    assert (exc.value.status, exc.value.code) == (422, "amount_mismatch")
    assert exc.value.detail == {"computed": 910, "order_total": 900}
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(
            ctx, _order(channel, "W-002", lines, 910, **amounts)
        )
    doc = owner.doc(SALES_ORDERS, str(result.order_id))
    assert doc["total"] == "910" and doc["order_discount"] == 50
    shipping = [ln for ln in doc["lines"] if ln["item_code"] == "SHIPPING"]
    assert [(s["qty"], s["unit_price_minor"]) for s in shipping] == [("1", 6000)]
    [platform] = [ln for ln in doc["lines"] if ln["line_kind"] == "adjustment"]
    assert (platform["item_id"], platform["description"], platform["unit_price_minor"]) == (
        None,
        "平台折扣（平台負擔）",
        -10000,
    )


def test_bundle_line_and_cancel(owner: ErpUser, prod_engine: Engine, prod_settings: Settings):
    company = owner.ready()
    main = owner.main_warehouse()
    single = owner.item("單品", code="ONE")
    bundle = owner.item(
        "禮盒",
        code="GIFT",
        item_type="bundle",
        bundle_lines=[{"component_item_id": single, "qty": "2"}],
    )
    owner.stock(single, main, "10")
    channel = owner.channel()
    lines = [ChannelOrderLine(qty=Decimal(2), unit_price_minor=50000, item_code="GIFT")]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, _order(channel, "W-003", lines, 1000))
    assert result.shortages == []
    doc = owner.doc(SALES_ORDERS, str(result.order_id))
    [line] = doc["lines"]
    assert line["item_id"] == bundle and line["bundle_snapshot"] == [
        {"item_id": single, "qty": "2"}
    ]
    assert (owner.available(single), owner.available(bundle)) == ("6", "3")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        cancelled = sales_api.cancel_channel_order(ctx, uuid.UUID(channel), "W-003", "買家取消")
    assert cancelled == result.order_id
    assert owner.doc(SALES_ORDERS, str(result.order_id))["status"] == "voided"
    assert owner.available(single) == "10"
    # 已出貨（Task 11 才有出貨單，這裡直接寫入已出數量模擬）
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        second = sales_api.create_channel_order(ctx, _order(channel, "W-004", lines, 1000))
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE sal_order_line SET shipped_qty = 1 WHERE doc_id = :d"),
            {"d": second.order_id},
        )
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        with pytest.raises(Problem) as exc:
            sales_api.cancel_channel_order(ctx, uuid.UUID(channel), "W-004", "買家取消")
    assert (exc.value.status, exc.value.code) == (409, "already_shipped")
