"""通路的發票責任（Task 9，細部設計 §5.8）：各通路種類的規則、生效時間不回溯、只能新增、
跨公司 404，以及 momo 商店代開的訂單不開發票（情境 5）。"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.einvoice import api, channel_modes, platforms
from src.modules.einvoice.periods import TAIPEI
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales import channels
from src.modules.erp.sales.api import ChannelOrder, ChannelOrderLine
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import CHANNELS, erp_ctx
from tests.prod_helpers import TAX_IDS, error

NOV20 = datetime(2026, 11, 20, 10, 0, tzinfo=TAIPEI).astimezone(UTC)


def _channel(o: EinvUser, kind: str, name: str | None = None) -> str:
    body = {"kind": kind, "display_name": name or kind}
    if kind != "website":
        body["external_shop_id"] = f"shop-{uuid.uuid4().hex[:6]}"
    return o.create_doc(CHANNELS, body)


def _responsibility(o: EinvUser, channel: str, at: datetime | None = None) -> dict:
    path = f"{EINV}/responsibility?channel_account_id={channel}"
    if at is not None:
        path += f"&at={quote(at.isoformat())}"
    return o.ok(o.get(path))


def _set_mode(o: EinvUser, channel: str, mode: str, effective_from: datetime | None = None):
    body: dict = {"channel_account_id": channel, "invoice_mode": mode}
    if effective_from is not None:
        body["effective_from"] = effective_from.isoformat()
    return o.post(f"{EINV}/channel-modes", body)


def test_rule_table_covers_every_channel_kind():
    """新增通路種類時規則表要一起補上（產品規則）。"""
    assert set(channel_modes.MODES) == set(channels.KINDS)
    assert set(channel_modes.DEFAULT_MODE) == set(channels.KINDS)
    for kind, mode in channel_modes.DEFAULT_MODE.items():
        assert mode in channel_modes.MODES[kind]
    used = {m for modes in channel_modes.MODES.values() for m in modes}
    assert used == set(channel_modes.MODE_LABELS)
    assert channel_modes.MODE_LABELS["shopee_collect_and_remit"] == (
        "蝦皮代收轉付（蝦皮開給買家，你每月開一張給蝦皮）"
    )
    # 平台開立的通路都有平台名稱（裁定 R-38）
    for kind, modes in channel_modes.MODES.items():
        if any(v != "merchant" for v in modes.values()):
            assert kind in platforms.PLATFORM_NAMES


def test_rules_per_channel_kind(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    shopee = _channel(o, "shopee", "蝦皮旗艦店")
    momo_store = _channel(o, "momo_store", "momo 商店")
    momo_supplier = _channel(o, "momo_supplier")
    pchome = _channel(o, "pchome_24h")
    website = _channel(o, "website", "官網")

    def resp(channel: str) -> str:
        return _responsibility(o, channel)["responsibility"]

    assert resp(shopee) == "merchant"
    assert _responsibility(o, shopee)["issuer_label"] is None
    assert resp(momo_store) == "platform_periodic"
    assert resp(momo_supplier) == "platform"
    assert resp(pchome) == "platform"
    assert _responsibility(o, pchome)["issuer_label"] == "由PChome開立，不需要你開"
    assert resp(website) == "merchant"

    res = _set_mode(o, momo_store, "self_issue")
    assert res.status_code == 200, res.text
    assert resp(momo_store) == "merchant"
    # 模式不屬於該通路種類
    assert error(_set_mode(o, website, "momo_issue")) == (422, "channel_mode_invalid")
    assert error(_set_mode(o, pchome, "self_issue")) == (422, "channel_mode_invalid")

    listing = o.ok(o.get(f"{EINV}/channel-modes"))
    by_id = {item["channel_account_id"]: item for item in listing["items"]}
    assert set(by_id) == {shopee, momo_store, momo_supplier, pchome, website}
    store = by_id[momo_store]
    assert (store["kind"], store["mode"], store["responsibility"]) == (
        "momo_store",
        "self_issue",
        "merchant",
    )
    assert [opt["mode"] for opt in store["options"]] == ["momo_issue", "self_issue"]
    assert store["mode_label"] == channel_modes.MODE_LABELS["self_issue"]
    [entry] = store["history"]
    assert entry["mode"] == "self_issue"
    assert entry["set_by_name"]
    assert store["actions"] == {"update": True}
    assert by_id[pchome]["actions"] == {"update": False}  # 只有一種模式
    assert by_id[shopee]["history"] == []
    assert by_id[shopee]["mode"] == "self_issue"


def test_effective_date_not_retroactive(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    o = einv_owner
    PinnedClock(monkeypatch, NOV20)
    o.login()
    company = o.ready_einvoice()
    shopee = _channel(o, "shopee")
    dec1 = datetime(2026, 12, 1, 0, 0, tzinfo=TAIPEI)
    res = _set_mode(o, shopee, "shopee_collect_and_remit", dec1)
    assert res.status_code == 200, res.text

    nov30 = datetime(2026, 11, 30, 23, 0, tzinfo=TAIPEI)
    dec2 = datetime(2026, 12, 2, 10, 0, tzinfo=TAIPEI)
    assert _responsibility(o, shopee, nov30)["responsibility"] == "merchant"
    after = _responsibility(o, shopee, dec2)
    assert after["responsibility"] == "platform_periodic"
    assert after["issuer_label"] == "由蝦皮開立，不需要你開"
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        channel_id = uuid.UUID(shopee)
        assert api.responsibility(ctx, channel_id, nov30) == "merchant"
        assert api.responsibility(ctx, channel_id, dec2) == "platform_periodic"
        assert channel_modes.mode_at(ctx.db, ctx.require_workspace().id, channel_id, dec1) == (
            "shopee_collect_and_remit"
        )
    # 現在仍是自行開立；尚未生效的設定列在紀錄裡
    [item] = o.ok(o.get(f"{EINV}/channel-modes"))["items"]
    assert item["mode"] == "self_issue"
    assert [(h["mode"], h["pending"]) for h in item["history"]] == [
        ("shopee_collect_and_remit", True)
    ]

    # 生效時間是昨天 → 不回溯
    res = _set_mode(o, shopee, "self_issue", NOV20 - timedelta(days=1))
    assert error(res) == (422, "channel_mode_invalid")
    assert res.json()["error"]["message"] == "生效時間不能早於現在，之前的訂單不回溯"
    # 幾分鐘內的時間差可以
    assert _set_mode(o, shopee, "self_issue", NOV20 - timedelta(minutes=2)).status_code == 200

    # 只能新增
    with pytest.raises(DBAPIError, match="只能新增"), prod_engine.begin() as conn:
        conn.execute(text("UPDATE einvoice_channel_mode SET invoice_mode = 'self_issue'"))
    with pytest.raises(DBAPIError, match="只能新增"), prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM einvoice_channel_mode"))
    assert len(o.rows("SELECT id FROM einvoice_channel_mode")) == 2

    # 另一家公司的通路帳號
    other = EinvUser(erp_app.app, prod_engine, "other@example.com")
    other.ready_books(tax_id=TAX_IDS[1])
    theirs = _channel(other, "momo_store")
    assert error(o.get(f"{EINV}/responsibility?channel_account_id={theirs}")) == (
        404,
        "record_missing",
    )
    assert error(o.get(f"{EINV}/responsibility?channel_account_id=nope")) == (
        404,
        "record_missing",
    )
    assert error(_set_mode(o, theirs, "self_issue")) == (404, "record_missing")
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        with pytest.raises(Problem) as caught:
            api.responsibility(ctx, uuid.UUID(theirs), dec2)
        assert (caught.value.status, caught.value.code) == (404, "record_missing")


def test_momo_order_not_invoiced(
    einv_owner: EinvUser, prod_engine: Engine, prod_settings: Settings
):
    """情境 5：momo 商店（預設 momo 代開）的訂單出貨後不開發票，畫面標示由 momo 開立。"""
    o = einv_owner
    company = o.ready_einvoice()
    momo = _channel(o, "momo_store", "我的 momo 店")
    item = o.item("茉莉綠茶", code="TEA-1", sale_price_minor=1050000)
    o.stock(item, o.main_warehouse(), "5")
    placed = datetime.now(TAIPEI)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        order = ChannelOrder(
            channel_account_id=uuid.UUID(momo),
            channel_order_no="MO-0001",
            placed_at=placed,
            lines=[ChannelOrderLine(qty=Decimal(1), unit_price_minor=1050000, item_code="TEA-1")],
            order_total=10500,
            buyer={"name": "王小明", "phone": None, "email": "wang@example.com", "address": None},
            invoice_by=api.responsibility(ctx, uuid.UUID(momo), placed),
        )
        created = sales_api.create_channel_order(ctx, order)
        assert created.order_id is not None
        shipment = sales_api.ship_order(ctx, created.order_id, placed.date())
    o.run_jobs()
    [row] = o.rows(
        "SELECT invoice_by, sale_request_id FROM sal_shipment WHERE id = :s", s=str(shipment)
    )
    assert row == {"invoice_by": "platform_periodic", "sale_request_id": None}
    assert o.rows("SELECT id FROM evt_invoice_request WHERE kind = 'sale'") == []
    assert o.rows("SELECT id FROM einvoice") == []
    res = _responsibility(o, momo, placed)
    assert res["responsibility"] == "platform_periodic"
    assert res["issuer_label"] == "由momo開立，不需要你開"


def test_upcoming_skips_rows_that_change_nothing(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """T14 re-review N-1：`upcoming` 略過模式和前一刻生效的模式相同的列，列出之後真的會換模式的
    那一列；新設定和已排定的模式相同時，寫入回應不提醒。"""
    o = einv_owner
    PinnedClock(monkeypatch, NOV20)
    o.login()
    o.ready_einvoice()
    shopee = _channel(o, "shopee")
    dec1 = datetime(2026, 12, 1, 0, 0, tzinfo=TAIPEI)
    jan1 = datetime(2027, 1, 1, 0, 0, tzinfo=TAIPEI)

    def upcoming() -> dict | None:
        [item] = [
            i
            for i in o.ok(o.get(f"{EINV}/channel-modes"))["items"]
            if i["channel_account_id"] == shopee
        ]
        return item["upcoming"]

    # 12/1 排定「自行開立」（和目前相同，不會改變任何事），1/1 排定蝦皮代收轉付
    assert _set_mode(o, shopee, "self_issue", dec1).status_code == 200
    assert upcoming() is None
    assert _set_mode(o, shopee, "shopee_collect_and_remit", jan1).status_code == 200
    nxt = upcoming()
    assert nxt is not None
    assert (nxt["mode"], nxt["effective_from"]) == (
        "shopee_collect_and_remit",
        "2026-12-31T16:00:00.000Z",
    )
    # 12/15 也排定蝦皮代收轉付：之後 1/1 的排定不會再改變模式，寫入回應不提醒；清單列出 12/15
    dec15 = datetime(2026, 12, 15, 0, 0, tzinfo=TAIPEI)
    res = _set_mode(o, shopee, "shopee_collect_and_remit", dec15)
    assert res.status_code == 200 and res.json()["warnings"] == []
    nxt = upcoming()
    assert nxt is not None
    assert (nxt["mode"], nxt["effective_from"]) == (
        "shopee_collect_and_remit",
        "2026-12-14T16:00:00.000Z",
    )
    # 現在就改成蝦皮代收轉付：12/1 的「自行開立」又會改變模式，提醒並列出
    res = _set_mode(o, shopee, "shopee_collect_and_remit")
    assert res.status_code == 200
    [warning] = res.json()["warnings"]
    assert warning["upcoming"]["mode"] == "self_issue"
    nxt = upcoming()
    assert nxt is not None and nxt["mode"] == "self_issue"


def test_upcoming_naive_time_and_module_disabled(
    einv_owner: EinvUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """修正回合 1：清單列出下一次排定的變更（M-3）；Python 介面不帶時區的時間視為臺灣時間
    （M-2）；公司沒有啟用電子發票模組時一律 merchant（裁定 T9-c8）。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, NOV20)
    o.login()
    company = o.ready_einvoice()
    shopee = _channel(o, "shopee")
    momo = _channel(o, "momo_store")
    dec1 = datetime(2026, 12, 1, 0, 0, tzinfo=TAIPEI)
    assert _set_mode(o, shopee, "shopee_collect_and_remit", dec1).status_code == 200
    by_id = {i["channel_account_id"]: i for i in o.ok(o.get(f"{EINV}/channel-modes"))["items"]}
    assert by_id[shopee]["mode"] == "self_issue"
    assert by_id[shopee]["upcoming"] == {
        "mode": "shopee_collect_and_remit",
        "mode_label": channel_modes.MODE_LABELS["shopee_collect_and_remit"],
        "effective_from": "2026-11-30T16:00:00.000Z",
    }
    assert by_id[momo]["upcoming"] is None

    # 立即改回自行開立：已排定的 12/1 變更仍會生效，回應提醒怎麼取消
    res = _set_mode(o, shopee, "self_issue")
    assert res.status_code == 200, res.text
    [warning] = res.json()["warnings"]
    assert warning["code"] == "channel_mode_scheduled"
    assert "2026-12-01 00:00" in warning["label"]
    assert warning["upcoming"]["mode"] == "shopee_collect_and_remit"
    # 以同一個生效時間設定一次就取消了排定的變更（同一個生效時間以後設定的為準）
    clk.set(NOV20 + timedelta(minutes=1), o)
    res = _set_mode(o, shopee, "self_issue", dec1)
    assert res.status_code == 200 and res.json()["warnings"] == []
    [item] = [
        i
        for i in o.ok(o.get(f"{EINV}/channel-modes"))["items"]
        if i["channel_account_id"] == shopee
    ]
    # 取消後不再列出排定（那一列的模式和前一刻相同，不會改變任何事；T14 re-review N-1）
    assert item["upcoming"] is None
    assert _responsibility(o, shopee, dec1 + timedelta(days=1))["responsibility"] == "merchant"

    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        # 不帶時區：臺灣時間 11/30 23:00 與 12/1 00:00
        assert api.responsibility(ctx, uuid.UUID(momo), datetime(2026, 11, 30, 23)) == (
            "platform_periodic"
        )
        assert channel_modes.mode_at(
            ctx.db, ctx.require_workspace().id, uuid.UUID(shopee), datetime(2026, 11, 30, 23)
        ) == ("self_issue")
    # HTTP 的 at 不帶時區同樣是臺灣時間
    path = f"{EINV}/responsibility?channel_account_id={momo}&at=2026-11-30T23:00:00"
    assert o.ok(o.get(path))["responsibility"] == "platform_periodic"

    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE workspace SET modules = array_remove(modules, 'einvoice') WHERE id = :c"),
            {"c": company},
        )
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        assert api.responsibility(ctx, uuid.UUID(momo), dec1) == "merchant"
        # 別家公司的通路帳號仍是 404
        with pytest.raises(Problem) as caught:
            api.responsibility(ctx, uuid.uuid4(), dec1)
        assert caught.value.code == "record_missing"


def test_same_instant_rows_tie_broken_by_id(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """SP4 最終審查 M-3：同一個生效時間、`created_at` 也相同（固定時鐘）的兩列，目前模式、排定的
    變更與設定紀錄都以 id 決定同一列，畫面與實際生效的規則一致。"""
    o = einv_owner
    PinnedClock(monkeypatch, NOV20)
    o.login()
    o.ready_einvoice()
    shopee = _channel(o, "shopee")
    dec1 = datetime(2026, 12, 1, 0, 0, tzinfo=TAIPEI)
    for mode in ("shopee_collect_and_remit", "self_issue", "shopee_collect_and_remit"):
        assert _set_mode(o, shopee, mode).status_code == 200
        assert _set_mode(o, shopee, mode, dec1).status_code == 200
    rows = o.rows(
        "SELECT invoice_mode, effective_from FROM einvoice_channel_mode"
        " WHERE channel_account_id = :a ORDER BY effective_from DESC, created_at DESC, id DESC",
        a=shopee,
    )
    assert len({r["effective_from"] for r in rows}) == 2
    now_rows = [r for r in rows if r["effective_from"] < dec1]
    later_rows = [r for r in rows if r["effective_from"] >= dec1]
    [item] = [
        i
        for i in o.ok(o.get(f"{EINV}/channel-modes"))["items"]
        if i["channel_account_id"] == shopee
    ]
    assert item["mode"] == now_rows[0]["invoice_mode"]
    assert [h["mode"] for h in item["history"]] == [r["invoice_mode"] for r in rows]
    later = later_rows[0]["invoice_mode"]
    assert (item["upcoming"] or {}).get("mode", item["mode"]) == later
    expected = channel_modes.responsibility_of("shopee", later)
    assert _responsibility(o, shopee, dec1 + timedelta(hours=1))["responsibility"] == expected
