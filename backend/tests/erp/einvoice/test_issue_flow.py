"""發票的送出工作（Task 3）：開立與回呼、沒收到回應或當掉後先查詢、退避重試、退回、重複號碼、
工作 payload 與事件日期、系統命令的 key。"""

import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice import issuing
from src.modules.einvoice.providers import simulated
from src.modules.einvoice.providers.base import (
    IssueRequest,
    IssueResult,
    ProviderError,
    ProviderRef,
    ProviderStatus,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.platform import jobs
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import SHIPMENTS, erp_ctx
from tests.prod_helpers import error

CARRIER = "/ABC1234"
_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,100}", re.ASCII)


def _provider_invoices(company_id: str) -> list[str]:
    """模擬加值中心記下的這家公司的 RelateNumber。"""
    with simulated._LOCK:
        return [rn for (cid, rn) in simulated._STATE.invoices if cid == uuid.UUID(company_id)]


def _dump(rows: list[dict]) -> str:
    return json.dumps(rows, ensure_ascii=False, default=str)


def test_sale_request_issues_and_calls_back(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["number"], inv["kind"]) == ("issued", "ZZ00000000", "b2c")
    assert (inv["total_amount"], inv["sales_amount"], inv["tax_amount"]) == (10500, 10500, 0)
    assert (inv["taxable_net"], inv["taxable_tax"]) == (10000, 500)
    assert inv["needs_query"] is False and inv["attempts"] == 1
    assert inv["carrier_type"] == "3J0002" and CARRIER not in inv["carrier_id_enc"]
    assert inv["period"] is not None and inv["void_deadline_at"] is not None
    [event] = o.events_of("invoice.issued")
    assert (event["doc_kind"], event["doc_no"], event["actor_kind"]) == (
        "einvoice",
        "ZZ00000000",
        "system",
    )
    payload = event["payload"]
    assert (payload["number"], payload["net"], payload["tax"], payload["total_amount"]) == (
        "ZZ00000000",
        10000,
        500,
        10500,
    )
    assert payload["request_id"] == rid and payload["source_kind"] == "shipment"
    assert CARRIER not in json.dumps(payload, ensure_ascii=False)
    doc = o.doc(SHIPMENTS, shipment)
    assert doc["invoice_no"] == "ZZ00000000"
    [request] = o.rows("SELECT status, invoice_no FROM evt_invoice_request WHERE id = :r", r=rid)
    assert (request["status"], request["invoice_no"]) == ("done", "ZZ00000000")
    [audit] = o.rows("SELECT actor_kind FROM audit_log WHERE event = 'sales.invoice_issued'")
    assert audit["actor_kind"] == "system"
    begin = o.rows("SELECT actor_kind FROM audit_log WHERE event = 'einvoice.job.issue'")
    assert begin and all(a["actor_kind"] == "system" for a in begin)
    # 載具號碼不出現在工作、稽核、收據與事件
    for table in ("bg_job", "audit_log", "receipt", "evt_business_event"):
        assert CARRIER not in _dump(o.rows(f"SELECT * FROM {table}")), table


def test_ambiguous_then_query_no_duplicate(einv_owner: EinvUser):
    """Review Focus 1：送出後沒收到回應 → 維持 issuing、needs_query；下一次先查詢，查到就記下。"""
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id="/SIMFAIL")
    assert o.run_jobs("einvoice.issue") == 1
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"], inv["number"]) == ("issuing", True, None)
    assert inv["last_error_code"] == "SIM_TIMEOUT"
    assert "/SIMFAIL" not in (inv["last_error_message"] or "")
    [job] = o.jobs_of("einvoice.issue")
    assert job["status"] == "failed" and "/SIMFAIL" not in (job["last_error"] or "")
    o.make_due()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"]) == ("issued", False)
    relate = issuing.relate_number(uuid.UUID(str(inv["id"])))
    assert _provider_invoices(company) == [relate]
    with simulated._LOCK:
        recorded = simulated._STATE.invoices[(uuid.UUID(company), relate)]
    assert inv["number"] == recorded.number
    assert len(o.events_of("invoice.issued")) == 1
    # 查詢不算一次送出
    assert inv["attempts"] == 1


def test_crash_after_provider_call_recovers(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """Review Focus 1：加值中心開好了，但記錄結果前當掉 → 下一次先查詢、記為 issued，只開一張。"""
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, rid = o.sell()
    real = issuing.finish
    calls: list[int] = []

    def crash_once(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("工作程序當掉")
        return real(*args, **kwargs)

    monkeypatch.setattr(issuing, "finish", crash_once)
    o.run_jobs("einvoice.issue")
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"]) == ("issuing", True)
    assert len(_provider_invoices(company)) == 1
    o.make_due()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["number"]) == ("issued", "ZZ00000000")
    assert _provider_invoices(company) == [issuing.relate_number(uuid.UUID(str(inv["id"])))]
    assert len(o.events_of("invoice.issued")) == 1


def test_retryable_backoff_keeps_queued(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    seen: list[str] = []

    def unreachable(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        assert req.carrier_id is not None
        seen.append(req.carrier_id.get_secret_value())
        raise ProviderError(
            "retryable",
            "NET",
            f"連線逾時，請稍後再試（載具 {req.carrier_id.get_secret_value()} password=hunter22）",
        )

    monkeypatch.setattr(SimulatedProvider, "issue", unreachable)
    pinned = clock.utcnow() + timedelta(seconds=5)
    monkeypatch.setattr(clock, "utcnow", lambda: pinned)
    o.run_jobs()
    assert seen == [CARRIER]
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["attempts"], inv["needs_query"]) == ("queued", 1, False)
    assert inv["last_error_code"] == "NET"
    message = inv["last_error_message"]
    assert CARRIER not in message and "hunter22" not in message and "***" in message
    [job] = o.jobs_of("einvoice.issue")
    assert job["status"] == "failed"
    assert job["run_after"] == pinned + timedelta(minutes=1)
    assert CARRIER not in (job["last_error"] or "")


def test_rejected_shows_plain_message(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell(buyer_tax_id="00000000")
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["kind"], inv["needs_query"]) == ("rejected", "b2b", False)
    assert inv["last_error_code"] == "SIM_TAX_ID"
    assert inv["last_error_message"] == (
        "模擬情境：買方統編 00000000 被加值中心退回。請修改統編再重送。"
    )
    assert o.events_of("invoice.issued") == []
    [job] = o.jobs_of("einvoice.issue")
    assert job["status"] == "done"


def test_duplicate_number_guard(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    o.ready_einvoice()
    _first, rid1 = o.sell()
    o.run_jobs()
    assert o.invoice_of(rid1)["number"] == "ZZ00000000"

    def same_number(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        return IssueResult("ZZ00000000", "1234", clock.utcnow())

    monkeypatch.setattr(SimulatedProvider, "issue", same_number)
    _second, rid2 = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid2)
    assert inv["number"] is None and inv["random_number"] is None
    assert (inv["status"], inv["last_error_code"]) == ("rejected", "duplicate_number")
    assert "ZZ00000000" in inv["last_error_message"]
    assert len(o.events_of("invoice.issued")) == 1


def test_job_payload_has_no_secrets(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    [job] = o.jobs_of("einvoice.issue")
    assert set(job["payload"]) == {"company_id", "invoice_id", "generation"}
    assert job["payload"]["generation"] == 1
    assert job["dedup_key"] == f"einvoice.issue:{job['payload']['invoice_id']}:1"
    o.run_jobs()
    [callback] = o.jobs_of("einvoice.callback")
    assert set(callback["payload"]) == {
        "company_id",
        "request_id",
        "op",
        "number",
        "date",
        "result",
    }
    assert CARRIER not in _dump(o.jobs_of("einvoice.issue") + o.jobs_of("einvoice.callback"))


def test_event_occurred_on_is_doc_date(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """開立時間 2027-01-01 00:30（臺灣），UTC 還是 2026-12-31：事件日期是臺灣的開立日。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell()
    pinned = datetime(2026, 12, 31, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(clock, "utcnow", lambda: pinned)
    o.run_jobs("einvoice.issue")
    [event] = o.events_of("invoice.issued")
    assert event["occurred_on"] == date(2027, 1, 1)
    assert event["payload"]["issued_on"] == "2027-01-01"
    inv = o.invoice_of(rid)
    assert inv["period"] == "11602"
    [callback] = o.jobs_of("einvoice.callback")
    assert callback["payload"]["date"] == "2027-01-01"


def test_system_keys_valid():
    invoice_id = uuid.uuid4()
    keys = [
        issuing.issue_key(invoice_id, gen, attempt, step)
        for gen in (1, 999)
        for attempt in range(1, 49)
        for step in ("begin", "result")
    ]
    keys += [
        issuing.callback_key(op, 2**63 - 1, "ZZ99999999") for op in ("issued", "voided", "adjusted")
    ]
    keys.append(f"{issuing.QUERY_KIND}:{invoice_id}:stored")
    longest = issuing.issue_key(invoice_id, 999, 48, "begin")
    assert longest in keys and len(longest) <= 100
    for key in keys:
        assert _KEY_RE.fullmatch(key), key
        assert len(key) <= 100, key


def test_query_job_marks_stored(einv_owner: EinvUser, prod_engine: Engine):
    """`einvoice.query`：加值中心已上傳大平台時記為 `stored`（模擬平台第二次查詢才上傳）。"""
    o = einv_owner
    company = o.ready_einvoice()
    _shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    payload = {"company_id": company, "invoice_id": str(inv["id"])}
    for expected in ("issued", "stored"):
        with Session(prod_engine) as db:
            jobs.insert_job(db, "einvoice.query", payload, company_id=uuid.UUID(company))
            db.commit()
        o.run_jobs("einvoice.query")
        assert o.invoice_of(rid)["status"] == expected
    assert o.invoice_of(rid)["stored_at"] is not None


def test_maybe_issued_invoice_recovers_and_refuses_withdraw(
    einv_owner: EinvUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """審查 I-1：加值中心開出了、但號碼與另一張重複 → rejected 且 needs_query；這張不能撤回；
    人工改回 queued 重新排入後先查詢，記為 issued，加值中心只有一張。"""
    o = einv_owner
    company = o.ready_einvoice()
    o.sell()
    o.run_jobs()
    real_issue = SimulatedProvider.issue

    def taken_number(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        real_issue(self, req)
        return IssueResult("ZZ00000000", "1234", clock.utcnow())

    monkeypatch.setattr(SimulatedProvider, "issue", taken_number)
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["last_error_code"], inv["needs_query"]) == (
        "rejected",
        "duplicate_number",
        True,
    )
    res = o.verb(SHIPMENTS, shipment, "void", {"reason": "客戶取消"})
    assert error(res) == (409, "invoice_in_progress")
    assert o.invoice_of(rid)["status"] == "rejected"
    monkeypatch.setattr(SimulatedProvider, "issue", real_issue)
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        row = issuing.lock_invoice(ctx, inv["id"])
        assert row is not None
        row.status = "queued"
        issuing.touch(ctx, row)
        issuing.enqueue_issue(ctx, row)
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["number"], inv["needs_query"]) == ("issued", "ZZ00000001", False)
    assert inv["attempts"] == 1
    relate = issuing.relate_number(uuid.UUID(str(inv["id"])))
    assert _provider_invoices(company).count(relate) == 1
    assert len(o.events_of("invoice.issued")) == 2


def test_retryable_on_query_path_keeps_needs_query(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """審查 m-2：先前送出沒有確定結果、這次查不到而送出又 retryable → 仍要先查詢。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id="/SIMFAIL")
    o.run_jobs("einvoice.issue")
    assert o.invoice_of(rid)["needs_query"] is True

    def not_found(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        return ProviderStatus(found=False)

    def unreachable(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        raise ProviderError("retryable", "NET", "連線逾時，請稍後再試")

    monkeypatch.setattr(SimulatedProvider, "query", not_found)
    monkeypatch.setattr(SimulatedProvider, "issue", unreachable)
    o.make_due()
    o.run_jobs("einvoice.issue")
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"], inv["last_error_code"]) == ("queued", True, "NET")


def test_provider_unavailable_leaves_invoice_unsent(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """SP4 最終審查 M-2：加值中心在開始段之前取得；金鑰解不開時工作退避重試，發票維持 queued、
    不算送出、不標成「可能已送出」，之後照常開立。作廢工作相同。"""
    from src.core.problem import Problem
    from src.modules.einvoice.providers import factory

    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell()
    real = factory.get_provider

    def unreadable(*_a: object, **_k: object) -> object:
        raise Problem(409, "credential_unreadable", "金鑰無法解開")

    monkeypatch.setattr(factory, "get_provider", unreadable)
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["attempts"], inv["needs_query"]) == ("queued", 0, False)
    [job] = o.jobs_of("einvoice.issue")
    assert job["status"] == "failed" and job["last_error"]
    monkeypatch.setattr(factory, "get_provider", real)
    o.make_due()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["attempts"]) == ("issued", 1)
