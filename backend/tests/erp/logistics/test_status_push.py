"""綠界的貨態通知與查詢補漏（Task 15，Review Focus 5）。"""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.channels import dispatch
from src.modules.logistics import poll
from src.modules.logistics.providers.ecpay import checkmac
from src.modules.logistics.providers.ecpay.stub import STUB_MERCHANT_ID, EcpayLogisticsStub
from src.platform import events, jobs
from src.platform.integrations import inbound
from tests.erp.developer.helpers import FrozenClock
from tests.erp.developer.open_helpers import OpenUser
from tests.erp.logistics.ecpay_helpers import (
    batch,
    consignment,
    cvs_order,
    ecpay_account,
    run_create_jobs,
)


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> FrozenClock:
    fake = FrozenClock(clock.utcnow().replace(microsecond=0))
    monkeypatch.setattr(clock, "utcnow", fake)
    return fake


@pytest.fixture
def web(frozen: FrozenClock, erp_app: TestClient, prod_engine: Engine) -> Iterator[OpenUser]:
    user = OpenUser(erp_app.app, prod_engine, "owner@example.com")
    user.ready_open()
    user.item("A001", qty_on_hand=100, price_cents=15000)
    yield user


def _created(user: OpenUser, external_order_id: str) -> dict:
    account = ecpay_account(user)
    res = batch(user, account, [cvs_order(user, external_order_id)])
    assert res.status_code == 200, res.text
    [cid] = res.json()["consignment_ids"]
    run_create_jobs(user)
    row = consignment(user, cid)
    assert row["status"] == "created"
    return row


def _hook_url(user: OpenUser, account_id: object) -> str:
    [acc] = user.rows("SELECT route_token FROM logistics_account WHERE id = :i", i=account_id)
    return f"/api/hooks/ecpay_logistics/{acc['route_token']}"


def _process(user: OpenUser) -> int:
    n = 0
    while jobs.run_once(user.engine, user.app_settings, kind=inbound.PROCESS_KIND):
        n += 1
    return n


def test_status_push_verified_and_idempotent(web: OpenUser, stub: EcpayLogisticsStub) -> None:
    row = _created(web, "W6001")
    url = _hook_url(web, row["logistics_account_id"])
    form = stub.notify_form(STUB_MERCHANT_ID, "2067", merchant_trade_no=row["merchant_trade_no"])

    # 檢查碼錯 → 401，什麼都不存
    bad = web.api.post(url, data={**form, "CheckMacValue": "0" * 32})
    assert bad.status_code == 401
    # 用別家公司（另一個特店）的金鑰簽、打到這家公司的網址 → 401
    stub.add_merchant("STUBB001", "OTHERKEY12345678", "OTHERIV123456789")
    unsigned = {k: v for k, v in form.items() if k != "CheckMacValue"}
    other = checkmac.sign(
        {**unsigned, "MerchantID": "STUBB001"}, "OTHERKEY12345678", "OTHERIV123456789"
    )
    assert web.api.post(url, data=other).status_code == 401
    forged = checkmac.sign(unsigned, "OTHERKEY12345678", "OTHERIV123456789")
    assert web.api.post(url, data=forged).status_code == 401
    # 不存在的路由碼也是 401（不分原因）
    assert web.api.post("/api/hooks/ecpay_logistics/" + "x" * 32, data=form).status_code == 401
    assert web.rows("SELECT id FROM inbound_event") == []

    # 正確的「已取貨」通知送 3 次 → 每次都回 1|OK，只存一筆、只處理一次
    for _ in range(3):
        res = web.api.post(url, data=form)
        assert res.status_code == 200, res.text
        assert res.text == "1|OK"
        assert res.headers["content-type"].startswith("text/plain")
    [stored] = web.rows("SELECT source, dedup_key, body FROM inbound_event")
    assert stored["source"] == "ecpay_logistics"
    assert "CheckMacValue" not in stored["body"]
    assert "ReceiverName" not in stored["body"] and "ReceiverCellPhone" not in stored["body"]
    assert stored["dedup_key"].startswith(f"{row['provider_ref']}:2067:")
    assert _process(web) == 1

    assert consignment(web, row["id"])["status"] == "delivered"
    delivered = web.rows(
        "SELECT source FROM consignment_event WHERE consignment_id = :c "
        "AND provider_status_code = '2067'",
        c=row["id"],
    )
    assert delivered == [{"source": "push"}]
    events.consume(web.engine, dispatch.NAME, settings=web.app_settings)
    events.consume(web.engine, dispatch.NAME, settings=web.app_settings)
    assert len([e for e in web.outbound() if e["type"] == "order.delivered"]) == 1
    assert web.channel_row("W6001")["status"] == "delivered"


def test_poll_fills_gap(web: OpenUser, stub: EcpayLogisticsStub, frozen: FrozenClock) -> None:
    row = _created(web, "W7001")
    stub.set_status(row["merchant_trade_no"], "2073")
    frozen.advance(hours=6)
    assert jobs.run_scheduler_tick(web.engine, clock.utcnow()) >= 1
    assert jobs.run_once(web.engine, web.app_settings, kind=poll.KIND) == 1
    polled = consignment(web, row["id"])
    assert polled["status"] == "arrived_store"
    assert polled["last_polled_at"] is not None
    codes = web.rows(
        "SELECT provider_status_code, source FROM consignment_event WHERE consignment_id = :c "
        "ORDER BY id",
        c=row["id"],
    )
    assert codes[-1] == {"provider_status_code": "2073", "source": "poll"}

    # 下一次查詢的代碼與最新一筆相同（查詢 API 沒有貨態時間）→ 不再多一筆
    frozen.advance(hours=6)
    jobs.run_scheduler_tick(web.engine, clock.utcnow())
    assert jobs.run_once(web.engine, web.app_settings, kind=poll.KIND) == 1
    again = web.rows("SELECT id FROM consignment_event WHERE consignment_id = :c", c=row["id"])
    assert len(again) == len(codes)

    # 送達後結案，不再查詢
    stub.set_status(row["merchant_trade_no"], "2067")
    frozen.advance(hours=6)
    jobs.run_scheduler_tick(web.engine, clock.utcnow())
    jobs.run_once(web.engine, web.app_settings, kind=poll.KIND)
    assert consignment(web, row["id"])["status"] == "delivered"
    before = len(stub.received)
    frozen.advance(hours=6)
    jobs.run_scheduler_tick(web.engine, clock.utcnow())
    jobs.run_once(web.engine, web.app_settings, kind=poll.KIND)
    assert len(stub.received) == before
    assert frozen.now - polled["last_polled_at"] >= timedelta(hours=18)
