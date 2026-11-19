"""平台訂單進件（子專案 5 Task 6）：採用判斷、與子專案 2／4 同步、待處理、事件與稽核。"""

import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.channels import api as channels_api
from src.modules.channels.unified import UnifiedOrder
from src.modules.erp.inventory.availability import available
from tests.erp.channels.helpers import ChnUser
from tests.erp.helpers import SALES_ORDERS, SHIPMENTS

SHIPPED = {"kind": "seller_home", "carrier": "tcat", "tracking_number": "TRK-0001"}


def _lines(*skus: str, price: int = 10000) -> list[dict[str, Any]]:
    return [
        {
            "external_line_id": str(n),
            "seller_sku": sku,
            "name": f"商品 {sku}",
            "quantity": Decimal(n),
            "unit_price_cents": price,
            "line_discount": 0,
        }
        for n, sku in enumerate(skus, start=1)
    ]


def _same(order: UnifiedOrder, **source: Any) -> UnifiedOrder:
    """同一份內容，只改 `source` 的欄位（`observed_at`、`origin` 不影響內容雜湊）。"""
    data = order.model_dump()
    data["source"] = {**data["source"], **source}
    return UnifiedOrder.model_validate(data)


def _changed(order: UnifiedOrder, **fields: Any) -> UnifiedOrder:
    """同一張訂單，改最上層的欄位（`source` 以 dict 合併）。"""
    data = order.model_dump()
    for key, value in fields.items():
        data[key] = {**data[key], **value} if key == "source" else value
    return UnifiedOrder.model_validate(data)


def _scalar(user: ChnUser, sql: str, **params: Any) -> Any:
    return next(iter(user.rows(sql, c=user.company_id, **params)[0].values()))


def _events(user: ChnUser, event_type: str) -> list[dict[str, Any]]:
    return user.rows(
        "SELECT event_type, payload FROM evt_business_event "
        "WHERE company_id = :c AND event_type = :t ORDER BY seq",
        c=user.company_id,
        t=event_type,
    )


def _sales_order(user: ChnUser, external_order_id: str) -> dict[str, Any] | None:
    found = user.rows(
        "SELECT * FROM sal_order WHERE workspace_id = :c AND channel_order_no = :n",
        c=user.company_id,
        n=external_order_id,
    )
    return found[0] if found else None


def _counts(user: ChnUser) -> tuple[int, int, int, int]:
    """(修訂, 出貨單, 銷售訂單, 事件) 筆數。"""
    return (
        _scalar(user, "SELECT count(*) FROM channel_order_revision WHERE workspace_id = :c"),
        _scalar(user, "SELECT count(*) FROM sal_shipment WHERE workspace_id = :c"),
        _scalar(user, "SELECT count(*) FROM sal_order WHERE workspace_id = :c"),
        _scalar(user, "SELECT count(*) FROM evt_business_event WHERE company_id = :c"),
    )


def _available(engine: Engine, user: ChnUser, item_id: str) -> Decimal:
    with Session(engine) as db:
        got = available(db, uuid.UUID(user.company_id), [uuid.UUID(item_id)])
    return got[uuid.UUID(item_id)]


@pytest.fixture
def shop(chn_owner: ChnUser) -> ChnUser:
    """公司、蝦皮賣場，商品 A001、A002 各 10 件在總倉。"""
    chn_owner.ready_channels()
    chn_owner.channel_account("shopee", "蝦皮旗艦店")
    chn_owner.items = {  # type: ignore[attr-defined]
        "A001": chn_owner.item("A001", qty_on_hand=10),
        "A002": chn_owner.item("A002", qty_on_hand=10),
    }
    return chn_owner


def test_creates_confirmed_sales_order(shop: ChnUser):
    order = shop.unified()
    shop.ingest(order)
    outcome = shop.last_outcome
    assert (outcome.result, outcome.attention) == ("created", None)
    ext = order.source.external_order_id
    so = _sales_order(shop, ext)
    assert so is not None and so["id"] == outcome.sales_order_id
    assert (so["status"], so["channel_order_no"], so["invoice_by"]) == (
        "confirmed",
        ext,
        "merchant",
    )
    assert so["buyer"] == {
        "name": "王小明",
        "phone": "0912345678",
        "email": None,
        "address": "臺北市中正區重慶南路一段 1 號",
    }
    assert shop.doc(SALES_ORDERS, str(so["id"]))["total"] == "360"
    [accepted] = _events(shop, "channel_order.accepted")
    assert accepted["payload"] == {
        "schema": 1,
        "channel_order_id": str(outcome.channel_order_id),
        "channel_account_id": shop.last_channel_account_id,
        "external_order_id": ext,
        "sales_order_id": str(so["id"]),
        "origin": "file",
        "backorder": False,
        "shortages": [],
    }
    assert _events(shop, "channel_order.status_changed") == []
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert detail["sales_order"] == {"id": str(so["id"]), "doc_no": so["doc_no"]}
    assert (detail["status"], detail["status_label"], detail["row_version"]) == (
        "awaiting_shipment",
        "待出貨",
        1,
    )
    assert detail["order_total"] == 360 and detail["account_label"] == "蝦皮旗艦店"
    assert [e["kind"] for e in detail["timeline"]] == ["revision"]


def test_backorder_shortages_in_accepted_event(shop: ChnUser):
    """可售量不足照收（裁定 R-30）：`backorder` 為真，缺貨以商品編號列出。"""
    shop.item("C001")
    shop.ingest(
        shop.unified(lines=_lines("C001"), amounts={"items_total": 100, "order_total": 160})
    )
    [accepted] = _events(shop, "channel_order.accepted")
    item_id = shop.rows(
        "SELECT id FROM inv_item WHERE workspace_id = :c AND code = 'C001'", c=shop.company_id
    )[0]["id"]
    assert accepted["payload"]["backorder"] is True
    assert accepted["payload"]["shortages"] == [
        {"item_id": str(item_id), "code": "C001", "shortfall": "1"}
    ]


def test_pending_payment_no_order(shop: ChnUser):
    unpaid = shop.unified(status="pending_payment", paid_at=None)
    shop.ingest(unpaid)
    ext = unpaid.source.external_order_id
    assert shop.last_outcome.result == "created"
    assert _sales_order(shop, ext) is None
    assert _events(shop, "channel_order.accepted") == []

    paid = _changed(unpaid, status="awaiting_shipment", paid_at=unpaid.placed_at)
    shop.ingest(paid)
    assert shop.last_outcome.result == "updated"
    so = _sales_order(shop, ext)
    assert so is not None and so["status"] == "confirmed" and so["payment_status"] == "paid"
    assert len(_events(shop, "channel_order.accepted")) == 1
    [changed] = _events(shop, "channel_order.status_changed")
    assert (changed["payload"]["status_before"], changed["payload"]["status_after"]) == (
        "pending_payment",
        "awaiting_shipment",
    )


def test_unchanged_writes_nothing(shop: ChnUser):
    order = shop.unified()
    shop.ingest(order)
    order_id = str(shop.last_outcome.channel_order_id)
    before = (_counts(shop), shop.channel_order(order_id)["row_version"])
    # 同內容再送一次、以及只有觀察時間與來源不同（不在內容雜湊內）：都不寫任何東西
    shop.ingest(order)
    assert shop.last_outcome.result == "unchanged"
    later = order.source.observed_at + timedelta(hours=1)
    shop.ingest(_same(order, observed_at=later, origin="api"))
    assert shop.last_outcome.result == "unchanged"
    assert (_counts(shop), shop.channel_order(order_id)["row_version"]) == before


def test_older_file_does_not_regress_status(shop: ChnUser):
    newer = shop.unified(status="shipped", fulfillment=SHIPPED)
    shop.ingest(newer)
    ext = newer.source.external_order_id
    so = _sales_order(shop, ext)
    assert so is not None and so["status"] == "shipped"
    before = _counts(shop)
    older = _changed(
        newer, status="awaiting_shipment", note="舊報表", fulfillment={"kind": "seller_home"}
    )
    shop.ingest(older)
    assert shop.last_outcome.result == "older_skipped"
    [row] = shop.rows(
        "SELECT status, raw_digest FROM channel_order WHERE external_order_id = :e", e=ext
    )
    assert row["status"] == "shipped"
    assert _counts(shop) == before
    assert _sales_order(shop, ext)["status"] == "shipped"  # type: ignore[index]


def test_api_older_observed_at_skipped(shop: ChnUser):
    first = shop.unified(source={"origin": "api"})
    shop.ingest(first)
    before = _counts(shop)
    stale = _changed(
        first,
        note="一分鐘前的資料",
        source={"observed_at": first.source.observed_at - timedelta(minutes=1)},
    )
    shop.ingest(stale)
    assert shop.last_outcome.result == "older_skipped"
    assert _counts(shop) == before
    newer = _changed(
        first,
        note="新的資料",
        source={"observed_at": first.source.observed_at + timedelta(minutes=1)},
    )
    shop.ingest(newer)
    assert shop.last_outcome.result == "updated"


def test_concurrent_ingest_same_order(shop: ChnUser, prod_engine: Engine):
    """管線先鎖公司列，兩邊實際上依序執行；`ON CONFLICT` 是第二層保險，這裡只是剛好走到。"""
    order = shop.unified()
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait(timeout=10)
            channels_api.run_ingest(
                prod_engine,
                shop.app_settings,
                company_id=uuid.UUID(shop.company_id),
                order=order,
                source="test",
                key=uuid.uuid4().hex,
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    ext = order.source.external_order_id
    assert _scalar(shop, "SELECT count(*) FROM channel_order WHERE workspace_id = :c") == 1
    assert (
        _scalar(
            shop,
            "SELECT count(*) FROM sal_order WHERE workspace_id = :c AND channel_order_no = :n",
            n=ext,
        )
        == 1
    )
    assert len(_events(shop, "channel_order.accepted")) == 1
    assert _scalar(shop, "SELECT count(*) FROM channel_order_revision WHERE workspace_id = :c") == 1


def test_cancel_before_and_after_ship(shop: ChnUser, prod_engine: Engine):
    a001 = shop.items["A001"]  # type: ignore[attr-defined]
    start = _available(prod_engine, shop, a001)
    open_order = shop.unified()
    shop.ingest(open_order)
    assert _available(prod_engine, shop, a001) == start - 1
    shop.ingest(_changed(open_order, status="cancelled"))
    assert shop.last_outcome.attention is None
    so = _sales_order(shop, open_order.source.external_order_id)
    assert so is not None and so["status"] == "voided"
    assert so["void_reason"] == "平台訂單已取消"
    assert _available(prod_engine, shop, a001) == start
    assert len(_events(shop, "sales.order_voided")) == 1

    shipped = shop.unified(status="shipped", fulfillment=SHIPPED)
    shop.ingest(shipped)
    ext = shipped.source.external_order_id
    shipments_before = shop.rows(
        "SELECT id, status, row_version FROM sal_shipment WHERE workspace_id = :c",
        c=shop.company_id,
    )
    invoices_sql = (
        "SELECT r.id, r.status, e.id AS invoice_id, e.status AS invoice_status "
        "FROM evt_invoice_request r LEFT JOIN einvoice e ON e.request_id = r.id "
        "WHERE r.company_id = :c ORDER BY r.id"
    )
    invoices_before = shop.rows(invoices_sql, c=shop.company_id)
    assert invoices_before  # 出貨過帳寫了發票請求（invoice_by = merchant）
    shop.ingest(_changed(shipped, status="cancelled"))
    assert shop.last_outcome.attention == "cancelled_after_shipped"
    assert _sales_order(shop, ext)["status"] == "shipped"  # type: ignore[index]
    assert (
        shop.rows(
            "SELECT id, status, row_version FROM sal_shipment WHERE workspace_id = :c",
            c=shop.company_id,
        )
        == shipments_before
    )
    assert shop.rows(invoices_sql, c=shop.company_id) == invoices_before
    assert len(_events(shop, "sales.order_voided")) == 1
    detail = shop.channel_order(str(shop.last_outcome.channel_order_id))
    assert detail["attention_text"]["problem"] == "蝦皮已取消這張訂單，但本系統已經出貨。"


def test_amount_changed_after_accept(shop: ChnUser):
    order = shop.unified()
    shop.ingest(order)
    so_id = str(shop.last_outcome.sales_order_id)
    total_before = shop.doc(SALES_ORDERS, so_id)["total"]
    repriced = _changed(
        order,
        lines=_lines("A001", "A002", price=9000),
        amounts={**order.amounts.model_dump(), "items_total": 270, "order_total": 330},
    )
    shop.ingest(repriced)
    assert shop.last_outcome.result == "updated"
    assert shop.last_outcome.attention == "amount_changed_after_accept"
    assert shop.doc(SALES_ORDERS, so_id)["total"] == total_before
    assert shop.attention_count() == {
        "total": 1,
        "by_account": {shop.last_channel_account_id: 1},
    }
    # 標記已處理：以目前內容為新的接單金額，之後的狀態更新不再重複提醒
    order_id = str(shop.last_outcome.channel_order_id)
    assert shop.order_cmd(order_id, "resolve", {"note": "已和買家確認"}).status_code == 200
    shop.ingest(_changed(repriced, status="shipped", fulfillment=SHIPPED))
    assert shop.last_outcome.attention is None
    assert shop.doc(SALES_ORDERS, so_id)["status"] == "shipped"


def test_shipped_autoships_and_stock_insufficient(shop: ChnUser):
    order = shop.unified(status="shipped", fulfillment=SHIPPED)
    shop.ingest(order)
    so = _sales_order(shop, order.source.external_order_id)
    assert so is not None and so["status"] == "shipped"
    [shipment] = shop.rows(
        "SELECT id, status, carrier, tracking_no, warehouse_id FROM sal_shipment "
        "WHERE order_id = :o",
        o=so["id"],
    )
    assert (shipment["carrier"], shipment["tracking_no"]) == ("tcat", "TRK-0001")
    assert str(shipment["warehouse_id"]) == shop.main_warehouse()
    assert shop.doc(SHIPMENTS, str(shipment["id"]))["status"] == "posted"

    # B001 夠（1 件要出，有 5 件）、B002 不夠：出貨過帳寫到一半失敗，SAVEPOINT 要把 B001 已寫的
    # 庫存異動與出貨事件一起回滾
    b1, b2 = shop.item("B001", qty_on_hand=5), shop.item("B002")
    moves_sql = "SELECT count(*) AS n FROM inv_move WHERE workspace_id = :c AND item_id = :i"
    moves_before = shop.rows(moves_sql, c=shop.company_id, i=b1)
    posted_before = len(_events(shop, "sales.shipment_posted"))
    short = shop.unified(status="shipped", fulfillment=SHIPPED, lines=_lines("B001", "B002"))
    shop.ingest(short)
    outcome = shop.last_outcome
    assert outcome.attention == "stock_insufficient"
    assert outcome.sales_order_id is not None
    order_id = str(outcome.channel_order_id)
    detail = shop.channel_order(order_id)
    assert detail["attention_text"]["fix"] == "請補進貨或調撥到總倉後按『重試』"
    shipped = shop.rows("SELECT id FROM sal_shipment WHERE order_id = :o", o=outcome.sales_order_id)
    assert shipped == []
    assert shop.rows(moves_sql, c=shop.company_id, i=b1) == moves_before
    assert len(_events(shop, "sales.shipment_posted")) == posted_before

    shop.stock(b2, shop.main_warehouse(), "5")
    res = shop.order_cmd(order_id, "rematch")
    assert res.status_code == 200, res.text
    detail = shop.channel_order(order_id)
    assert detail["attention"] is None and detail["attention_text"] is None
    assert shop.doc(SALES_ORDERS, str(outcome.sales_order_id))["status"] == "shipped"


def test_sp2_amount_mismatch_becomes_attention(shop: ChnUser):
    order = shop.unified(amounts={"order_total": 999})
    shop.ingest(order)
    outcome = shop.last_outcome
    assert (outcome.result, outcome.attention, outcome.sales_order_id) == (
        "created",
        "amount_mismatch",
        None,
    )
    detail = shop.channel_order(str(outcome.channel_order_id))
    assert detail["attention_params"]["computed"] == 360
    assert detail["attention_params"]["order_total"] == 999
    assert "360" in detail["attention_text"]["problem"]
    assert _sales_order(shop, order.source.external_order_id) is None
    assert _events(shop, "channel_order.accepted") == []
    assert _scalar(shop, "SELECT count(*) FROM channel_order_revision WHERE workspace_id = :c") == 1


def test_responsibility_from_einvoice(shop: ChnUser):
    shop.channel_account("momo_store", "momo 摩天商城店")
    order = shop.unified()
    shop.ingest(order)
    assert _sales_order(shop, order.source.external_order_id)["invoice_by"] == "platform_periodic"  # type: ignore[index]

    # 沒有停用模組的流程，直接以 SQL 拿掉 einvoice
    with shop.engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'einvoice') WHERE id = :c"),
            {"c": shop.company_id},
        )
    later = shop.unified()
    shop.ingest(later)
    assert _sales_order(shop, later.source.external_order_id)["invoice_by"] == "merchant"  # type: ignore[index]


def test_system_audit_on_behalf(shop: ChnUser):
    shop.ingest(shop.unified(), on_behalf_of=shop.account_id)
    [row] = shop.rows(
        "SELECT actor_kind, account_id, on_behalf_of_account_id, target_kind, target_id, changes "
        "FROM audit_log WHERE company_id = :c AND event = 'channels.ingest_order'",
        c=shop.company_id,
    )
    assert (row["actor_kind"], row["account_id"]) == ("system", None)
    assert row["on_behalf_of_account_id"] == shop.account_id
    assert row["target_kind"] == "channel_order"
    assert row["target_id"] == str(shop.last_outcome.channel_order_id)
    assert row["changes"]["unified"] == {"changed": True}
    assert "王小明" not in str(row["changes"])
    items = shop.ok(shop.get("/api/v1/company/audit?event=channels.ingest_order"))["items"]
    assert items[0]["actor_kind"] == "system"
    assert items[0]["on_behalf_of"]["display_name"] == "測試帳號"


def test_other_company_account_not_found(shop: ChnUser, erp_app, prod_engine: Engine):
    """通路帳號屬於別家公司：404 record_missing，什麼都不寫。"""
    from src.core.problem import Problem
    from tests.prod_helpers import TAX_IDS

    other = ChnUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    order = shop.unified()  # 通路帳號是 shop 公司的
    with pytest.raises(Problem) as caught:
        other.ingest(order)
    assert (caught.value.status, caught.value.code) == (404, "record_missing")
    assert _scalar(other, "SELECT count(*) FROM channel_order WHERE workspace_id = :c") == 0
