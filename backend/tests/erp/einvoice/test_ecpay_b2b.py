"""綠界轉接器（B2B 存證）：開立的未稅金額與稅額、零稅率、作廢與折讓送到 B2B 端點、查詢的上傳旗標。

全部透過 `EcpayStub`（`httpx.MockTransport`）進行，不連外。"""

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice import issuing
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    IssueLine,
    IssueRequest,
    ProviderError,
    ProviderRef,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay import b2b, b2c, errors
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.modules.einvoice.providers.ecpay.stub import (
    DUPLICATE_CODE,
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.platform import http

BUYER = "12345675"
NOW = datetime(2026, 11, 5, 2, 0, tzinfo=UTC)  # 臺灣時間 2026-11-05 10:00
NOW_TEXT = "2026-11-05 10:00:00"
B2C_PATHS = {b2c.ISSUE, b2c.INVALID, b2c.ALLOWANCE, b2c.ALLOWANCE_INVALID, b2c.GET_ISSUE}


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[EcpayStub]:
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    s = EcpayStub()
    http.set_transport_for_tests(s.transport())
    yield s


@pytest.fixture
def provider(prod_settings: Settings, stub: EcpayStub) -> EcpayProvider:
    return EcpayProvider(
        prod_settings,
        environment="test",
        merchant_id=STUB_MERCHANT_ID,
        hash_key=SecretStr(STUB_HASH_KEY),
        hash_iv=SecretStr(STUB_HASH_IV),
    )


def _line(amount: int, *, seq: int = 1, qty: str = "1", tax: str = "1") -> IssueLine:
    q = Decimal(qty)
    return IssueLine(
        seq, f"商品{seq}", q, "個", (Decimal(amount) / q).quantize(Decimal("0.01")), amount, tax
    )  # type: ignore[arg-type]


def _request(**fields: object) -> IssueRequest:
    base: dict[str, object] = {
        "relate_number": issuing.relate_number(uuid.uuid4()),
        "kind": "b2b",
        "buyer_tax_id": BUYER,
        "buyer_name": "買方股份有限公司",
        "buyer_email": "buyer@example.com",
        "buyer_address": "臺北市中正區",
        "carrier_type": None,
        "carrier_id": None,
        "donate_npoban": None,
        "print_mark": False,
        "tax_type": "1",
        "zero_tax_reason": None,
        "customs_clearance_mark": None,
        "sales_amount": 20000,
        "zero_tax_sales_amount": 0,
        "free_tax_sales_amount": 0,
        "tax_amount": 1000,
        "total_amount": 21000,
        "lines": [_line(12000, seq=1, qty="3"), _line(8000, seq=2)],
        "remark": None,
    }
    base.update(fields)
    return IssueRequest(**base)  # type: ignore[arg-type]


def test_b2b_issue_mapping(provider: EcpayProvider, stub: EcpayStub):
    issued = provider.issue(_request())
    assert issued.number == "ST00000000" and len(issued.random_number) == 4
    # 回應沒有開立時間：取我方帶入的 InvoiceTime（送出當下）
    assert issued.issued_at == NOW
    [sent] = stub.data_of(b2b.ISSUE)
    assert sent["MerchantID"] == STUB_MERCHANT_ID
    assert sent["CustomerIdentifier"] == BUYER
    assert (sent["InvType"], sent["TaxType"], sent["InvoiceTime"]) == ("07", "1", NOW_TEXT)
    # 金額未稅，稅額另計
    assert (sent["SalesAmount"], sent["TaxAmount"], sent["TotalAmount"]) == (20000, 1000, 21000)
    first, second = sent["Items"]
    assert (first["ItemAmount"], first["ItemCount"], first["ItemPrice"]) == (12000, 3, 4000)
    assert (second["ItemAmount"], second["ItemPrice"]) == (8000, 8000)
    assert first["ItemTax"] + second["ItemTax"] == 1000
    assert (first["ItemTax"], second["ItemTax"]) == (600, 400)
    for key in ("CarrierType", "Donation", "vat", "ClearanceMark", "ItemTaxType"):
        assert key not in sent and key not in first
    assert stub.data_of(b2c.ISSUE) == []

    # 零稅率：帶零稅率原因與通關註記（數字）
    provider.issue(
        _request(
            tax_type="2",
            zero_tax_reason="71",
            customs_clearance_mark="2",
            sales_amount=0,
            zero_tax_sales_amount=20000,
            tax_amount=0,
            total_amount=20000,
            lines=[_line(20000, tax="2")],
        )
    )
    zero = stub.data_of(b2b.ISSUE)[-1]
    assert (zero["TaxType"], zero["ZeroTaxRateReason"], zero["ClearanceMark"]) == ("2", "71", 2)
    assert (zero["SalesAmount"], zero["TaxAmount"], zero["TotalAmount"]) == (20000, 0, 20000)
    assert zero["Items"][0]["ItemTax"] == 0

    # 免稅：SpecialTaxType 8
    provider.issue(
        _request(
            tax_type="3",
            sales_amount=0,
            free_tax_sales_amount=500,
            tax_amount=0,
            total_amount=500,
            lines=[_line(500, tax="3")],
        )
    )
    exempt = stub.data_of(b2b.ISSUE)[-1]
    assert (exempt["TaxType"], exempt["SpecialTaxType"]) == ("3", 8)
    assert "ClearanceMark" not in exempt

    # 混合稅別不能開 B2B：送出前就退回
    count = len(stub.received)
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request(tax_type="9"))
    assert (exc.value.kind, exc.value.code) == ("rejected", "b2b_mixed_tax")
    assert len(stub.received) == count


def test_b2b_duplicate_relate_number_without_followup_query(
    provider: EcpayProvider, stub: EcpayStub
):
    stub.set_mode("reject_next", code=DUPLICATE_CODE, message="特店自訂編號重複")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert exc.value.code == errors.DUPLICATE_RELATE_NUMBER
    # 其他退回維持 rejected，也不以 RelateNumber 補查（B2B 查詢要號碼與日期）
    stub.set_mode("reject_next")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert (exc.value.kind, exc.value.code) == ("rejected", "1200125")
    assert stub.data_of(b2b.GET_ISSUE) == []


def test_b2b_void_and_allowance(provider: EcpayProvider, stub: EcpayStub):
    req = _request()
    issued = provider.issue(req)
    issued_on = date(2026, 11, 5)

    # 折讓：未稅 200、稅 10
    allowance = provider.allowance(
        AllowanceRequest(
            allowance_number="AL-202611-0001",
            kind="b2b",
            invoice_number=issued.number,
            invoice_issued_on=issued_on,
            buyer_tax_id=BUYER,
            buyer_name="買方股份有限公司",
            buyer_email="buyer@example.com",
            lines=[_line(200, seq=2)],
            amount=200,
            tax_amount=10,
        )
    )
    assert allowance.provider_allowance_no is not None
    assert len(allowance.provider_allowance_no) == 16
    assert allowance.issued_at == NOW
    [sent] = stub.data_of(b2b.ALLOWANCE)
    assert (sent["TotalAmount"], sent["TaxAmount"], sent["AllowanceDate"]) == (200, 10, NOW_TEXT)
    [detail] = sent["Details"]
    assert detail == {
        "OriginalInvoiceNumber": issued.number,
        "OriginalInvoiceDate": "2026-11-05",
        "OriginalSequenceNumber": 2,
        "ItemName": "商品2",
        "ItemCount": 1,
        "ItemPrice": 200,
        "ItemAmount": 200,
        "Tax": 10,
    }
    status = provider.query(
        ProviderRef(
            relate_number=req.relate_number,
            kind="b2b",
            number=issued.number,
            issued_on=issued_on,
            allowance_number="AL-202611-0001",
            provider_allowance_no=allowance.provider_allowance_no,
        )
    )
    assert (status.found, status.voided, status.issued_at) == (True, False, NOW)

    provider.void_allowance(
        VoidAllowanceRequest(
            kind="b2b",
            invoice_number=issued.number,
            allowance_number="AL-202611-0001",
            provider_allowance_no=allowance.provider_allowance_no,
            reason="  ",
        )
    )
    assert stub.data_of(b2b.CANCEL_ALLOWANCE) == [
        {
            "MerchantID": STUB_MERCHANT_ID,
            "AllowanceNo": allowance.provider_allowance_no,
            "Reason": "作廢折讓",
        }
    ]

    provider.void(
        VoidRequest(
            relate_number=req.relate_number,
            kind="b2b",
            number=issued.number,
            issued_on=issued_on,
            reason="開立錯誤，重新開立正確的發票內容給買方公司",
        )
    )
    [void] = stub.data_of(b2b.INVALID)
    assert (void["InvoiceNumber"], void["InvoiceDate"]) == (issued.number, "2026-11-05")
    assert len(void["Reason"]) == 20
    ref = ProviderRef(req.relate_number, "b2b", issued.number, issued_on)
    assert provider.query(ref).voided is True
    # 全部走 B2B 端點
    assert not {r["path"] for r in stub.received} & B2C_PATHS


def test_query_uploaded_flag(provider: EcpayProvider, stub: EcpayStub):
    req = _request()
    issued = provider.issue(req)
    ref = ProviderRef(req.relate_number, "b2b", issued.number, date(2026, 11, 5))
    status = provider.query(ref)
    assert (status.found, status.number, status.random_number) == (
        True,
        issued.number,
        issued.random_number,
    )
    assert (status.uploaded, status.voided, status.issued_at) == (False, False, NOW)
    [sent] = stub.data_of(b2b.GET_ISSUE)
    assert (sent["InvoiceCategory"], sent["InvoiceDate"]) == (0, "2026-11-05")

    stub.mark_uploaded(issued.number)
    assert provider.query(ref).uploaded is True
    # 日期不符時綠界查無資料
    assert (
        provider.query(
            ProviderRef(req.relate_number, "b2b", issued.number, NOW.date().replace(day=6))
        ).found
        is False
    )

    # B2B 只能以號碼與日期查，不能只用 RelateNumber
    with pytest.raises(ProviderError) as exc:
        provider.query(ProviderRef(req.relate_number, "b2b", None, None))
    assert (exc.value.kind, exc.value.code) == ("unsupported", "b2b_query_needs_number")


def test_query_parsing_variants():
    """`RtnData` 是物件或 JSON 字串都接受；上傳失敗（2）不算已上傳；CreateDate 與發票日期不同天時
    以發票日期的 00:00 為開立時間。"""
    data = {
        "InvoiceNumber": "AB12345678",
        "InvoiceDate": "2026-11-05",
        "CreateDate": "2026-11-04 23:59:59",
        "RandomNumber": "1234",
        "Upload_Status": "2",
        "Invalid_Status": "0",
        "Issue_Status": "1",
    }
    status = b2b.parse_invoice_status({"RtnCode": 1, "RtnData": data})
    assert status.uploaded is False
    assert status.issued_at == datetime(2026, 11, 4, 16, 0, tzinfo=UTC)
    assert b2b.parse_invoice_status({"RtnCode": 1, "RtnData": "not json"}).found is False
    with pytest.raises(ProviderError) as exc:
        b2b.parse_invoice_status({"RtnCode": 1, "RtnData": {**data, "InvoiceDate": ""}})
    assert (exc.value.kind, exc.value.code) == ("ambiguous", "issued_at_missing")
