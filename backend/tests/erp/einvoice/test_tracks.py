"""字軌（Task 9）：新增字軌區間的檢查、同步、剩餘號碼、號碼不足與預估用完日期。"""

from datetime import timedelta

from sqlalchemy import Engine, text

from src.core import clock
from src.modules.einvoice import tracks
from src.modules.einvoice.periods import invoice_period, next_period, taipei_date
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
        "number, period, issued_at) SELECT gen_random_uuid(), :c, :origin, 'simulated', 'b2c', "
        "'1', :status, 'AB' || lpad((:base + n)::text, 8, '0'), :p, "
        "now() - (n * interval '2 hours') - :age * interval '1 day' "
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
    assert item["estimated_run_out"] == (today + timedelta(days=9)).isoformat()


def test_period_stat_rules():
    """整期計算：停用的不算；下一期從期初起算；期別結束後沒有預估。"""
    from datetime import date

    from src.modules.einvoice.entity import EinvoiceTrackRow

    def row(start: int, end: int, used: int, status: str | None = "in_use") -> EinvoiceTrackRow:
        return EinvoiceTrackRow(
            period="11512", track="AB", start_no=start, end_no=end, used_count=used,
            provider_status=status,
        )  # fmt: skip

    rows = [row(0, 499, 480), row(500, 999, 0), row(1000, 1999, 0, "disabled")]
    stat = tracks.period_stat("11512", rows, 140, date(2026, 11, 18))
    assert (stat.total, stat.remaining, stat.low) == (1000, 520, False)
    assert stat.estimated_run_out == date(2026, 11, 18) + timedelta(days=52)
    future = tracks.period_stat("11602", [row(0, 999, 0)], 140, date(2026, 11, 18))
    assert future.estimated_run_out == date(2027, 1, 1) + timedelta(days=100)
    past = tracks.period_stat("11510", [row(0, 999, 0)], 140, date(2026, 11, 18))
    assert past.estimated_run_out is None
    assert tracks.period_stat("11512", [row(0, 999, 0)], 0, date(2026, 11, 18)).low is False
