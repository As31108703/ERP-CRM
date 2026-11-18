"""人工確認沒有確定結果的折讓（Task 7，承接 Task 5 的 `allowance_unconfirmed`、
`allowance_void_unconfirmed`）：確認已開立（填加值中心的折讓單號與日期）或確認沒有開出；確認已作廢
或沒有作廢。都要原因、寫稽核，權限是 `einvoice:void`。"""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.base import ProviderError, ProviderRef, ProviderStatus
from src.modules.einvoice.providers.simulated import SimulatedProvider
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import add_member
from tests.prod_helpers import error

NOV20 = datetime(2026, 11, 20, 10, 0, tzinfo=TAIPEI).astimezone(UTC)


def _no_answer(self: SimulatedProvider, req: Any) -> Any:
    raise ProviderError("ambiguous", "TIMEOUT", "連線逾時，沒有收到回應")


def _cannot_query(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
    raise ProviderError("unsupported", "allowance_query_unavailable", "沒有折讓單號")


def _unconfirmed(o: EinvUser, monkeypatch: pytest.MonkeyPatch, total: int) -> tuple[Any, str]:
    """開一張發票，折讓送出沒有回應、又查不到 → `allowance_unconfirmed`。回傳（發票, 折讓 id）。"""
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    inv = o.invoice_of(rid)
    with monkeypatch.context() as m:
        m.setattr(SimulatedProvider, "allowance", _no_answer)
        m.setattr(SimulatedProvider, "query", _cannot_query)
        res = o.manual_allowance(inv["id"], total)
        assert res.status_code == 200, res.text
        allowance_id = res.json()["result"]
        o.run_jobs("einvoice.allowance")
        o.make_due()
        o.run_jobs("einvoice.allowance")
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["needs_query"], row["last_error_code"]) == (
        "rejected",
        True,
        "allowance_unconfirmed",
    )
    return inv, allowance_id


def _resolve(o: EinvUser, allowance_id: str, body: dict[str, Any], verb: str = "resolve") -> Any:
    version = o.allowance_row(allowance_id)["row_version"]
    return o.post(f"{EINV}/allowances/{allowance_id}/{verb}", body, record_version=version)


def _detail_allowance(o: EinvUser, invoice_id: Any, allowance_id: str) -> dict[str, Any]:
    detail = o.ok(o.get(f"{EINV}/invoices/{invoice_id}"))
    [found] = [a for a in detail["allowances"] if a["id"] == allowance_id]
    return found


def test_resolve_unconfirmed_as_issued(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    o = einv_owner
    PinnedClock(monkeypatch, NOV20)
    o.login()
    company = o.ready_einvoice()
    inv, allowance_id = _unconfirmed(o, monkeypatch, 300)
    seen = _detail_allowance(o, inv["id"], allowance_id)
    assert seen["actions"] == {
        "void": False,
        "resolve_issue": True,
        "resolve_void": False,
        "retry_void": False,
    }
    assert seen["last_error"]["code"] == "allowance_unconfirmed"

    # 業務沒有權限
    sales = EinvUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert (
        _resolve(sales, allowance_id, {"outcome": "not_issued", "reason": "x"}).status_code == 403
    )
    assert _detail_allowance(sales, inv["id"], allowance_id)["actions"]["resolve_issue"] is False
    # 原因、結果、單號與日期都要檢查
    assert error(_resolve(o, allowance_id, {"outcome": "issued"})) == (422, "reason_required")
    assert error(_resolve(o, allowance_id, {"outcome": "maybe", "reason": "查過"})) == (
        422,
        "payload_invalid",
    )
    body = {"outcome": "issued", "reason": "綠界後台有這張", "issued_on": "2026-11-20"}
    assert error(_resolve(o, allowance_id, body)) == (422, "payload_invalid")
    future = {**body, "provider_allowance_no": "2026112000000001", "issued_on": "2026-11-21"}
    assert error(_resolve(o, allowance_id, future)) == (422, "payload_invalid")
    res = _resolve(o, allowance_id, {**body, "provider_allowance_no": "2026112000000001"})
    assert res.status_code == 200, res.text
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["needs_query"], row["last_error_code"]) == ("issued", False, None)
    assert row["provider_allowance_no"] == "2026112000000001" and row["period"] == "11512"
    [event] = o.events_of("allowance.issued")
    assert event["payload"]["issued_on"] == "2026-11-20"
    [audit] = o.rows("SELECT * FROM audit_log WHERE event = 'einvoice.allowance.resolve'")
    assert audit["target_id"] == allowance_id
    assert audit["changes"]["reason"] == "綠界後台有這張"
    assert audit["changes"]["outcome"] == "issued"
    # 已確認的不能再確認
    again = {"outcome": "not_issued", "reason": "再按一次"}
    assert error(_resolve(o, allowance_id, again)) == (409, "allowance_status")


def test_resolve_unconfirmed_as_not_issued(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    inv, allowance_id = _unconfirmed(o, monkeypatch, 300)
    detail = o.ok(o.get(f"{EINV}/invoices/{inv['id']}"))
    assert detail["actions"]["allowance"]["remaining"] == 750  # 還沒確認前仍計入
    res = _resolve(o, allowance_id, {"outcome": "not_issued", "reason": "綠界後台沒有"})
    assert res.status_code == 200, res.text
    row = o.allowance_row(allowance_id)
    assert (row["status"], row["needs_query"], row["last_error_code"]) == (
        "rejected",
        False,
        "allowance_not_issued",
    )
    detail = o.ok(o.get(f"{EINV}/invoices/{inv['id']}"))
    assert detail["actions"]["allowance"]["remaining"] == 1050  # 不再計入已折讓金額
    assert o.events_of("allowance.issued") == []


def test_resolve_void_unconfirmed(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    PinnedClock(monkeypatch, NOV20)
    o.login()
    o.ready_einvoice()
    _shipment, rid = o.sell([105000])
    o.run_jobs()
    inv = o.invoice_of(rid)
    ids = []
    for total in (210, 105):
        res = o.manual_allowance(inv["id"], total)
        assert res.status_code == 200, res.text
        ids.append(res.json()["result"])
    o.run_jobs()
    with monkeypatch.context() as m:
        m.setattr(SimulatedProvider, "void_allowance", _no_answer)
        m.setattr(SimulatedProvider, "query", _cannot_query)
        for allowance_id in ids:
            assert o.void_allowance(allowance_id).status_code == 200
        o.run_jobs("einvoice.void_allowance")
        o.make_due()
        o.run_jobs("einvoice.void_allowance")
    first, second = ids
    for allowance_id in ids:
        row = o.allowance_row(allowance_id)
        assert (row["status"], row["last_error_code"]) == ("issued", "allowance_void_unconfirmed")
        seen = _detail_allowance(o, inv["id"], allowance_id)
        assert seen["actions"] == {
            "void": False,
            "resolve_issue": False,
            "resolve_void": True,
            "retry_void": False,
        }
    # 確認已作廢
    body = {"outcome": "voided", "reason": "綠界後台已作廢"}
    assert error(_resolve(o, first, body, "resolve-void")) == (422, "payload_invalid")
    res = _resolve(o, first, {**body, "voided_on": "2026-11-20"}, "resolve-void")
    assert res.status_code == 200, res.text
    row = o.allowance_row(first)
    assert (row["status"], row["last_error_code"]) == ("voided", None)
    [event] = o.events_of("allowance.voided")
    assert event["payload"]["allowance_id"] == first and str(event["occurred_on"]) == "2026-11-20"
    # 確認沒有作廢：回到已開立，可以再作廢一次
    res = _resolve(o, second, {"outcome": "not_voided", "reason": "還沒作廢"}, "resolve-void")
    assert res.status_code == 200, res.text
    row = o.allowance_row(second)
    assert (row["status"], row["last_error_code"]) == ("issued", None)
    assert _detail_allowance(o, inv["id"], second)["actions"]["void"] is True
    assert error(_resolve(o, second, {"outcome": "not_voided", "reason": "x"}, "resolve-void")) == (
        409,
        "allowance_status",
    )
    assert o.void_allowance(second).status_code == 200
    o.run_jobs()
    assert o.allowance_row(second)["status"] == "voided"


def test_resolve_date_bounds(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """修正回合 1 M-6：日期不能早於折讓建立（作廢則是送出作廢）的那天，也不能落在已結帳的月份或
    已申報的營業稅期。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, NOV20)
    o.login()
    o.ready_einvoice()
    _inv, allowance_id = _unconfirmed(o, monkeypatch, 300)
    base = {"outcome": "issued", "reason": "後台有", "provider_allowance_no": "A1"}
    early = _resolve(o, allowance_id, {**base, "issued_on": "2026-11-19"})
    assert error(early) == (422, "payload_invalid")
    assert "折讓單建立" in early.json()["error"]["message"]
    clk.set(datetime(2026, 12, 6, 10, 0, tzinfo=TAIPEI).astimezone(UTC), o)
    o.lock_period("202611")
    res = _resolve(o, allowance_id, {**base, "issued_on": "2026-11-25"})
    assert error(res) == (409, "period_locked")
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_on, filed_at, created_at, updated_at) VALUES (:c, '11512', 'bimonthly',"
                " 'filed', '{}', '2026-12-05', now(), now(), now())"
            ),
            {"c": o.company_id},
        )
    res = _resolve(o, allowance_id, {**base, "issued_on": "2026-12-01"})
    assert error(res) == (409, "vat_period_filed")
    assert o.allowance_row(allowance_id)["status"] == "rejected"
