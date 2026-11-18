"""B2B 的 A4 證明聯（Task 13）。"""

import uuid
from datetime import UTC, datetime

from src.modules.einvoice import pdf
from src.modules.einvoice.entity import EinvoiceRow, EinvoiceSettingRow
from tests.erp.einvoice.helpers import EINV, EinvUser
from tests.prod_helpers import error


def test_fields_and_pdf(einv_owner: EinvUser):
    inv = EinvoiceRow(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        origin="system",
        provider="simulated",
        kind="b2b",
        tax_type="1",
        status="issued",
        number="ZZ00000001",
        random_number="1234",
        period="11512",
        issued_at=datetime(2026, 11, 5, 2, tzinfo=UTC),
        buyer_tax_id="12345675",
        buyer_name="乙公司",
        sales_amount=10000,
        tax_amount=500,
        total_amount=10500,
    )
    setting = EinvoiceSettingRow(company_id=inv.company_id, seller_name="測試商行")
    fields = pdf.proof_fields(inv, setting, seller_tax_id="24549210")
    assert fields["barcode"] == "11512ZZ000000011234" and len(fields["barcode"]) == 19
    assert fields["period_label"] == "115年11-12月"
    assert (fields["date"], fields["number_label"]) == ("2026-11-05", "ZZ-00000001")
    assert fields["total_words"] == "壹萬零伍佰元整"
    assert pdf.chinese_amount(100000) == "壹拾萬元整"
    assert pdf.chinese_amount(1001) == "壹仟零壹元整"

    o = einv_owner
    o.ready_einvoice()
    _s, rid = o.sell(buyer_tax_id="12345675", buyer={"name": "乙公司", "address": "臺北市"})
    _s2, rid_b2c = o.sell()
    o.run_jobs()
    b2b, b2c = o.invoice_of(rid), o.invoice_of(rid_b2c)
    res = o.get(f"{EINV}/invoices/{b2b['id']}/proof.pdf")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/pdf"
    assert res.content.startswith(b"%PDF")
    assert error(o.get(f"{EINV}/invoices/{b2c['id']}/proof.pdf")) == (409, "not_b2b")
    other = uuid.uuid4()
    assert error(o.get(f"{EINV}/invoices/{other}/proof.pdf")) == (404, "doc_missing")
