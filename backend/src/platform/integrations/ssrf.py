"""webhook 網址的 SSRF 防護（子專案 5 §5.3）：網址規則、位址分類與解析。

- `check_url`：網址本身的規則（正式模式只接受 https、連接埠 443；不能帶帳密或片段；主機名稱
  轉成 IDNA 的 ASCII 形式（`xn--…`）並檢查格式；IP 字面值只接受標準寫法，而且不能是內部位址）。
  建立端點與每次送出前都檢查。
- `resolve`：只解析一次，任何一個位址是內部位址就拒絕；送出時依解析順序連線
  （`http.request_webhook`），之後 DNS 改指向內部位址（DNS rebinding）也連不到。
- `blocked_category`：以 `ipaddress` 的通用分類判斷，回傳白話類別；IPv4 對應、6to4、Teredo、
  NAT64 這類「IPv6 包著 IPv4」的位址先拆出內層 IPv4 再判斷。

`stub_host`（`INTEGRATIONS__WEBHOOK_STUB_HOST`，只能是官網測試替身的主機名稱）只給測試與 e2e：
主機等於它時不檢查協定、連接埠與內部位址。`allow_private`（`APP__WEBHOOK_ALLOW_PRIVATE`，只限
自架版）允許內部位址，但協定與連接埠規則照舊。兩者都不放行雲端中繼資料與鏈結本地位址
（`ALWAYS_BLOCKED`）：公司內網的官網用不到它們，送過去只會洩漏主機的憑證。
"""

import ipaddress
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from src.core.problem import Problem

INVALID = "webhook_url_invalid"
BLOCKED = "webhook_url_blocked"
_PRODUCTION_RULE = "正式環境的 webhook 網址必須是 https，連接埠 443"
_BAD_HOST = "webhook 網址的主機名稱不正確"

METADATA = "雲端中繼資料"
LINK_LOCAL = "鏈結本地"
# 自架版允許內部位址、測試替身也一樣，仍然一律擋下的類別
ALWAYS_BLOCKED = frozenset({METADATA, LINK_LOCAL})

# 雲端主機的中繼資料服務：AWS、GCP、Azure 共用 169.254.169.254；AWS 的 IPv6 端點；
# Azure 的 WireServer（公開位址，其他規則擋不到）
_METADATA = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("fd00:ec2::254"),
        ipaddress.ip_address("168.63.129.16"),
    }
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
# 主機名稱（IDNA 轉換後）：每段 1–63 個英數字或連字號，不以連字號開頭或結尾；全長最多 253
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_HOST_MAX = 253

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class ParsedTarget:
    scheme: str
    # 連線用的主機：ASCII（IDN 轉成 `xn--…`）、小寫、沒有結尾的點；IPv6 不含方括號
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
        return METADATA
    if ip.is_loopback:
        return "本機"
    if ip.is_link_local:
        return LINK_LOCAL
    if ip.version == 4 and ip in _SHARED:
        return "電信共用位址"
    if ip.is_multicast:
        return "多播"
    if any(ip.version == net.version and ip in net for net in _PRIVATE):
        return "私有網路"
    # 已廢止的 IPv6 站台本地位址（fec0::/10），舊網路可能仍在使用
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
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


def _check_address(address: str, *, exempt: bool) -> None:
    """位址被擋時拋 422；`exempt`（自架版或測試替身）只擋 `ALWAYS_BLOCKED` 的類別。"""
    category = blocked_category(address)
    if category is None or (exempt and category not in ALWAYS_BLOCKED):
        return
    raise _blocked(category)


def _legacy_ipv4(host: str) -> bool:
    """`inet_aton` 接受、但不是標準四段十進位的 IPv4 寫法（例如 `2130706433`、`0x7f.1`、
    `0177.0.0.1`、`127.1`）。DNS 解析會把它們當成 IP，網址規則要與解析一致。"""
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return False
    return socket.inet_ntoa(packed) != host


def _normalize_host(raw: str) -> str:
    """把主機名稱轉成連線用的 ASCII 形式；格式不對拋 422。IP 字面值原樣回傳。"""
    if _parse_ip(raw) is not None:
        return raw
    host = raw[:-1] if raw.endswith(".") else raw
    if not host or _legacy_ipv4(host):
        raise _invalid(_BAD_HOST)
    try:
        ascii_host = host.encode("idna").decode("ascii").casefold()
    except UnicodeError:
        raise _invalid(_BAD_HOST) from None
    labels = ascii_host.split(".")
    if len(ascii_host) > _HOST_MAX or not all(_LABEL.fullmatch(label) for label in labels):
        raise _invalid(_BAD_HOST)
    return ascii_host


def _is_stub(host: str, stub_host: str | None) -> bool:
    return stub_host is not None and host == stub_host.casefold()


def check_url(
    url: str, *, mode: str, stub_host: str | None, allow_private: bool = False
) -> ParsedTarget:
    """檢查網址本身的規則（不連線、不解析 DNS），回傳拆好的目標。不合規則拋 422。

    `allow_private`（自架版的 `APP__WEBHOOK_ALLOW_PRIVATE`）為真時，主機是內部 IP 字面值也接受
    （雲端中繼資料與鏈結本地位址除外）。"""
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.casefold()
        raw_host = (parts.hostname or "").casefold()
        port = parts.port
    except ValueError:
        raise _invalid("webhook 網址格式不正確") from None
    if scheme not in ("http", "https"):
        raise _invalid("webhook 網址必須是 http 或 https")
    if not raw_host:
        raise _invalid("webhook 網址缺少主機名稱")
    if parts.username is not None or parts.password is not None:
        raise _invalid("webhook 網址不能包含帳號密碼")
    if parts.fragment or url.strip().endswith("#"):
        raise _invalid("webhook 網址不能包含 # 片段")
    host = _normalize_host(raw_host)
    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    stub = _is_stub(host, stub_host)
    if mode == "production" and not stub and (scheme != "https" or resolved_port != 443):
        raise _invalid(_PRODUCTION_RULE)
    literal = _parse_ip(host)
    if literal is not None:
        _check_address(str(literal), exempt=stub or allow_private)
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
    時只擋 `ALWAYS_BLOCKED`。解析失敗或沒有位址時拋 `OSError`；主機名稱無法編碼時拋
    `UnicodeError`（`ValueError`）。兩者都由呼叫端當成連線失敗。"""
    infos = resolver(target.host, target.port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise OSError("找不到這個網址的主機")
    exempt = allow_private or _is_stub(target.host, stub_host)
    for address in addresses:
        _check_address(address, exempt=exempt)
    return addresses
