"""模擬加值中心：號碼依序配發、RelateNumber 擋重複、隨機碼可重現、教學情境與存證確認。"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr

from src.core import clock
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    IssueLine,
    IssueRequest,
    ProviderError,
    ProviderRef,
    VoidRequest,
)
from src.modules.einvoice.providers.simulated import SimulatedProvider, random_number_of

NOW = datetime(2026, 11, 5, 2, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)


def _request(relate: str | None = None, **fields: object) -> IssueRequest:
    base: dict[str, object] = {
        "relate_number": relate or str(uuid.uuid4()),
        "kind": "b2c",
        "buyer_tax_id": None,
        "buyer_name": "王小明",
        "buyer_email": None,
        "buyer_address": None,
        "carrier_type": None,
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
        "lines": [IssueLine(1, "茶葉", Decimal("1"), "個", Decimal("1050.00"), 1050, "1", None)],
        "remark": None,
    }
    return IssueRequest(**{**base, **fields})  # type: ignore[arg-type]


def _ref(relate: str) -> ProviderRef:
    return ProviderRef(relate_number=relate, kind="b2c", number=None, issued_on=None)


def test_numbers_idempotency_and_scenarios():
    company = uuid.uuid4()
    sim = SimulatedProvider(company)
    first_rn, second_rn = str(uuid.uuid4()), str(uuid.uuid4())
    first = sim.issue(_request(first_rn))
    second = sim.issue(_request(second_rn))
    assert (first.number, second.number) == ("ZZ00000000", "ZZ00000001")
    assert first.issued_at == NOW

    # 同一個 RelateNumber 第二次開立被擋下，查詢找得到第一張
    with pytest.raises(ProviderError) as exc:
        sim.issue(_request(first_rn))
    assert (exc.value.kind, exc.value.code) == ("rejected", "duplicate_relate_number")
    found = sim.query(_ref(first_rn))
    assert found.found is True and found.number == "ZZ00000000"
    # 隨機碼以 RelateNumber 計算，兩次相同
    assert first.random_number == random_number_of(first_rn) == found.random_number
    assert len(first.random_number) == 4 and first.random_number.isdigit()

    # 教學情境：買方統編 00000000 被退回（不占號碼）
    with pytest.raises(ProviderError) as exc:
        sim.issue(_request(kind="b2b", buyer_tax_id="00000000"))
    assert (exc.value.kind, exc.value.code) == ("rejected", "SIM_TAX_ID")
    assert "00000000" in exc.value.message and "重送" in exc.value.message

    # 教學情境：載具 /SIMFAIL 回 ambiguous，但加值中心其實已經開立
    fail_rn = str(uuid.uuid4())
    with pytest.raises(ProviderError) as exc:
        sim.issue(_request(fail_rn, carrier_type="3J0002", carrier_id=SecretStr("/SIMFAIL")))
    assert exc.value.kind == "ambiguous"
    assert "/SIMFAIL" not in exc.value.message
    after = sim.query(_ref(fail_rn))
    assert after.found is True and after.number == "ZZ00000002"

    # 存證確認：第一次查詢還沒上傳，之後已上傳
    third_rn = str(uuid.uuid4())
    sim.issue(_request(third_rn))
    assert [sim.query(_ref(third_rn)).uploaded for _ in range(3)] == [False, True, True]
    assert sim.query(_ref(str(uuid.uuid4()))).found is False

    # 作廢後查詢看得到
    sim.void(VoidRequest(third_rn, "b2c", "ZZ00000003", date(2026, 11, 5), "客戶取消"))
    assert sim.query(_ref(third_rn)).voided is True

    # 另一家公司從 ZZ00000000 開始
    other = SimulatedProvider(uuid.uuid4()).issue(_request())
    assert other.number == "ZZ00000000"

    # 能力與驗證
    assert sim.capabilities().cancel_for_reissue is True
    assert sim.verify_love_code("000") is False
    assert sim.verify_love_code("168001") is True
    assert sim.verify_mobile_barcode("/ABC1234") is True
    assert sim.verify_mobile_barcode("ABC1234") is False
    [track] = sim.list_tracks("11512")
    assert (track.track, track.start_no, track.end_no, track.used_count) == ("ZZ", 0, 999, 4)


def _allowance(number: str, invoice_number: str) -> AllowanceRequest:
    return AllowanceRequest(
        allowance_number=number,
        kind="b2c",
        invoice_number=invoice_number,
        invoice_issued_on=date(2026, 11, 5),
        buyer_tax_id=None,
        buyer_name=None,
        buyer_email=None,
        lines=[IssueLine(1, "茶葉", Decimal("1"), "個", Decimal("100.00"), 100, "1", None)],
        amount=95,
        tax_amount=5,
    )


def test_allowance_numbers_per_company():
    """審查 M-3：加值中心的折讓單號依公司各自編，不受其他公司影響。"""
    first, second = SimulatedProvider(uuid.uuid4()), SimulatedProvider(uuid.uuid4())
    first_no = first.issue(_request()).number
    second_no = second.issue(_request()).number
    a1 = first.allowance(_allowance("AL-1", first_no))
    b1 = second.allowance(_allowance("AL-1", second_no))
    a2 = first.allowance(_allowance("AL-2", first_no))
    assert a1.provider_allowance_no == b1.provider_allowance_no == "SIM0000000000001"
    assert a2.provider_allowance_no == "SIM0000000000002"
    with pytest.raises(ProviderError) as exc:
        first.allowance(_allowance("AL-1", first_no))
    assert exc.value.code == "duplicate_allowance_number"
