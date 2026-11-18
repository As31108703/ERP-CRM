"""平台 API 抓單、推播與令牌桶（子專案 5 Task 17）。

`FakeApiAdapter` 暫時以 `shopee` 登記（`api_orders`、`push_orders`、每秒 2 次）；
`test_file_only_adapters_never_polled` 用真正的蝦皮轉接器（只有檔案）。
"""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.channels import polling, push
from src.modules.channels.adapters import base
from src.modules.channels.adapters.base import BaseAdapter, InboundRequest, Page
from src.modules.channels.ratelimit import RateLimited, take
from src.modules.channels.unified import UnifiedOrder
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import jobs
from src.platform.integrations import inbound
from src.platform.integrations.inbound import HookRejected, VerifiedInbound
from tests.erp.channels.helpers import ChnUser, registered
from tests.erp.developer.helpers import FrozenClock


class FakeApiAdapter(BaseAdapter):
    """抓單與推播的假平台：`listed` 是 `fetch_orders` 回傳的訂單，`orders` 是 `fetch_order`
    查得到的訂單；`error` 有值時下一次呼叫拋出它。推播以 `x-fake-signature: good` 驗章，
    路由碼就是公司 id。"""

    kind: ClassVar[str] = "shopee"
    capabilities: ClassVar[frozenset[str]] = frozenset({"api_orders", "push_orders"})
    rate_per_second: ClassVar[float] = 2.0

    def __init__(self) -> None:
        self.listed: list[UnifiedOrder] = []
        self.orders: dict[str, UnifiedOrder] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.error: Exception | None = None

    def _maybe_raise(self) -> None:
        if self.error is not None:
            error, self.error = self.error, None
            raise error

    def fetch_orders(
        self, account: ChannelAccountRow, since: datetime, cursor: str | None
    ) -> Page[UnifiedOrder]:
        self.calls.append(("orders", since, cursor))
        self._maybe_raise()
        return Page(list(self.listed), None)

    def fetch_order(self, account: ChannelAccountRow, external_order_id: str) -> UnifiedOrder:
        self.calls.append(("order", external_order_id))
        self._maybe_raise()
        return self.orders[external_order_id]

    def verify_push(self, request: InboundRequest) -> VerifiedInbound:
        if request.headers.get("x-fake-signature") != "good":
            raise HookRejected("簽章不符")
        data = json.loads(request.body)
        return VerifiedInbound(
            workspace_id=uuid.UUID(request.route_token),
            dedup_key=str(data["push_id"]),
            body={
                "channel_account_id": data["channel_account_id"],
                "external_order_id": data["external_order_id"],
                "order_total": data.get("order_total"),
            },
        )

    def order_calls(self) -> int:
        return sum(1 for c in self.calls if c[0] == "orders")


@pytest.fixture
def fake_api() -> Iterator[FakeApiAdapter]:
    with registered(FakeApiAdapter()) as adapter:
        push.register_channel_push("shopee")
        try:
            yield adapter  # type: ignore[misc]
        finally:
            push.unregister_channel_push("shopee")


@pytest.fixture
def shop(chn_owner: ChnUser, fake_api: FakeApiAdapter) -> ChnUser:
    chn_owner.ready_channels()
    chn_owner.item("A001")
    chn_owner.item("A002")
    account = chn_owner.channel_account("shopee", "蝦皮 API 賣場")
    res = chn_owner.connection_cmd(account, "connection", {"connection": "api"})
    assert res.status_code == 200, res.text
    return chn_owner


def _api_order(user: ChnUser, external_order_id: str, **overrides: Any) -> UnifiedOrder:
    return user.unified(
        source={"origin": "api", "external_order_id": external_order_id}, **overrides
    )


def _poll(user: ChnUser) -> dict[str, Any]:
    """排入並執行一次抓單排程，回傳那筆工作。"""
    with Session(user.engine) as db:
        job_id = jobs.insert_job(db, polling.KIND, {}, company_id=None)
        db.commit()
    assert jobs.run_once(user.engine, user.app_settings, kind=polling.KIND) == 1
    [job] = user.rows("SELECT status, last_error FROM bg_job WHERE id = :i", i=job_id)
    assert job == {"status": "done", "last_error": None}
    return job


def _connection(user: ChnUser) -> dict[str, Any]:
    [row] = user.rows(
        "SELECT * FROM channel_connection WHERE channel_account_id = :a",
        a=user.last_channel_account_id,
    )
    return row


def _count(user: ChnUser, table: str) -> int:
    column = "workspace_id"
    rows = user.rows(f"SELECT count(*) AS n FROM {table} WHERE {column} = :c", c=user.company_id)
    return int(rows[0]["n"])


def test_poll_overlap_no_duplicates(shop: ChnUser, fake_api: FakeApiAdapter):
    order = _api_order(shop, "API-1001")
    fake_api.listed = [order]
    before = clock.utcnow()
    _poll(shop)
    first_sync = _connection(shop)["last_synced_at"]
    assert first_sync >= before
    # 第一次抓單往回抓 FIRST_WINDOW，再重疊 5 分鐘
    [(_, since, cursor)] = fake_api.calls
    assert cursor is None
    assert since <= before - polling.FIRST_WINDOW - polling.OVERLAP + timedelta(seconds=5)

    # 第二次：時間窗與上一次重疊，同一張訂單又出現
    _poll(shop)
    assert fake_api.order_calls() == 2
    assert fake_api.calls[1][1] == first_sync - polling.OVERLAP
    assert _count(shop, "channel_order") == 1
    assert _count(shop, "channel_order_revision") == 1
    assert _count(shop, "sal_order") == 1
    [row] = shop.rows(
        "SELECT sales_order_id FROM channel_order WHERE workspace_id = :c", c=shop.company_id
    )
    assert row["sales_order_id"] is not None


def test_push_refetches_and_ignores_push_amount(
    shop: ChnUser, fake_api: FakeApiAdapter, erp_app: TestClient
):
    _poll(shop)  # 上次抓單時間（推播後的略過要兩個條件都在 60 分鐘內）
    assert fake_api.order_calls() == 1
    account = shop.last_channel_account_id
    fake_api.orders["API-2001"] = _api_order(
        shop,
        "API-2001",
        amounts={"items_total": 939, "shipping_fee_buyer": 60, "order_total": 999},
    )
    hook = f"/api/hooks/{push.source_name('shopee')}/{shop.company_id}"
    body = {
        "push_id": "p-1",
        "channel_account_id": account,
        "external_order_id": "API-2001",
        "order_total": 1,
    }
    client = TestClient(erp_app.app)
    # 簽章不符：401，不存任何內容
    bad = client.post(hook, content=json.dumps(body), headers={"x-fake-signature": "bad"})
    assert bad.status_code == 401
    assert shop.rows("SELECT id FROM inbound_event") == []
    # 別家公司的路由碼帶這個帳號：當成簽章不符
    other = f"/api/hooks/{push.source_name('shopee')}/{uuid.uuid4()}"
    res = client.post(other, content=json.dumps(body), headers={"x-fake-signature": "good"})
    assert res.status_code == 401

    res = client.post(hook, content=json.dumps(body), headers={"x-fake-signature": "good"})
    assert (res.status_code, res.text) == (200, "OK")
    assert jobs.run_once(shop.engine, shop.app_settings, kind=inbound.PROCESS_KIND) == 1
    [event] = shop.rows("SELECT id, processed_at, error FROM inbound_event")
    assert event["processed_at"] is not None and event["error"] is None
    assert ("order", "API-2001") in fake_api.calls
    [row] = shop.rows("SELECT unified FROM channel_order WHERE external_order_id = 'API-2001'")
    assert row["unified"]["amounts"]["order_total"] == 999
    [receipt] = shop.rows("SELECT key FROM receipt WHERE system_scope AND key LIKE 'push:%'")
    assert receipt["key"] == f"push:{event['id']}"
    assert _connection(shop)["last_push_at"] is not None

    # 推播後 60 分鐘內（上次抓單也在 60 分鐘內）的排程略過這個帳號
    _poll(shop)
    assert fake_api.order_calls() == 1
    # 上次抓單超過 60 分鐘：照常抓
    with shop.engine.begin() as conn:
        conn.execute(
            text("UPDATE channel_connection SET last_synced_at = now() - interval '61 minutes'")
        )
    _poll(shop)
    assert fake_api.order_calls() == 2


def test_rate_limited_backoff(
    shop: ChnUser, fake_api: FakeApiAdapter, monkeypatch: pytest.MonkeyPatch
):
    frozen = FrozenClock(clock.utcnow())
    monkeypatch.setattr(clock, "utcnow", frozen)
    now = frozen.now
    fake_api.error = RateLimited(timedelta(minutes=3))
    fake_api.listed = [_api_order(shop, "API-3001")]
    _poll(shop)
    conn = _connection(shop)
    assert conn["backoff_until"] == now + timedelta(minutes=3)
    assert conn["last_synced_at"] is None
    assert fake_api.order_calls() == 1

    # 在那之前不呼叫轉接器
    frozen.advance(minutes=2)
    _poll(shop)
    assert fake_api.order_calls() == 1
    assert _count(shop, "channel_order") == 0

    frozen.advance(minutes=1, seconds=1)
    _poll(shop)
    assert fake_api.order_calls() == 2
    assert _count(shop, "channel_order") == 1
    assert _connection(shop)["last_synced_at"] == frozen.now


def test_file_only_adapters_never_polled(chn_owner: ChnUser, monkeypatch: pytest.MonkeyPatch):
    chn_owner.ready_channels()
    account = chn_owner.channel_account("shopee", "蝦皮旗艦店")
    adapter = base.get_adapter("shopee")
    assert "api_orders" not in adapter.capabilities
    calls: list[str] = []

    def spy(*_a: Any, **_k: Any) -> Any:
        calls.append("called")
        raise AssertionError("不應該呼叫")

    monkeypatch.setattr(adapter, "fetch_orders", spy)
    monkeypatch.setattr(adapter, "fetch_order", spy)
    # 介面不允許，資料被直接改成 API 連線
    with chn_owner.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO channel_connection (workspace_id, channel_account_id, connection, "
                "updated_at) VALUES (:w, :a, 'api', now())"
            ),
            {"w": chn_owner.company_id, "a": account},
        )
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        _poll(chn_owner)
    finally:
        logger.remove(sink)
    assert calls == []
    assert any(account in line and "api_orders" in line for line in lines)
    assert _connection(chn_owner)["last_synced_at"] is None


def test_take_token_bucket(chn_owner: ChnUser):
    """每秒 2 個、最多存 2 個：連取兩個不用等，第三個要等 0.5 秒；時間到了再取得到。"""
    account = uuid.uuid4()
    start = datetime(2026, 11, 19, 1, 0, tzinfo=UTC)

    def take_at(at: datetime) -> timedelta:
        with Session(chn_owner.engine) as db:
            wait = take(db, account, 2.0, 2, at)
            db.commit()
        return wait

    assert take_at(start) == timedelta(0)
    assert take_at(start) == timedelta(0)
    assert take_at(start) == timedelta(milliseconds=500)
    assert take_at(start + timedelta(milliseconds=250)) == timedelta(milliseconds=250)
    assert take_at(start + timedelta(milliseconds=500)) == timedelta(0)
    # 很久沒用也只補到上限
    later = start + timedelta(hours=1)
    assert [take_at(later) for _ in range(3)] == [
        timedelta(0),
        timedelta(0),
        timedelta(milliseconds=500),
    ]
