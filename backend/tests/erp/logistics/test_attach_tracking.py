"""帶回託運單號與刷單號（子專案 5 Task 11）：以平台訂單編號、銷售訂單單號或出貨單號找訂單，
出貨或補上出貨單的單號，單號不能重複用在別的訂單。"""

import uuid
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.logistics import consignments
from src.modules.logistics.adapters.base import StatusEvent
from src.platform import events
from tests.erp.helpers import SHIPMENTS, add_member
from tests.erp.logistics.helpers import LOG, LogUser
from tests.prod_helpers import TAX_IDS


def err(res: Any) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def test_attach_by_platform_or_sales_no(shop: LogUser) -> None:
    first = shop.accepted("250101ABC")
    second = shop.accepted()
    assert shop.shipments_of(first["sales_order_id"]) == []

    res = shop.attach("250101ABC", "8012345678")
    assert res.status_code == 200, res.text
    res = shop.attach(second["doc_no"], " 8012345679 ")
    assert res.status_code == 200, res.text
    assert second["doc_no"].startswith("SO-")

    for order, number in ((first, "8012345678"), (second, "8012345679")):
        [shipment] = shop.shipments_of(order["sales_order_id"])
        assert shipment["status"] == "posted"
        assert (shipment["carrier"], shipment["tracking_no"]) == ("hct", number)
        assert shop.doc("/api/v1/sales/sales-orders", order["sales_order_id"])["status"] == (
            "shipped"
        )

    attached = [e["payload"] for e in shop.events("consignment.tracking_attached")]
    assert [e["tracking_number"] for e in attached] == ["8012345678", "8012345679"]
    assert attached[0]["channel_order_id"] == first["channel_order_id"]
    assert attached[1]["sales_order_id"] == second["sales_order_id"]
    assert attached[0]["carrier"] == "hct"

    listing = shop.consignments()["items"]
    assert len(listing) == 2
    latest = listing[0]
    assert latest["tracking_number"] == "8012345679"
    assert (latest["status"], latest["provider"], latest["service"]) == (
        "in_transit",
        "hct",
        "home",
    )
    assert latest["label"] == "已出貨（新竹物流 8012345679）"
    assert latest["sales_order"] == {"id": second["sales_order_id"], "doc_no": second["doc_no"]}
    assert latest["tracking_url"].startswith("https://www.hct.com.tw/")
    [event] = shop.rows(
        "SELECT source, status, provider_status_code FROM consignment_event "
        "WHERE consignment_id = :c",
        c=latest["id"],
    )
    assert event == {
        "source": "manual",
        "status": "in_transit",
        "provider_status_code": "tracking_attached",
    }
    # 平台訂單詳情的時間軸看得到託運單
    timeline = shop.channel_order(first["channel_order_id"])["timeline"]
    assert any(t["kind"] == "consignment" and "新竹物流 8012345678" in t["text"] for t in timeline)


def test_tracking_taken(shop: LogUser) -> None:
    first = shop.accepted()
    second = shop.accepted()
    assert shop.attach(first["doc_no"], "8012345678").status_code == 200
    res = shop.attach(second["external_order_id"], "8012345678")
    assert err(res) == (409, "tracking_taken")
    assert res.json()["error"]["message"] == f"這張託運單號已經用在訂單 {first['doc_no']}"
    assert shop.shipments_of(second["sales_order_id"]) == []

    # 同一張訂單同一個單號再送：冪等
    res = shop.attach(first["external_order_id"], "8012345678")
    assert res.status_code == 200, res.text
    assert len(shop.consignments()["items"]) == 1
    assert len(shop.events("consignment.tracking_attached")) == 1
    assert len(shop.shipments_of(first["sales_order_id"])) == 1

    # 另一家物流的同一個號碼不衝突
    assert shop.attach(second["doc_no"], "8012345678", carrier="tcat").status_code == 200


def test_scan_with_shipment_barcode(shop: LogUser) -> None:
    order = shop.accepted()
    shipment_id = shop.ship(order["sales_order_id"])
    doc_no = shop.doc(SHIPMENTS, shipment_id)["doc_no"]
    assert doc_no.startswith("SH-")
    res = shop.scan(doc_no, "8012345678")
    assert res.status_code == 200, res.text
    [shipment] = shop.shipments_of(order["sales_order_id"])
    assert shipment["doc_no"] == doc_no
    assert (shipment["carrier"], shipment["tracking_no"]) == ("hct", "8012345678")
    [consignment] = shop.consignments()["items"]
    assert consignment["shipment_id"] == shipment_id
    [tracked] = shop.events("sales.tracking_set")
    assert tracked["payload"]["tracking_no"] == "8012345678"


def test_ambiguous_order_ref(shop: LogUser) -> None:
    shop.accepted("A123")
    shop.channel_account("momo_store", "momo 商店")
    shop.accepted("A123")
    res = shop.attach("A123", "8012345678")
    assert err(res) == (409, "order_ref_ambiguous")
    candidates = res.json()["error"]["detail"]["candidates"]
    assert [c["account_label"] for c in candidates] == ["蝦皮旗艦店", "momo 商店"]
    assert err(shop.attach("NOPE-1", "8012345678")) == (404, "order_ref_unknown")
    assert res.json()["error"]["message"] == "有多個通路都有訂單 A123，請改用銷售訂單單號"
    assert err(shop.attach("A123", "80 12")) == (409, "order_ref_ambiguous")
    assert err(shop.attach("x", "!!")) == (422, "tracking_invalid")


def test_permissions(shop: LogUser, erp_app: TestClient, prod_engine: Engine) -> None:
    order = shop.accepted()
    accountant = LogUser(erp_app.app, prod_engine, "accountant@example.com")
    add_member(prod_engine, accountant, shop.company_id, "accountant")
    assert err(accountant.attach(order["doc_no"], "8012345678")) == (403, "permission_denied")
    clerk = LogUser(erp_app.app, prod_engine, "warehouse@example.com")
    add_member(prod_engine, clerk, shop.company_id, "warehouse")
    assert clerk.attach(order["doc_no"], "8012345678").status_code == 200

    # 會計看得到待出貨與託運單，但收件人只有姓氏
    other = shop.accepted()
    [row] = accountant.ok(accountant.get(f"{LOG}/to-ship?group=home"))["items"]
    assert row["channel_order_id"] == other["channel_order_id"]
    assert row["recipient_name"] == "王○○"
    assert row["sales_order"]["doc_no"] == other["doc_no"]
    [full] = clerk.ok(clerk.get(f"{LOG}/to-ship"))["items"]
    assert full["recipient_name"] == "王小明" and full["group"] == "home"
    assert accountant.ok(accountant.get(f"{LOG}/to-ship?group=cvs"))["items"] == []
    assert len(accountant.consignments()["items"]) == 1

    # 別家公司看不到這張訂單
    stranger = LogUser(erp_app.app, prod_engine, "other@example.com")
    stranger.ready_channels(tax_id=TAX_IDS[1])
    assert err(stranger.attach(other["doc_no"], "8012345670")) == (404, "order_ref_unknown")
    assert stranger.consignments()["items"] == []


def test_wrong_number_void_and_reattach(shop: LogUser) -> None:
    """帶錯單號：自行輸入的託運單在還沒有貨態時可以作廢，單號釋放後帶回正確的訂單。"""
    wrong, right = shop.accepted(), shop.accepted()
    assert shop.attach(wrong["doc_no"], "8012345678").status_code == 200
    [c] = shop.consignments()["items"]
    assert c["can_void"] is True
    assert c["void_hint"] and "請帶回正確的單號" in c["void_hint"]
    res = shop.post(f"{LOG}/consignments/{c['id']}/void", {}, record_version=9)
    assert err(res) == (409, "record_stale")
    res = shop.post(f"{LOG}/consignments/{c['id']}/void", {}, record_version=c["row_version"])
    assert res.status_code == 200, res.text
    [voided] = shop.consignments(status="void")["items"]
    assert voided["id"] == c["id"] and voided["closed_at"]
    assert shop.attach(right["doc_no"], "8012345678").status_code == 200
    [shipment] = shop.shipments_of(right["sales_order_id"])
    assert shipment["tracking_no"] == "8012345678"
    assert err(shop.get(f"{LOG}/consignments?status=nope")) == (422, "query_invalid")
    assert shop.consignments(group="cvs")["items"] == []


def test_void_refused_after_carrier_status(shop: LogUser) -> None:
    order = shop.accepted()
    assert shop.attach(order["doc_no"], "8012345678").status_code == 200
    [c] = shop.consignments()["items"]
    consignments.run_apply_status(
        shop.engine,
        shop.app_settings,
        company_id=uuid.UUID(shop.company_id),
        consignment_id=uuid.UUID(c["id"]),
        event=StatusEvent(None, "arrived", "arrived_store", clock.utcnow(), None),
        source="poll",
        key=uuid.uuid4().hex,
    )
    [c] = shop.consignments()["items"]
    assert c["can_void"] is False and c["void_hint"] is None
    res = shop.post(f"{LOG}/consignments/{c['id']}/void", {}, record_version=c["row_version"])
    assert err(res) == (409, "consignment_status")


def test_shipment_void_releases_number(shop: LogUser) -> None:
    """子專案 2 的出貨單作廢：指向它的託運單一起作廢，單號可以用在別張訂單。"""
    wrong, right = shop.accepted(), shop.accepted()
    assert shop.attach(wrong["doc_no"], "8012345678").status_code == 200
    [shipment] = shop.shipments_of(wrong["sales_order_id"])
    res = shop.verb(SHIPMENTS, str(shipment["id"]), "void", {"reason": "單號刷錯"})
    assert res.status_code == 200, res.text
    events.consume(shop.engine, consignments.SHIPMENT_CONSUMER, settings=shop.app_settings)
    [c] = shop.consignments()["items"]
    assert c["status"] == "void"
    assert shop.attach(right["external_order_id"], "8012345678").status_code == 200
    # 重讀同一個事件不重複處理
    events.consume(shop.engine, consignments.SHIPMENT_CONSUMER, settings=shop.app_settings)
    assert {c["status"] for c in shop.consignments()["items"]} == {"void", "in_transit"}


def test_scan_draft_shipment_posts_it(shop: LogUser) -> None:
    order = shop.accepted()
    draft = shop.create_doc(
        SHIPMENTS, {"source_kind": "sal_order", "source_id": order["sales_order_id"]}
    )
    doc_no = shop.doc(SHIPMENTS, draft)["doc_no"]
    assert shop.scan(doc_no, "8012345678").status_code == 200
    [shipment] = shop.shipments_of(order["sales_order_id"])
    assert (shipment["status"], shipment["tracking_no"]) == ("posted", "8012345678")
    # 庫存只扣一次（兩個品項各一筆異動）
    moves = shop.rows("SELECT id FROM inv_move WHERE doc_id = :d", d=draft)
    assert len(moves) == 2
    [posted] = shop.events("sales.shipment_posted")
    assert posted["payload"].get("reversal") is not True
    assert shop.events("sales.tracking_set") == []


def test_order_with_draft_posts_draft(shop: LogUser) -> None:
    order = shop.accepted()
    draft = shop.create_doc(
        SHIPMENTS, {"source_kind": "sal_order", "source_id": order["sales_order_id"]}
    )
    assert shop.attach(order["external_order_id"], "8012345678").status_code == 200
    [shipment] = shop.shipments_of(order["sales_order_id"])
    assert str(shipment["id"]) == draft
    assert (shipment["status"], shipment["tracking_no"]) == ("posted", "8012345678")


def test_draft_post_failure_attaches_nothing(shop: LogUser) -> None:
    order = shop.accepted()
    draft = shop.create_doc(
        SHIPMENTS, {"source_kind": "sal_order", "source_id": order["sales_order_id"]}
    )
    shop.count_diff(shop.main_warehouse(), shop.item_id("A001"), -20)
    doc_no = shop.doc(SHIPMENTS, draft)["doc_no"]
    res = shop.scan(doc_no, "8012345678")
    assert err(res) == (409, "stock_insufficient")
    [shipment] = shop.shipments_of(order["sales_order_id"])
    assert (shipment["status"], shipment["tracking_no"]) == ("draft", None)
    assert shop.consignments()["items"] == []
    assert shop.events("consignment.tracking_attached") == []


def test_shipment_void_keeps_tracked_numbers(shop: LogUser) -> None:
    """出貨單作廢時，物流商或平台正在追蹤的託運單不作廢：只清掉出貨單，單號仍被占用。"""
    # 平台物流：蝦皮帶單號、已出貨
    shop.ingest(
        shop.unified(
            status="shipped",
            fulfillment={
                "kind": "platform_logistics",
                "carrier": "platform",
                "tracking_number": "SP1",
            },
        )
    )
    platform_so = str(shop.last_outcome.sales_order_id)
    # 自行輸入而已經有物流商貨態
    manual = shop.accepted()
    assert shop.attach(manual["doc_no"], "8012345678").status_code == 200
    [manual_c] = [c for c in shop.consignments()["items"] if c["provider"] == "hct"]
    consignments.run_apply_status(
        shop.engine,
        shop.app_settings,
        company_id=uuid.UUID(shop.company_id),
        consignment_id=uuid.UUID(manual_c["id"]),
        event=StatusEvent(None, "arrived", "arrived_store", clock.utcnow(), None),
        source="poll",
        key=uuid.uuid4().hex,
    )
    for so in (platform_so, manual["sales_order_id"]):
        [shipment] = shop.shipments_of(so)
        res = shop.verb(SHIPMENTS, str(shipment["id"]), "void", {"reason": "批號選錯"})
        assert res.status_code == 200, res.text
    events.consume(shop.engine, consignments.SHIPMENT_CONSUMER, settings=shop.app_settings)

    rows = {r["tracking_number"]: r for r in shop.rows("SELECT * FROM consignment")}
    assert rows["SP1"]["status"] == "in_transit" and rows["SP1"]["shipment_id"] is None
    assert rows["8012345678"]["status"] == "arrived_store"
    assert rows["8012345678"]["shipment_id"] is None
    other = shop.accepted()
    assert err(shop.attach(other["doc_no"], "8012345678")) == (409, "tracking_taken")
    [audit] = shop.rows(
        "SELECT changes FROM audit_log WHERE event = 'consignment.release_shipment' "
        "AND target_id = :t",
        t=manual_c["id"],
    )
    assert audit["changes"]["shipment_id"]["to"] is None
