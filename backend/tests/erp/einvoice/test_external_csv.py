"""外部發票登錄：CSV 匯入、單張登錄與平台加值中心的提醒、401 銷項資料（Task 10）。"""

import base64
import csv
import io
import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.einvoice import external
from src.modules.einvoice.vat_source import EInvoiceVatSource
from tests.erp.accounting.closing_helpers import pin_clock
from tests.erp.accounting.helpers import OPENING
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.erp.helpers import CHANNELS, add_member
from tests.prod_helpers import error
from tests.test_firm import create_firm, engage_by_company

HEADER = list(external.TEMPLATE_COLUMNS[:9])
BUYER = "12345675"
BAD_BUYER = "12345678"  # 檢查碼不對
EXTERNAL = f"{EINV}/external"
KIND = "einvoice_external"


def _csv(rows: list[list[str]], header: list[str] = HEADER) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows([header, *rows])
    return buf.getvalue().encode("utf-8-sig")


def _upload(user: EinvUser, data: bytes, file_name: str = "invoices.csv") -> str:
    return user.upload_import(KIND, data, {}, file_name)


def _codes(batch: dict[str, Any]) -> list[tuple[str, str | None]]:
    """每一列（依檔案順序）的（等級, 代碼）；批次輸出只列有狀況的列，其餘是 ok。"""
    found = {r["row_no"]: (r["level"], r["code"]) for r in batch["rows"]}
    first = batch["header_row"] + 2  # header_row 從 0 起算、列號從 1 起算
    return [found.get(n, ("ok", None)) for n in range(first, first + batch["counts"]["total"])]


def _external(o: EinvUser) -> list[dict[str, Any]]:
    return o.rows("SELECT * FROM einvoice WHERE origin = 'external' ORDER BY number")


ROWS = [
    ["AB-12345678", "2026/11/05", "e_invoice", "taxable", "1050", "", "", "", "valid"],
    ["AB1234", "2026/11/05", "e_invoice", "taxable", "1050", "", "", "", "valid"],
    ["ab 12345678", "2026/11/06", "e_invoice", "taxable", "525", "", "", "", "valid"],
    ["AB12345679", "2026/11/05", "triplicate", "taxable", "2100", "2000", "50", BUYER, ""],
    ["AB12345680", "2026/11/05", "triplicate", "taxable", "2100", "2000", "100", BAD_BUYER, ""],
]


def test_precheck_codes_and_commit(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    batch_id = _upload(o, _csv(ROWS))
    batch = o.import_batch(batch_id)
    assert _codes(batch) == [
        ("ok", None),
        ("error", "invoice_no_invalid"),
        ("error", "duplicate_in_file"),
        ("error", "amount_mismatch"),
        ("error", "tax_id_invalid"),
    ]
    # 欄位與選項的白話名稱由後端輸出；範本表頭與欄位一致（裁定 R-29）
    fields = {f["key"]: f for f in batch["fields"]}
    assert [f["label"] for f in batch["fields"]] == list(external.TEMPLATE_COLUMNS)
    assert fields["invoice_kind"]["options"][1] == {"value": "triplicate", "label": "三聯式手開"}
    messages = {r["row_no"]: r["message"] for r in batch["rows"] if r["code"]}
    assert any("第" in m and "AB12345678" in m for m in messages.values())

    errors = [r["row_no"] for r in batch["rows"] if r["level"] == "error"]
    res = o.import_verb(batch_id, "skip", {"rows": errors, "skip": True})
    assert res.status_code == 200, res.text
    res = o.import_verb(batch_id, "confirm")
    assert res.status_code == 200, res.text
    assert o.import_batch(batch_id)["result"] == {"registered": 1, "skipped": 0}

    [inv] = _external(o)
    assert (inv["number"], inv["status"], inv["origin"], inv["external_kind"]) == (
        "AB12345678",
        "registered",
        "external",
        "e_invoice",
    )
    assert (inv["source_kind"], str(inv["source_id"])) == ("external_csv", batch_id)
    assert (inv["period"], inv["kind"], inv["tax_type"]) == ("11512", "b2c", "1")
    assert (inv["taxable_net"], inv["taxable_tax"], inv["total_amount"]) == (1000, 50, 1050)
    assert inv["issued_at"].isoformat().startswith("2026-11-04T16:00")  # 臺灣 11/05 00:00
    [line] = o.lines_of(inv["id"])
    assert (line["tax_type"], line["amount"]) == ("1", 1050)
    [event] = o.events_of("invoice.registered")
    payload = event["payload"]
    assert (payload["origin"], payload["external_kind"], payload["voided"]) == (
        "external",
        "e_invoice",
        False,
    )
    assert (payload["net"], payload["tax"], payload["number"]) == (1000, 50, "AB12345678")
    assert event["occurred_on"] == date(2026, 11, 5)
    # 外部發票不送加值中心
    assert o.jobs_of("einvoice.issue") == []
    assert o.events_of("invoice.issued") == []


def test_second_upload_existing_and_permissions(
    einv_owner: EinvUser, erp_app: TestClient, prod_engine: Engine
):
    o = einv_owner
    company = o.ready_einvoice()
    data = _csv([ROWS[0], ROWS[3][:5] + ["2000", "100", BUYER, "voided"]])
    first = _upload(o, data)
    assert _codes(o.import_batch(first)) == [("ok", None), ("ok", None)]
    assert o.import_verb(first, "confirm").status_code == 200
    rows = _external(o)
    assert [(r["number"], r["status"], r["kind"]) for r in rows] == [
        ("AB12345678", "registered", "b2c"),
        ("AB12345679", "voided", "b2b"),
    ]
    assert rows[1]["external_kind"] == "triplicate"
    assert [e["payload"]["voided"] for e in o.events_of("invoice.registered")] == [False, True]

    # 記帳士可以上傳；同一份檔案再上傳是已登錄過（existing），確認時略過
    keeper = EinvUser(erp_app.app, prod_engine, "boss@firm.example.com")
    engage_by_company(o, keeper, create_firm(keeper))
    keeper.company_id = company
    again = _upload(keeper, data)
    assert _codes(keeper.import_batch(again)) == [
        ("existing", "invoice_exists"),
        ("existing", "invoice_exists"),
    ]
    assert keeper.import_verb(again, "confirm").status_code == 200
    assert keeper.import_batch(again)["result"] == {"registered": 0, "skipped": 2}
    assert len(_external(o)) == 2

    # 倉管看得到電子發票，但不能登錄外部發票
    clerk = EinvUser(erp_app.app, prod_engine, "clerk@example.com")
    add_member(prod_engine, clerk, company, "warehouse")
    body = {
        "file_name": "x.csv",
        "content_base64": base64.b64encode(data).decode(),
        "params": {},
    }
    assert error(clerk.post(f"/api/v1/imports/{KIND}/upload", body)) == (403, "permission_denied")
    assert error(clerk.post(EXTERNAL, {})) == (403, "permission_denied")


def test_zero_rated_and_filed_period(einv_owner: EinvUser):
    o = einv_owner
    o.ready_einvoice()
    header = list(external.TEMPLATE_COLUMNS)
    rows = [
        ["ZR00000001", "2026/11/05", "e_invoice", "zero_rated", "5000", "", "", "", "", "2", "71"],
        ["ZR00000002", "2026/11/05", "e_invoice", "zero_rated", "5000", "", "", "", "", "2", ""],
        ["ZR00000003", "2026/11/05", "e_invoice", "exempt", "300", "300", "5", "", "", "", ""],
        ["ZR00000004", "2026/11/05", "e_invoice", "taxable", "10.5", "", "", "", "", "", ""],
    ]
    batch = o.import_batch(_upload(o, _csv(rows, header)))
    assert _codes(batch) == [
        ("ok", None),
        ("error", "zero_tax_reason_required"),
        ("error", "amount_mismatch"),
        ("error", "amount_invalid"),
    ]
    # 所屬營業稅期已申報：warning（仍可登錄）
    with o.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_vat_period (company_id, period, cycle, status, result_json,"
                " filed_at, created_at, updated_at)"
                " VALUES (:c, '11512', 'bimonthly', 'filed', '{}', now(), now(), now())"
            ),
            {"c": o.company_id},
        )
    batch_id = _upload(o, _csv(rows[:1], header), "again.csv")
    assert _codes(o.import_batch(batch_id)) == [("warning", "vat_period_filed")]
    assert o.import_verb(batch_id, "confirm").status_code == 200
    [inv] = _external(o)
    assert (inv["tax_type"], inv["zero_tax_sales_amount"], inv["customs_clearance_mark"]) == (
        "2",
        5000,
        "2",
    )
    assert (inv["zero_tax_reason"], inv["taxable_net"], inv["sales_amount"]) == ("71", 0, 0)


# --- 單張登錄與平台加值中心的提醒 ---------------------------------------------------------


def _momo_reminder(o: EinvUser) -> dict[str, Any]:
    o.ready_einvoice()
    o.set_opening("2026-11-01")
    assert o.post(f"{OPENING}/skip", {}).status_code == 200
    momo = o.create_doc(
        CHANNELS,
        {"kind": "momo_store", "display_name": "momo 好客店", "external_shop_id": "momo 好客店"},
    )
    statement = o.ingest_payout(
        {
            "channel_account_id": momo,
            "kind": "monthly_settlement",
            "statement_key": "H101-202611",
            "period_from": "2026-11-01",
            "period_to": "2026-11-30",
            "net_amount": 0,
            "lines": [],
            "invoice_split": [
                {"label": "mo 點折抵", "amount": 300, "issue_via": "platform_value_center"}
            ],
        }
    )
    assert o.payout_verb(statement, "confirm", {}).status_code == 200
    [reminder] = o.ok(o.get(f"{EINV}/platform-reminders"))["items"]
    return reminder


def _body(**kw: Any) -> dict[str, Any]:
    return {
        "invoice_no": "MO-00000001",
        "invoice_date": "2026-11-30",
        "external_kind": "e_invoice",
        "tax_type": "taxable",
        "total": 300,
        "buyer_tax_id": "53100003",
        **kw,
    }


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch)  # 2027-01-10：11 月已經結束（要在使用者登入之前）


def test_manual_register_with_reminder(pinned: None, einv_owner: EinvUser):
    o = einv_owner
    reminder = _momo_reminder(o)
    assert (reminder["label"], reminder["amount"]) == ("mo 點折抵", 300)

    assert error(o.post(EXTERNAL, _body(invoice_no="MO1"))) == (422, "invoice_no_invalid")
    assert error(o.post(EXTERNAL, _body(buyer_tax_id=BAD_BUYER))) == (422, "tax_id_invalid")
    assert error(o.post(EXTERNAL, _body(net=280, tax=15))) == (422, "amount_mismatch")
    assert error(o.post(EXTERNAL, _body(extra=1))) == (422, "payload_invalid")
    missing = str(uuid.uuid4())
    assert error(o.post(EXTERNAL, _body(reminder_id=missing))) == (404, "record_missing")

    res = o.post(EXTERNAL, _body(reminder_id=reminder["id"]))
    assert res.status_code == 200, res.text
    invoice_id = res.json()["result"]
    inv = o.invoice(invoice_id)
    assert (inv["number"], inv["status"], inv["source_kind"], inv["kind"]) == (
        "MO00000001",
        "registered",
        "external_manual",
        "b2b",
    )
    assert (inv["taxable_net"], inv["taxable_tax"], inv["sales_amount"]) == (286, 14, 286)
    [row] = o.rows("SELECT * FROM einvoice_platform_reminder")
    assert (row["status"], str(row["invoice_id"])) == ("registered", invoice_id)
    assert o.ok(o.get(f"{EINV}/platform-reminders"))["items"] == []
    [done] = o.ok(o.get(f"{EINV}/platform-reminders?status=registered"))["items"]
    assert done["id"] == reminder["id"]

    # 同號碼再登錄
    assert error(o.post(EXTERNAL, _body())) == (409, "invoice_no_taken")
    assert error(o.post(EXTERNAL, _body(invoice_no="MO00000002", reminder_id=reminder["id"]))) == (
        409,
        "reminder_registered",
    )
    # 不同期別的同一個號碼可以登錄（號碼在期別內唯一，裁定 T7-c1）
    res = o.post(EXTERNAL, _body(invoice_date="2027-01-05"))
    assert res.status_code == 200, res.text
    assert o.invoice(res.json()["result"])["period"] == "11602"
    audit = o.ok(o.get("/api/v1/company/audit?event=einvoice.external.register"))
    assert audit["items"][0]["event_label"] == "登錄外部發票"


# --- 401 銷項資料（T12 交接：外部登錄要寫入 vat_source 讀的欄位） ------------------------------


def test_registered_rows_feed_401(einv_owner: EinvUser, prod_engine: Engine):
    o = einv_owner
    company = o.ready_einvoice()
    bodies = [
        _body(invoice_no="EX00000001", total=1050, buyer_tax_id=None),
        _body(
            invoice_no="EX00000002",
            external_kind="triplicate",
            total=2100,
            net=2000,
            tax=100,
            buyer_tax_id=BUYER,
        ),
        _body(
            invoice_no="EX00000003",
            tax_type="zero_rated",
            total=5000,
            buyer_tax_id=BUYER,
            zero_tax_reason="71",
            customs_clearance_mark="2",
        ),
        _body(
            invoice_no="EX00000004",
            external_kind="cash_register_duplicate",
            tax_type="exempt",
            total=300,
            buyer_tax_id=None,
        ),
        _body(invoice_no="EX00000005", total=525, buyer_tax_id=None, voided=True),
    ]
    for body in bodies:
        res = o.post(EXTERNAL, body)
        assert res.status_code == 200, res.text
    assert all(r["external_kind"] for r in _external(o))
    with Session(prod_engine) as db:
        summary = EInvoiceVatSource().period_summary(db, uuid.UUID(company), "11512")
    assert (summary.invoices_used, summary.voided_count) == (5, 1)
    assert summary.voided_invoice_nos == ["EX00000005"]
    assert (summary.einvoice_taxable_net, summary.einvoice_taxable_tax) == (1000, 50)
    assert summary.b2c_inclusive_total == 1050
    assert (summary.triplicate_net, summary.triplicate_tax) == (2000, 100)
    assert (summary.zero_rated_customs, summary.zero_rated_non_customs) == (5000, 0)
    assert summary.exempt == 300
    assert summary.external_by_kind["triplicate"] == {
        "count": 1,
        "net": 2000,
        "tax": 100,
        "total": 2100,
    }
    assert summary.external_by_kind["e_invoice"] == {
        "count": 2,
        "net": 6000,
        "tax": 50,
        "total": 6050,
    }
