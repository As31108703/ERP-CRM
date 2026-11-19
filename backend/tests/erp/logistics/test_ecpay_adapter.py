"""綠界物流轉接器（`EcpayLogisticsAdapter`）對替身（`EcpayLogisticsStub`）的行為。

不連資料庫的部分只用 `prod_settings`；呼叫一律經 `http.request`，傳輸層換成替身的
`httpx.MockTransport`。
"""

import re
import uuid
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote_plus

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger
from pydantic import SecretStr

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.logistics.adapters.base import (
    ConsignmentIn,
    find_logistics_adapter,
    has_capability,
)
from src.modules.logistics.providers.ecpay import checkmac, codes, stub_server
from src.modules.logistics.providers.ecpay.adapter import (
    MSG_B2C,
    EcpayAccount,
    EcpayLogisticsAdapter,
    merchant_trade_no_for,
    push_body,
    push_dedup_key,
)
from src.modules.logistics.providers.ecpay.client import EcpayLogisticsError
from src.modules.logistics.providers.ecpay.stub import (
    STUB_HASH_IV,
    STUB_HASH_KEY,
    STUB_MERCHANT_ID,
    EcpayLogisticsStub,
)
from src.platform import credentials, http
from src.platform.integrations.inbound import HookRejected

PUBLIC_URL = "https://erp.example.com"
ROUTE_TOKEN = "r" * 32
RECEIVER = "林小華"
RECEIVER_PHONE = "0987654321"
STAGE_MAP = "https://logistics-stage.ecpay.com.tw/Express/map"


def _settings(base: Settings, **integrations: object) -> Settings:
    return base.model_copy(
        update={
            "app": base.app.model_copy(update={"public_url": PUBLIC_URL}),
            "integrations": base.integrations.model_copy(update=integrations),
        }
    )


@pytest.fixture
def settings(prod_settings: Settings) -> Settings:
    return _settings(prod_settings)


@pytest.fixture
def stub() -> Iterator[EcpayLogisticsStub]:
    target = EcpayLogisticsStub()
    http.set_transport_for_tests(target.transport())
    yield target


@pytest.fixture
def adapter(settings: Settings, stub: EcpayLogisticsStub) -> EcpayLogisticsAdapter:
    return EcpayLogisticsAdapter(settings)


@pytest.fixture
def log_lines() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


def _account(**kw: object) -> EcpayAccount:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "environment": "test",
        "merchant_id": STUB_MERCHANT_ID,
        "hash_key": SecretStr(STUB_HASH_KEY),
        "hash_iv": SecretStr(STUB_HASH_IV),
        "route_token": ROUTE_TOKEN,
        "b2c_verified": False,
        "sender": {"name": "王小明", "phone": "0912345678"},
    }
    base.update(kw)
    return EcpayAccount(**base)  # type: ignore[arg-type]


def _creds() -> dict[str, SecretStr]:
    return {
        "merchant_id": SecretStr(STUB_MERCHANT_ID),
        "hash_key": SecretStr(STUB_HASH_KEY),
        "hash_iv": SecretStr(STUB_HASH_IV),
    }


def _consignment(**kw: object) -> ConsignmentIn:
    base: dict[str, object] = {
        "merchant_trade_no": merchant_trade_no_for(uuid.uuid4()),
        "service": "cvs_c2c",
        "sub_type": "FAMIC2C",
        "receiver_name": RECEIVER,
        "receiver_phone": RECEIVER_PHONE,
        "receiver_address": None,
        "cvs_store_id": "006598",
        "goods_amount": 350,
        "cod_amount": None,
        "goods_name": "測試商品 #1 [大]",
    }
    base.update(kw)
    return ConsignmentIn(**base)  # type: ignore[arg-type]


# --- 建構與登記 ----------------------------------------------------------------------------


def test_constructor_refuses_simulation(test_settings: Settings, prod_settings: Settings):
    assert test_settings.app.mode == "simulation"
    with pytest.raises(RuntimeError):
        EcpayLogisticsAdapter(test_settings)
    EcpayLogisticsAdapter(prod_settings)
    # 模組匯入時登記的是能力宣告；不能拿它呼叫綠界
    spec = find_logistics_adapter("ecpay")
    assert spec is not None and not isinstance(spec, EcpayLogisticsAdapter)
    assert spec.credential_kind == "ecpay_logistics"
    assert all(
        has_capability(spec, cap)
        for cap in ("create", "print", "cvs_map", "status_push", "status_poll")
    )
    assert not has_capability(spec, "file_tracking")
    with pytest.raises(RuntimeError):
        spec.create(_account(), _consignment())
    assert credentials.fields_of("ecpay_logistics") == [
        {"key": "merchant_id", "label": "特店編號（MerchantID）"},
        {"key": "hash_key", "label": "HashKey"},
        {"key": "hash_iv", "label": "HashIV"},
    ]


def test_merchant_trade_no_rules():
    cid = uuid.uuid4()
    no = merchant_trade_no_for(cid)
    assert no == merchant_trade_no_for(cid)
    assert re.fullmatch(r"[0-9A-Z]{20}", no)


# --- 建單 ----------------------------------------------------------------------------------


def test_create_c2c_via_stub(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    c = _consignment()
    created = adapter.create(_account(), c)

    [form] = stub.forms_of("/Express/Create")
    assert form["MerchantID"] == STUB_MERCHANT_ID
    assert form["LogisticsSubType"] == "FAMIC2C"
    assert form["LogisticsType"] == "CVS"
    assert form["MerchantTradeNo"] == c.merchant_trade_no
    assert checkmac.verify(form, STUB_HASH_KEY, STUB_HASH_IV)
    assert form["ServerReplyURL"] == f"{PUBLIC_URL}/api/hooks/ecpay_logistics/{ROUTE_TOKEN}"
    assert form["GoodsName"] == "測試商品 1 大"
    assert form["IsCollection"] == "N" and "CollectionAmount" not in form
    assert form["SenderCellPhone"] == "0912345678"
    assert form["ReceiverStoreID"] == "006598"
    assert re.fullmatch(r"\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}", form["MerchantTradeDate"])
    assert created.provider_ref == "2000001"
    assert created.cvs_payment_no == "90000001"
    assert created.tracking_number == "90000001"

    # 同一個 MerchantTradeNo 再建一次：綠界拒絕，查詢找得到第一張
    with pytest.raises(EcpayLogisticsError) as again:
        adapter.create(_account(), c)
    assert again.value.kind == "rejected"
    assert adapter.query(_account(), c.merchant_trade_no) == created
    assert adapter.query(_account(), "NOSUCHTRADE000000000") is None

    # 7-ELEVEN 交貨便：代碼是寄貨編號加驗證碼；代收貨款時商品金額等於代收金額
    seven = adapter.create(
        _account(), _consignment(sub_type="UNIMARTC2C", cvs_store_id="131386", cod_amount=500)
    )
    form = stub.forms_of("/Express/Create")[-1]
    assert form["IsCollection"] == "Y"
    assert form["CollectionAmount"] == form["GoodsAmount"] == "500"
    assert seven.cvs_payment_no == "90000002"
    assert seven.tracking_number == "900000020001"


def test_b2c_requires_verified(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    c = _consignment(service="cvs_b2c", sub_type="FAMI")
    with pytest.raises(Problem) as refused:
        adapter.create(_account(b2c_verified=False), c)
    assert (refused.value.status, refused.value.code) == (409, "cvs_b2c_not_verified")
    assert refused.value.message == (
        "綠界的 B2C 超商寄件要先完成測標驗證，完成後請在物流帳號勾選『已完成 B2C 測標』"
    )
    assert refused.value.message == MSG_B2C
    assert stub.received == []

    created = adapter.create(_account(b2c_verified=True), c)
    assert created.provider_ref is not None
    # B2C 的寄貨編號以查詢的 ShipmentNo 取得
    assert adapter.query(_account(), c.merchant_trade_no).tracking_number == "90000001"


def test_create_validation(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    cases = [
        (_consignment(service="home", sub_type=None), "service_unsupported"),
        (_consignment(sub_type="FAMI"), "sub_type_invalid"),
        (_consignment(cvs_store_id=None), "cvs_store_missing"),
        (_consignment(goods_amount=20001), "goods_amount_invalid"),
        (_consignment(goods_amount=0), "goods_amount_invalid"),
    ]
    for c, code in cases:
        with pytest.raises(Problem) as refused:
            adapter.create(_account(), c)
        assert refused.value.code == code
    assert stub.received == []


def test_c2c_needs_goods_name_and_sender_cell(
    adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub
):
    seven = {"sub_type": "UNIMARTC2C", "cvs_store_id": "131386"}
    with pytest.raises(Problem) as no_name:
        adapter.create(_account(), _consignment(goods_name="#@!*", **seven))
    assert (no_name.value.status, no_name.value.code) == (422, "goods_name_missing")
    landline = _account(sender={"name": "王小明", "phone": "0223456789"})
    for sub_type in ("UNIMARTC2C", "HILIFEC2C", "OKMARTC2C"):
        with pytest.raises(Problem) as no_cell:
            adapter.create(landline, _consignment(sub_type=sub_type))
        assert (no_cell.value.status, no_cell.value.code) == (422, "sender_cell_phone_missing")
    assert stub.received == []
    # 全家 C2C 不受這條限制（綠界會改帶廠商後台的手機）
    adapter.create(landline, _consignment())
    assert stub.forms_of("/Express/Create")[0]["SenderPhone"] == "0223456789"


def test_unreadable_replies(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    """只有 `0|…` 才是拒絕或查無資料；其他看不懂的 200 本文：建單 ambiguous、查詢 retryable。"""
    maintenance = "<html><body>系統維護中</body></html>"
    c = _consignment()
    stub.reply_raw_next(maintenance)
    with pytest.raises(EcpayLogisticsError) as create:
        adapter.create(_account(), c)
    assert (create.value.kind, create.value.code) == ("ambiguous", "ecpay_unreadable")
    stub.reply_raw_next(maintenance)
    with pytest.raises(EcpayLogisticsError) as query:
        adapter.query(_account(), c.merchant_trade_no)
    assert (query.value.kind, query.value.code) == ("retryable", "ecpay_unreadable")
    stub.reply_raw_next("1|")
    with pytest.raises(EcpayLogisticsError) as no_id:
        adapter.create(_account(), c)
    assert no_id.value.kind == "ambiguous"
    # 綠界的 0|… 才是查無資料、明確拒絕
    assert adapter.query(_account(), c.merchant_trade_no) is None
    stub.reject_next("收件人姓名錯誤")
    with pytest.raises(EcpayLogisticsError) as rejected:
        adapter.create(_account(), c)
    assert rejected.value.kind == "rejected"
    # 查詢的檢查碼不符仍是錯誤，不是查無資料
    stub.reply_raw_next(
        f"AllPayLogisticsID=2000009&MerchantTradeNo={c.merchant_trade_no}"
        "&LogisticsStatus=300&CheckMacValue=0123456789ABCDEF0123456789ABCDEF"
    )
    with pytest.raises(EcpayLogisticsError) as mismatch:
        adapter.query(_account(), c.merchant_trade_no)
    assert (mismatch.value.kind, mismatch.value.code) == ("rejected", "checkmac_mismatch")


def test_create_needs_public_url(prod_settings: Settings, stub: EcpayLogisticsStub):
    with pytest.raises(Problem) as refused:
        EcpayLogisticsAdapter(prod_settings).create(_account(), _consignment())
    assert refused.value.code == "public_url_missing"
    assert stub.received == []


def test_errors_masked(
    adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub, log_lines: list[str]
):
    stub.reject_next(
        f"金鑰 {STUB_HASH_KEY} {quote_plus(STUB_HASH_IV + '+/')} "
        f"收件人 {RECEIVER} {RECEIVER_PHONE} " + "x" * 2000
    )
    with pytest.raises(EcpayLogisticsError) as rejected:
        adapter.create(_account(), _consignment())
    error = rejected.value
    assert error.kind == "rejected"
    text = str(error)
    assert len(text) <= 512
    assert text.startswith("綠界物流沒有受理")
    for secret in (STUB_HASH_KEY, STUB_HASH_IV, RECEIVER, RECEIVER_PHONE):
        assert secret not in text
        assert all(secret not in line for line in log_lines)
    # 日誌只有一行外送紀錄（主機與路徑）
    assert any("outbound POST logistics-stage.ecpay.com.tw/Express/Create" in x for x in log_lines)

    # 連不上 → 稍後重試；處理完但逾時 → 不知道結果，查詢找得到
    stub.set_mode("down")
    with pytest.raises(EcpayLogisticsError) as down:
        adapter.create(_account(), _consignment())
    assert down.value.kind == "retryable"
    stub.set_mode("timeout_after_accept")
    c = _consignment()
    with pytest.raises(EcpayLogisticsError) as timeout:
        adapter.create(_account(), c)
    assert timeout.value.kind == "ambiguous"
    found = adapter.query(_account(), c.merchant_trade_no)
    assert found is not None and found.provider_ref is not None

    # 金鑰不符：綠界回 0|…，訊息不帶金鑰
    wrong = _account(hash_key=SecretStr("WRONGKEY12345678"))
    with pytest.raises(EcpayLogisticsError) as mismatch:
        adapter.create(wrong, _consignment())
    assert mismatch.value.kind == "rejected"
    assert "WRONGKEY12345678" not in str(mismatch.value)


# --- 貨態 ----------------------------------------------------------------------------------


def test_status_push_verify_and_mapping(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    c = _consignment()
    created = adapter.create(_account(), c)
    form = stub.notify_form(STUB_MERCHANT_ID, "3022")

    [event] = adapter.verify_status_push(_account(), _creds(), form)
    assert event.provider_ref == created.provider_ref
    assert event.provider_status_code == "3022"
    assert event.status == codes.status_of("CVS", "3022") == "delivered"
    assert event.occurred_at.tzinfo is not None
    expected = datetime.strptime(form["UpdateStatusDate"], "%Y/%m/%d %H:%M:%S")
    assert event.occurred_at == expected.replace(tzinfo=clock.TAIPEI)

    # 檢查碼錯一碼
    mac = form[checkmac.FIELD]
    flipped = mac[:-1] + ("0" if mac[-1] != "0" else "1")
    with pytest.raises(HookRejected):
        adapter.verify_status_push(_account(), _creds(), {**form, checkmac.FIELD: flipped})
    # 內容被改
    with pytest.raises(HookRejected):
        adapter.verify_status_push(_account(), _creds(), {**form, "RtnCode": "3018"})
    # 用別家特店的金鑰簽、送到這個帳號
    stub.add_merchant("OTHER001", "OTHERKEY12345678", "OTHERIV123456789")
    other = stub.notify_form(STUB_MERCHANT_ID, "3022", sign_with="OTHER001")
    with pytest.raises(HookRejected):
        adapter.verify_status_push(_account(), _creds(), other)
    # 別家特店編號但檢查碼正確（以別家的帳號資料簽）也不接受
    with pytest.raises(HookRejected):
        adapter.verify_status_push(
            _account(),
            _creds(),
            checkmac.sign({**form, "MerchantID": "OTHER001"}, STUB_HASH_KEY, STUB_HASH_IV),
        )

    # 未知代碼：照樣是事件，status 為 None
    [unknown] = adapter.verify_status_push(
        _account(), _creds(), stub.notify_form(STUB_MERCHANT_ID, "9998")
    )
    assert unknown.status is None and unknown.provider_status_code == "9998"

    # 要存進資料庫的內容：沒有檢查碼與收件人個資
    body = push_body(form)
    assert checkmac.FIELD not in body
    assert RECEIVER not in body.values() and RECEIVER_PHONE not in body.values()
    assert body["RtnCode"] == "3022" and body["AllPayLogisticsID"] == created.provider_ref
    assert push_dedup_key(form) == f"{created.provider_ref}:3022:{form['UpdateStatusDate']}"


def test_poll_status(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    c = _consignment()
    created = adapter.create(_account(), c)
    stub.set_status(c.merchant_trade_no, "3018")
    rows = [
        SimpleNamespace(provider_ref=created.provider_ref),
        SimpleNamespace(provider_ref="9999999"),
        SimpleNamespace(provider_ref=None),
    ]
    [event] = adapter.poll_status(_account(), rows)
    assert event.provider_ref == created.provider_ref
    assert (event.provider_status_code, event.status) == ("3018", "arrived_store")

    stub.set_mode("down")
    with pytest.raises(EcpayLogisticsError):
        adapter.poll_status(_account(), rows)


def test_codes_table():
    assert codes.status_of("CVS", "300") == "created"
    assert codes.status_of("CVS", "2030") == "in_transit"
    assert codes.status_of("CVS", "3024") == "in_transit"
    assert codes.status_of("CVS", "2063") == "arrived_store"
    assert codes.status_of("CVS", "2073") == "arrived_store"
    assert codes.status_of("CVS_UNIMART", "2067") == "delivered"
    assert codes.status_of("CVS", "2074") == "returning"
    assert codes.status_of("CVS", "3023") == "returned"
    assert codes.status_of("CVS", "7013") == "failed"
    assert codes.status_of("CVS", "2042") is None  # 包裹遺失：交給人處理
    assert codes.status_of("HOME", "3003") == "delivered"
    assert codes.status_of("CVS", "3003") is None
    assert codes.status_of("XYZ", "300") is None
    assert {status for table in (codes._CVS, codes._HOME) for status in table.values()} <= {
        "created",
        "in_transit",
        "arrived_store",
        "delivered",
        "returning",
        "returned",
        "failed",
    }
    assert codes.sub_type_for("cvs_711", "cvs_c2c") == "UNIMARTC2C"
    assert codes.sub_type_for("cvs_ok", "cvs_b2c") is None


# --- 列印 ----------------------------------------------------------------------------------


def test_print_labels(adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub):
    made = [
        adapter.create(_account(), _consignment(sub_type="UNIMARTC2C", cvs_store_id="131386"))
        for _ in range(2)
    ]
    rows = [
        SimpleNamespace(
            carrier="cvs_711",
            service="cvs_c2c",
            provider_ref=m.provider_ref,
            cvs_payment_no=m.cvs_payment_no,
            tracking_number=m.tracking_number,
        )
        for m in made
    ]
    doc = adapter.print_labels(_account(), rows)
    assert doc.media_type.startswith("text/html")
    assert b"2000001,2000002" in doc.body
    [form] = stub.forms_of("/Express/PrintUniMartC2COrderInfo")
    assert form["CVSPaymentNo"] == "90000001,90000002"
    assert form["CVSValidationNo"] == "0000,0001"
    assert checkmac.verify(form, STUB_HASH_KEY, STUB_HASH_IV)

    mixed = [*rows, SimpleNamespace(**{**vars(rows[0]), "carrier": "cvs_family"})]
    with pytest.raises(Problem) as refused:
        adapter.print_labels(_account(), mixed)
    assert refused.value.code == "label_mixed"


# --- 電子地圖 ------------------------------------------------------------------------------


def _hidden_inputs(page: str) -> dict[str, str]:
    import html

    return {
        html.unescape(k): html.unescape(v)
        for k, v in re.findall(r'name="([^"]*)" value="([^"]*)"', page)
    }


def test_map_form_and_reply(
    adapter: EcpayLogisticsAdapter, stub: EcpayLogisticsStub, prod_settings: Settings
):
    reply_url = f"{PUBLIC_URL}/api/hooks/cvs-map/tok/reply"
    form = adapter.map_form(_account(), "UNIMARTC2C", reply_url, "sess-1")
    assert form.action == STAGE_MAP
    assert form.fields["LogisticsSubType"] == "UNIMARTC2C"
    assert form.fields["ServerReplyURL"] == reply_url
    assert form.fields["ExtraData"] == "sess-1"
    assert checkmac.verify(form.fields, STUB_HASH_KEY, STUB_HASH_IV)
    live = adapter.map_form(_account(environment="live"), "FAMIC2C", reply_url, "")
    assert live.action == "https://logistics.ecpay.com.tw/Express/map"

    # 指向替身時，替身的頁面以固定門市 POST 回 ServerReplyURL
    via_stub = EcpayLogisticsAdapter(
        _settings(prod_settings, ecpay_logistics_base_url_override="http://localhost:18299")
    ).map_form(_account(), "UNIMARTC2C", reply_url, "sess-1")
    assert via_stub.action == "http://localhost:18299/Express/map"
    page = stub.handle(httpx.Request("POST", via_stub.action, data=via_stub.fields)).text
    assert f'action="{reply_url}"' in page
    store = adapter.parse_map_reply(_hidden_inputs(page))
    assert (store.brand, store.sub_type, store.store_id) == ("cvs_711", "UNIMARTC2C", "131386")
    assert store.store_name == "替身七門市"
    assert store.address == "臺北市中正區替身路1號"
    assert store.extra == "sess-1"
    assert store.outside is False

    with pytest.raises(Problem) as bad:
        adapter.parse_map_reply({"LogisticsSubType": "UNIMARTC2C", "CVSStoreID": ""})
    assert bad.value.code == "cvs_store_invalid"
    with pytest.raises(Problem):
        adapter.map_form(_account(), "NOPE", reply_url, "")


# --- 替身的 HTTP 服務 ----------------------------------------------------------------------


def test_stub_server_routes():
    target = EcpayLogisticsStub()
    client = TestClient(stub_server.create_app(target))
    assert client.post("/_stub/mode", json={"mode": "down"}).json() == {"mode": "down"}
    assert client.post("/Express/Create", data={"MerchantID": "x"}).status_code == 503
    bad_mode = client.post("/_stub/mode", json={"mode": "nope"})
    assert (bad_mode.status_code, bad_mode.json()) == (422, {"detail": "不認得的模式"})
    client.post("/_stub/mode", json={"mode": "ok"})
    signed = checkmac.sign(
        {
            "MerchantID": STUB_MERCHANT_ID,
            "MerchantTradeNo": "T1",
            "LogisticsType": "CVS",
            "LogisticsSubType": "FAMIC2C",
            "GoodsAmount": "100",
            "ReceiverName": RECEIVER,
            "ReceiverCellPhone": RECEIVER_PHONE,
        },
        STUB_HASH_KEY,
        STUB_HASH_IV,
    )
    res = client.post("/Express/Create", data=signed)
    assert res.status_code == 200 and res.text.startswith("1|")
    assert target.order("T1")["AllPayLogisticsID"] == "2000001"


def test_stub_server_notify_uses_reply_url():
    """`/_stub/notify` 沒給 `url` 時送到建單帶來的 `ServerReplyURL`；`origin` 換掉主機與埠
    （容器裡的替身通知主機上的 ERP 後端）；沒有這張物流訂單時說明原因。"""
    target = EcpayLogisticsStub()
    client = TestClient(stub_server.create_app(target))
    assert client.post("/_stub/notify", json={"code": "2067"}).status_code == 422
    reply_to = "http://127.0.0.1:18381/api/hooks/ecpay_logistics/route-1?x=1"
    signed = checkmac.sign(
        {
            "MerchantID": STUB_MERCHANT_ID,
            "MerchantTradeNo": "T1",
            "LogisticsType": "CVS",
            "LogisticsSubType": "FAMIC2C",
            "GoodsAmount": "100",
            "ReceiverName": RECEIVER,
            "ReceiverCellPhone": RECEIVER_PHONE,
            "ServerReplyURL": reply_to,
        },
        STUB_HASH_KEY,
        STUB_HASH_IV,
    )
    assert client.post("/Express/Create", data=signed).text.startswith("1|")
    assert target.reply_url(STUB_MERCHANT_ID) == reply_to
    sent: list[httpx.Request] = []

    def capture(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, text="1|OK")

    real_client = httpx.Client
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(capture))
        )
        out = client.post(
            "/_stub/notify", json={"code": "2067", "origin": "http://host.docker.internal:18381"}
        ).json()
    assert out == {
        "status": 200,
        "body": "1|OK",
        "url": "http://host.docker.internal:18381/api/hooks/ecpay_logistics/route-1?x=1",
    }
    [request] = sent
    form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
    assert form["RtnCode"] == "2067" and form["MerchantTradeNo"] == "T1"
    assert checkmac.verify(form, STUB_HASH_KEY, STUB_HASH_IV)
    bad = client.post("/_stub/notify", json={"code": "2067", "origin": "ftp://x"})
    assert bad.status_code == 422
