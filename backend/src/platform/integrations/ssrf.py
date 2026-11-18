"""webhook 網址的 SSRF 防護（子專案 5 §5.3）：網址規則、位址分類與解析。

- `check_url`：網址本身的規則（正式模式只接受 https、連接埠 443；不能帶帳密或片段；主機是
  IP 字面值時不能是內部位址）。建立端點與每次送出前都檢查。
- `resolve`：只解析一次，任何一個位址是內部位址就拒絕；送出時以解析出的第一個位址連線
  （`http.request_webhook`），之後 DNS 改指向內部位址（DNS rebinding）也連不到。
- `blocked_category`：以 `ipaddress` 的通用分類判斷，回傳白話類別；IPv4 對應、6to4、Teredo、
  NAT64 這類「IPv6 包著 IPv4」的位址先拆出內層 IPv4 再判斷。

`stub_host`（`INTEGRATIONS__WEBHOOK_STUB_HOST`，只能是官網測試替身的主機名稱）只給測試與 e2e：
主機等於它時不檢查協定、連接埠與位址。`allow_private`（`APP__WEBHOOK_ALLOW_PRIVATE`，只限自架版）
允許內部位址，但協定與連接埠規則照舊。
"""

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from src.core.problem import Problem

INVALID = "webhook_url_invalid"
BLOCKED = "webhook_url_blocked"
_PRODUCTION_RULE = "正式環境的 webhook 網址必須是 https，連接埠 443"

# 雲端主機的中繼資料服務（AWS、GCP、Azure 共用 169.254.169.254；AWS 的 IPv6 端點）。
# 這兩個位址本來就屬於鏈結本地／私有網路而被擋，這裡只是讓訊息說得更清楚
_METADATA = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)
# 電信業者的共用位址（RFC 6598）；`ipaddress` 沒有對應的屬性
_SHARED = ipaddress.ip_network("100.64.0.0/10")
# NAT64 的通用前綴（RFC 6052），後 32 位元是 IPv4
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# RFC 1918 與 IPv6 的唯一本地位址
_PRIVATE = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class ParsedTarget:
    scheme: str
    host: str
    port: int
    path: str


def _invalid(message: str) -> Problem:
    return Problem(422, INVALID, message)


def _blocked(category: str) -> Problem:
    return Problem(422, BLOCKED, f"這個網址指向內部網路（{category}），不能當作 webhook 網址")


def _parse_ip(text: str) -> Address | None:
    try:
        return ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None


def _embedded_v4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv6 位址裡包著的 IPv4（IPv4 對應、6to4、Teredo 的兩端、NAT64）。"""
    inner: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        inner.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        inner.append(ip.sixtofour)
    if ip.teredo is not None:
        server, client = ip.teredo
        inner += [client, server]
    if ip in _NAT64:
        inner.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return inner


def _category(ip: Address) -> str | None:
    if ip in _METADATA:
        return "雲端中繼資料"
    if ip.is_loopback:
        return "本機"
    if ip.is_link_local:
        return "鏈結本地"
    if ip.version == 4 and ip in _SHARED:
        return "電信共用位址"
    if ip.is_multicast:
        return "多播"
    if any(ip.version == net.version and ip in net for net in _PRIVATE):
        return "私有網路"
    # 其餘不在公開網際網路上的位址（0.0.0.0、文件範例、保留給未來用途等）
    if ip.is_unspecified or ip.is_reserved or ip.is_private or not ip.is_global:
        return "保留位址"
    return None


def blocked_category(ip: str) -> str | None:
    """位址不能當作 webhook 目的地時回傳白話類別，可以時回 None；無法解讀的位址視為保留位址。"""
    addr = _parse_ip(ip)
    if addr is None:
        return "保留位址"
    if isinstance(addr, ipaddress.IPv6Address):
        for inner in _embedded_v4(addr):
            found = _category(inner)
            if found is not None:
                return found
        if addr.ipv4_mapped is not None:
            return None
    return _category(addr)


def _is_stub(host: str, stub_host: str | None) -> bool:
    return stub_host is not None and host == stub_host.casefold()


def check_url(
    url: str, *, mode: str, stub_host: str | None, allow_private: bool = False
) -> ParsedTarget:
    """檢查網址本身的規則（不連線、不解析 DNS），回傳拆好的目標。不合規則拋 422。

    `allow_private`（自架版的 `APP__WEBHOOK_ALLOW_PRIVATE`）為真時，主機是內部 IP 字面值也接受。"""
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.casefold()
        host = (parts.hostname or "").casefold()
        port = parts.port
    except ValueError:
        raise _invalid("webhook 網址格式不正確") from None
    if scheme not in ("http", "https"):
        raise _invalid("webhook 網址必須是 http 或 https")
    if not host:
        raise _invalid("webhook 網址缺少主機名稱")
    if parts.username is not None or parts.password is not None:
        raise _invalid("webhook 網址不能包含帳號密碼")
    if parts.fragment or url.strip().endswith("#"):
        raise _invalid("webhook 網址不能包含 # 片段")
    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    stub = _is_stub(host, stub_host)
    if mode == "production" and not stub and (scheme != "https" or resolved_port != 443):
        raise _invalid(_PRODUCTION_RULE)
    literal = _parse_ip(host)
    if literal is not None and not stub and not allow_private:
        category = blocked_category(str(literal))
        if category is not None:
            raise _blocked(category)
    return ParsedTarget(scheme=scheme, host=host, port=resolved_port, path=parts.path or "/")


Resolver = Callable[..., list]


def resolve(
    target: ParsedTarget,
    *,
    allow_private: bool,
    stub_host: str | None,
    resolver: Resolver = socket.getaddrinfo,
) -> list[str]:
    """解析主機（只解析一次），回傳不重複的位址（依解析順序）。

    任何一個位址是內部位址就拋 422 `webhook_url_blocked`；`allow_private` 或主機等於 `stub_host`
    時不擋。解析失敗或沒有位址時拋 `OSError`（由呼叫端當成連線失敗）。"""
    infos = resolver(target.host, target.port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise OSError("找不到這個網址的主機")
    if allow_private or _is_stub(target.host, stub_host):
        return addresses
    for address in addresses:
        category = blocked_category(address)
        if category is not None:
            raise _blocked(category)
    return addresses
