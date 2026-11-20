"""手動開立的發票入帳（SP6 使用者決定 (b)：手動開立的發票要有傳票）。

手動開立、作廢、註銷重開、折讓與折讓作廢都經過同一個入帳讀取方 `accounting.posting`
（`engine.post_event`）：開立借應收（統編相同的客戶）貸銷貨收入與銷項稅額；作廢沖回；折讓借
銷貨折讓與銷項稅額、貸應收並與發票的應收沖帳；鎖定月份照一般規則列在入帳待處理。
"""

from sqlalchemy import text

from src.core import clock
from tests.erp.accounting.helpers import consume_all, posting_logs
from tests.erp.einvoice.helpers import EINV, EinvUser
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
