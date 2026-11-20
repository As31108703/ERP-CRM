"""Session cookie：`/api/v1` 底下的每個請求都帶一個 64 位小寫 hex 權杖。

這個 middleware 只處理 cookie，不碰資料庫，也不拋出 Problem。

模擬模式（`erpcrm_session`）：
- 請求沒有 cookie、或格式不對時，產生新權杖；
- 權杖放在 `request.state.session_token`，由命令管線與 `touch_session` 對應到資料庫的 session 列；
- 每個回應都重新寫入 cookie，延長 Max-Age。

正式模式（`erpcrm_auth`）：
- 只讀取 `erpcrm_auth`，放在 `request.state.auth_token`（沒有或格式不對時為 None），
  由驗證模組對應到 `auth_session`；cookie 只在登入、登出時由驗證路由寫入；
- 絕不產生或讀取 `erpcrm_session`，也不設定 `request.state.session_token`：
  模擬模式的程式路徑若在正式模式被執行到，`session_token()` 會直接失敗，不會默默建立模擬 session。
"""

import hashlib
import re
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request, cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.config.settings import Settings
from src.core.ids import token_hex

COOKIE_NAME = "erpcrm_session"
AUTH_COOKIE_NAME = "erpcrm_auth"
MAX_AGE_PUBLIC_DEMO = 259_200  # 72 小時
MAX_AGE_PRIVATE = 31_536_000  # 365 天
_TOKEN_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SCOPED_PREFIX = "/api/v1/"


def hash_token(token: str) -> str:
    """資料庫只存權杖的 sha256。"""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def session_token(request: Request) -> str:
    token = getattr(request.state, "session_token", None)
    if not isinstance(token, str):
        raise RuntimeError("session middleware 未套用到這個路徑")
    return token


def auth_token(request: Request) -> str | None:
    """正式模式 `erpcrm_auth` cookie 的權杖；沒有登入時為 None。"""
    token = getattr(request.state, "auth_token", None)
    return token if isinstance(token, str) else None


def _read_token(headers: Headers, name: str = COOKIE_NAME) -> str | None:
    raw = headers.get("cookie")
    if not raw:
        return None
    # 用與瀏覽器相容的寬鬆解析：SimpleCookie 遇到同站其他不合 RFC 的 cookie
    # 會整串放棄，導致 session 權杖遺失
    token = cookie_parser(raw).get(name)
    if token is None or _TOKEN_RE.fullmatch(token) is None:
        return None
    return token


def _first(value: str | None) -> str:
    # X-Forwarded-* 經過多層代理時是逗號分隔清單，以最前面（最接近客戶端）的為準
    return (value or "").split(",")[0].strip()


def request_scheme(scope: Scope, headers: Headers) -> str:
    return (_first(headers.get("x-forwarded-proto")) or scope.get("scheme", "http")).lower()


def cookie_secure(settings: Settings, scope: Scope, headers: Headers) -> bool:
    """cookie 是否加上 Secure：這個請求是 https（前端 nginx 只在前一層是可信任的代理時轉送
    X-Forwarded-Proto），或 `APP__PUBLIC_URL` 是 https 而且請求的主機就是那個網址的主機（使用者
    從對外網址進來；前面的代理沒有設定成可信任、標頭不被採用時也一樣 Secure）。

    直接以 http 連本機或內網位址（主機不是對外網址的，例如 localhost:18082）的設定照舊不加，
    才能在 http 上登入。"""
    if request_scheme(scope, headers) == "https":
        return True
    public = settings.app.public_url or ""
    if not public.startswith("https://"):
        return False
    public_host = (urlsplit(public).hostname or "").casefold()
    host = (_first(headers.get("host")) or "").casefold()
    # Host 標頭可能帶埠號（IPv6 位址以方括號包住）
    request_host = urlsplit(f"//{host}").hostname or ""
    return bool(public_host) and request_host == public_host


def cookie_header(token: str, settings: Settings, secure: bool) -> str:
    max_age = MAX_AGE_PUBLIC_DEMO if settings.app.public_demo else MAX_AGE_PRIVATE
    value = f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
    return value + "; Secure" if secure else value


def auth_cookie_header(token: str, max_age: int, secure: bool) -> str:
    """`erpcrm_auth`：屬性與模擬模式相同（HttpOnly、SameSite=Strict、https 時 Secure）。
    max_age 為 0 時清除 cookie（登出）。"""
    value = f"{AUTH_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
    return value + "; Secure" if secure else value


class SessionCookieMiddleware:
    """純 ASGI middleware：解析或產生 session 權杖，並在回應寫入 cookie。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_SCOPED_PREFIX):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        settings: Settings = scope["app"].state.settings
        if settings.app.mode == "production":
            scope.setdefault("state", {})["auth_token"] = _read_token(headers, AUTH_COOKIE_NAME)
            await self.app(scope, receive, send)
            return

        token = _read_token(headers) or token_hex(32)
        scope.setdefault("state", {})["session_token"] = token
        cookie = cookie_header(token, settings, cookie_secure(settings, scope, headers))

        async def send_with_cookie(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).append("set-cookie", cookie)
            await send(message)

        await self.app(scope, receive, send_with_cookie)
