"""通路訂單（子專案 2 §5.13）：冪等、找不到的商品、金額驗算、組合商品與取消。"""

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from src.modules.erp.sales.entity import SalesOrderRow
from src.platform.events import TAIPEI
from tests.erp.helpers import SALES_ORDERS, ErpUser, erp_ctx
from tests.prod_helpers import error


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
    [short] = first.shortages
    assert (short["shortfall"], short["warehouse_id"]) == ("2", owner.main_warehouse())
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
    # 賣家折扣只分攤到商品與運費列，合計恰好 50 元；平台折扣列不參與分攤
    items = [ln for ln in doc["lines"] if ln["line_kind"] == "item"]
    gross = {"TEA-1": 60000, "TEA-2": 40000, "SHIPPING": 6000}
    assert sum(gross[ln["item_code"]] - ln["amount_minor"] for ln in items) == 5000
    assert all(ln["amount_minor"] < gross[ln["item_code"]] for ln in items)
    shipping = [ln for ln in doc["lines"] if ln["item_code"] == "SHIPPING"]
    assert [(s["qty"], s["unit_price_minor"]) for s in shipping] == [("1", 6000)]
    [platform] = [ln for ln in doc["lines"] if ln["line_kind"] == "adjustment"]
    assert (platform["item_id"], platform["description"], platform["unit_price_minor"]) == (
        None,
        "平台折扣（平台負擔）",
        -10000,
    )
    assert platform["amount_minor"] == -10000


def test_line_discount_stays_on_its_line(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """賣家負擔的商品折扣只從那一列扣除，不併入整張折扣。"""
    company = owner.ready()
    owner.item("甲商品", code="A")
    owner.item("乙商品", code="B")
    channel = owner.channel()
    lines = [
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="A", line_discount=200),
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="B"),
    ]
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, _order(channel, "W-010", lines, 1800))
    doc = owner.doc(SALES_ORDERS, str(result.order_id))
    assert (doc["order_discount"], doc["total"]) == (0, "1800")
    got = {ln["item_code"]: (ln["discount_minor"], ln["amount_minor"]) for ln in doc["lines"]}
    assert got == {"A": (20000, 80000), "B": (0, 100000)}


def test_platform_discount_split_by_tax_type(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """免稅商品 1000 元＋應稅運費 60 元、平台折扣 100 元：依各稅別未稅比例拆成兩列，
    沒有任何稅別被扣成負數。"""
    company = owner.ready()
    owner.item("免稅書", code="BOOK", tax_type="exempt")
    channel = owner.channel()
    lines = [ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="BOOK")]
    order = _order(channel, "W-011", lines, 960, shipping_fee=60, platform_discount=100)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order)
    doc = owner.doc(SALES_ORDERS, str(result.order_id))
    adjustments = {
        ln["tax_type"]: ln["amount_minor"] for ln in doc["lines"] if ln["line_kind"] == "adjustment"
    }
    assert adjustments == {"exempt": -9460, "taxable": -540}
    assert sum(adjustments.values()) == -10000
    assert doc["total"] == "960" and int(doc["tax"]) >= 0
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        from src.modules.erp.sales import lines as sl
        from src.modules.erp.sales import orders

        row = docs.load(ctx, SalesOrderRow, str(result.order_id))
        totals = sl.totals(row, orders.order_lines(ctx, row))
    assert all(net >= 0 and tax >= 0 for net, tax, _ in totals.groups.values())


def test_editing_draft_lines_keeps_platform_discount(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """通路訂單草稿改商品數量（畫面不送調整列）時，平台折扣總額不變，依建立時的同一條規則
    （各稅別未稅比例）重新分攤到新的商品列。"""
    company = owner.ready()
    owner.item("免稅書", code="BOOK", tax_type="exempt")
    channel = owner.channel()
    lines = [ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="BOOK")]
    order = _order(channel, "W-012", lines, 960, shipping_fee=60, platform_discount=100)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order, confirm=False)
    so = str(result.order_id)
    before = owner.doc(SALES_ORDERS, so)
    assert before["status"] == "draft"

    def _adjustments(doc: dict) -> list[tuple[str, int, str]]:
        return [
            (ln["tax_type"], ln["amount_minor"], ln["description"])
            for ln in doc["lines"]
            if ln["line_kind"] == "adjustment"
        ]

    items = [
        {
            "item_id": ln["item_id"],
            "qty": "2" if ln["item_id"] == before["lines"][0]["item_id"] else ln["qty"],
            "unit_price_minor": ln["unit_price_minor"],
        }
        for ln in before["lines"]
        if ln["line_kind"] == "item"
    ]
    res = owner.update_doc(SALES_ORDERS, so, {"lines": items})
    assert res.status_code == 200, res.text
    after = owner.doc(SALES_ORDERS, so)
    assert _adjustments(before) == [
        ("exempt", -9460, "平台折扣（平台負擔）"),
        ("taxable", -540, "平台折扣（平台負擔）"),
    ]
    # 免稅書變成 2000 元、應稅運費未稅 5714 分：100 元依 200000 : 5714 重新分攤，尾差放在免稅
    assert _adjustments(after) == [
        ("exempt", -9723, "平台折扣（平台負擔）"),
        ("taxable", -277, "平台折扣（平台負擔）"),
    ]
    assert [ln["qty"] for ln in after["lines"] if ln["line_kind"] == "item"][0] == "2"
    assert int(after["total"]) == int(before["total"]) + 1000


def _group_totals(prod_engine: Engine, prod_settings: Settings, company, so: str) -> dict:
    from src.modules.erp.sales import lines as sl
    from src.modules.erp.sales import orders

    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        row = docs.load(ctx, SalesOrderRow, so)
        return dict(sl.totals(row, orders.order_lines(ctx, row)).groups)


def test_removing_last_taxable_item_moves_platform_discount(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """刪掉唯一的應稅商品後，應稅的平台折扣不留下（不會變成沒有商品的負數稅別），改由剩下的
    免稅商品負擔；平台折扣總額不變。"""
    company = owner.ready()
    owner.item("免稅書", code="BOOK", tax_type="exempt")
    owner.item("茉莉綠茶", code="TEA-1")
    channel = owner.channel()
    lines = [
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="BOOK"),
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=30000, item_code="TEA-1"),
    ]
    order = _order(channel, "W-013", lines, 1200, platform_discount=100)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order, confirm=False)
    so = str(result.order_id)
    before = owner.doc(SALES_ORDERS, so)
    adjustments = {
        ln["tax_type"]: ln["amount_minor"]
        for ln in before["lines"]
        if ln["line_kind"] == "adjustment"
    }
    assert adjustments == {"exempt": -7778, "taxable": -2222}
    book = [
        {"item_id": ln["item_id"], "qty": ln["qty"], "unit_price_minor": ln["unit_price_minor"]}
        for ln in before["lines"]
        if ln["item_code"] == "BOOK"
    ]
    res = owner.update_doc(SALES_ORDERS, so, {"lines": book})
    assert res.status_code == 200, res.text
    after = owner.doc(SALES_ORDERS, so)
    assert [
        (ln["tax_type"], ln["amount_minor"])
        for ln in after["lines"]
        if ln["line_kind"] == "adjustment"
    ] == [("exempt", -10000)]
    assert after["total"] == "900"
    groups = _group_totals(prod_engine, prod_settings, company, so)
    assert set(groups) == {"exempt"}
    assert all(net >= 0 and tax >= 0 for net, tax, _ in groups.values())


def test_editing_quantities_cannot_push_tax_group_negative(
    owner: ErpUser, prod_engine: Engine, prod_settings: Settings
):
    """改單價或數量後商品金額比平台折扣還少時 422 discount_invalid，草稿不變。"""
    company = owner.ready()
    owner.item("免稅書", code="BOOK", tax_type="exempt")
    owner.item("茉莉綠茶", code="TEA-1")
    channel = owner.channel()
    lines = [
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=100000, item_code="BOOK"),
        ChannelOrderLine(qty=Decimal(1), unit_price_minor=30000, item_code="TEA-1"),
    ]
    order = _order(channel, "W-014", lines, 1200, platform_discount=100)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        result = sales_api.create_channel_order(ctx, order, confirm=False)
    so = str(result.order_id)
    before = owner.doc(SALES_ORDERS, so)
    cheap = [
        {"item_id": ln["item_id"], "qty": "1", "unit_price_minor": 2000}
        for ln in before["lines"]
        if ln["line_kind"] == "item"
    ]
    res = owner.update_doc(SALES_ORDERS, so, {"lines": cheap})
    assert error(res) == (422, "discount_invalid")
    assert owner.doc(SALES_ORDERS, so)["total"] == before["total"] == "1200"
    # 降低數量但商品金額仍足夠：照比例重新分攤，各稅別都不是負數
    fewer = [
        {
            "item_id": ln["item_id"],
            "qty": "1",
            "unit_price_minor": 5000 if ln["item_code"] == "BOOK" else ln["unit_price_minor"],
        }
        for ln in before["lines"]
        if ln["line_kind"] == "item"
    ]
    res = owner.update_doc(SALES_ORDERS, so, {"lines": fewer})
    assert res.status_code == 200, res.text
    after = owner.doc(SALES_ORDERS, so)
    adjustments = [ln["amount_minor"] for ln in after["lines"] if ln["line_kind"] == "adjustment"]
    assert sum(adjustments) == -10000 and after["total"] == "250"
    groups = _group_totals(prod_engine, prod_settings, company, so)
    assert all(net >= 0 and tax >= 0 for net, tax, _ in groups.values())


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
