"""字軌（Task 9）：新增字軌區間的檢查、同步、剩餘號碼、號碼不足與預估用完日期。"""

from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice import tracks
from src.modules.einvoice.entity import EinvoiceTrackRow
from src.modules.einvoice.periods import invoice_period, next_period, period_range, taipei_date
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.platform import http
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.prod_helpers import error


def _current_period() -> str:
    return invoice_period(taipei_date(clock.utcnow()))


def _listing(o: EinvUser, period: str | None = None) -> dict:
    path = f"{EINV}/tracks" + (f"?period={period}" if period else "")
    return o.ok(o.get(path))


def _keys(listing: dict) -> list[tuple[str, str, int, int]]:
    return [(r["period"], r["track"], r["start_no"], r["end_no"]) for r in listing["items"]]


def test_add_track_validation(einv_owner: EinvUser, prod_engine: Engine):
    o = einv_owner
    company = o.ready_einvoice()
    period = _current_period()
    good = {"period": period, "track": "AB", "start_no": 12345600, "end_no": 12345699}

    res = o.post(f"{EINV}/tracks", {**good, "start_no": 12345601})
    assert error(res) == (422, "track_range_invalid")
    assert res.json()["error"]["message"] == (
        "起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）"
    )
    for bad in (
        {"period": "11511"},  # 奇數月
        {"end_no": 12345698},
        {"end_no": 12345649, "start_no": 12345650},
        {"track": "ab"},
        {"start_no": "12345600"},
        {"end_no": 100000049},  # 超過 8 碼
    ):
        assert error(o.post(f"{EINV}/tracks", {**good, **bad})) == (422, "track_range_invalid")
    assert _listing(o)["items"] == []

    # 同步：模擬加值中心每期一段 ZZ00000000–ZZ00000999
    res = o.post(f"{EINV}/tracks/sync", {})
    assert res.status_code == 200, res.text
    listing = _listing(o)
    assert _keys(listing) == [
        (period, "ZZ", 0, 999),
        (next_period(period), "ZZ", 0, 999),
    ]
    assert listing["synced_at"] is not None
    assert listing["actions"] == {"sync": True, "add": True}

    res = o.post(f"{EINV}/tracks", good)
    assert res.status_code == 200, res.text
    current = _listing(o, period)
    assert _keys(current) == [(period, "AB", 12345600, 12345699), (period, "ZZ", 0, 999)]
    added = current["items"][0]
    assert (added["used_count"], added["remaining"], added["status_label"]) == (0, 100, "使用中")
    # 重送同一段不會多一段
    assert o.post(f"{EINV}/tracks", good).status_code == 200
    assert len(_listing(o, period)["items"]) == 2

    # 加值中心沒有列出的舊快照標記為 absent，不再顯示（字軌不能刪除）
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO einvoice_track (company_id, period, track, start_no, end_no) "
                "VALUES (:c, :p, 'QQ', 0, 49)"
            ),
            {"c": company, "p": period},
        )
    assert len(_listing(o, period)["items"]) == 3
    assert o.post(f"{EINV}/tracks/sync", {"period": period}).status_code == 200
    assert len(_listing(o, period)["items"]) == 2
    [stale] = o.rows("SELECT provider_status FROM einvoice_track WHERE track = 'QQ'")
    assert stale["provider_status"] == "absent"

    assert error(o.post(f"{EINV}/tracks/sync", {"period": "11511"})) == (422, "payload_invalid")
    assert error(o.get(f"{EINV}/tracks?period=abc")) == (422, "query_invalid")


def test_remaining_low_and_estimate(einv_owner: EinvUser, prod_engine: Engine):
    o = einv_owner
    company = o.ready_einvoice()
    period = _current_period()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO einvoice_track (company_id, period, track, start_no, end_no, "
                "provider_status, used_count) VALUES (:c, :p, 'AB', 10000000, 10000999, "
                "'in_use', 910)"
            ),
            {"c": company, "p": period},
        )
    listing = _listing(o, period)
    [item] = listing["items"]
    assert (item["remaining"], item["low"], item["estimated_run_out"]) == (90, True, None)
    assert [w["code"] for w in listing["warnings"]] == ["track_low"]

    # 最近 14 天開了 140 張（每天 10 張）；14 天以前的、撤回的與外部登錄的不算
    insert = text(
        "INSERT INTO einvoice (id, company_id, origin, provider, kind, tax_type, status, "
        "number, period, issued_at, external_kind) SELECT gen_random_uuid(), :c, :origin, "
        "'simulated', 'b2c', '1', :status, 'AB' || lpad((:base + n)::text, 8, '0'), :p, "
        "now() - (n * interval '2 hours') - :age * interval '1 day', "
        # 外部登錄的發票一定有原本的發票種類（Task 10 migration 000307 的檢查）
        "CASE WHEN :origin = 'external' THEN 'e_invoice' END "
        "FROM generate_series(0, :count - 1) AS n"
    )
    with prod_engine.begin() as conn:
        for origin, status, base, age, count in (
            ("system", "issued", 0, 0, 140),
            ("system", "issued", 1000, 15, 50),
            ("system", "withdrawn", 2000, 0, 30),
            ("external", "registered", 3000, 0, 30),
        ):
            conn.execute(
                insert,
                {
                    "c": company,
                    "origin": origin,
                    "status": status,
                    "base": base,
                    "age": age,
                    "count": count,
                    "p": period,
                },
            )
    [item] = _listing(o, period)["items"]
    today = taipei_date(clock.utcnow())
    assert item["remaining"] == 90
    assert item["low"] is True
    run_out = today + timedelta(days=9)
    if run_out <= period_range(period)[1]:
        assert item["estimated_run_out"] == run_out.isoformat()
        assert item["enough_for_period"] is False
    else:  # 期末前 9 天內執行：晚於期末的預估不給日期
        assert (item["estimated_run_out"], item["enough_for_period"]) == (None, True)


def test_period_stat_rules():
    """整期計算：只算使用中（或沒有狀態）的字軌；下一期從期初起算；期別結束後沒有預估；
    預估晚於期末時為 null 並標示夠用到期末（修正回合 1 I-1、M-1）。"""

    def row(start: int, end: int, used: int, status: str | None = "in_use") -> EinvoiceTrackRow:
        return EinvoiceTrackRow(
            period="11512", track="AB", start_no=start, end_no=end, used_count=used,
            provider_status=status,
        )  # fmt: skip

    nov18 = date(2026, 11, 18)
    not_usable = [
        row(1000, 1999, 0, status)
        for status in ("disabled", "authorized", "not_enabled", "paused", "pending_review")
    ]
    rows = [row(0, 499, 480), row(500, 999, 0, None), *not_usable]
    stat = tracks.period_stat("11512", rows, 140, nov18)
    assert (stat.total, stat.remaining, stat.low, stat.not_set) == (1000, 520, False, 2)
    # 520 張、每天 10 張 → 1/9 才用完，晚於 12/31 期末
    assert (stat.estimated_run_out, stat.enough_for_period) == (None, True)
    assert tracks.run_out_label(stat) == "依最近 14 天的開立量，目前的字軌夠用到期末"
    soon = tracks.period_stat("11512", [row(0, 999, 600)], 140, nov18)
    assert (soon.estimated_run_out, soon.enough_for_period) == (date(2026, 12, 28), False)
    assert tracks.run_out_label(soon) == "依最近 14 天的開立量，預估 12 月 28 日用完"
    future = tracks.period_stat("11602", [row(0, 999, 600)], 140, nov18)
    assert future.estimated_run_out == date(2027, 1, 1) + timedelta(days=40)
    assert tracks.period_stat("11602", [row(0, 999, 0)], 140, nov18).enough_for_period is True
    past = tracks.period_stat("11510", [row(0, 999, 0)], 140, nov18)
    assert (past.estimated_run_out, past.enough_for_period) == (None, False)
    assert tracks.period_stat("11512", [row(0, 999, 0)], 0, nov18).low is False
    # 只有大平台授權、還沒設定的：沒有可用張數
    only_authorized = tracks.period_stat("11512", [row(0, 999, 0, "authorized")], 140, nov18)
    assert (only_authorized.total, only_authorized.estimated_run_out) == (0, None)


@pytest.fixture
def ecpay_stub(prod_settings: Settings) -> Iterator[EcpayStub]:
    """正式模式的字軌改由綠界轉接器（替身）回答。"""
    stub = EcpayStub()
    stub.default_tracks = False
    http.set_transport_for_tests(stub.transport())

    def provider(_company_id: object, environment: str) -> EcpayProvider:
        return EcpayProvider(
            prod_settings,
            environment=environment,  # type: ignore[arg-type]
            merchant_id=STUB_MERCHANT_ID,
            hash_key=SecretStr(STUB_HASH_KEY),
            hash_iv=SecretStr(STUB_HASH_IV),
        )

    with factory.override(provider):
        yield stub
    http.set_transport_for_tests(None)


def _step(o: EinvUser, key: str) -> bool:
    [step] = [s for s in o.einv_settings()["steps"] if s["key"] == key]
    return bool(step["done"])


def test_ecpay_authorized_only_is_not_usable(einv_owner: EinvUser, ecpay_stub: EcpayStub):
    """只在大平台授權給綠界、還沒在綠界設定字軌：不算有字軌，精靈的字軌步驟不算完成。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    period = _current_period()
    ecpay_stub.add_gov_allocation(period, "AB", 12345600, 12345699)
    assert o.post(f"{EINV}/tracks/sync", {}).status_code == 200
    listing = _listing(o, period)
    [item] = listing["items"]
    assert (item["status"], item["usable"], item["remaining"]) == ("authorized", False, 100)
    assert [w["code"] for w in listing["warnings"]] == ["track_missing", "track_not_set"]
    not_set = listing["warnings"][1]["label"]
    assert "財政部已配號，尚未在加值中心設定／啟用" in not_set
    assert _step(o, "tracks") is False

    # 在系統內新增（綠界新增後啟用）→ 使用中，步驟完成
    res = o.post(
        f"{EINV}/tracks",
        {"period": period, "track": "AB", "start_no": 12345600, "end_no": 12345699},
    )
    assert res.status_code == 200, res.text
    listing = _listing(o, period)
    assert [(i["status"], i["usable"]) for i in listing["items"]] == [("in_use", True)]
    assert listing["warnings"] == []
    assert _step(o, "tracks") is True


def test_ecpay_low_counts_only_enabled_range(einv_owner: EinvUser, ecpay_stub: EcpayStub):
    """大平台配 1,000 張、只在綠界設定並啟用前 50 張且用掉 46 張（剩 4 張，少於一成）：號碼不足
    要提醒；沒設定的 950 張不算。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    period = _current_period()
    ecpay_stub.add_gov_allocation(period, "AB", 12345000, 12345999)
    ecpay_stub.add_track_setting(period, "AB", 12345000, 12345049, used=46)
    assert o.post(f"{EINV}/tracks/sync", {}).status_code == 200
    listing = _listing(o, period)
    by_start = {i["start_no"]: i for i in listing["items"]}
    assert (by_start[12345000]["status"], by_start[12345000]["remaining"]) == ("in_use", 4)
    assert by_start[12345050]["status"] == "authorized"
    assert all(i["low"] for i in listing["items"])
    assert [w["code"] for w in listing["warnings"]] == ["track_low", "track_not_set"]
    assert "只剩 4 張" in listing["warnings"][0]["label"]
    assert _step(o, "tracks") is True
