"""平台訂單同步遇到問題時（子專案 5 Task 6 修正輪 1）：

- 商品比對只在要建立銷售訂單時執行（I-1）；
- 子專案 2／4 的 4xx 錯誤轉成待處理，平台訂單與修訂照常保存（I-2），不合法的發票資訊丟掉後照常
  建立；5xx 照常拋出；
- 內容沒變的重送會重試可重試的待處理（M-1）；狀態事實的待處理標記已處理後不再出現（M-2）；
- 銷售訂單被手動作廢後平台出貨（M-4）、封存的通路帳號（M-5）。
"""

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.sales import api as sales_api
from tests.erp.channels.helpers import ChnUser
from tests.erp.helpers import CHANNELS, ITEMS, SALES_ORDERS, WAREHOUSES

SHIPPED = {"kind": "seller_home", "carrier": "tcat", "tracking_number": "TRK-0001"}
BAD_TAX_ID = "12345679"


def _changed(order: Any, **fields: Any) -> Any:
    data = order.model_dump()
    data.update(fields)
    return type(order).model_validate(data)


def _count(user: ChnUser, sql: str, **params: Any) -> int:
    return int(next(iter(user.rows(sql, c=user.company_id, **params)[0].values())))


def _so(user: ChnUser, order_id: Any) -> dict[str, Any]:
    return user.doc(SALES_ORDERS, str(order_id))


def _version(user: ChnUser, table: str, rid: str) -> int:
    return _count(user, f"SELECT row_version FROM {table} WHERE id = :i", i=rid)


@pytest.fixture
def shop(chn_owner: ChnUser) -> ChnUser:
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    for code in ("A001", "A002"):
        chn_owner.item(code, qty_on_hand=10)
    return chn_owner


def test_unaccepted_cancel_clears_match_attention(shop: ChnUser):
    blank = [{**line, "seller_sku": None} for line in shop.unified().model_dump()["lines"]]
    unpaid = shop.unified(status="pending_payment", paid_at=None, lines=blank)
    shop.ingest(unpaid)
    # 未付款不建立銷售訂單，也就不比對商品
    assert shop.last_outcome.attention is None
    waiting = _changed(unpaid, status="awaiting_shipment")
    shop.ingest(waiting)
    assert shop.last_outcome.attention == "sku_missing"
    shop.ingest(_changed(waiting, status="cancelled"))
    assert shop.last_outcome.attention is None
    assert shop.attention_count()["total"] == 0


def test_archived_or_renamed_item_still_cancels_and_ships(shop: ChnUser):
    x = shop.item("X001")  # 沒有庫存（有庫存的商品不能封存）：照收、缺貨待補
    y = shop.item("Y001", qty_on_hand=5)
    one = {"items_total": 100, "order_total": 160}

    def line(sku: str) -> list[dict[str, Any]]:
        return [
            {
                "external_line_id": "1",
                "seller_sku": sku,
                "name": sku,
                "quantity": "1",
                "unit_price_cents": 10000,
            }
        ]

    cancel_me = shop.unified(lines=line("X001"), amounts=one)
    shop.ingest(cancel_me)
    cancel_so = shop.last_outcome.sales_order_id
    ship_me = shop.unified(lines=line("Y001"), amounts=one)
    shop.ingest(ship_me)
    ship_so = shop.last_outcome.sales_order_id

    assert (
        shop.post(f"{ITEMS}/{x}/archive", record_version=_version(shop, "inv_item", x)).status_code
        == 200
    )
    res = shop.patch(
        f"{ITEMS}/{y}", {"code": "Y001-NEW"}, record_version=_version(shop, "inv_item", y)
    )
    assert res.status_code == 200, res.text

    shop.ingest(_changed(cancel_me, status="cancelled"))
    assert shop.last_outcome.attention is None
    assert _so(shop, cancel_so)["status"] == "voided"
    shop.ingest(_changed(ship_me, status="shipped", fulfillment=SHIPPED))
    assert shop.last_outcome.attention is None
    assert _so(shop, ship_so)["status"] == "shipped"


@pytest.mark.parametrize(
    ("hint", "code"),
    [
        ({"buyer_tax_id": BAD_TAX_ID}, "tax_id_invalid"),
        ({"carrier_type": "XX", "carrier_id": "/ABC1234"}, "carrier_type_invalid"),
    ],
)
def test_invalid_invoice_hint_dropped(shop: ChnUser, hint: dict[str, Any], code: str):
    order = shop.unified(invoice_hint=hint)
    shop.ingest(order)
    outcome = shop.last_outcome
    assert outcome.attention == "invoice_hint_invalid" and outcome.sales_order_id is not None
    so = _so(shop, outcome.sales_order_id)
    assert (so["status"], so["buyer_tax_id"], so["carrier_type"]) == ("confirmed", None, None)
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert detail["attention_params"] == {"code": code}
    words = str(detail["attention_text"])
    assert BAD_TAX_ID not in words and "/ABC1234" not in words
    # 之後的狀態更新照常出貨，提醒保留到標記已處理
    shop.ingest(_changed(order, status="shipped", fulfillment=SHIPPED))
    assert shop.last_outcome.attention == "invoice_hint_invalid"
    assert _so(shop, outcome.sales_order_id)["status"] == "shipped"


def test_archived_default_warehouse_then_retry(shop: ChnUser):
    house = shop.warehouse("二倉")
    account = shop.last_channel_account_id
    assert account is not None
    res = shop.patch(
        f"{CHANNELS}/{account}",
        {"default_warehouse_id": house},
        record_version=_version(shop, "sal_channel_account", account),
    )
    assert res.status_code == 200, res.text
    res = shop.post(
        f"{WAREHOUSES}/{house}/archive", record_version=_version(shop, "inv_warehouse", house)
    )
    assert res.status_code == 200, res.text

    order = shop.unified()
    shop.ingest(order)
    outcome = shop.last_outcome
    assert (outcome.result, outcome.attention, outcome.sales_order_id) == (
        "created",
        "sync_failed",
        None,
    )
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert detail["attention_params"] == {
        "code": "record_archived",
        "step": "create",
        "label": "建立銷售訂單",
    }
    assert "record_archived" in detail["attention_text"]["problem"]
    assert _count(shop, "SELECT count(*) FROM channel_order_revision WHERE workspace_id = :c") == 1
    assert _count(shop, "SELECT count(*) FROM sal_order WHERE workspace_id = :c") == 0

    # 改回總倉後，同一份內容再進一次：內容沒變，但可重試的待處理會自動重試（不寫修訂）
    res = shop.patch(
        f"{CHANNELS}/{account}",
        {"default_warehouse_id": shop.main_warehouse()},
        record_version=_version(shop, "sal_channel_account", account),
    )
    assert res.status_code == 200, res.text
    shop.ingest(order)
    retried = shop.last_outcome
    assert (retried.result, retried.attention) == ("unchanged", None)
    assert retried.sales_order_id is not None
    assert _count(shop, "SELECT count(*) FROM channel_order_revision WHERE workspace_id = :c") == 1


def test_cancel_in_closed_period(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    order = shop.unified()
    shop.ingest(order)
    so_id = shop.last_outcome.sales_order_id

    def locked(_ctx: Any, _doc_date: Any, _kind: str) -> Problem:
        return Problem(409, "period_locked", "這個月份已關帳")

    with monkeypatch.context() as m:
        m.setitem(date_guard._CHECKS, date_guard.OPENING_DATE, locked)
        cancelled = _changed(order, status="cancelled")
        shop.ingest(cancelled)
    outcome = shop.last_outcome
    assert outcome.attention == "sync_failed"
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert detail["status"] == "cancelled"
    assert detail["attention_params"]["code"] == "period_locked"
    assert detail["attention_params"]["step"] == "cancel"
    assert _so(shop, so_id)["status"] == "confirmed"
    # 重新開帳後重試
    shop.ingest(cancelled)
    assert shop.last_outcome.attention is None
    assert _so(shop, so_id)["status"] == "voided"


def test_server_error_still_raises(shop: ChnUser, monkeypatch: pytest.MonkeyPatch):
    def boom(*_a: Any, **_k: Any) -> Any:
        raise Problem(503, "upstream_unavailable", "暫時無法處理")

    monkeypatch.setattr(sales_api, "create_channel_order", boom)
    with pytest.raises(Problem) as caught:
        shop.ingest(shop.unified())
    assert caught.value.status == 503
    assert _count(shop, "SELECT count(*) FROM channel_order WHERE workspace_id = :c") == 0


def test_voided_sales_order_then_platform_ships(shop: ChnUser):
    order = shop.unified()
    shop.ingest(order)
    so_id = str(shop.last_outcome.sales_order_id)
    assert shop.verb(SALES_ORDERS, so_id, "void", {"reason": "買家來電取消"}).status_code == 200
    shop.ingest(_changed(order, status="shipped", fulfillment=SHIPPED))
    outcome = shop.last_outcome
    assert outcome.attention == "so_not_open"
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert "作廢" in detail["attention_text"]["problem"]
    assert _count(shop, "SELECT count(*) FROM sal_shipment WHERE workspace_id = :c") == 0


def test_resolved_status_fact_stays_resolved(shop: ChnUser):
    order = shop.unified(status="shipped", fulfillment=SHIPPED)
    shop.ingest(order)
    returning = _changed(order, status="return_requested")
    shop.ingest(returning)
    assert shop.last_outcome.attention == "return_requested"
    order_id = str(shop.last_outcome.channel_order_id)
    assert shop.order_cmd(order_id, "resolve", {"note": "已開銷貨退回單"}).status_code == 200
    # 平台補上新的物流資訊（內容變了、狀態沒變）與重新比對：都不會再跳出來
    shop.ingest(_changed(returning, note="買家已寄回"))
    assert shop.last_outcome.attention is None
    assert shop.order_cmd(order_id, "rematch").status_code == 200
    assert shop.channel_order(order_id)["attention"] is None


def test_archived_channel_account_rejected(shop: ChnUser):
    order = shop.unified()
    account = shop.last_channel_account_id
    assert account is not None
    res = shop.post(
        f"{CHANNELS}/{account}/archive",
        record_version=_version(shop, "sal_channel_account", account),
    )
    assert res.status_code == 200, res.text
    with pytest.raises(Problem) as caught:
        shop.ingest(order)
    assert (caught.value.status, caught.value.code) == (409, "record_archived")
    with shop.engine.connect() as conn:
        n = conn.execute(
            text("SELECT count(*) FROM channel_order WHERE workspace_id = :c"),
            {"c": shop.company_id},
        ).scalar_one()
    assert n == 0
    assert uuid.UUID(account)


def _hint_line(sku: str) -> dict[str, Any]:
    return {
        "invoice_hint": {"buyer_tax_id": BAD_TAX_ID},
        "lines": [
            {
                "external_line_id": "1",
                "seller_sku": sku,
                "name": sku,
                "quantity": "1",
                "unit_price_cents": 10000,
            }
        ],
        "amounts": {"items_total": 100, "order_total": 160},
    }


def test_hint_notice_survives_shortage_on_first_ship(shop: ChnUser):
    """一開始就是已出貨、統編錯、缺貨：缺貨蓋過發票提醒，補貨重試後發票提醒回來。"""
    item = shop.item("S001")
    shop.ingest(shop.unified(status="shipped", fulfillment=SHIPPED, **_hint_line("S001")))
    outcome = shop.last_outcome
    order_id = str(outcome.channel_order_id)
    assert outcome.attention == "stock_insufficient"
    detail = shop.channel_order(order_id)
    params = detail["attention_params"]
    assert params["invoice_hint_invalid"] == "tax_id_invalid"
    # 被蓋住的發票提醒：後端給三段說明，畫面照它顯示（最終審查前端 M3）
    assert "發票資訊不正確" in detail["covered_hint"]["problem"]
    assert set(detail["covered_hint"]) == {"problem", "reason", "fix"}

    shop.stock(item, shop.main_warehouse(), "3")
    assert shop.order_cmd(order_id, "rematch").status_code == 200
    detail = shop.channel_order(order_id)
    assert detail["attention"] == "invoice_hint_invalid"
    assert detail["covered_hint"] is None
    assert detail["attention_params"] == {"code": "tax_id_invalid"}
    assert _so(shop, outcome.sales_order_id)["status"] == "shipped"
    # 只有對發票提醒本身標記已處理才清除
    assert shop.order_cmd(order_id, "resolve", {"note": "已補統編"}).status_code == 200
    assert shop.channel_order(order_id)["attention"] is None


def test_hint_notice_returns_after_other_items_clear(shop: ChnUser):
    """待出貨時設了發票提醒，之後被缺貨與金額改變蓋過；那些清除後發票提醒回來。"""
    item = shop.item("S002")
    waiting = shop.unified(**_hint_line("S002"))
    shop.ingest(waiting)
    order_id = str(shop.last_outcome.channel_order_id)
    assert shop.last_outcome.attention == "invoice_hint_invalid"

    # 平台出貨但缺貨 → 缺貨；補貨後同內容重送（自動重試）→ 發票提醒回來
    shipped = _changed(waiting, status="shipped", fulfillment=SHIPPED)
    shop.ingest(shipped)
    assert shop.last_outcome.attention == "stock_insufficient"
    shop.stock(item, shop.main_warehouse(), "3")
    shop.ingest(shipped)
    assert shop.last_outcome.attention == "invoice_hint_invalid"

    # 平台改金額 → 金額改變；處理掉金額改變後，發票提醒回來
    repriced = _changed(shipped, amounts={"items_total": 90, "order_total": 150})
    repriced = _changed(
        repriced, lines=[{**shipped.model_dump()["lines"][0], "unit_price_cents": 9000}]
    )
    shop.ingest(repriced)
    assert shop.last_outcome.attention == "amount_changed_after_accept"
    assert shop.order_cmd(order_id, "resolve", {"note": "已確認新金額"}).status_code == 200
    detail = shop.channel_order(order_id)
    assert detail["attention"] == "invoice_hint_invalid"
    assert detail["attention_params"] == {"code": "tax_id_invalid"}
