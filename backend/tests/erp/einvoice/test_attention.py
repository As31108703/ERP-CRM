"""「需要處理」清單、存證確認與記帳士的「發票異常」計數（Task 13）。"""

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.einvoice import reconcile
from src.modules.einvoice.periods import TAIPEI
from src.modules.einvoice.providers.base import (
    IssueRequest,
    IssueResult,
    ProviderError,
    ProviderRef,
    ProviderStatus,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider
from src.modules.erp.accounting import api as acc_api
from src.platform import jobs
from tests.erp.einvoice.helpers import EINV, EinvUser, PinnedClock
from tests.erp.helpers import SHIPMENTS, add_member
from tests.prod_helpers import TAX_IDS, error


def tpe(y: int, m: int, d: int, h: int = 10, minute: int = 0, s: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, s, tzinfo=TAIPEI).astimezone(UTC)


def attention(o: EinvUser) -> dict:
    res = o.get(f"{EINV}/attention")
    assert res.status_code == 200, res.text
    return res.json()


def codes_of(data: dict, invoice_id: object) -> list[str]:
    return [i["code"] for i in data["items"] if i["invoice_id"] == str(invoice_id)]


def sweep(o: EinvUser) -> None:
    """排程器排入存證確認的掃描（每次一筆，不帶 dedup_key），再執行背景工作。"""
    with Session(o.engine) as db:
        jobs.insert_job(db, reconcile.SWEEP_KIND, {}, company_id=None)
        db.commit()
    o.run_jobs()


def test_codes_and_countdown(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """情境 7：加值中心連不上 → 第一次失敗就列「送出失敗」（SP6 使用者決定，原本要 4 次以上），
    帶『重試』動作；距存證期限不到 24 小時另列一項；同一張只算一次；恢復後按重試 → 項目消失。
    時間依裁定 R-23b 固定在 11/7 04:00（離期限 19 小時 59 分）。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    original = SimulatedProvider.issue
    down = {"on": True}
    calls = {"n": 0}

    def flaky(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        calls["n"] += 1
        if down["on"]:
            raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")
        return original(self, req)

    monkeypatch.setattr(SimulatedProvider, "issue", flaky)
    _shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert inv["status"] == "queued" and inv["attempts"] == 1
    # 第一次失敗就列出，並帶重試動作
    data = attention(o)
    assert codes_of(data, inv["id"]) == ["send_failed"]
    [item] = data["items"]
    assert item["title"] == "送出加值中心失敗：加值中心暫時無法連線"
    assert item["next_step"] == "系統會自動重試，你也可以按『重試』立刻重新送出"
    assert item["actions"] == {"retry_issue": True}
    assert data["count"] == 1

    clk.set(tpe(2026, 11, 7, 4), o)
    with o.engine.begin() as conn:
        conn.execute(text("UPDATE einvoice SET attempts = 4 WHERE id = :i"), {"i": inv["id"]})
    data = attention(o)
    assert sorted(codes_of(data, inv["id"])) == ["deadline_near", "send_failed"]
    near = next(i for i in data["items"] if i["code"] == "deadline_near")
    assert datetime.fromisoformat(near["deadline_at"]) == datetime(
        2026, 11, 7, 23, 59, 59, tzinfo=TAIPEI
    )
    assert near["title"] and near["next_step"] and near["source_doc_no"]
    retry = next(i for i in data["items"] if i["code"] == "send_failed")
    assert retry["title"].startswith("已經送出 4 次仍然失敗：加值中心暫時無法連線")
    assert data["count"] == 1
    summary = o.ok(o.get(f"{EINV}/summary"))
    assert summary["status"] == "live" and summary["attention_count"] == 1
    assert (summary["current_period"], summary["held_count"]) == ("11512", 0)

    down["on"] = False
    fresh = o.invoice(inv["id"])
    path = f"{EINV}/invoices/{inv['id']}/retry"
    key = f"retry-{uuid.uuid4().hex}"
    res = o.post(path, {}, record_version=fresh["row_version"], key=key)
    assert res.status_code == 200, res.text
    # 排入後、工作執行前：錯誤已清掉，清單不再列出、明細也不能再按重試（M-2）
    assert "send_failed" not in codes_of(attention(o), inv["id"])
    assert o.ok(o.get(f"{EINV}/invoices/{inv['id']}"))["actions"]["retry"] is False
    # 同一把冪等鍵重送：回放結果，不再排入
    again = o.post(path, {}, record_version=fresh["row_version"], key=key)
    assert again.status_code == 200, again.text
    # 舊版本號再按一次（例如雙擊、兩個分頁）：版本不符，不會重複排入
    assert error(o.post(path, {}, record_version=fresh["row_version"]))[0] == 409
    before = calls["n"]
    o.run_jobs()
    assert o.invoice(inv["id"])["status"] == "issued"
    assert calls["n"] == before + 1  # 只送出一次
    assert len(o.rows("SELECT id FROM einvoice WHERE id = :i", i=inv["id"])) == 1
    data = attention(o)
    assert codes_of(data, inv["id"]) == [] and data["count"] == 0


def test_send_failed_next_step_matches_action(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """只有真的能按『重試』時下一步才這樣寫（M-1）：送出結果不確定、正在查詢的不帶動作並說明會先
    查詢；暫停中的不列（恢復後才會送出，列在暫停送出那一項）。"""
    o = einv_owner
    o.login()
    o.ready_einvoice()

    def down(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    monkeypatch.setattr(SimulatedProvider, "issue", down)
    _shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    [item] = [i for i in attention(o)["items"] if i["code"] == "send_failed"]
    assert item["actions"] == {"retry_issue": True}
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE einvoice SET status = 'issuing', needs_query = true WHERE id = :i"),
            {"i": inv["id"]},
        )
    [item] = [i for i in attention(o)["items"] if i["code"] == "send_failed"]
    assert item["actions"] == {}
    assert "按『重試』" not in item["next_step"]
    assert item["next_step"].startswith("上一次送出沒有確定結果，系統會先向加值中心查詢")
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE einvoice SET status = 'queued', needs_query = false, "
                "held_reason = 'suspended' WHERE id = :i"
            ),
            {"i": inv["id"]},
        )
    assert "send_failed" not in codes_of(attention(o), inv["id"])


def test_send_failed_retry_permission(
    einv_owner: EinvUser, erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """沒有開立權限的角色看得到項目，但 `retry_issue` 是 false，直接呼叫 403。"""
    o = einv_owner
    o.login()
    company = o.ready_einvoice()

    def down(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    monkeypatch.setattr(SimulatedProvider, "issue", down)
    _shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    viewer = EinvUser(erp_app.app, prod_engine, "viewer-retry@example.com")
    add_member(prod_engine, viewer, company, "warehouse")
    [item] = [i for i in attention(viewer)["items"] if i["code"] == "send_failed"]
    assert item["actions"] == {"retry_issue": False}
    [mine] = [i for i in attention(o)["items"] if i["code"] == "send_failed"]
    assert mine["actions"] == {"retry_issue": True}
    fresh = o.invoice(inv["id"])
    res = viewer.post(f"{EINV}/invoices/{inv['id']}/retry", {}, record_version=fresh["row_version"])
    assert res.status_code == 403


def test_store_overdue_and_sweep(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    _s1, rid1 = o.sell()
    shipment2, rid2 = o.sell()
    o.run_jobs()
    first, second = o.invoice_of(rid1), o.invoice_of(rid2)
    original = SimulatedProvider.query

    def never_uploaded(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        status = original(self, ref)
        if ref.number == second["number"]:
            return ProviderStatus(found=status.found, number=status.number, uploaded=False)
        return status

    monkeypatch.setattr(SimulatedProvider, "query", never_uploaded)
    # 開立不到 1 小時：不查
    sweep(o)
    assert o.jobs_of("einvoice.query") == []
    clk.set(tpe(2026, 11, 5, 11, 10), o)
    sweep(o)
    assert len(o.jobs_of("einvoice.query")) == 2
    assert o.invoice(first["id"])["status"] == "issued"  # 假平台第一次回還沒上傳
    sweep(o)  # 同一個時段不重複排入
    assert len(o.jobs_of("einvoice.query")) == 2
    clk.set(tpe(2026, 11, 5, 11, 40), o)
    sweep(o)
    stored = o.invoice(first["id"])
    assert stored["status"] == "stored" and stored["stored_at"] is not None
    assert o.invoice(second["id"])["status"] == "issued"

    clk.set(tpe(2026, 11, 8, 1), o)
    data = attention(o)
    assert codes_of(data, first["id"]) == []
    assert codes_of(data, second["id"]) == ["store_overdue"]
    item = next(i for i in data["items"] if i["code"] == "store_overdue")
    assert item["title"] + "。" + item["next_step"] == (
        "加值中心還沒把這張發票上傳到財政部，已超過存證期限。請聯絡綠界客服確認"
    )


def test_pending_summary_extra(einv_owner: EinvUser):
    """兩張被退回的發票 → 子專案 3 記帳士待辦的「發票異常」2（裁定 R-2 的形狀）。"""
    o = einv_owner
    company = o.ready_einvoice()
    _s1, rid1 = o.sell(buyer_tax_id="00000000")
    _s2, rid2 = o.sell(buyer_tax_id="00000000")
    o.run_jobs()
    assert {o.invoice_of(r)["status"] for r in (rid1, rid2)} == {"rejected"}
    data = attention(o)
    assert [i["code"] for i in data["items"]] == ["rejected", "rejected"]
    assert data["items"][0]["next_step"] == "修改後按『重送』"
    with Session(o.engine) as db:
        extra = acc_api.pending_summary(db, uuid.UUID(company)).extra
    assert {"key": "einvoice_attention", "label": "發票異常", "count": 2} in extra


def test_returns_waiting_listed(einv_owner: EinvUser):
    """交接 2：退回在等原發票開出（設定還沒啟用，發票暫停送出）。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    shipment, _rid = o.sell()
    o.return_shipment(shipment, "1")
    data = attention(o)
    waiting = [i for i in data["items"] if i["code"] == "return_waiting"]
    assert len(waiting) == 1 and waiting[0]["title"].startswith("銷貨退回 SR-")
    assert [i["code"] for i in data["items"] if i["code"] == "held_not_live"] == ["held_not_live"]
    assert data["count"] == 0


def test_full_allowance_and_auto_void_warning(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """交接 16、17、18：全額折讓由後端組明細、退回自動作廢的 B2B 提醒、出貨單的通路帳號。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    # 手動開立的 B2B 發票：先折讓一部分，再全額折讓剩下的
    body = {
        "buyer_tax_id": "12345675",
        "buyer_name": "乙公司",
        "buyer_address": "臺北市信義路 1 號",
        "price_includes_tax": False,
        "lines": [
            {"description": "顧問", "qty": "1", "unit_price_minor": 333300, "tax_type": "taxable"},
            {"description": "教材", "qty": "1", "unit_price_minor": 100000, "tax_type": "exempt"},
        ],
    }
    invoice_id = o.create_doc(f"{EINV}/invoices", body)
    o.run_jobs()
    inv = o.invoice(invoice_id)
    assert inv["status"] == "issued"
    assert o.manual_allowance(invoice_id, 1000).status_code == 200
    o.run_jobs()
    version = o.invoice(invoice_id)["row_version"]
    res = o.einv_post(
        f"/invoices/{invoice_id}/allowances",
        version,
        {"reason": "全額退", "full": True, "lines": []},
    )
    assert error(res) == (422, "payload_invalid")
    res = o.einv_post(
        f"/invoices/{invoice_id}/allowances", version, {"reason": "全額退", "full": True}
    )
    assert res.status_code == 200, res.text
    detail = o.ok(o.get(f"{EINV}/invoices/{invoice_id}"))
    assert detail["allowance_total"] == inv["total_amount"]
    assert detail["actions"]["allowance"]["remaining"] == 0

    # 出貨給有統編的買方、同期全數退回：系統自動作廢，明細提醒聯絡買方
    clk.set(tpe(2026, 11, 6), o)
    shipment, rid = o.sell(buyer_tax_id="12345675", buyer={"name": "乙公司", "address": "臺北市"})
    o.run_jobs()
    b2b = o.invoice_of(rid)
    o.return_shipment(shipment, "1")
    detail = o.ok(o.get(f"{EINV}/invoices/{b2b['id']}"))
    [void] = detail["voids"]
    assert (void["source"], void["source_label"]) == ("return", "銷貨退回自動作廢")
    assert void["source_doc_no"].startswith("SR-")
    assert [w["code"] for w in detail["warnings"]] == ["b2b_contact_buyer"]
    # 出貨單帶出通路帳號與訂單日期（交接 18）
    shipped = o.doc(SHIPMENTS, shipment)
    assert "channel_account_id" in shipped and shipped["order_date"] == "2026-11-06"


def test_options_carrier_types(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    options = o.ok(o.get("/api/v1/erp/options"))
    assert options["einvoice_carrier_types"] == [
        {
            "value": "3J0002",
            "label": "手機條碼",
            "pattern": "^/[0-9A-Z.+-]{7}$",
            "verify": "mobile_barcode",
        },
        {
            "value": "CQ0001",
            "label": "自然人憑證條碼",
            "pattern": "^[A-Z]{2}[0-9]{14}$",
            "verify": None,
        },
        {"value": "vendor", "label": "加值中心會員載具", "pattern": None, "verify": None},
    ]
    assert [k["value"] for k in options["einvoice_external_kinds"]] == [
        "e_invoice",
        "triplicate",
        "computer",
        "cash_register_triplicate",
        "cash_register_duplicate",
    ]
    assert [p["value"] for p in options["einvoice_default_carrier_policies"]] == [
        "vendor_member_carrier",
        "print",
    ]
    reasons = options["einvoice_zero_tax_reasons"]
    assert [r["value"] for r in reasons] == [str(n) for n in range(71, 80)]
    assert reasons[0]["label"].startswith("外銷貨物")
    assert options["einvoice_customs_marks"] == [
        {"value": "1", "label": "非經海關出口"},
        {"value": "2", "label": "經海關出口"},
    ]
    # 設定接受這些選項的值
    res = o.patch_einvoice(
        {
            "default_carrier_policy": "print",
            "default_zero_tax_reason": "71",
            "default_customs_clearance_mark": "2",
        }
    )
    assert res.status_code == 200, res.text


def test_summary_headline_and_backlog_labels(einv_owner: EinvUser):
    """附錄 4、5、7：首頁卡片的狀態與標題、累積待送與試開發票的名稱與動作。"""
    o = einv_owner
    o.ready_einvoice(live=False)
    o.sell()
    summary = o.ok(o.get(f"{EINV}/summary"))
    assert (summary["status_label"], summary["headline"]) == (
        "電子發票尚未開通",
        "電子發票尚未開通",
    )
    assert summary["held_count"] == 1
    backlog = o.ok(o.get(f"{EINV}/backlog"))
    [held] = backlog["held_invoices"]
    assert (held["held_reason_label"], held["kind_label"]) == ("發票功能尚未啟用", "出貨發票")
    trial_id = o.ok(o.trial("b2c"))["result"]
    [item] = o.einv_settings()["trial"]["items"]
    assert item["id"] == trial_id
    assert (item["status_label"], item["actions"]) == ("已開立", {"void": True})
    o.set_einvoice(status="suspended")
    summary = o.ok(o.get(f"{EINV}/summary"))
    assert (summary["status_label"], summary["headline"]) == ("電子發票暫停中", "電子發票暫停中")
    o.set_einvoice(status="live")
    assert o.ok(o.get(f"{EINV}/summary"))["headline"] == "沒有發票異常"


def test_unconfirmed_allowance_listed_and_warned_before_filing(einv_owner: EinvUser):
    """交接 1、10：等人確認的折讓列在需要處理、計入發票異常，並在 401 的銷項提醒。"""
    from src.modules.einvoice.vat_source import EInvoiceVatSource
    from src.modules.erp.accounting.vat import compute

    o = einv_owner
    company = o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert o.manual_allowance(inv["id"], 1000).status_code == 200
    [row] = o.allowances_of(inv["id"])
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE einvoice_allowance SET status = 'rejected', needs_query = true,"
                " last_error_code = 'allowance_unconfirmed', last_error_message = '請確認'"
                " WHERE id = :i"
            ),
            {"i": row["id"]},
        )
    data = attention(o)
    [item] = [i for i in data["items"] if i["code"] == "allowance_unconfirmed"]
    assert item["allowance_id"] == str(row["id"]) and item["invoice_id"] == str(inv["id"])
    assert item["title"] == f"折讓單 {row['allowance_number']}：請確認"
    assert data["count"] == 1
    period = inv["period"]
    with Session(o.engine) as db:
        warnings = EInvoiceVatSource().filing_warnings(db, uuid.UUID(company), period)
        result = compute.compute(db, uuid.UUID(company), period, carry_forward_in=0)
    assert len(warnings) == 1 and warnings[0].startswith("本期有 1 張折讓單")
    assert warnings[0] in result.notices


def test_invoice_list_by_vat_period(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """附錄 13：發票清單以營業稅期篩選，按月申報的單數月也可以。"""
    o = einv_owner
    PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    url = f"{EINV}/invoices"
    assert error(o.get(f"{url}?vat_period=11511")) == (422, "query_invalid")
    [item] = o.ok(o.get(f"{url}?vat_period=11512"))["items"]
    assert item["id"] == str(inv["id"])
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_company_setting SET vat_cycle = 'monthly' WHERE company_id = :c"),
            {"c": o.company_id},
        )
    assert [i["id"] for i in o.ok(o.get(f"{url}?vat_period=11511"))["items"]] == [str(inv["id"])]
    assert o.ok(o.get(f"{url}?vat_period=11512"))["items"] == []
    assert error(o.get(f"{url}?vat_period=11511&period=11512")) == (422, "query_invalid")
    backlog = o.ok(o.get(f"{EINV}/backlog"))
    assert backlog["actions"] == {"send_held": True, "register_store_sales": True}


def test_stored_invoice_voiding_not_overdue(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """T13 I-1：已存證的發票作廢卡住（void_pending）時，過了存證期限也不列「已超過存證期限」。"""
    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    shipment, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    clk.set(tpe(2026, 11, 5, 11, 10), o)
    sweep(o)
    clk.set(tpe(2026, 11, 5, 11, 40), o)
    sweep(o)
    assert o.invoice(inv["id"])["status"] == "stored"

    def down(self: SimulatedProvider, req: object) -> object:
        raise ProviderError("retryable", "SIM_DOWN", "加值中心暫時無法連線")

    monkeypatch.setattr(SimulatedProvider, "void", down)
    o.return_shipment(shipment, "1")  # 同期全數退回：系統自動作廢
    o.run_jobs()
    voiding = o.invoice(inv["id"])
    assert voiding["status"] == "void_pending" and voiding["stored_at"] is not None
    clk.set(tpe(2026, 11, 9), o)
    data = attention(o)
    assert codes_of(data, inv["id"]) == [] and data["count"] == 0


def test_late_confirmation_after_filing(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """T13 c3：送出後沒有確定結果的發票，標記已申報時提醒；申報之後才確認已開出、開立時間落在
    已申報期別的，需要處理清單列出（再次申報後不再列）。"""
    from types import SimpleNamespace

    from src.modules.einvoice.vat_source import EInvoiceVatSource
    from src.modules.erp.accounting.vat import filing

    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    company = o.ready_einvoice()
    original = SimulatedProvider.issue

    def lost(self: SimulatedProvider, req: IssueRequest) -> IssueResult:
        original(self, req)  # 加值中心開出了，回應卻沒有收到
        raise ProviderError("ambiguous", "SIM_TIMEOUT", "加值中心沒有回應")

    monkeypatch.setattr(SimulatedProvider, "issue", lost)
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"]) == ("issuing", True)
    monkeypatch.setattr(SimulatedProvider, "issue", original)

    # 標記已申報時再檢查（只提醒）
    with Session(o.engine) as db:
        ctx = SimpleNamespace(db=db, warnings=[])
        filing._filing_warnings(ctx, uuid.UUID(company), "11512")  # type: ignore[arg-type]
    assert [w["code"] for w in ctx.warnings] == ["vat_filing_uncertain"]
    assert ctx.warnings[0]["label"].startswith("本期有 1 張發票送出後還沒確定")

    filed_at = tpe(2027, 1, 15)
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_on, filed_at, created_at, updated_at) VALUES (:c, '11512', 'bimonthly',"
                " 'filed', '{}'::jsonb, '2027-01-15', :f, :f, :f)"
            ),
            {"c": company, "f": filed_at},
        )
    # 申報之後才查到已開出
    clk.set(tpe(2027, 1, 20), o)
    o.make_due()
    o.run_jobs()
    issued = o.invoice(inv["id"])
    assert issued["status"] == "issued" and issued["recorded_at"] is not None
    data = attention(o)
    [item] = [i for i in data["items"] if i["code"] == "filed_period_changed"]
    assert item["invoice_id"] == str(inv["id"])
    assert item["title"] == (
        f"發票 {issued['number']} 在營業稅已申報之後才確認已開出，已申報的 401 沒有包含它"
    )
    # 重新申報（申報時間晚於確認）後不再列出
    with o.engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_vat_period SET filed_at = :f WHERE company_id = :c"),
            {"c": company, "f": tpe(2027, 1, 21)},
        )
    codes = [i["code"] for i in attention(o)["items"]]
    assert "filed_period_changed" not in codes

    # 折讓作廢沒有確定結果的也在申報前提醒（M-6）
    clk.set(tpe(2026, 11, 6), o)
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    o.run_jobs()
    [row] = o.allowances_of(inv["id"])
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE einvoice_allowance SET last_error_code = 'allowance_void_unconfirmed'"
                " WHERE id = :i"
            ),
            {"i": row["id"]},
        )
    with Session(o.engine) as db:
        warnings = EInvoiceVatSource().filing_warnings(db, uuid.UUID(company), "11512")
    assert any(w.startswith("本期有 1 張折讓單送出作廢後還沒確定") for w in warnings)


def test_requests_carry_issue_api(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """T13 M-2：開立記下 API，之後的作廢、折讓、折讓作廢與存證查詢都帶 `issued_via`。"""
    from dataclasses import replace

    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    seen: dict[str, list[object]] = {}
    for name in ("void", "allowance", "void_allowance", "query"):
        method = getattr(SimulatedProvider, name)

        def capture(self: SimulatedProvider, req: object, _m=method, _n=name) -> object:
            seen.setdefault(_n, []).append(req.issued_via)  # type: ignore[attr-defined]
            return _m(self, req)

        monkeypatch.setattr(SimulatedProvider, name, capture)
    original = SimulatedProvider.issue
    monkeypatch.setattr(
        SimulatedProvider, "issue", lambda self, req: replace(original(self, req), api="b2c")
    )
    _s1, rid1 = o.sell()
    shipment2, rid2 = o.sell()
    o.run_jobs()
    first, second = o.invoice_of(rid1), o.invoice_of(rid2)
    [row] = o.rows("SELECT issue_api FROM einvoice WHERE id = :i", i=first["id"])
    assert row["issue_api"] == "b2c"
    assert o.manual_allowance(first["id"], 100).status_code == 200
    o.run_jobs()
    [allowance] = o.allowances_of(first["id"])
    assert o.void_allowance(allowance["id"]).status_code == 200
    o.run_jobs()
    o.return_shipment(shipment2, "1")  # 同期全數退回：系統自動作廢
    o.run_jobs()
    assert o.invoice(second["id"])["status"] == "voided"
    clk.set(tpe(2026, 11, 5, 11, 10), o)
    sweep(o)
    assert {name: set(values) for name, values in seen.items()} == {
        "allowance": {"b2c"},
        "void_allowance": {"b2c"},
        "void": {"b2c"},
        "query": {"b2c"},
    }


def test_sweep_only_live_capped_and_no_provider(
    einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch
):
    """T13 c6、M-5、RR-M3：只掃 live 的公司、每次有上限；沒有設定或金鑰時查詢直接結束、不重試，
    其他錯誤照常重試。"""
    from src.modules.einvoice.providers import factory
    from src.modules.einvoice.providers.base import ProviderUnavailable

    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    o.ready_einvoice()
    o.sell()
    o.sell()
    o.run_jobs()
    clk.set(tpe(2026, 11, 5, 11, 10), o)
    o.set_einvoice(status="suspended")
    sweep(o)
    assert o.jobs_of("einvoice.query") == []
    o.set_einvoice(status="live")
    monkeypatch.setattr(reconcile, "SWEEP_BATCH", 1)

    def missing(*_a: object, **_k: object) -> object:
        raise ProviderUnavailable("公司沒有電子發票設定（einvoice_setting）")

    monkeypatch.setattr(factory, "get_provider", missing)
    sweep(o)
    [job] = o.jobs_of("einvoice.query")
    assert (job["status"], job["attempts"]) == ("done", 1), job

    # 程式錯誤：照常記錄並重試
    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("程式錯誤")

    monkeypatch.setattr(factory, "get_provider", broken)
    clk.set(tpe(2026, 11, 5, 11, 40), o)
    sweep(o)
    [_done, retried] = o.jobs_of("einvoice.query")
    assert retried["status"] != "done" and retried["attempts"] == 1
    assert retried["last_error"]


def test_sweep_per_company_fair(
    einv_owner: EinvUser,
    erp_app: TestClient,
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
):
    """T13 RR-I1：每家公司各有額度、查過還沒上傳的往後排；一家公司卡住不會擋住另一家。"""
    a = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    a.login()
    company_a = a.ready_einvoice()
    for _ in range(3):
        a.sell()
    b = EinvUser(erp_app.app, prod_engine, "other@example.com")
    b.ready_einvoice(tax_id=TAX_IDS[2])
    b.sell()
    a.run_jobs()
    original = SimulatedProvider.query

    def stuck_a(self: SimulatedProvider, ref: ProviderRef) -> ProviderStatus:
        status = original(self, ref)
        if str(self.company_id) == company_a:  # A 的發票一直查不到上傳
            return ProviderStatus(found=status.found, number=status.number, uploaded=False)
        return status

    monkeypatch.setattr(SimulatedProvider, "query", stuck_a)
    monkeypatch.setattr(reconcile, "SWEEP_PER_COMPANY", 1)
    monkeypatch.setattr(reconcile, "SWEEP_BATCH", 2)

    def queried() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for job in a.jobs_of("einvoice.query"):
            out.setdefault(str(job["company_id"]), []).append(job["payload"]["invoice_id"])
        return out

    slots = [tpe(2026, 11, 5, 11, 10), tpe(2026, 11, 5, 11, 40), tpe(2026, 11, 5, 12, 10)]
    for when in slots:
        clk.set(when, a)
        sweep(a)
    seen = queried()
    # A 每個時段一張、輪流查過三張（查過的往後排），B 每個時段都排得到
    assert len(seen[company_a]) == 3 and len(set(seen[company_a])) == 3
    company_b = next(c for c in seen if c != company_a)
    assert len(seen[company_b]) >= 1
    [b_invoice] = b.rows("SELECT * FROM einvoice WHERE company_id = :c", c=company_b)
    assert b_invoice["status"] == "stored"
    assert {
        r["status"]
        for r in a.rows("SELECT status FROM einvoice WHERE company_id = :c", c=company_a)
    } == {"issued"}


def test_allowance_confirmed_after_filing(einv_owner: EinvUser, monkeypatch: pytest.MonkeyPatch):
    """T13 RR-M1：折讓送出後沒有回應，申報之後才查到已開出 → 列為 filed_period_changed。"""
    from src.modules.einvoice.providers.base import AllowanceRequest, AllowanceResult

    o = einv_owner
    clk = PinnedClock(monkeypatch, tpe(2026, 11, 5))
    o.login()
    company = o.ready_einvoice()
    _s, rid = o.sell()
    o.run_jobs()
    inv = o.invoice_of(rid)
    original = SimulatedProvider.allowance

    def lost(self: SimulatedProvider, req: AllowanceRequest) -> AllowanceResult:
        original(self, req)  # 加值中心開出了，回應卻沒有收到
        raise ProviderError("ambiguous", "SIM_TIMEOUT", "加值中心沒有回應")

    monkeypatch.setattr(SimulatedProvider, "allowance", lost)
    clk.set(tpe(2026, 11, 6), o)
    assert o.manual_allowance(inv["id"], 100).status_code == 200
    o.run_jobs()
    [row] = o.allowances_of(inv["id"])
    assert (row["status"], row["needs_query"]) == ("issuing", True)
    monkeypatch.setattr(SimulatedProvider, "allowance", original)
    filed_at = tpe(2027, 1, 15)
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_on, filed_at, created_at, updated_at) VALUES (:c, '11512', 'bimonthly',"
                " 'filed', '{}'::jsonb, '2027-01-15', :f, :f, :f)"
            ),
            {"c": company, "f": filed_at},
        )
    clk.set(tpe(2027, 1, 20), o)
    o.make_due()
    o.run_jobs()
    [row] = o.allowances_of(inv["id"])
    assert row["status"] == "issued" and row["recorded_at"] is not None
    [item] = [i for i in attention(o)["items"] if i["code"] == "filed_period_changed"]
    assert (item["invoice_id"], item["allowance_id"]) == (str(inv["id"]), str(row["id"]))
    assert item["title"].startswith(f"折讓單 {row['allowance_number']}（發票 {inv['number']}）")
