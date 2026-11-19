"""外送 HTTP 用戶端（子專案 4 §5.3，子專案 5 沿用）：全系統唯一允許對外連線的元件。

- `request`（加值中心、平台與物流轉接器）：模擬模式在任何 I/O 之前拒絕（`RuntimeError`），
  教學環境不會連到外部服務。
- `request_webhook`（子專案 5，送給客戶官網的 webhook）：兩種模式都可用（沙盒也送 webhook），
  一律經 SSRF 檢查並以解析一次的位址連線（見 `platform/integrations/ssrf.py`）。
- 日誌只記一行「方法、主機、路徑（不含查詢字串）、狀態碼、耗時」，不記內容。
- 非 2xx 照常回傳，由呼叫端判斷；連線問題拋 `OutboundError`，只帶種類與遮蔽、截斷過的
  訊息，不保存 request、headers 或 body（例外鏈也不留）。
- 遮蔽沿用 `platform/redact.py`（唯一的遮蔽機制，R-26）：本次請求的密鑰原文與
  `quote_plus` 後的形式都換成 `redact.MASK`，再截斷到 `redact.ERROR_MAX` 字。
- 不跟隨轉址：加值中心不該轉址，轉址回應交給呼叫端當成錯誤處理。
- 逾時同時是每個階段的逾時與整個請求的總時限；回應超過 `MAX_RESPONSE_BYTES` 就中止。
- 呼叫端的規則：處理 `OutboundError` 時只記 `error.safe_message`，不要用
  `logger.exception`／`logger.opt(exception=…)`。loguru 的 diagnose 會印出各層呼叫的變數值
  （密鑰、送出的內容）；程式的日誌設定（`core/logs.configure`）已關閉 diagnose，這條規則
  是第二道防線。
- 測試以 `set_transport_for_tests` 換掉傳輸層；`tests/conftest.py` 預設裝上拒絕一切連線的
  傳輸層，測試不會意外連到外部。
"""

import json as _json
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qsl, quote_plus, urlsplit, urlunsplit

import httpx
from loguru import logger

from src.config.settings import Settings
from src.platform import redact

ErrorKind = Literal["timeout", "connect", "protocol"]

# 回應內容的上限（位元組）；加值中心與 webhook 的回應都遠小於此
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
# webhook 回應只讀這麼多（接收端回什麼都不影響結果，只留下給開發者頁顯示的開頭）
WEBHOOK_RESPONSE_BYTES = 64 * 1024
# webhook 路徑中至少這麼長的片段視為可能的權杖，錯誤訊息裡遮蔽
_PATH_SECRET_MIN = 8
_TOO_LARGE = "回應內容超過上限"
_TOO_SLOW = "超過連線總時限"

_transport: httpx.BaseTransport | None = None


@dataclass(frozen=True)
class OutboundResponse:
    status: int
    body: bytes
    elapsed_ms: int

    def json(self) -> Any:
        return _json.loads(self.body)


class OutboundError(Exception):
    """對外連線失敗。只帶種類與安全的訊息（已遮蔽密鑰、截斷）。"""

    def __init__(self, kind: ErrorKind, safe_message: str) -> None:
        super().__init__(safe_message)
        self.kind: ErrorKind = kind
        self.safe_message = safe_message


def set_transport_for_tests(transport: httpx.BaseTransport | None) -> None:
    """測試用：換掉傳輸層（None 表示還原為真實連線）。"""
    global _transport
    _transport = transport


def mask(text: str, secrets: Sequence[str]) -> str:
    """把密鑰原文與 `quote_plus` 後的形式換成 `redact.MASK`，再截斷到 `redact.ERROR_MAX` 字。"""
    variants = [s for s in secrets if s]
    variants += [quote_plus(s) for s in variants]
    return redact.redact(text, variants)[: redact.ERROR_MAX]


def _target(url: str) -> str:
    """日誌用的主機與路徑：不含帳密、查詢字串與片段。"""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "(網址格式不符)"
    return f"{host}{port}{parts.path or '/'}"


def _error_kind(exc: httpx.HTTPError | httpx.InvalidURL) -> ErrorKind:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect"
    return "protocol"


def _exchange(
    settings: Settings,
    verb: str,
    url: str,
    *,
    target: str,
    seconds: float,
    cap: int,
    truncate: bool,
    secrets: Sequence[str],
    send: dict[str, Any],
    trust_env: bool = True,
    connect_seconds: float | None = None,
) -> OutboundResponse:
    """送出一個請求並讀回應（兩個公開函式共用）。

    `seconds` 同時是每個階段的逾時與總時限（`connect_seconds` 有值時，連線階段改用較短的
    那一個）；回應超過 `cap` 位元組時，`truncate` 為真就只留前
    `cap` 位元組並停止讀取，否則拋 `OutboundError`。日誌只記一行方法、主機、路徑、結果與耗時。"""
    started = time.monotonic()
    deadline = started + seconds
    error: OutboundError | None = None
    response: OutboundResponse | None = None
    try:
        with (
            httpx.Client(
                transport=_transport,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    seconds,
                    connect=seconds if connect_seconds is None else min(connect_seconds, seconds),
                ),
                trust_env=trust_env,
            ) as client,
            client.stream(verb, url, **send) as raw,
        ):
            declared = raw.headers.get("content-length", "")
            if not truncate and declared.isdigit() and int(declared) > cap:
                error = OutboundError("protocol", _TOO_LARGE)
            chunks: list[bytes] = []
            size = 0
            if error is None:
                for chunk in raw.iter_bytes():
                    if size + len(chunk) > cap:
                        if truncate:
                            chunks.append(chunk[: cap - size])
                            size = cap
                        else:
                            error = OutboundError("protocol", _TOO_LARGE)
                        break
                    size += len(chunk)
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        error = OutboundError("timeout", _TOO_SLOW)
                        break
            if error is None and time.monotonic() > deadline:
                error = OutboundError("timeout", _TOO_SLOW)
            if error is None:
                response = OutboundResponse(
                    status=raw.status_code,
                    body=b"".join(chunks),
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        error = OutboundError(
            _error_kind(exc),
            mask(message, [*secrets, *redact.settings_secrets(settings)]),
        )
    # 在 except 區塊外拋出，例外鏈不會留下帶著 request 的原始例外
    if error is not None:
        elapsed = int((time.monotonic() - started) * 1000)
        logger.info("outbound {} {} {} {}ms", verb, target, error.kind, elapsed)
        raise error
    assert response is not None
    logger.info("outbound {} {} {} {}ms", verb, target, response.status, response.elapsed_ms)
    return response


def request(
    settings: Settings,
    method: str,
    url: str,
    *,
    json: Any = None,
    form: dict | None = None,
    secrets: Sequence[str] = (),
    timeout: float | None = None,
) -> OutboundResponse:
    """送出一個請求。非 2xx 照常回傳；連線失敗、超過總時限或回應太大拋 `OutboundError`。

    `timeout`（預設 `settings.einvoice.http_timeout_seconds`）同時是每個階段（連線、送出、
    讀取）的逾時與整個請求的總時限：讀取回應時逐段檢查，超過就中止。"""
    if settings.app.mode != "production":
        raise RuntimeError("模擬模式不能對外連線")
    seconds = timeout if timeout is not None else settings.einvoice.http_timeout_seconds
    return _exchange(
        settings,
        method.upper(),
        url,
        target=_target(url),
        seconds=seconds,
        cap=MAX_RESPONSE_BYTES,
        truncate=False,
        secrets=secrets,
        send={"json": json, "data": form},
    )


def _resolve_within(resolve: Callable[[], list[str]], seconds: float) -> list[str]:
    """在 `seconds` 秒內完成 DNS 解析，否則拋 `TimeoutError`。`getaddrinfo` 不能中斷，
    所以在 daemon 執行緒裡跑：逾時後不等它，它結束時結果直接丟掉。"""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["ok"] = resolve()
        except BaseException as exc:  # 交回呼叫端的執行緒再拋出
            box["error"] = exc

    worker = threading.Thread(target=run, name="webhook-resolve", daemon=True)
    worker.start()
    worker.join(max(seconds, 0.0))
    if worker.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["ok"]


def request_webhook(
    settings: Settings,
    url: str,
    *,
    body: bytes,
    headers: dict[str, str],
    timeout: float = 10.0,
    connect_timeout: float = 3.0,
    resolver: Callable[..., list] | None = None,
) -> OutboundResponse:
    """送出 webhook（POST），兩種模式都可用（沙盒的 webhook 也走這裡）。

    1. `ssrf.check_url`：網址規則（正式模式 https、443；不帶帳密與片段；主機轉成 IDNA 的
       ASCII 形式）；
    2. `ssrf.resolve`：只解析一次，任何位址是內部網路就拋 422 `webhook_url_blocked`；
    3. 依解析順序逐一連線（全部位址都已通過檢查；連不上才換下一個），`Host` 標頭與 TLS 的 SNI
       用原主機名稱。DNS 之後改指向別處（DNS rebinding）也不會再解析；
    4. 不跟隨轉址（3xx 照常回傳給呼叫端）；回應本文最多讀 `WEBHOOK_RESPONSE_BYTES`，其餘捨棄；
    5. `timeout` 是含 DNS 解析在內的總時限，連線階段（TCP 與 TLS 交握）另以 `connect_timeout`
       為上限（收下連線卻不回應的端點不會每個位址都耗滿總時限）；不使用環境變數的代理設定（`trust_env=False`）：
       代理的通道不帶 SNI，憑證會改以 IP 比對而失敗，連線也不再是檢查過的位址。

    非 2xx 照常回傳；解析失敗、連線失敗或逾時拋 `OutboundError`。日誌只記方法、協定與主機
    （webhook 的路徑常帶著權杖，例如 `/services/T…/B…/XXXX`），不記路徑、查詢字串、請求標頭
    與內容。"""
    from src.platform.integrations import ssrf

    stub_host = settings.integrations.webhook_stub_host
    allow_private = settings.app.webhook_allow_private
    parsed = ssrf.check_url(
        url, mode=settings.app.mode, stub_host=stub_host, allow_private=allow_private
    )
    default_port = 443 if parsed.scheme == "https" else 80
    port_suffix = "" if parsed.port == default_port else f":{parsed.port}"
    host_text = parsed.host if ":" not in parsed.host else f"[{parsed.host}]"
    target = f"{parsed.scheme}://{host_text}{port_suffix}"
    started = time.monotonic()
    deadline = started + timeout
    error: OutboundError | None = None
    try:
        addresses = _resolve_within(
            lambda: ssrf.resolve(
                parsed,
                allow_private=allow_private,
                stub_host=stub_host,
                resolver=resolver or socket.getaddrinfo,
            ),
            timeout,
        )
    except TimeoutError:
        error = OutboundError("timeout", _TOO_SLOW)
    except (OSError, ValueError):
        # 解析失敗、主機名稱無法編碼（UnicodeError 是 ValueError）
        error = OutboundError("connect", "找不到這個網址的主機")
    if error is not None:
        elapsed = int((time.monotonic() - started) * 1000)
        logger.info("outbound POST {} {} {}ms", target, error.kind, elapsed)
        raise error
    query = urlsplit(url.strip()).query
    send_headers = {**headers, "Host": f"{host_text}{port_suffix}"}
    # 查詢字串與較長的路徑片段可能帶著權杖：錯誤訊息裡出現時一併遮蔽
    secrets = [value for _, value in parse_qsl(query, keep_blank_values=True)]
    secrets += [part for part in parsed.path.split("/") if len(part) >= _PATH_SECRET_MIN]
    for index, address in enumerate(addresses):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = OutboundError("timeout", _TOO_SLOW)
            logger.info("outbound POST {} {} {}ms", target, error.kind, int(timeout * 1000))
            raise error
        netloc = f"[{address}]" if ":" in address else address
        pinned = urlunsplit((parsed.scheme, f"{netloc}{port_suffix}", parsed.path, query, ""))
        try:
            return _exchange(
                settings,
                "POST",
                pinned,
                target=target,
                seconds=remaining,
                cap=WEBHOOK_RESPONSE_BYTES,
                truncate=True,
                secrets=secrets,
                send={
                    "content": body,
                    "headers": send_headers,
                    "extensions": {"sni_hostname": parsed.host},
                },
                trust_env=False,
                connect_seconds=connect_timeout,
            )
        except OutboundError as exc:
            # 只有連不上（還沒送出任何內容）才換下一個位址；逾時或協定錯誤可能已經送達
            if exc.kind != "connect" or index == len(addresses) - 1:
                raise
    raise AssertionError("unreachable")
