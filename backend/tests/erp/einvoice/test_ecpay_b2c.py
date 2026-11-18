"""綠界轉接器（B2C）：欄位對應、錯誤分類、金鑰與載具遮蔽、模擬模式拒絕建構、作廢折讓查詢驗證。

全部透過 `EcpayStub`（`httpx.MockTransport`）進行，不連外。"""

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from loguru import logger
from pydantic import SecretStr
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.einvoice import issuing
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    IssueLine,
    IssueRequest,
    ProviderError,
    ProviderRef,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.modules.einvoice.providers.ecpay import b2c
from src.modules.einvoice.providers.ecpay import stub as stub_module
from src.modules.einvoice.providers.ecpay.crypto import encrypt_data
from src.modules.einvoice.providers.ecpay.provider import CREDENTIAL_KINDS, EcpayProvider
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.platform import credentials, http
from src.platform.context import CommandContext, WorkspaceRow
from tests.erp.einvoice.helpers import EinvUser

CARRIER = "/ABC1234"
NOW = datetime(2026, 11, 5, 2, 0, tzinfo=UTC)  # 臺灣時間 2026-11-05 10:00


@pytest.fixture
def stub() -> Iterator[EcpayStub]:
    """綠界替身裝成外送 HTTP 的傳輸層（測試結束由上層 `deny_transport` 還原為拒絕連線）。"""
    s = EcpayStub()
    http.set_transport_for_tests(s.transport())
    yield s


def _provider(settings: Settings) -> EcpayProvider:
    return EcpayProvider(
        settings,
        environment="test",
        merchant_id=STUB_MERCHANT_ID,
        hash_key=SecretStr(STUB_HASH_KEY),
        hash_iv=SecretStr(STUB_HASH_IV),
    )


@pytest.fixture
def provider(prod_settings: Settings, stub: EcpayStub) -> EcpayProvider:
    return _provider(prod_settings)


@pytest.fixture
def via_stub(einv_owner: EinvUser, stub: EcpayStub) -> Iterator[EinvUser]:
    """送出工作改用接上替身的綠界轉接器。"""
    p = _provider(einv_owner.app_settings)
    with factory.override(lambda _cid, _env: p):
        yield einv_owner


def _line(amount: int, *, seq: int = 1, qty: str = "1", tax: str = "1") -> IssueLine:
    q = Decimal(qty)
    return IssueLine(
        seq, f"商品{seq}", q, "個", (Decimal(amount) / q).quantize(Decimal("0.01")), amount, tax
    )  # type: ignore[arg-type]


def _request(relate: str | None = None, **fields: object) -> IssueRequest:
    base: dict[str, object] = {
        "relate_number": relate or issuing.relate_number(uuid.uuid4()),
        "kind": "b2c",
        "buyer_tax_id": None,
        "buyer_name": None,
        "buyer_email": "buyer@example.com",
        "buyer_address": None,
        "carrier_type": "vendor",
        "carrier_id": None,
        "donate_npoban": None,
        "print_mark": False,
        "tax_type": "1",
        "zero_tax_reason": None,
        "customs_clearance_mark": None,
        "sales_amount": 1050,
        "zero_tax_sales_amount": 0,
        "free_tax_sales_amount": 0,
        "tax_amount": 0,
        "total_amount": 1050,
        "lines": [_line(1050)],
        "remark": None,
    }
    base.update(fields)
    return IssueRequest(**base)  # type: ignore[arg-type]


def _ref(relate: str, **fields: object) -> ProviderRef:
    base: dict[str, object] = {
        "relate_number": relate,
        "kind": "b2c",
        "number": None,
        "issued_on": None,
    }
    base.update(fields)
    return ProviderRef(**base)  # type: ignore[arg-type]


@pytest.fixture
def log_lines() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


# --- 開立的欄位對應 --------------------------------------------------------------------------


def test_issue_mapping_via_stub(via_stub: EinvUser, stub: EcpayStub):
    o = via_stub
    o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    _shipment, donated_rid = o.sell(npoban="168001")
    o.run_jobs()
    inv = o.invoice_of(rid)
    donated = o.invoice_of(donated_rid)
    assert (inv["status"], inv["number"]) == ("issued", "ST00000000")
    assert (donated["status"], donated["number"]) == ("issued", "ST00000001")
    sent, sent_donated = stub.data_of(b2c.ISSUE)
    relate = issuing.relate_number(uuid.UUID(str(inv["id"])))
    assert sent["RelateNumber"] == relate and len(relate) <= 30
    assert sent["MerchantID"] == STUB_MERCHANT_ID
    assert (sent["CarrierType"], sent["CarrierNum"]) == ("3", CARRIER)
    assert (sent["Donation"], sent["LoveCode"], sent["Print"]) == ("0", "", "0")
    assert (sent["TaxType"], sent["InvType"], sent["vat"]) == ("1", "07", "1")
    assert sent["SalesAmount"] == 10500
    [item] = sent["Items"]
    # 明細單價是元（含稅）
    assert (item["ItemPrice"], item["ItemCount"], item["ItemAmount"]) == (10500, 1, 10500)
    assert (sent_donated["Donation"], sent_donated["LoveCode"]) == ("1", "168001")
    assert (sent_donated["CarrierType"], sent_donated["Print"]) == ("", "0")
    # 開立時間取綠界回傳的時間（臺灣時間）
    assert inv["issued_at"] is not None and inv["period"] is not None


def test_relate_number_fits_and_is_case_insensitive_safe():
    """綠界查詢文件的上限 30 字、大小寫視為相同：Base32 只有大寫與數字，26 字、可還原。"""
    for _ in range(50):
        invoice_id = uuid.uuid4()
        relate = issuing.relate_number(invoice_id)
        assert len(relate) == 26 and relate.isalnum() and relate == relate.upper()
        assert issuing.relate_number(invoice_id) == relate


def test_issue_mapping_tax_types_and_zero_line(provider: EcpayProvider, stub: EcpayStub):
    # 免稅：SpecialTaxType 8；0 元明細照送（文件沒有禁止，決策 9）
    provider.issue(_request(tax_type="3", lines=[_line(1050), _line(0, seq=2)], total_amount=1050))
    # 零稅率：通關註記與零稅率原因
    provider.issue(_request(tax_type="2", zero_tax_reason="71", customs_clearance_mark="1"))
    # 數量有小數：單價＝含稅金額 ÷ 數量（最多 7 位小數）
    provider.issue(_request(lines=[_line(1050, qty="3")]))
    exempt, zero, fractional = stub.data_of(b2c.ISSUE)
    assert exempt["SpecialTaxType"] == 8 and "ClearanceMark" not in exempt
    assert [(i["ItemAmount"], i["ItemPrice"]) for i in exempt["Items"]] == [(1050, 1050), (0, 0)]
    assert (zero["ClearanceMark"], zero["ZeroTaxRateReason"]) == ("1", "71")
    assert "SpecialTaxType" not in zero
    [item] = fractional["Items"]
    assert (item["ItemCount"], item["ItemPrice"], item["ItemAmount"]) == (3, 350, 1050)


# --- 錯誤分類 ------------------------------------------------------------------------------


def test_error_classification(provider: EcpayProvider, stub: EcpayStub):
    req = _request()
    stub.set_mode("down")
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert exc.value.kind == "retryable"
    stub.set_mode("ok")

    stub.set_mode("timeout_after_commit")
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert exc.value.kind == "ambiguous"
    found = provider.query(_ref(req.relate_number))
    [recorded] = stub.invoices.values()
    assert found.found and found.number == recorded["number"] == "ST00000000"
    assert found.random_number == recorded["random"]

    stub.set_mode("reject_next", code=1200125, message="統一編號檢查碼驗證失敗")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert exc.value.kind == "rejected" and "統一編號" in exc.value.message

    stub.set_mode("reject_next", code=9999999, message="未知的錯誤")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert exc.value.kind == "rejected" and "（代碼 9999999）" in exc.value.message
    assert "未知的錯誤" in exc.value.message

    # 財政部系統維護：可重試
    stub.set_mode("reject_next", code=9000001, message="財政部系統異常")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert exc.value.kind == "retryable"


def test_duplicate_relate_number_maps_to_kind(provider: EcpayProvider, stub: EcpayStub):
    """必要測試（Task 3 交接 C2）：綠界回 RelateNumber 重複 → `duplicate_relate_number`。"""
    req = _request()
    first = provider.issue(req)
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert (exc.value.kind, exc.value.code) == ("rejected", "duplicate_relate_number")
    # 大小寫視為相同（綠界文件）
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request(req.relate_number.lower()))
    assert exc.value.code == "duplicate_relate_number"
    # 不依賴代碼：退回的代碼不認得、但以 RelateNumber 查得到 → 一樣是重複
    stub.set_mode("reject_next", code=7654321, message="其他錯誤")
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert exc.value.code == "duplicate_relate_number"
    assert (
        len(stub.invoices) == 1 and provider.query(_ref(req.relate_number)).number == first.number
    )


def test_timeout_after_commit_flow_issues_once(via_stub: EinvUser, stub: EcpayStub):
    """送出工作：處理完但逾時 → ambiguous；下一次先查詢，查到同一張，綠界只開一張。"""
    o = via_stub
    o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    stub.set_mode("timeout_after_commit")
    o.run_jobs("einvoice.issue")
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["needs_query"], inv["number"]) == ("issuing", True, None)
    o.make_due()
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert (inv["status"], inv["number"]) == ("issued", "ST00000000")
    assert len(stub.data_of(b2c.ISSUE)) == 1 and len(stub.invoices) == 1
    [recorded] = stub.invoices.values()
    assert inv["issued_at"] == b2c.parse_datetime(recorded["created"])


def test_secrets_masked_in_errors_and_logs(
    via_stub: EinvUser, stub: EcpayStub, provider: EcpayProvider, log_lines: list[str]
):
    """Review Focus 2：綠界在錯誤訊息裡帶回 HashKey、HashIV 與載具 → 都遮蔽。"""
    leak = f"驗證失敗 HashKey={STUB_HASH_KEY} IV {STUB_HASH_IV} 載具 {CARRIER}"
    stub.set_mode("reject_next", code=7777777, message=leak)
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request(carrier_type="3J0002", carrier_id=SecretStr(CARRIER)))
    for secret in (STUB_HASH_KEY, STUB_HASH_IV, CARRIER):
        assert secret not in exc.value.message and secret not in repr(exc.value)
    assert "（代碼 7777777）" in exc.value.message

    o = via_stub
    o.ready_einvoice()
    _shipment, rid = o.sell(carrier_type="3J0002", carrier_id=CARRIER)
    stub.set_mode("reject_next", code=7777777, message=leak)
    o.run_jobs()
    inv = o.invoice_of(rid)
    assert inv["status"] == "rejected" and inv["last_error_code"] == "7777777"
    message = inv["last_error_message"] or ""
    assert "7777777" in message
    for secret in (STUB_HASH_KEY, STUB_HASH_IV, CARRIER):
        assert secret not in message
        assert all(secret not in line for line in log_lines), secret
    assert log_lines  # 確實攔到外送的日誌


def test_constructor_refuses_simulation(test_settings: Settings):
    """Review Focus 4：模擬模式不能建立綠界轉接器。"""
    with pytest.raises(RuntimeError):
        _provider(test_settings)


# --- 作廢、折讓、查詢、驗證 ---------------------------------------------------------------


def test_void_allowance_query_verify(
    provider: EcpayProvider, stub: EcpayStub, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    req = _request()
    issued = provider.issue(req)
    assert issued.issued_at == NOW and len(issued.random_number) == 4
    status = provider.query(_ref(req.relate_number))
    assert (status.found, status.uploaded, status.voided, status.issued_at) == (
        True,
        False,
        False,
        NOW,
    )
    stub.mark_uploaded(issued.number)
    assert provider.query(_ref(req.relate_number)).uploaded is True
    assert provider.query(_ref(issuing.relate_number(uuid.uuid4()))).found is False

    # 折讓：含稅 105 元（未稅 100、稅 5）
    allowance = provider.allowance(
        AllowanceRequest(
            allowance_number="AL-202611-0001",
            kind="b2c",
            invoice_number=issued.number,
            invoice_issued_on=date(2026, 11, 5),
            buyer_tax_id=None,
            buyer_name=None,
            buyer_email="buyer@example.com",
            lines=[_line(105)],
            amount=100,
            tax_amount=5,
        )
    )
    [sent] = stub.data_of(b2c.ALLOWANCE)
    assert (sent["InvoiceNo"], sent["InvoiceDate"], sent["AllowanceAmount"]) == (
        issued.number,
        "2026-11-05",
        105,
    )
    assert [i["ItemAmount"] for i in sent["Items"]] == [105]
    assert (sent["AllowanceNotify"], sent["NotifyMail"]) == ("E", "buyer@example.com")
    assert "AL-202611-0001" not in str(sent)  # 折讓單號由綠界產生
    assert allowance.provider_allowance_no and len(allowance.provider_allowance_no) == 16
    assert allowance.issued_at == NOW
    aref = _ref(
        req.relate_number,
        number=issued.number,
        allowance_number="AL-202611-0001",
        provider_allowance_no=allowance.provider_allowance_no,
    )
    assert (provider.query(aref).found, provider.query(aref).voided) == (True, False)
    # 沒有綠界的折讓單號就查不了
    with pytest.raises(ProviderError) as exc:
        provider.query(_ref(req.relate_number, allowance_number="AL-202611-0001"))
    assert exc.value.kind == "unsupported"

    provider.void_allowance(
        VoidAllowanceRequest(
            kind="b2c",
            invoice_number=issued.number,
            allowance_number="AL-202611-0001",
            provider_allowance_no=allowance.provider_allowance_no,
            reason="退貨取消，客戶改要換貨並重新議價",
        )
    )
    [sent_void_allowance] = stub.data_of(b2c.ALLOWANCE_INVALID)
    assert sent_void_allowance["AllowanceNo"] == allowance.provider_allowance_no
    assert len(sent_void_allowance["Reason"]) <= 20
    assert provider.query(aref).voided is True

    # 作廢
    provider.void(
        VoidRequest(
            relate_number=req.relate_number,
            kind="b2c",
            number=issued.number,
            issued_on=date(2026, 11, 5),
            reason="開錯",
        )
    )
    [sent_void] = stub.data_of(b2c.INVALID)
    assert (sent_void["InvoiceNo"], sent_void["InvoiceDate"], sent_void["Reason"]) == (
        issued.number,
        "2026-11-05",
        "開錯",
    )
    assert provider.query(_ref(req.relate_number)).voided is True

    # 手機條碼與捐贈碼驗證
    assert provider.verify_mobile_barcode(CARRIER) is True
    stub.missing_barcodes.add("/XYZ9999")
    assert provider.verify_mobile_barcode("/XYZ9999") is False
    assert provider.verify_love_code("168001") is True
    stub.missing_love_codes.add("999")
    assert provider.verify_love_code("999") is False


def test_query_without_issued_at_is_ambiguous(provider: EcpayProvider, stub: EcpayStub):
    """查到發票但沒有開立時間：不以「現在」代替（Task 3 審查 m-1）。"""
    req = _request()
    provider.issue(req)
    [recorded] = stub.invoices.values()
    recorded["created"] = ""
    with pytest.raises(ProviderError) as exc:
        provider.query(_ref(req.relate_number))
    assert exc.value.kind == "ambiguous"


def test_capabilities(provider: EcpayProvider):
    # B2B 存證在 Task 6 接上（test_ecpay_b2b.py）
    caps = provider.capabilities()
    assert caps.cancel_for_reissue is False and caps.vendor_member_carrier is True


def test_factory_builds_from_db(einv_owner: EinvUser, stub: EcpayStub):
    """`from_db` 讀特店編號與金鑰（建構時就讀出，呼叫時資料庫連線已關閉也能用）。"""
    o = einv_owner
    company_id = uuid.UUID(o.ready_einvoice())
    o.set_einvoice(merchant_id_test=STUB_MERCHANT_ID, merchant_id_live=STUB_MERCHANT_ID)
    with Session(o.engine, expire_on_commit=False) as db:
        company = db.get(WorkspaceRow, company_id)
        ctx = CommandContext(
            db=db,
            session_row=None,
            workspace=company,
            now=clock.utcnow(),
            settings=o.app_settings,
            mode="production",
        )
        values = {"hash_key": STUB_HASH_KEY, "hash_iv": STUB_HASH_IV}
        for kind in CREDENTIAL_KINDS.values():
            credentials.put(ctx, kind, values)
        db.commit()
    with factory.override(None), Session(o.engine) as db:
        built = factory.get_provider(o.app_settings, db, company_id, environment="live")
    assert isinstance(built, EcpayProvider)
    result = built.issue(_request())
    assert result.number == "ST00000000"


# --- Fix round 1 ---------------------------------------------------------------------------


def _wrap(stub: EcpayStub, override: Callable[[str], httpx.Response | None]) -> None:
    """替身前面再包一層：`override(path)` 回傳 Response 時直接回它，回 None 時交給替身。"""

    def handler(request: httpx.Request) -> httpx.Response:
        replaced = override(request.url.path)
        return replaced if replaced is not None else stub.handle(request)

    http.set_transport_for_tests(httpx.MockTransport(handler))


def _reply(data: dict | None = None, *, trans_code: int = 1, trans_msg: str = "") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "MerchantID": STUB_MERCHANT_ID,
            "RpHeader": {"Timestamp": 0},
            "TransCode": trans_code,
            "TransMsg": trans_msg,
            "Data": encrypt_data(data or {}, STUB_HASH_KEY, STUB_HASH_IV),
        },
    )


def test_rejection_with_failed_followup_query_is_ambiguous(
    provider: EcpayProvider, stub: EcpayStub
):
    """I-1：退回後補查逾時 → ambiguous（下一次先查詢），不是 rejected。"""
    req = _request()
    provider.issue(req)  # 綠界那邊其實已經開好

    def query_times_out(path: str) -> httpx.Response | None:
        if path == b2c.GET_ISSUE:
            raise httpx.ReadTimeout("查詢逾時")
        return None

    _wrap(stub, query_times_out)
    stub.set_mode("reject_next", code=7654321, message="其他錯誤")
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert (exc.value.kind, exc.value.code) == ("ambiguous", "7654321")


def test_rejection_found_without_date_is_ambiguous(provider: EcpayProvider, stub: EcpayStub):
    """I-1：補查查到發票但沒有開立時間 → ambiguous，不是 rejected。"""
    req = _request()
    provider.issue(req)
    [recorded] = stub.invoices.values()
    recorded["created"] = ""
    stub.set_mode("reject_next", code=7654321, message="其他錯誤")
    with pytest.raises(ProviderError) as exc:
        provider.issue(req)
    assert exc.value.kind == "ambiguous"
    # 補查明確查無資料時維持 rejected
    stub.set_mode("reject_next", code=7654321, message="其他錯誤")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert (exc.value.kind, exc.value.code) == ("rejected", "7654321")


def test_issue_response_without_date_is_ambiguous(
    provider: EcpayProvider, stub: EcpayStub, monkeypatch: pytest.MonkeyPatch
):
    """M-1：開立回應沒有 InvoiceDate → ambiguous（issued_at_missing），不以「現在」代替。"""
    monkeypatch.setattr(stub_module, "_now_text", lambda: "")
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert (exc.value.kind, exc.value.code) == ("ambiguous", "issued_at_missing")


def test_verify_masks_codes(provider: EcpayProvider, stub: EcpayStub):
    """M-2：驗證失敗時，綠界原文帶回的條碼與捐贈碼都遮蔽。"""

    def echo(path: str) -> httpx.Response | None:
        if path == b2c.CHECK_BARCODE:
            return _reply({"RtnCode": 7777777, "RtnMsg": f"條碼 {CARRIER} 查詢失敗"})
        if path == b2c.CHECK_LOVE_CODE:
            return _reply({"RtnCode": 7777777, "RtnMsg": "捐贈碼 1680001 查詢失敗"})
        return None

    _wrap(stub, echo)
    with pytest.raises(ProviderError) as exc:
        provider.verify_mobile_barcode(CARRIER)
    assert CARRIER not in exc.value.message and "7777777" in exc.value.message
    with pytest.raises(ProviderError) as exc:
        provider.verify_love_code("1680001")
    assert "1680001" not in exc.value.message


def test_transcode_errors_classified_separately(provider: EcpayProvider, stub: EcpayStub):
    """M-5：TransCode 是另一個代碼空間：不查 RtnCode 對照表，一律 rejected、代碼加 trans_，
    也不做補查（綠界沒有受理）。"""
    paths: list[str] = []

    def refuse(path: str) -> httpx.Response:
        paths.append(path)
        return _reply(trans_code=9000001, trans_msg=f"解密失敗 {STUB_HASH_KEY}")

    _wrap(stub, refuse)
    with pytest.raises(ProviderError) as exc:
        provider.issue(_request())
    assert (exc.value.kind, exc.value.code) == ("rejected", "trans_9000001")
    assert STUB_HASH_KEY not in exc.value.message and "財政部" not in exc.value.message
    assert paths == [b2c.ISSUE]


def test_routes_by_issue_api():
    """Task 13（T5／T6 RM-3）：已開出的發票依開立時的 API 選端點，不看建構時的旗標。"""
    from src.modules.einvoice.providers.ecpay.provider import EcpayProvider

    provider = EcpayProvider.__new__(EcpayProvider)
    provider.b2b_storage = True
    assert provider._storage("b2b") is True
    assert provider._storage("b2b", "b2c") is False
    provider.b2b_storage = False
    assert provider._storage("b2b") is False
    assert provider._storage("b2c", "b2b_storage") is True
