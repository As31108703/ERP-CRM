"""綠界轉接器的字軌：合併大平台授權的配號與已設定的字軌使用張數、新增後啟用、重送不重複新增。

全部透過 `EcpayStub`（`httpx.MockTransport`）進行，不連外。"""

from collections.abc import Iterator

import pytest
from pydantic import SecretStr

from src.config.settings import Settings
from src.modules.einvoice.providers.base import ProviderError, TrackRange
from src.modules.einvoice.providers.ecpay import tracks
from src.modules.einvoice.providers.ecpay.provider import EcpayProvider
from src.modules.einvoice.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayStub,
)
from src.platform import http

PERIOD = "11512"
ADD_PATH = tracks.path("b2c", tracks.ADD)
ENABLE_PATH = tracks.path("b2c", tracks.UPDATE_STATUS)


@pytest.fixture
def stub() -> Iterator[EcpayStub]:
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


def test_year_term():
    assert tracks.year_term("11512") == ("115", 6)
    assert tracks.year_term("11502") == ("115", 1)
    assert tracks.year_term("11608") == ("116", 4)


def test_list_and_add_track(provider: EcpayProvider, stub: EcpayStub):
    stub.default_tracks = False
    stub.add_gov_allocation(PERIOD, "AB", 12345600, 12345649)
    stub.add_gov_allocation(PERIOD, "AB", 12345650, 12345699)
    stub.add_track_setting(PERIOD, "AB", 12345600, 12345699, used=12)
    assert provider.list_tracks(PERIOD) == [
        TrackRange(
            period="11512",
            track="AB",
            start_no=12345600,
            end_no=12345699,
            status="in_use",
            used_count=12,
        )
    ]
    gov = stub.data_of(tracks.path("b2c", tracks.GOV))
    assert gov[-1]["InvoiceYear"] == "115"
    settings = stub.data_of(tracks.path("b2c", tracks.SETTINGS))
    assert (settings[-1]["InvoiceTerm"], settings[-1]["InvoiceCategory"]) == (6, 1)

    # 大平台授權、還沒設定到綠界的區間列為 authorized
    stub.add_gov_allocation(PERIOD, "AB", 12345700, 12345799)
    listed = provider.list_tracks(PERIOD)
    assert [(r.start_no, r.end_no, r.status) for r in listed] == [
        (12345600, 12345699, "in_use"),
        (12345700, 12345799, "authorized"),
    ]

    ack = provider.add_track(TrackRange(PERIOD, "AB", 12345700, 12345749))
    assert ack.provider_ref
    [added] = stub.data_of(ADD_PATH)
    assert added == {
        "MerchantID": STUB_MERCHANT_ID,
        "InvoiceTerm": 6,
        "InvoiceYear": "115",
        "InvType": "07",
        "InvoiceCategory": "1",
        "InvoiceHeader": "AB",
        "InvoiceStart": "12345700",
        "InvoiceEnd": "12345749",
    }
    [enabled] = stub.data_of(ENABLE_PATH)
    assert (enabled["TrackID"], enabled["InvoiceStatus"]) == (ack.provider_ref, 2)
    listed = provider.list_tracks(PERIOD)
    assert [(r.start_no, r.end_no, r.status, r.used_count) for r in listed] == [
        (12345600, 12345699, "in_use", 12),
        (12345700, 12345749, "in_use", 0),
        (12345750, 12345799, "authorized", 0),
    ]

    # 重送同一段：已經啟用，不再新增也不再啟用
    assert provider.add_track(TrackRange(PERIOD, "AB", 12345700, 12345749)) == ack
    assert len(stub.data_of(ADD_PATH)) == 1 and len(stub.data_of(ENABLE_PATH)) == 1


def test_add_existing_disabled_only_enables(provider: EcpayProvider, stub: EcpayStub):
    track_id = stub.add_track_setting(PERIOD, "CD", 10000000, 10000049, status="1")
    ack = provider.add_track(TrackRange(PERIOD, "CD", 10000000, 10000049))
    assert ack.provider_ref == track_id
    assert stub.data_of(ADD_PATH) == []
    assert [d["TrackID"] for d in stub.data_of(ENABLE_PATH)] == [track_id]


def test_add_track_validation(provider: EcpayProvider, stub: EcpayStub):
    for start, end in ((12345601, 12345699), (12345600, 12345698), (12345650, 12345649)):
        with pytest.raises(ProviderError) as exc:
            provider.add_track(TrackRange(PERIOD, "AB", start, end))
        assert (exc.value.kind, exc.value.code) == ("rejected", "track_range_invalid")
    assert stub.received == []


def test_default_track_and_b2b_settings(
    provider: EcpayProvider, stub: EcpayStub, prod_settings: Settings
):
    """替身預設每期一段 ST00000000–ST00000999。B2B 字軌（InvoiceCategory 2）只在 B2B 存證開啟時
    列出（有統編的發票預設走 B2C API，只用 B2C 字軌）。"""
    [default] = provider.list_tracks(PERIOD)
    assert (default.track, default.start_no, default.end_no) == ("ST", 0, 999)
    assert (default.status, default.used_count) == ("in_use", 0)
    stub.add_track_setting(PERIOD, "EF", 20000000, 20000049, used=3, category=2)
    assert [r.track for r in provider.list_tracks(PERIOD)] == ["ST"]
    assert stub.data_of(tracks.path("b2b", tracks.SETTINGS)) == []
    storage = EcpayProvider(
        prod_settings,
        environment="test",
        merchant_id=STUB_MERCHANT_ID,
        hash_key=SecretStr(STUB_HASH_KEY),
        hash_iv=SecretStr(STUB_HASH_IV),
        b2b_storage=True,
    )
    listed = storage.list_tracks(PERIOD)
    assert [(r.track, r.used_count) for r in listed] == [("EF", 3), ("ST", 0)]
    b2b_query = stub.data_of(tracks.path("b2b", tracks.SETTINGS))[-1]
    assert b2b_query["InvoiceCategory"] == 2


def test_new_company_first_track(provider: EcpayProvider, stub: EcpayStub):
    """新公司：還沒授權、還沒設定任何字軌（綠界回「查無資料」）→ 列表是空的；第一段字軌能新增並
    啟用（I-1）。"""
    stub.default_tracks = False
    assert provider.list_tracks(PERIOD) == []
    ack = provider.add_track(TrackRange(PERIOD, "GH", 30000000, 30000049))
    assert len(stub.data_of(ADD_PATH)) == 1
    assert [d["TrackID"] for d in stub.data_of(ENABLE_PATH)] == [ack.provider_ref]
    [track] = provider.list_tracks(PERIOD)
    assert (track.track, track.start_no, track.status) == ("GH", 30000000, "in_use")


@pytest.mark.parametrize("status", ["3", "5", "6"])
def test_add_unusable_segment_rejected(provider: EcpayProvider, stub: EcpayStub, status: str):
    """已停用、待審核、審核不通過的同一段：不送啟用，白話退回（M-3）。"""
    stub.add_track_setting(PERIOD, "CD", 10000000, 10000049, status=status)
    with pytest.raises(ProviderError) as exc:
        provider.add_track(TrackRange(PERIOD, "CD", 10000000, 10000049))
    assert (exc.value.kind, exc.value.code) == ("rejected", "track_unusable")
    assert stub.data_of(ADD_PATH) == [] and stub.data_of(ENABLE_PATH) == []


def test_add_segment_already_in_b2b_rejected(provider: EcpayProvider, stub: EcpayStub):
    stub.add_track_setting(PERIOD, "CD", 10000000, 10000099, category=2)
    with pytest.raises(ProviderError) as exc:
        provider.add_track(TrackRange(PERIOD, "CD", 10000050, 10000099))
    assert (exc.value.kind, exc.value.code) == ("rejected", "track_unusable")
    assert stub.data_of(ADD_PATH) == []


def test_stub_track_status_rules(provider: EcpayProvider, stub: EcpayStub):
    """替身：停用後不能再啟用；不認得的狀態值回錯誤代碼（不是 500）。"""
    track_id = stub.add_track_setting(PERIOD, "CD", 10000000, 10000049, status="3")
    for status in (2, 9):
        result = provider._client.call_raw(
            ENABLE_PATH, {"TrackID": track_id, "InvoiceStatus": status}, write=True
        )
        assert str(result["RtnCode"]) != "1"


def test_parse_settings_variants():
    """InvoiceInfo 是單一物件也接受；InvoiceNo 空白或小於起號為 0 張；其他期別略過。"""
    result = {
        "RtnCode": 1,
        "InvoiceInfo": {
            "TrackID": "1",
            "InvoiceTerm": 6,
            "InvoiceHeader": "ab",
            "InvoiceStart": "10000000",
            "InvoiceEnd": "10000049",
            "InvoiceNo": "",
            "UseStatus": 1,
        },
    }
    [setting] = tracks.parse_settings(result, 6)
    assert (setting.header, setting.used_count, setting.status) == ("AB", 0, "not_enabled")
    assert tracks.parse_settings(result, 5) == []
    # T13 M-7：沒有 UseStatus（缺欄位、空字串）時沒有狀態（可開立）；不認得的非空值才是 unknown
    for raw, expected in ((None, None), ("", None), (" ", None), ("9", "unknown"), (2, "in_use")):
        info = dict(result["InvoiceInfo"])
        if raw is None:
            info.pop("UseStatus")
        else:
            info["UseStatus"] = raw
        [setting] = tracks.parse_settings({**result, "InvoiceInfo": info}, 6)
        assert setting.status == expected, raw
