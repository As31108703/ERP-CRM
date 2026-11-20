"""平台後台的入口檢查 `platform_guard`：路由依賴，在任何身分檢查與資料庫動作之前執行。

不符合時一律 404 `not_found`「找不到指定的 API」，與路徑不存在完全相同，不透露平台後台的存在：
- 不是雲端正式模式（自架版與模擬模式本來就不掛這些路由，這裡再擋一次）；
- `APP__PLATFORM__ALLOWED_HOSTS` 非空，而 `Host` 標頭不在其中（只看 `Host`，不讀可由請求者指定的
  X-Forwarded-Host；反向代理要以 `proxy_set_header Host $host` 轉送）；
- `APP__PLATFORM__ALLOWED_CIDRS` 非空，而用戶端 IP 不在其中。IP 與登入節流相同，取連線來源
  （`throttle.client_ip`：反向代理後面由 uvicorn 的 proxy headers 只採信代理送來的值）；
  無法解析成 IP 時視為不符。
"""

import ipaddress

from fastapi import Request

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.auth import throttle


def not_found() -> Problem:
    # 與框架層的路徑不存在相同（`middleware/errors._HTTP_ERRORS`）
    return Problem(404, "not_found", "找不到指定的 API")


def available(settings: Settings) -> bool:
    return settings.app.mode == "production" and settings.app.deployment == "cloud"


def host_allowed(settings: Settings, host_header: str) -> bool:
    allowed = settings.app.platform.allowed_hosts
    if not allowed:
        return True
    host = host_header.strip().casefold()
    if not host:
        return False
    # 名單可以帶埠號（完全相符），也可以只寫網域（不論埠號）
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host in allowed or name in allowed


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


def platform_guard(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if not available(settings):
        raise not_found()
    if not host_allowed(settings, request.headers.get("host", "")):
        raise not_found()
    if not ip_allowed(settings, throttle.client_ip(request)):
        raise not_found()
