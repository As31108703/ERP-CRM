"""手動開立的發票入帳（SP6 使用者決定 (b)：手動開立的發票要有傳票）。

手動開立、作廢、註銷重開、折讓與折讓作廢都經過同一個入帳讀取方 `accounting.posting`
（`engine.post_event`）：開立借應收（統編相同的客戶）貸銷貨收入與銷項稅額；作廢沖回；折讓借
銷貨折讓與銷項稅額、貸應收並與發票的應收沖帳；鎖定月份照一般規則列在入帳待處理。
"""

import uuid
from datetime import date

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.erp.accounting.closing import checks, month
from src.modules.erp.accounting.posting import consumer as posting_consumer
from tests.erp.accounting.helpers import consume_all, emit_test_event, posting_logs
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.job_helpers import run_due_once
from tests.prod_helpers import CUSTOMERS, TAX_IDS

INVOICES = f"{EINV}/invoices"
BUYER_TAX_ID = "12345675"
ROLES = ("ar", "sales_revenue", "output_vat", "sales_allowance")
SERVICE = {"description": "顧問服務", "qty": "1", "unit_price_minor": 1000000}


def _customer(o: EinvUser, tax_id: str = BUYER_TAX_ID, name: str = "乙公司") -> str:
    customer = o.create_customer(name)
    res = o.patch(f"{CUSTOMERS}/{customer}/profile", {"tax_id": tax_id}, record_version=1)
    assert res.status_code == 200, res.text
    return customer


def _issue(o: EinvUser, *, tax_id: str | None = BUYER_TAX_ID) -> str:
    body: dict = {"price_includes_tax": False, "lines": [{**SERVICE, "tax_type": "taxable"}]}
    if tax_id is not None:
        body.update(buyer_tax_id=tax_id, buyer_name="乙公司", buyer_address="臺北市信義路 1 號")
    else:
        body.update(price_includes_tax=True, carrier_type="3J0002", carrier_id="/ABC1234")
    invoice_id = o.create_doc(INVOICES, body)
    o.run_jobs()
    assert o.invoice(invoice_id)["status"] == "issued"
    return invoice_id


def _post(o: EinvUser) -> None:
    consume_all(o.engine, o.app_settings)


def _log(o: EinvUser, event_type: str, index: int = -1) -> dict:
    event = o.events_of(event_type)[index]
    [log] = posting_logs(o.engine, event["id"])
    return log


def _lines(o: EinvUser, voucher_id: str) -> dict[tuple[str, str], int]:
    """傳票明細：{(科目角色或代碼, 借|貸): 金額}。"""
    roles = {o.acc_account_id(r): r for r in ROLES}
    out: dict[tuple[str, str], int] = {}
    for line in o.voucher(voucher_id)["lines"]:
        side = "debit" if line["debit"] else "credit"
        key = (roles[line["account"]["id"]], side)
        out[key] = out.get(key, 0) + (line["debit"] or line["credit"])
    return out


def _voucher_lines(o: EinvUser, voucher_id: str) -> list[dict]:
    return o.voucher(voucher_id)["lines"]


def test_manual_invoice_posts_balanced_voucher_and_void_reverses(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    customer = _customer(o)
    invoice_id = _issue(o)
    number = o.invoice(invoice_id)["number"]
    _post(o)

    log = _log(o, "invoice.issued")
    assert log["status"] == "posted", log
    voucher = o.voucher(str(log["voucher_id"]))
    assert voucher["status"] == "posted"
    assert _lines(o, str(log["voucher_id"])) == {
        ("ar", "debit"): 10500,
        ("sales_revenue", "credit"): 10000,
        ("output_vat", "credit"): 500,
    }
    [ar_line] = [x for x in _voucher_lines(o, str(log["voucher_id"])) if x["debit"]]
    assert ar_line["party"]["id"] == customer
    assert ar_line["invoice_no"] == number
    assert number in voucher["summary"] and "乙公司" in voucher["summary"]

    # 作廢（有統編：已通知買方）→ 沖回開立的傳票
    res = o.void_invoice(invoice_id, {"reason": "開錯", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    assert o.invoice(invoice_id)["status"] == "voided"
    _post(o)
    void_log = _log(o, "invoice.voided")
    assert void_log["status"] == "posted", void_log
    reversal = o.voucher(str(void_log["voucher_id"]))
    assert reversal["reverses"]["id"] == str(log["voucher_id"])
    assert _lines(o, str(void_log["voucher_id"])) == {
        ("ar", "credit"): 10500,
        ("sales_revenue", "debit"): 10000,
        ("output_vat", "debit"): 500,
    }


def test_cancel_reissue_reverses_and_posts_to_corrected_buyer(einv_owner: EinvUser):
    """註銷重開：原發票的傳票沖回，新發票依更正後的統編記到另一位客戶。"""
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    other = _customer(o, TAX_IDS[2], "丙公司")
    invoice_id = _issue(o)
    _post(o)
    first = _log(o, "invoice.issued", 0)
    assert first["status"] == "posted"
    res = o.cancel_reissue(
        invoice_id,
        {
            "reason": "統編打錯",
            "buyer_contacted": True,
            "corrections": {"buyer_tax_id": TAX_IDS[2]},
        },
    )
    assert res.status_code == 200, res.text
    o.run_jobs()
    assert o.invoice(invoice_id)["status"] == "cancelled"
    _post(o)
    cancelled = _log(o, "invoice.cancelled")
    assert cancelled["status"] == "posted", cancelled
    assert o.voucher(str(cancelled["voucher_id"]))["reverses"]["id"] == str(first["voucher_id"])
    second = _log(o, "invoice.issued", 1)
    assert second["status"] == "posted", second
    [ar_line] = [x for x in _voucher_lines(o, str(second["voucher_id"])) if x["debit"]]
    assert ar_line["party"]["id"] == other


def test_sales_invoices_are_not_posted_twice(einv_owner: EinvUser):
    """出貨自動開立的發票：收入在出貨時已入帳，發票事件記為不需要入帳。"""
    o = einv_owner
    o.ready_einvoice()
    _shipment, rid = o.sell()
    o.run_jobs()
    assert o.invoice_of(rid)["status"] == "issued"
    _post(o)
    log = _log(o, "invoice.issued")
    assert (log["status"], log["voucher_id"]) == ("skipped", None)
    assert "出貨" in log["message"]


def test_manual_allowance_posts_reduction_and_void_reverses(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    customer = _customer(o)
    invoice_id = _issue(o)
    _post(o)
    issued = _log(o, "invoice.issued")
    [ar_item] = o.rows(
        "SELECT * FROM acc_open_item WHERE doc_kind = 'einvoice' AND doc_id = :i", i=invoice_id
    )
    assert (ar_item["amount"], ar_item["settled_amount"]) == (10500, 0)

    res = o.manual_allowance(invoice_id, 2000)
    assert res.status_code == 200, res.text
    o.run_jobs()
    [allowance] = o.allowances_of(invoice_id)
    assert allowance["status"] == "issued"
    assert (allowance["amount"], allowance["tax_amount"]) == (2000, 100)
    _post(o)
    log = _log(o, "allowance.issued")
    assert log["status"] == "posted", log
    assert _lines(o, str(log["voucher_id"])) == {
        ("sales_allowance", "debit"): 2000,
        ("output_vat", "debit"): 100,
        ("ar", "credit"): 2100,
    }
    [credit] = [x for x in _voucher_lines(o, str(log["voucher_id"])) if x["credit"]]
    assert credit["party"]["id"] == customer
    # 折讓的應收與發票的應收自動沖帳：發票還欠 8,400
    [ar_item] = o.rows("SELECT * FROM acc_open_item WHERE id = :i", i=str(ar_item["id"]))
    assert ar_item["amount"] - ar_item["settled_amount"] == 8400

    # 折讓作廢 → 沖回折讓的傳票
    res = o.void_allowance(allowance["id"])
    assert res.status_code == 200, res.text
    o.run_jobs()
    assert o.allowance_row(allowance["id"])["status"] == "voided"
    _post(o)
    void_log = _log(o, "allowance.voided")
    assert void_log["status"] == "posted", void_log
    reversal = o.voucher(str(void_log["voucher_id"]))
    assert reversal["reverses"]["id"] == str(log["voucher_id"])
    assert _lines(o, str(void_log["voucher_id"])) == {
        ("sales_allowance", "credit"): 2000,
        ("output_vat", "credit"): 100,
        ("ar", "debit"): 2100,
    }
    # 原開立的傳票沒有被動到
    assert o.voucher(str(issued["voucher_id"]))["status"] == "posted"


def test_customer_missing_goes_to_pending_and_retry_after_adding_customer(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    _issue(o)
    _post(o)
    log = _log(o, "invoice.issued")
    assert (log["status"], log["code"]) == ("failed", "invoice_customer_missing")
    [item] = o.posting_pending()
    assert item["event_type_label"] == "手動開立發票"
    assert "新增這個統編的客戶" in item["message"]
    assert [a["verb"] for a in item["actions"]] == ["retry", "complete_manually"]

    # 新增統編相同的客戶後重新入帳
    customer = _customer(o)
    res = o.post("/api/v1/accounting/posting/retry", {"event_id": item["event_id"]})
    assert res.status_code == 200, res.text
    log = _log(o, "invoice.issued")
    assert log["status"] == "posted"
    [ar_line] = [x for x in _voucher_lines(o, str(log["voucher_id"])) if x["debit"]]
    assert ar_line["party"]["id"] == customer


def test_b2c_manual_invoice_completed_manually(einv_owner: EinvUser):
    """開給消費者（沒有統編）：不知道收款方式，列在入帳待處理，手動完成時帶入能確定的金額。"""
    o = einv_owner
    o.ready_einvoice()
    _issue(o, tax_id=None)
    _post(o)
    log = _log(o, "invoice.issued")
    assert (log["status"], log["code"]) == ("failed", "invoice_customer_missing")
    assert "開給消費者" in log["message"]
    res = o.post("/api/v1/accounting/posting/complete-manually", {"event_id": log["event_id"]})
    assert res.status_code == 200, res.text
    draft = o.voucher(res.json()["result"])
    assert draft["status"] == "draft"
    assert _lines(o, draft["id"]) == {
        ("ar", "debit"): 10000,
        ("sales_revenue", "credit"): 9524,
        ("output_vat", "credit"): 476,
    }


def test_locked_period_is_listed_and_can_move_to_first_open_month(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    invoice_id = _issue(o)
    issued_on = o.invoice(invoice_id)["issued_at"].astimezone(clock.TAIPEI).date()
    period = f"{issued_on.year:04d}{issued_on.month:02d}"
    o.lock_period(period)
    _post(o)
    log = _log(o, "invoice.issued")
    assert (log["status"], log["code"]) == ("failed", "period_locked")
    [item] = o.posting_pending()
    assert "first_open" in [a["verb"] for a in item["actions"]]
    res = o.post(
        "/api/v1/accounting/posting/retry",
        {"event_id": item["event_id"], "post_to": "first_open"},
    )
    assert res.status_code == 200, res.text
    log = _log(o, "invoice.issued")
    assert log["status"] == "posted"
    voucher = o.voucher(str(log["voucher_id"]))
    assert voucher["period"] > period
    assert "已結帳改記在" in voucher["summary"]


def test_no_voucher_without_accounting(einv_owner: EinvUser):
    """沒有啟用會計的公司：發票照開，入帳讀取方不寫任何入帳紀錄。"""
    o = einv_owner
    company = o.ready_einvoice()
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    invoice_id = o.create_doc(
        INVOICES,
        {
            "price_includes_tax": False,
            "lines": [{**SERVICE, "tax_type": "taxable"}],
            "buyer_tax_id": BUYER_TAX_ID,
            "buyer_name": "乙公司",
            "buyer_address": "臺北市信義路 1 號",
        },
    )
    o.run_jobs()
    assert o.invoice(invoice_id)["status"] == "issued"
    _post(o)
    assert posting_logs(o.engine) == []


# --- 開帳日之前（I-1）、原發票沒有傳票的折讓（m-2）、啟用會計後補傳票（m-4、m-7） --------


def _failed_before(o: EinvUser, day: str) -> int:
    [row] = o.rows(
        "SELECT count(*) AS n FROM acc_posting_log l JOIN evt_business_event e ON e.id = l.event_id"
        " WHERE l.status = 'failed' AND e.occurred_on < CAST(:d AS date)",
        d=day,
    )
    return int(row["n"])


def test_invoice_before_opening_date_is_skipped(einv_owner: EinvUser):
    """電子發票不受單據日期檢查：開帳日訂在之後時，開帳日之前開的發票由期初餘額涵蓋，不入帳、
    不進入帳待處理；它的作廢也一樣。"""
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    o.set_opening("2027-01-01")
    invoice_id = _issue(o)
    _post(o)
    log = _log(o, "invoice.issued")
    assert (log["status"], log["voucher_id"]) == ("skipped", None)
    assert log["message"] == "開帳日之前的交易由期初餘額涵蓋，不需要入帳"
    assert o.posting_pending() == []
    res = o.void_invoice(invoice_id, {"reason": "開錯", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    _post(o)
    assert _log(o, "invoice.voided")["status"] == "skipped"
    assert o.posting_pending() == []


def test_opening_date_moved_later_clears_failed_items(einv_owner: EinvUser):
    """入帳失敗（找不到客戶）的發票，開帳日改到它之後：改為不需要入帳，不擋月結。"""
    o = einv_owner
    o.ready_einvoice()
    _issue(o)
    _post(o)
    assert _log(o, "invoice.issued")["status"] == "failed"
    assert _failed_before(o, "2027-01-01") == 1
    o.set_opening("2027-01-01")
    log = _log(o, "invoice.issued")
    assert (log["status"], log["message"]) == (
        "skipped",
        "開帳日之前的交易由期初餘額涵蓋，不需要入帳",
    )
    assert o.posting_pending() == []
    assert _failed_before(o, "2027-01-01") == 0


def test_reversal_after_opening_of_pre_opening_original(einv_owner: EinvUser):
    """開帳日之後作廢開帳日之前的發票：沒有傳票可以沖回，記為不需要入帳並說明以調整傳票處理。"""
    o = einv_owner
    o.ready_einvoice()
    settings = o.app_settings
    doc = ("einvoice", str(uuid.uuid4()), "AB12345678")
    first = emit_test_event(
        o.engine,
        settings,
        o.company_id,
        "invoice.issued",
        {"source_kind": "manual"},
        doc=doc,
        occurred_on=date(2026, 10, 20),
    )
    second = emit_test_event(o.engine, settings, o.company_id, "invoice.voided", {}, doc=doc)
    _post(o)
    [issued] = posting_logs(o.engine, first)
    [voided] = posting_logs(o.engine, second)
    assert issued["status"] == voided["status"] == "skipped"
    assert (issued["code"], voided["code"]) == ("before_opening", "original_before_opening")
    assert "調整傳票" in voided["message"]
    assert o.posting_pending() == []
    # 月結第 1 步：不擋結帳的提醒（後端文字）
    period = clock.utcnow().astimezone(clock.TAIPEI).strftime("%Y%m")
    with Session(o.engine) as db:
        found = checks.documents(db, o.company_id, period)
    [reminder] = [r for r in found.required if "開帳日之前" in r.text]
    assert reminder.required is False and "調整傳票" in reminder.text
    # 只有這個提醒、沒有業務草稿：摘要不說「還有業務單據草稿」，也不要求勾選「日後處理」
    # （先選「沒有期初餘額」，讓期初這個前置條件不擋）
    res = o.post("/api/v1/accounting/opening/skip", {})
    assert res.status_code == 200, res.text
    with Session(o.engine) as db:
        step = month._documents(db, o.company_id, period)
    assert step.status == "warn", step.reasons
    assert step.summary == "有需要留意的提醒，不影響結帳"
    assert step.ack is None


def test_allowance_waits_for_its_invoice_voucher(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    invoice_id = _issue(o)
    assert o.manual_allowance(invoice_id, 2000).status_code == 200
    o.run_jobs()
    _post(o)
    # 原發票還在入帳待處理：折讓也列入（不會記一筆對不上的應收貸方）
    allowance = _log(o, "allowance.issued")
    assert (allowance["status"], allowance["code"]) == ("failed", "invoice_not_posted")
    customer = _customer(o)
    for event_type in ("invoice.issued", "allowance.issued"):
        res = o.post(
            "/api/v1/accounting/posting/retry", {"event_id": _log(o, event_type)["event_id"]}
        )
        assert res.status_code == 200, res.text
    allowance = _log(o, "allowance.issued")
    assert allowance["status"] == "posted"
    [credit] = [x for x in _voucher_lines(o, str(allowance["voucher_id"])) if x["credit"]]
    assert credit["party"]["id"] == customer
    [item] = o.rows(
        "SELECT * FROM acc_open_item WHERE doc_kind = 'einvoice' AND doc_id = :i", i=invoice_id
    )
    assert item["amount"] - item["settled_amount"] == 8400


def test_allowance_on_invoice_without_voucher_is_skipped(einv_owner: EinvUser):
    """原發票不需要入帳（例如功能上線前已記為 skipped）：折讓也不自動入帳，並說明原因。"""
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    invoice_id = _issue(o)
    [event] = o.events_of("invoice.issued")
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_posting_log (company_id, event_id, seq, event_type, status,"
                " message, created_at, updated_at) VALUES (:c, :e, :s, 'invoice.issued',"
                " 'skipped', '這種事件不需要入帳', now(), now())"
            ),
            {"c": o.company_id, "e": event["id"], "s": event["seq"]},
        )
    assert o.manual_allowance(invoice_id, 2000).status_code == 200
    o.run_jobs()
    _post(o)
    log = _log(o, "allowance.issued")
    assert (log["status"], log["voucher_id"]) == ("skipped", None)
    assert "原發票沒有傳票" in log["message"]


def test_enable_accounting_backfills_einvoice_events_in_order(einv_owner: EinvUser):
    """會計還沒啟用時開的手動發票、折讓與折讓作廢：啟用會計後依序補上傳票；補傳票的工作執行前
    讀取方先暫停，不會讓新事件比原發票先入帳。"""
    o = einv_owner
    company = o.ready_einvoice()
    _customer(o)
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    invoice_id = _issue(o)
    assert o.manual_allowance(invoice_id, 2000).status_code == 200
    o.run_jobs()
    [allowance] = o.allowances_of(invoice_id)
    assert o.void_allowance(allowance["id"]).status_code == 200
    o.run_jobs()
    _post(o)
    assert posting_logs(o.engine) == []

    res = o.post("/api/v1/company/modules/enable", {"module": "accounting"})
    assert res.status_code == 200, res.text
    # 補傳票的工作還沒執行：讀取方暫停在這家公司
    _post(o)
    assert posting_logs(o.engine) == []
    assert run_due_once(o.engine, o.app_settings, kind=posting_consumer.BACKFILL) == 1
    _post(o)
    issued = _log(o, "invoice.issued")
    posted = _log(o, "allowance.issued")
    voided = _log(o, "allowance.voided")
    assert (issued["status"], posted["status"], voided["status"]) == ("posted",) * 3
    assert o.voucher(str(voided["voucher_id"]))["reverses"]["id"] == str(posted["voucher_id"])


def test_manual_notes_and_opening_date_lock(einv_owner: EinvUser):
    """手動開立頁的提醒來自後端；第一張發票的傳票過帳後開帳日鎖住，訊息是既有的那一句。"""
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    notes = o.ok(o.get(f"{EINV}/manual-notes"))["notes"]
    assert len(notes) == 2
    assert "銷貨收入與銷項稅額" in notes[0]
    assert "開帳日" in notes[1] and "不能再改" in notes[1]
    _issue(o)
    _post(o)
    assert _log(o, "invoice.issued")["status"] == "posted"
    version = o.settings()["row_version"]
    assert o.settings()["opening_date_locked"] is True
    res = o.patch("/api/v1/erp/settings", {"opening_date": "2027-01-01"}, record_version=version)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "opening_date_locked"
    assert "開帳日不能再改" in res.json()["error"]["message"]


def test_manual_notes_empty_without_accounting(einv_owner: EinvUser):
    o = einv_owner
    company = o.ready_einvoice()
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workspace SET modules = array_remove(modules, 'accounting') WHERE id = :c"
            ),
            {"c": company},
        )
    assert o.ok(o.get(f"{EINV}/manual-notes"))["notes"] == []


def test_opening_moved_later_then_earlier_posts_again(einv_owner: EinvUser):
    """開帳日先改晚（發票記為開帳日之前、不需要入帳），再改早：這些發票改回入帳失敗
    （`opening_moved`），可以重新入帳；作廢要等原發票先入帳，補傳票的工作依序處理。"""
    o = einv_owner
    o.ready_einvoice()
    _customer(o)
    o.set_opening("2027-01-01")
    first = _issue(o)
    second = _issue(o)
    res = o.void_invoice(second, {"reason": "開錯", "buyer_contacted": True})
    assert res.status_code == 200, res.text
    o.run_jobs()
    _post(o)
    assert {log["status"] for log in posting_logs(o.engine)} == {"skipped"}
    assert {log["code"] for log in posting_logs(o.engine)} == {"before_opening"}

    o.set_opening("2026-11-01")
    logs = posting_logs(o.engine)
    assert {(log["status"], log["code"]) for log in logs} == {("failed", "opening_moved")}
    assert len(o.posting_pending()) == 3
    # 作廢先重新入帳：原發票還沒入帳，409，作廢仍在待處理
    void_event = _log(o, "invoice.voided")["event_id"]
    res = o.post("/api/v1/accounting/posting/retry", {"event_id": void_event})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "original_not_posted"
    assert _log(o, "invoice.voided")["status"] == "failed"
    # 第一張發票重新入帳
    res = o.post(
        "/api/v1/accounting/posting/retry", {"event_id": _log(o, "invoice.issued", 0)["event_id"]}
    )
    assert res.status_code == 200, res.text
    assert _log(o, "invoice.issued", 0)["status"] == "posted"
    # 其他的由補傳票的工作依事件順序處理：第二張發票入帳後作廢沖回
    assert run_due_once(o.engine, o.app_settings, kind=posting_consumer.BACKFILL) == 1
    _post(o)
    second_log = _log(o, "invoice.issued", 1)
    void_log = _log(o, "invoice.voided")
    assert (second_log["status"], void_log["status"]) == ("posted", "posted")
    reversal = o.voucher(str(void_log["voucher_id"]))
    assert reversal["reverses"]["id"] == str(second_log["voucher_id"])
    assert o.posting_pending() == []
    assert first != second


def test_opening_moved_later_voids_manual_completion_draft(einv_owner: EinvUser):
    """入帳失敗、已經手動完成成草稿的事件，開帳日改到它之後：草稿一併作廢，不擋月結。"""
    o = einv_owner
    o.ready_einvoice()
    _issue(o)
    _post(o)
    log = _log(o, "invoice.issued")
    res = o.post("/api/v1/accounting/posting/complete-manually", {"event_id": log["event_id"]})
    assert res.status_code == 200, res.text
    draft_id = res.json()["result"]
    assert o.voucher(draft_id)["status"] == "draft"
    o.set_opening("2027-01-01")
    assert _log(o, "invoice.issued")["status"] == "skipped"
    assert o.voucher(draft_id)["status"] == "voided"
    [row] = o.rows(
        "SELECT count(*) AS n FROM acc_voucher WHERE company_id = :c AND status = 'draft'",
        c=o.company_id,
    )
    assert row["n"] == 0
