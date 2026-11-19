"""綠界超商寄件單（Task 15）：批次建立、逾時後先查詢、拒絕與檢查、列印。"""

from typing import Any

import httpx
from sqlalchemy import text

from src.modules.channels import dispatch
from src.modules.logistics.create_job import FAILED_BUT_CREATED, VOIDED_BUT_CREATED
from src.modules.logistics.poll import MSG_NOT_FOUND
from src.modules.logistics.providers.ecpay.adapter import merchant_trade_no_for
from src.modules.logistics.providers.ecpay.client import CREATE, QUERY
from src.modules.logistics.providers.ecpay.stub import STUB_MERCHANT_ID, EcpayLogisticsStub
from src.platform import events, jobs
from src.platform.integrations import inbound
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.logistics.ecpay_helpers import (
    LOG,
    batch,
    consignment,
    cvs_order,
    ecpay_account,
    make_due,
    run_create_jobs,
)


def _ids(res: Any) -> list[str]:
    assert res.status_code == 200, res.text
    return list(res.json()["consignment_ids"])


def test_batch_create_20_orders(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    account = ecpay_account(web)
    orders = [cvs_order(web, f"W{2000 + n}") for n in range(20)]
    ids = _ids(batch(web, account, orders))
    assert len(ids) == 20
    rows = [consignment(web, i) for i in ids]
    assert {r["status"] for r in rows} == {"requested"}
    assert {str(r["logistics_account_id"]) for r in rows} == {account}
    assert all(r["merchant_trade_no"] == merchant_trade_no_for(r["id"]) for r in rows)

    listed = web.ok(web.get("/api/v1/logistics/consignments?group=cvs"))["items"]
    assert {(c["creating"], c["can_print"]) for c in listed} == {(True, False)}
    assert run_create_jobs(web) == 20
    rows = [consignment(web, i) for i in ids]
    assert {r["status"] for r in rows} == {"created"}
    listed = web.ok(web.get("/api/v1/logistics/consignments?group=cvs"))["items"]
    assert {(c["creating"], c["can_print"]) for c in listed} == {(False, True)}
    assert len({r["provider_ref"] for r in rows}) == 20
    assert len(stub.forms_of(CREATE)) == 20
    for r in rows:
        [shipment] = web.rows(
            "SELECT id, status, carrier, tracking_no FROM sal_shipment WHERE order_id = :o",
            o=r["sales_order_id"],
        )
        assert shipment["status"] == "posted"
        assert shipment["carrier"] == "cvs_family"
        assert shipment["tracking_no"] == r["cvs_payment_no"]
        assert r["shipment_id"] == shipment["id"]
        # 送出的表單：門市、收件人、商品金額與貨態通知網址
        [form] = [
            f for f in stub.forms_of(CREATE) if f["MerchantTradeNo"] == r["merchant_trade_no"]
        ]
        assert form["ReceiverStoreID"] == "006598"
        assert form["LogisticsSubType"] == "FAMIC2C"
        assert form["GoodsAmount"] == "360"
        assert form["ServerReplyURL"].startswith(
            "https://erp.example.test/api/hooks/ecpay_logistics/"
        )
    events.consume(web.engine, dispatch.NAME, settings=web.app_settings)
    shipped = [e for e in web.outbound() if e["type"] == "order.shipped"]
    assert len(shipped) == 20
    assert {e["payload"]["shipment"]["cvs_payment_no"] for e in shipped} == {
        r["cvs_payment_no"] for r in rows
    }
    # 同一批訂單再建一次：已有寄件單
    again = batch(web, account, orders[:1])
    assert again.status_code == 422
    assert again.json()["error"]["detail"]["rows"][0]["code"] == "consignment_exists"


def test_timeout_after_accept_queries_first(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    account = ecpay_account(web)
    [cid] = _ids(batch(web, account, [cvs_order(web, "W3001")]))
    trade_no = consignment(web, cid)["merchant_trade_no"]
    stub.set_mode("timeout_after_accept")
    assert run_create_jobs(web) == 1
    first = consignment(web, cid)
    assert first["status"] == "requested"
    assert first["needs_query"] is True
    assert first["attempts"] == 1
    assert "沒有收到確定的回應" in first["last_error"]
    [job] = web.rows("SELECT status FROM bg_job WHERE kind = 'logistics.create_consignment'")
    assert job["status"] == "failed"

    make_due(web.engine)
    assert run_create_jobs(web) == 1
    done = consignment(web, cid)
    assert done["status"] == "created"
    assert done["attempts"] == 2 and done["needs_query"] is False
    assert done["last_error"] is None
    # 第二次先查詢、查到就不再建立：替身對這個 MerchantTradeNo 只建過一張
    created = [f for f in stub.forms_of(CREATE) if f["MerchantTradeNo"] == trade_no]
    assert len(created) == 1
    assert [f["MerchantTradeNo"] for f in stub.forms_of(QUERY)][0] == trade_no
    assert done["provider_ref"] == stub.order(trade_no, STUB_MERCHANT_ID)["AllPayLogisticsID"]
    assert len(web.rows("SELECT id FROM sal_shipment")) == 1


def test_ambiguous_then_rejected_queries_again(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    """前一次沒有確定結果，下一次查詢查不到、建單又被拒絕（例如交易編號重複）時，先再查一次。"""
    account = ecpay_account(web)
    [cid] = _ids(batch(web, account, [cvs_order(web, "W3002")]))
    trade_no = consignment(web, cid)["merchant_trade_no"]
    stub.set_mode("timeout_after_accept")
    run_create_jobs(web)
    # 第二次：查詢回看不懂的「查無資料」（綠界其實已成立），建單回「重複」
    order = stub.orders.pop((STUB_MERCHANT_ID, trade_no))
    original = stub._query

    calls: list[int] = []

    def flaky(form: dict[str, str], keys: tuple[str, str]) -> Any:
        calls.append(1)
        if len(calls) == 1:
            stub.orders[(STUB_MERCHANT_ID, trade_no)] = order
            return original({**form, "MerchantTradeNo": "NOPE"}, keys)
        return original(form, keys)

    stub._query = flaky  # type: ignore[method-assign]
    make_due(web.engine)
    run_create_jobs(web)
    done = consignment(web, cid)
    assert done["status"] == "created", done["last_error"]
    assert done["provider_ref"] == order["AllPayLogisticsID"]
    assert len(calls) >= 2


def test_rejected_and_validation(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    account = ecpay_account(web)
    ok_order = cvs_order(web, "W4001")
    [cid] = _ids(batch(web, account, [ok_order]))
    stub.reject_next("收件人姓名格式錯誤")
    run_create_jobs(web)
    failed = consignment(web, cid)
    assert failed["status"] == "failed"
    assert failed["last_error"] == "綠界物流沒有受理：收件人姓名格式錯誤"
    assert failed["shipment_id"] is None
    # 建立失敗的可以重送：新的寄件單、新的 MerchantTradeNo
    [again] = _ids(batch(web, account, [ok_order]))
    assert again != cid
    run_create_jobs(web)
    assert consignment(web, again)["status"] == "created"
    assert consignment(web, again)["merchant_trade_no"] != failed["merchant_trade_no"]

    # 平台物流的訂單放進批次 → 整批 422，detail.rows 說明是哪一張
    web.channel_account("shopee", "蝦皮")
    web.ingest(
        web.unified(
            fulfillment={"kind": "platform_logistics", "carrier": "platform"},
            lines=[
                {
                    "external_line_id": "1",
                    "seller_sku": "A001",
                    "name": "A001",
                    "quantity": "1",
                    "unit_price_cents": 15000,
                }
            ],
            amounts={"items_total": 150, "shipping_fee_buyer": 0, "order_total": 150},
        )
    )
    platform_order = str(web.last_outcome.channel_order_id)  # type: ignore[union-attr]
    other = cvs_order(web, "W4002")
    res = batch(web, account, [other, platform_order])
    assert res.status_code == 422, res.text
    error = res.json()["error"]
    assert error["code"] == "payload_invalid"
    [row] = error["detail"]["rows"]
    assert row["channel_order_id"] == platform_order
    assert row["code"] == "platform_logistics"
    assert row["message"] == "這張訂單由平台安排物流，不能建立超商寄件單"
    assert not web.rows("SELECT id FROM consignment WHERE channel_order_id = :o", o=other)

    # 帳號沒有憑證 → 409；別家公司或不存在的訂單 → 404；沒有門市 → 422
    bare = ecpay_account(web, credentials=False)
    res = batch(web, bare, [other])
    assert (res.status_code, res.json()["error"]["code"]) == (409, "logistics_not_configured")
    res = batch(web, account, ["00000000-0000-4000-8000-000000000000"])
    assert (res.status_code, res.json()["error"]["code"]) == (404, "record_missing")
    home = web.create_order(
        {**_home_body("W4003")},
    )
    assert home.status_code == 201, home.text
    res = batch(web, account, [str(web.channel_row("W4003")["id"])])
    assert res.json()["error"]["detail"]["rows"][0]["code"] == "cvs_store_missing"


def _home_body(external_order_id: str) -> dict[str, Any]:
    from tests.erp.developer.open_helpers import order_body

    return order_body(external_order_id=external_order_id)


def test_print_labels(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    account = ecpay_account(web)
    ids = _ids(batch(web, account, [cvs_order(web, "W5001"), cvs_order(web, "W5002")]))
    run_create_jobs(web)
    res = web.post(f"{LOG}/consignments/print", {"ids": ids})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/html")
    assert "sandbox" in res.headers["content-security-policy"]
    assert "替身託運單" in res.text
    refs = [consignment(web, i)["provider_ref"] for i in ids]
    [form] = stub.forms_of("/Express/PrintFAMIC2COrderInfo")
    assert form["AllPayLogisticsID"] == ",".join(refs)
    assert all(consignment(web, i)["label_printed_at"] is not None for i in ids)
    missing = web.post(
        f"{LOG}/consignments/print", {"ids": ["00000000-0000-4000-8000-000000000000"]}
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "record_missing")


def test_accounts_push_reachable(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    ecpay_account(web)
    [row] = web.ok(web.get(f"{LOG}/accounts"))["items"]
    # 測試的 APP__PUBLIC_URL 是 https 的公開網域
    assert row["push_reachable"] is True


def test_stock_insufficient_keeps_consignment(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    """寄件單已在綠界建立，但出貨時庫存不足：寄件單照樣記錄（已建立、沒有出貨單），平台訂單設
    待處理 stock_insufficient。"""
    account = ecpay_account(web)
    web.item("B001", qty_on_hand=0, price_cents=15000)
    order = cvs_order(
        web,
        "W8001",
        lines=[{"code": "B001", "quantity": 1, "unit_price_cents": 15000}],
        amounts={"items_total": 150, "shipping_fee_buyer": 60, "order_total": 210},
    )
    [cid] = _ids(batch(web, account, [order]))
    run_create_jobs(web)
    row = consignment(web, cid)
    assert row["status"] == "created" and row["provider_ref"]
    assert row["shipment_id"] is None
    assert row["last_error"]
    assert web.channel_row("W8001")["attention"] == "stock_insufficient"
    assert web.rows("SELECT id FROM sal_shipment") == []


def test_query_errors_never_fail_the_consignment(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    """前一次沒有確定結果時，下一次的查詢若是檢查碼不符或 HTTP 4xx，寄件單維持建立中、繼續
    先查詢（審查 I-1：不能記成失敗，否則重送後綠界會有兩張）。"""
    account = ecpay_account(web)
    [cid] = _ids(batch(web, account, [cvs_order(web, "W9001")]))
    trade_no = consignment(web, cid)["merchant_trade_no"]
    stub.set_mode("timeout_after_accept")
    run_create_jobs(web)

    stub.reply_raw_next("MerchantID=STUB0002&AllPayLogisticsID=1&CheckMacValue=BAD")
    make_due(web.engine)
    run_create_jobs(web)
    row = consignment(web, cid)
    assert (row["status"], row["needs_query"], row["attempts"]) == ("requested", True, 2)
    assert "檢查碼不符" in row["last_error"]

    original = stub._query
    stub._query = lambda form, keys: httpx.Response(400, text="bad request")  # type: ignore[method-assign]
    make_due(web.engine)
    run_create_jobs(web)
    row = consignment(web, cid)
    assert (row["status"], row["needs_query"], row["attempts"]) == ("requested", True, 3)

    stub._query = original  # type: ignore[method-assign]
    make_due(web.engine)
    run_create_jobs(web)
    assert consignment(web, cid)["status"] == "created"
    assert len([f for f in stub.forms_of(CREATE) if f["MerchantTradeNo"] == trade_no]) == 1


def test_void_during_create_keeps_ecpay_ref(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    """建單途中被作廢、綠界卻已成立：作廢的託運單記下綠界的編號並提醒到綠界後台取消；之後的
    貨態通知照常回 1|OK、記下貨態，狀態仍是作廢（審查 M-1）。"""
    account = ecpay_account(web)
    [cid] = _ids(batch(web, account, [cvs_order(web, "W9101")]))
    original = stub._create

    def voiding(request: Any, form: dict[str, str], keys: tuple[str, str]) -> Any:
        with web.engine.begin() as conn:
            conn.execute(
                text("UPDATE consignment SET status = 'void', closed_at = now() WHERE id = :i"),
                {"i": cid},
            )
        return original(request, form, keys)

    stub._create = voiding  # type: ignore[method-assign]
    run_create_jobs(web)
    row = consignment(web, cid)
    assert row["status"] == "void"
    assert row["provider_ref"] and row["cvs_payment_no"]
    assert row["last_error"] == VOIDED_BUT_CREATED
    assert row["shipment_id"] is None
    assert web.rows("SELECT id FROM sal_shipment") == []
    [item] = web.ok(web.get(f"{LOG}/consignments"))["items"]
    assert item["last_error"] == VOIDED_BUT_CREATED

    [acc] = web.rows("SELECT route_token FROM logistics_account WHERE id = :i", i=account)
    form = stub.notify_form(STUB_MERCHANT_ID, "2067", merchant_trade_no=row["merchant_trade_no"])
    res = web.api.post(f"/api/hooks/ecpay_logistics/{acc['route_token']}", data=form)
    assert (res.status_code, res.text) == (200, "1|OK")
    while jobs.run_once(web.engine, web.app_settings, kind=inbound.PROCESS_KIND):
        pass
    [event] = web.rows("SELECT processed_at, error FROM inbound_event")
    assert event["processed_at"] is not None and event["error"] is None
    codes = [
        r["provider_status_code"]
        for r in web.rows(
            "SELECT provider_status_code FROM consignment_event WHERE consignment_id = :c", c=cid
        )
    ]
    assert "2067" in codes
    assert consignment(web, cid)["status"] == "void"


def test_failed_by_sweep_then_created_keeps_ecpay_ref(
    web: OpenUser, stub: EcpayLogisticsStub
) -> None:
    """補救查詢與積壓的建單工作競爭（審查 T15 M-5）：補救查詢在綠界成立前查無資料而記成失敗，
    延遲的建單工作才在綠界成立。失敗的託運單照作廢的做法記下綠界的編號，`last_error` 與狀態
    說明都提醒到綠界後台取消；狀態、出貨不變。之後的貨態通知照常回 1|OK 並推進貨態（綠界那張
    是真的寄件單），提醒隨之清除。"""
    account = ecpay_account(web)
    [cid] = _ids(batch(web, account, [cvs_order(web, "W9201")]))
    original = stub._create

    def swept(request: Any, form: dict[str, str], keys: tuple[str, str]) -> Any:
        # 與 poll.sweep_stuck 查無資料時寫入的相同（record_create_error，failed=True）
        with web.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE consignment SET status = 'failed', needs_query = false, "
                    "last_error = :e WHERE id = :i"
                ),
                {"i": cid, "e": MSG_NOT_FOUND},
            )
        return original(request, form, keys)

    stub._create = swept  # type: ignore[method-assign]
    run_create_jobs(web)
    row = consignment(web, cid)
    assert row["status"] == "failed"
    assert row["provider_ref"] and row["cvs_payment_no"]
    assert row["last_error"] == FAILED_BUT_CREATED
    assert row["shipment_id"] is None
    assert web.rows("SELECT id FROM sal_shipment") == []
    [item] = web.ok(web.get(f"{LOG}/consignments"))["items"]
    assert item["last_error"] == FAILED_BUT_CREATED
    assert "請到綠界後台取消" in item["label"]
    assert row["cvs_payment_no"] in item["label"] or row["tracking_number"] in item["label"]

    [acc] = web.rows("SELECT route_token FROM logistics_account WHERE id = :i", i=account)
    form = stub.notify_form(STUB_MERCHANT_ID, "2067", merchant_trade_no=row["merchant_trade_no"])
    res = web.api.post(f"/api/hooks/ecpay_logistics/{acc['route_token']}", data=form)
    assert (res.status_code, res.text) == (200, "1|OK")
    while jobs.run_once(web.engine, web.app_settings, kind=inbound.PROCESS_KIND):
        pass
    [event] = web.rows("SELECT processed_at, error FROM inbound_event")
    assert event["processed_at"] is not None and event["error"] is None
    after = consignment(web, cid)
    assert after["status"] == "delivered"
    assert after["shipment_id"] is None
    # 真的在走：「請到綠界後台取消」的提醒清除（審查 T17 m-5）
    assert after["last_error"] is None
