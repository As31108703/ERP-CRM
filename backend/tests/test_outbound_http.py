"""外送 HTTP 用戶端（子專案 4 §5.3）：模擬模式不連線、日誌不含查詢字串與內容、錯誤遮蔽並截斷、
測試預設禁止對外連線。"""

import io
import threading
import time
from urllib.parse import quote_plus

import httpx
import pytest
from loguru import logger

from src.config.settings import Settings
from src.core import logs as log_setup
from src.platform import http
from src.platform.redact import ERROR_MAX, MASK
from tests.conftest import PROCESS_DENY_TRANSPORT, DenyTransport


class CountingTransport(httpx.MockTransport):
    def __init__(self, handler) -> None:  # type: ignore[no-untyped-def]
        self.calls = 0

        def counted(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return handler(request)

        super().__init__(counted)


@pytest.fixture
def logs() -> list[str]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


def test_simulation_mode_refuses_before_io(test_settings: Settings):
    transport = CountingTransport(lambda _r: httpx.Response(200, json={}))
    http.set_transport_for_tests(transport)
    with pytest.raises(RuntimeError) as exc:
        http.request(test_settings, "GET", "https://einvoice-stage.ecpay.com.tw/")
    assert str(exc.value) == "模擬模式不能對外連線"
    assert transport.calls == 0


def test_log_line_has_no_query_or_body(prod_settings: Settings, logs: list[str]):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"RtnCode": 1})

    http.set_transport_for_tests(CountingTransport(handler))
    url = "https://einvoice-stage.ecpay.com.tw/B2CInvoice/Issue?token=QQQQ"
    out = http.request(prod_settings, "post", url, json={"Data": "BODYSECRET"})
    assert out.status == 200 and out.json() == {"RtnCode": 1}
    assert out.elapsed_ms >= 0
    # 請求確實帶著查詢字串與內容送出，只是不進日誌
    assert seen[0].url.query == b"token=QQQQ"
    assert b"BODYSECRET" in seen[0].content

    joined = "\n".join(logs)
    assert "outbound POST einvoice-stage.ecpay.com.tw/B2CInvoice/Issue 200" in joined
    assert "token=QQQQ" not in joined
    assert "QQQQ" not in joined
    assert "BODYSECRET" not in joined


def test_non_2xx_returned_and_no_redirect_follow(prod_settings: Settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"Location": "https://other.example.com/"})
        return httpx.Response(503, content=b"busy")

    transport = CountingTransport(handler)
    http.set_transport_for_tests(transport)
    out = http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/x")
    assert (out.status, out.body) == (503, b"busy")
    out = http.request(
        prod_settings, "POST", "https://einvoice-stage.ecpay.com.tw/moved", form={"a": "1"}
    )
    assert out.status == 302
    assert transport.calls == 2


def test_errors_masked_and_truncated(prod_settings: Settings):
    secret = "HK_TEST_1234567"

    def connect_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach with {secret} " + "x" * 2000, request=request)

    http.set_transport_for_tests(httpx.MockTransport(connect_fail))
    with pytest.raises(http.OutboundError) as exc:
        http.request(
            prod_settings, "POST", "https://einvoice-stage.ecpay.com.tw/", secrets=[secret]
        )
    err = exc.value
    assert err.kind == "connect"
    assert secret not in err.safe_message and secret not in str(err)
    assert MASK in err.safe_message
    assert len(err.safe_message) <= ERROR_MAX
    # 例外不保存 request，也不留原始例外鏈
    assert err.__cause__ is None and err.__context__ is None
    assert not hasattr(err, "request")

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    http.set_transport_for_tests(httpx.MockTransport(timeout))
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/", timeout=1)
    assert exc.value.kind == "timeout"

    def protocol(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("bad response", request=request)

    http.set_transport_for_tests(httpx.MockTransport(protocol))
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/")
    assert exc.value.kind == "protocol"

    assert http.mask("abc HK123456 x", ["HK123456"]) == f"abc {MASK} x"
    weird = "a+b/c=d&e f"
    masked = http.mask(f"raw {weird} encoded {quote_plus(weird)}", [weird])
    assert weird not in masked and quote_plus(weird) not in masked
    assert masked == f"raw {MASK} encoded {MASK}"
    # 太短的值不當成密鑰
    assert http.mask("abc", ["ab"]) == "abc"
    assert len(http.mask("y" * 5000, [])) == ERROR_MAX


def test_tests_deny_network_by_default(prod_settings: Settings, deny_transport: DenyTransport):
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://example.com/")
    assert exc.value.kind == "connect"
    assert deny_transport.calls == 1


def test_total_deadline_and_body_cap(prod_settings: Settings, monkeypatch: pytest.MonkeyPatch):
    def slow_body():  # type: ignore[no-untyped-def]
        for _ in range(20):
            time.sleep(0.05)
            yield b"x"

    # 每段都在單階段逾時內送達，但整體超過總時限
    http.set_transport_for_tests(
        httpx.MockTransport(lambda _r: httpx.Response(200, content=slow_body()))
    )
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/", timeout=0.3)
    assert exc.value.kind == "timeout"
    assert exc.value.safe_message == "超過連線總時限"
    assert exc.value.__context__ is None

    monkeypatch.setattr(http, "MAX_RESPONSE_BYTES", 10)
    # 宣告的長度超過上限
    http.set_transport_for_tests(
        httpx.MockTransport(lambda _r: httpx.Response(200, content=b"y" * 11))
    )
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/")
    assert (exc.value.kind, exc.value.safe_message) == ("protocol", "回應內容超過上限")

    # 沒有宣告長度、邊讀邊超過
    def chunks():  # type: ignore[no-untyped-def]
        yield b"y" * 6
        yield b"y" * 6

    http.set_transport_for_tests(
        httpx.MockTransport(lambda _r: httpx.Response(200, content=chunks()))
    )
    with pytest.raises(http.OutboundError) as exc:
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/")
    assert (exc.value.kind, exc.value.safe_message) == ("protocol", "回應內容超過上限")

    http.set_transport_for_tests(
        httpx.MockTransport(lambda _r: httpx.Response(200, content=b"y" * 10))
    )
    assert (
        http.request(prod_settings, "GET", "https://einvoice-stage.ecpay.com.tw/").body == b"y" * 10
    )


def _send_with_secret(settings: Settings, hash_key: str) -> None:
    http.request(settings, "POST", "https://einvoice-stage.ecpay.com.tw/", secrets=[hash_key])


def test_logger_exception_has_no_secret_values(prod_settings: Settings):
    """程式的日誌設定關閉 diagnose：`logger.exception` 不會印出各層呼叫的變數值。"""
    hash_key = "HK_DIAG_" + "7" * 8
    buffer = io.StringIO()
    log_setup.configure(stream=buffer)
    try:
        try:
            _send_with_secret(prod_settings, hash_key)
        except http.OutboundError:
            logger.exception("送出失敗")
    finally:
        log_setup.configure()
    text = buffer.getvalue()
    assert "送出失敗" in text and "OutboundError" in text
    assert hash_key not in text


@pytest.fixture(scope="session")
def session_transport() -> httpx.BaseTransport | None:
    return http._transport


@pytest.fixture(scope="module")
def module_transport_after_tests() -> httpx.BaseTransport | None:
    # 第一次被使用時才建立：前面的測試都已結束並還原
    return http._transport


def test_process_wide_deny_transport(
    session_transport: httpx.BaseTransport | None,
    deny_transport: DenyTransport,
    prod_settings: Settings,
):
    # session 層的 fixture 建立時（早於每個測試的 fixture）就已經是拒絕連線的傳輸層
    assert session_transport is PROCESS_DENY_TRANSPORT
    assert http._transport is deny_transport
    assert deny_transport is not PROCESS_DENY_TRANSPORT

    # 測試中的其他執行緒同樣連不出去
    kinds: list[str] = []

    def worker() -> None:
        try:
            http.request(prod_settings, "GET", "https://example.com/")
        except http.OutboundError as exc:
            kinds.append(exc.kind)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert kinds == ["connect"]
    assert deny_transport.calls == 1


def test_restored_to_process_deny_after_each_test(
    module_transport_after_tests: httpx.BaseTransport | None,
):
    # 前面的測試換過 MockTransport；結束後還原為整個程序的拒絕連線傳輸層（不是 None）
    assert module_transport_after_tests is PROCESS_DENY_TRANSPORT
