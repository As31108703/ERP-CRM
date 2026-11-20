"""平台後台的入口檢查：在路由比對、任何身分檢查與資料庫動作之前執行。

不符合時一律 404 `not_found`「找不到指定的 API」，與路徑不存在完全相同，不透露平台後台的存在：
- 不是雲端正式模式（自架版與模擬模式本來就不掛這些路由，這裡再擋一次）；
- `APP__PLATFORM__ALLOWED_HOSTS` 與 `APP__PLATFORM__ALLOWED_CIDRS` **都是空的**（預設關閉，
  上線前必須至少設定一項；啟動時記一筆 error 等級的日誌）；
- `ALLOWED_HOSTS` 非空，而 `Host` 標頭不在其中（只看 `Host`，不讀可由請求者指定的
  X-Forwarded-Host；反向代理要以 `proxy_set_header Host $host` 轉送）；
- `ALLOWED_CIDRS` 非空，而用戶端 IP 不在其中。IP 與登入節流相同，取連線來源
  （`throttle.client_ip`：反向代理後面由 uvicorn 的 proxy headers 只採信代理送來的值）；
  無法解析成 IP 時視為不符。
只設定其中一項時只檢查那一項。

`PlatformGuardMiddleware` 對 `/api/v1/platform` 開頭的路徑在路由比對之前檢查（方法不符也不會
回 405 與 `Allow` 而透露路由存在）；路由本身另外以 `platform_guard` 依賴再檢查一次。

`check_platform_origin`：平台寫入的 Origin 除了公司端的規則（`pipeline.check_origin`），也接受
`ALLOWED_HOSTS` 的網域（平台在自己的子網域時不必把它加進 `APP__ALLOWED_ORIGINS`）。
"""

import ipaddress
from urllib.parse import urlsplit

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from src.config.settings import Settings
from src.core.problem import Problem
from src.middleware.errors import problem_response
from src.modules.auth import throttle
from src.platform.pipeline import check_origin

PREFIX = "/api/v1/platform"


def not_found() -> Problem:
    # 與框架層的路徑不存在相同（`middleware/errors._HTTP_ERRORS`）
    return Problem(404, "not_found", "找不到指定的 API")


def available(settings: Settings) -> bool:
    return settings.app.mode == "production" and settings.app.deployment == "cloud"


def unrestricted(settings: Settings) -> bool:
    """雲端正式模式卻沒有設定任何網域或 IP 白名單（平台路由一律 404）。"""
    platform = settings.app.platform
    return available(settings) and not platform.allowed_hosts and not platform.allowed_cidrs


UNRESTRICTED_MESSAGE = (
    "平台管理後台沒有設定網域或 IP 白名單（APP__PLATFORM__ALLOWED_HOSTS、"
    "APP__PLATFORM__ALLOWED_CIDRS 都是空的），平台路由一律 404；請至少設定其中一項"
)


def _host_matches(allowed_hosts: list[str], host_header: str) -> bool:
    host = host_header.strip().casefold()
    if not host:
        return False
    # 名單可以帶埠號（完全相符），也可以只寫網域（不論埠號）
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host in allowed_hosts or name in allowed_hosts


def host_allowed(settings: Settings, host_header: str) -> bool:
    hosts = settings.app.platform.allowed_hosts
    return not hosts or _host_matches(hosts, host_header)


def ip_allowed(settings: Settings, ip: str) -> bool:
    networks = settings.app.platform.allowed_cidrs
    if not networks:
        return True
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    candidates = [address]
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        candidates.append(mapped)
    # 版本不同時 `in` 為 False（IPv4 對應的 IPv6 位址另以 IPv4 比對）
    return any(a in ipaddress.ip_network(n) for n in networks for a in candidates)


def allowed(settings: Settings, host_header: str, ip: str) -> bool:
    return (
        available(settings)
        and not unrestricted(settings)
        and host_allowed(settings, host_header)
        and ip_allowed(settings, ip)
    )


def platform_guard(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if not allowed(settings, request.headers.get("host", ""), throttle.client_ip(request)):
        raise not_found()


def _platform_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class PlatformGuardMiddleware:
    """`/api/v1/platform` 開頭的請求在路由比對之前先經過入口檢查。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _platform_path(scope["path"]):
            request = Request(scope)
            settings: Settings = request.app.state.settings
            ip = throttle.client_ip(request)
            if not allowed(settings, request.headers.get("host", ""), ip):
                await problem_response(not_found())(scope, receive, send)
                return
        await self.app(scope, receive, send)


def check_platform_origin(request: Request, settings: Settings) -> None:
    """平台寫入的 Origin：來自 `ALLOWED_HOSTS` 的網域（https；`APP__PUBLIC_URL` 是 http 時也接受
    http）直接通過，其他照公司端的規則（不符 403 `origin_invalid`）。"""
    origin = request.headers.get("origin", "")
    hosts = settings.app.platform.allowed_hosts
    if origin and hosts:
        try:
            parts = urlsplit(origin)
            scheme, netloc, path = parts.scheme.casefold(), parts.netloc, parts.path
        except ValueError:
            scheme, netloc, path = "", "", "x"
        schemes = {"https"} | (
            {"http"} if (settings.app.public_url or "").startswith("http://") else set()
        )
        if scheme in schemes and not path and _host_matches(hosts, netloc):
            return
    check_origin(request, settings)
