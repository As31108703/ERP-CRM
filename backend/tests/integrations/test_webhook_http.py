"""webhook 外送（子專案 5 Task 2，`http.request_webhook`）：只解析一次並以該位址連線
（DNS rebinding）、不跟隨轉址、模擬模式只允許 webhook、日誌不含查詢字串、回應只讀 64 KB。"""

import socket
import threading
import time

import httpx
import pytest
from loguru import logger

from src.config.settings import IntegrationsConfig, Settings
from src.core.problem import Problem
from src.platform import http
from tests.integrations.test_ssrf import fake_resolver


class Recorder(httpx.MockTransport):
    def __init__(self, handler) -> None:  # type: ignore[no-untyped-def]
        self.requests: list[httpx.Request] = []

        def recorded(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        super().__init__(recorded)


@pytest.fixture
def logs() -> list[str]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


def test_dns_rebinding_pinned(prod_settings: Settings):
    answers = ["93.184.216.34", "127.0.0.1"]
    calls: list[str] = []

    def rebinding(host: str, port: int, *args, **kwargs) -> list:
        calls.append(host)
        address = answers[min(len(calls) - 1, 1)]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    transport = Recorder(lambda _r: httpx.Response(204))
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        prod_settings,
        "https://hooks.example.com/erp?x=1",
        body=b'{"type":"ping"}',
        headers={"Content-Type": "application/json", "X-Signature": "sig"},
        resolver=rebinding,
    )
    assert out.status == 204
    assert calls == ["hooks.example.com"]
    [sent] = transport.requests
    assert sent.method == "POST"
    assert sent.url.host == "93.184.216.34"
    assert sent.url.path == "/erp" and sent.url.query == b"x=1"
    assert sent.headers["host"] == "hooks.example.com"
    assert sent.extensions["sni_hostname"] == "hooks.example.com"
    assert sent.headers["x-signature"] == "sig"
    assert sent.content == b'{"type":"ping"}'


def test_no_redirect_follow(prod_settings: Settings):
    transport = Recorder(
        lambda _r: httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
    )
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        prod_settings,
        "https://hooks.example.com/h",
        body=b"{}",
        headers={},
        resolver=fake_resolver("93.184.216.34"),
    )
    assert out.status == 302
    assert len(transport.requests) == 1


def test_blocked_before_any_request(prod_settings: Settings):
    transport = Recorder(lambda _r: httpx.Response(200))
    http.set_transport_for_tests(transport)
    with pytest.raises(Problem) as exc:
        http.request_webhook(
            prod_settings,
            "https://hooks.example.com/h",
            body=b"{}",
            headers={},
            resolver=fake_resolver("10.0.0.1"),
        )
    assert exc.value.code == "webhook_url_blocked"
    assert "內部網路" in exc.value.message
    with pytest.raises(Problem) as exc:
        http.request_webhook(prod_settings, "http://hooks.example.com/h", body=b"", headers={})
    assert exc.value.code == "webhook_url_invalid"

    def failing(*_args, **_kwargs) -> list:
        raise socket.gaierror("Name or service not known")

    with pytest.raises(http.OutboundError) as out_exc:
        http.request_webhook(
            prod_settings, "https://nowhere.example.com/h", body=b"", headers={}, resolver=failing
        )
    assert out_exc.value.kind == "connect"
    assert transport.requests == []


def test_simulation_allows_webhook_only(test_settings: Settings):
    transport = Recorder(lambda _r: httpx.Response(200, content=b"ok"))
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        test_settings,
        "http://hooks.example.com:8080/h",
        body=b"{}",
        headers={},
        resolver=fake_resolver("93.184.216.34"),
    )
    assert (out.status, out.body) == (200, b"ok")
    assert transport.requests[0].url.port == 8080
    assert transport.requests[0].headers["host"] == "hooks.example.com:8080"
    with pytest.raises(RuntimeError):
        http.request(test_settings, "POST", "https://hooks.example.com/h")
    assert len(transport.requests) == 1


def test_stub_host_reaches_private_address(test_settings: Settings):
    settings = test_settings.model_copy(
        update={"integrations": IntegrationsConfig(webhook_stub_host="website-stub")}
    )
    transport = Recorder(lambda _r: httpx.Response(200))
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        settings,
        "http://website-stub:9000/hook",
        body=b"{}",
        headers={},
        resolver=fake_resolver("172.18.0.5"),
    )
    assert out.status == 200
    assert transport.requests[0].url.host == "172.18.0.5"
    assert transport.requests[0].headers["host"] == "website-stub:9000"


def test_log_has_no_query_and_body_capped(prod_settings: Settings, logs: list[str]):
    transport = Recorder(lambda _r: httpx.Response(200, content=b"x" * 100 * 1024))
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        prod_settings,
        "https://hooks.example.com/services/PATHSECRET99?token=QQQQ",
        body=b'{"secret":"BODYSECRET"}',
        headers={"X-Signature": "SIGVALUE"},
        resolver=fake_resolver("93.184.216.34"),
    )
    assert len(out.body) == 65536
    assert transport.requests[0].url.query == b"token=QQQQ"
    joined = "\n".join(logs)
    # 只記協定與主機：webhook 的路徑常帶著權杖
    assert "outbound POST https://hooks.example.com 200" in joined
    for leaked in (
        "token=QQQQ",
        "QQQQ",
        "BODYSECRET",
        "SIGVALUE",
        "93.184.216.34",
        "PATHSECRET99",
        "/services",
    ):
        assert leaked not in joined


def test_errors_masked(prod_settings: Settings):
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.url}", request=request)

    http.set_transport_for_tests(httpx.MockTransport(boom))
    with pytest.raises(http.OutboundError) as exc:
        http.request_webhook(
            prod_settings,
            "https://hooks.example.com/hook/PATHSECRET99?token=QQQQSECRET",
            body=b"{}",
            headers={},
            resolver=fake_resolver("93.184.216.34"),
        )
    assert exc.value.kind == "connect"
    assert "QQQQSECRET" not in exc.value.safe_message
    assert "PATHSECRET99" not in exc.value.safe_message
    assert exc.value.__cause__ is None and exc.value.__context__ is None


def test_ipv6_and_idn_pinned(prod_settings: Settings):
    transport = Recorder(lambda _r: httpx.Response(200))
    http.set_transport_for_tests(transport)
    resolver = fake_resolver("2606:2800:220:1:248:1893:25c8:1946")
    out = http.request_webhook(
        prod_settings, "https://例子.台灣/hook", body=b"{}", headers={}, resolver=resolver
    )
    assert out.status == 200
    ascii_host = "例子.台灣".encode("idna").decode("ascii")
    assert resolver.calls == [(ascii_host, 443)]  # type: ignore[attr-defined]
    [sent] = transport.requests
    assert sent.url.host == "2606:2800:220:1:248:1893:25c8:1946"
    assert str(sent.url).startswith("https://[2606:2800:220:1:248:1893:25c8:1946]/hook")
    assert sent.headers["host"] == ascii_host
    assert sent.extensions["sni_hostname"] == ascii_host

    with pytest.raises(Problem) as exc:
        http.request_webhook(
            prod_settings, f"https://{'a' * 64}.com/", body=b"", headers={}, resolver=resolver
        )
    assert exc.value.code == "webhook_url_invalid"


def test_resolver_encoding_error_is_outbound_error(prod_settings: Settings):
    def bad(*_args, **_kwargs) -> list:
        raise UnicodeError("label empty or too long")

    with pytest.raises(http.OutboundError) as exc:
        http.request_webhook(
            prod_settings, "https://hooks.example.com/h", body=b"", headers={}, resolver=bad
        )
    assert exc.value.kind == "connect"


def test_tries_addresses_in_order(prod_settings: Settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "2606:2800:220:1:248:1893:25c8:1946":
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(200)

    transport = Recorder(handler)
    http.set_transport_for_tests(transport)
    out = http.request_webhook(
        prod_settings,
        "https://hooks.example.com/h",
        body=b"{}",
        headers={},
        resolver=fake_resolver("2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"),
    )
    assert out.status == 200
    assert [r.url.host for r in transport.requests] == [
        "2606:2800:220:1:248:1893:25c8:1946",
        "93.184.216.34",
    ]
    # 每個位址都要通過檢查：其中一個是內部位址就一個都不送
    transport.requests.clear()
    with pytest.raises(Problem):
        http.request_webhook(
            prod_settings,
            "https://hooks.example.com/h",
            body=b"{}",
            headers={},
            resolver=fake_resolver("93.184.216.34", "10.0.0.1"),
        )
    assert transport.requests == []

    # 非連線錯誤（例如已送出後的逾時）不換位址，避免重複投遞
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    slow_transport = Recorder(slow)
    http.set_transport_for_tests(slow_transport)
    with pytest.raises(http.OutboundError) as exc:
        http.request_webhook(
            prod_settings,
            "https://hooks.example.com/h",
            body=b"{}",
            headers={},
            resolver=fake_resolver("93.184.216.34", "93.184.216.35"),
        )
    assert exc.value.kind == "timeout"
    assert len(slow_transport.requests) == 1


def test_dns_counts_toward_deadline(prod_settings: Settings):
    release = threading.Event()

    def hanging(host: str, port: int, *args, **kwargs) -> list:
        release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    transport = Recorder(lambda _r: httpx.Response(200))
    http.set_transport_for_tests(transport)
    started = time.monotonic()
    try:
        with pytest.raises(http.OutboundError) as exc:
            http.request_webhook(
                prod_settings,
                "https://hooks.example.com/h",
                body=b"{}",
                headers={},
                timeout=0.3,
                resolver=hanging,
            )
    finally:
        release.set()
    assert exc.value.kind == "timeout"
    assert time.monotonic() - started < 2
    assert transport.requests == []


def test_ignores_proxy_environment(prod_settings: Settings, monkeypatch: pytest.MonkeyPatch):
    # 代理的通道不帶 SNI：webhook 不使用環境變數的代理設定（trust_env=False）；
    # 加值中心的 request 維持原本的行為
    seen: list[bool] = []
    real_client = httpx.Client

    def client(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen.append(kwargs.get("trust_env", True))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(http.httpx, "Client", client)
    http.set_transport_for_tests(Recorder(lambda _r: httpx.Response(200)))
    http.request_webhook(
        prod_settings,
        "https://hooks.example.com/h",
        body=b"{}",
        headers={},
        resolver=fake_resolver("93.184.216.34"),
    )
    http.request(prod_settings, "POST", "https://einvoice-stage.ecpay.com.tw/x")
    assert seen == [False, True]


def test_webhook_connect_timeout_is_short(test_settings: Settings):
    """連線階段的逾時比總時限短（最終審查 I-3）：收下連線卻不回應的端點不會每個位址都耗滿。"""
    transport = Recorder(lambda _r: httpx.Response(200))
    http.set_transport_for_tests(transport)
    http.request_webhook(
        test_settings,
        "http://hooks.example.com/h",
        body=b"{}",
        headers={},
        timeout=10.0,
        connect_timeout=3.0,
        resolver=fake_resolver("93.184.216.34"),
    )
    timeout = transport.requests[0].extensions["timeout"]
    assert timeout["connect"] == 3.0
    assert 9.0 < timeout["read"] <= 10.0
