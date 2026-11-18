"""webhook 網址的 SSRF 防護（子專案 5 Task 2）：網址規則依模式、內部位址一律拒絕、混合解析結果
也拒絕、自架版允許內部位址、測試替身主機只放行自己。"""

import socket

import pytest

from src.core.problem import Problem
from src.platform.integrations import ssrf


def fake_resolver(*addresses: str):
    calls: list[tuple[str, int]] = []

    def resolver(host: str, port: int, *args, **kwargs) -> list:
        calls.append((host, port))
        out = []
        for address in addresses:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    resolver.calls = calls  # type: ignore[attr-defined]
    return resolver


def _code(exc: pytest.ExceptionInfo[Problem]) -> tuple[int, str]:
    return exc.value.status, exc.value.code


def test_url_rules_by_mode():
    for url in ("http://example.com/h", "https://example.com:8443/h"):
        with pytest.raises(Problem) as exc:
            ssrf.check_url(url, mode="production", stub_host=None)
        assert _code(exc) == (422, "webhook_url_invalid")
        assert exc.value.message == "正式環境的 webhook 網址必須是 https，連接埠 443"
        target = ssrf.check_url(url, mode="simulation", stub_host=None)
        assert target.host == "example.com"

    ok = ssrf.check_url("https://Example.com/h?x=1", mode="production", stub_host=None)
    assert ok == ssrf.ParsedTarget(scheme="https", host="example.com", port=443, path="/h")
    assert ssrf.check_url("https://example.com:443", mode="production", stub_host=None).path == "/"

    for mode in ("production", "simulation"):
        for url in (
            "https://user:pw@example.com/",
            "https://example.com/h#frag",
            "ftp://example.com/",
            "https:///nohost",
            "https://example.com:99999/",
        ):
            with pytest.raises(Problem) as exc:
                ssrf.check_url(url, mode=mode, stub_host=None)
            assert _code(exc) == (422, "webhook_url_invalid"), url
        # 主機是內部 IP 字面值：不必解析就拒絕
        for url in ("https://127.0.0.1/h", "https://[::1]/h", "https://169.254.169.254/"):
            with pytest.raises(Problem) as exc:
                ssrf.check_url(url, mode=mode, stub_host=None)
            assert _code(exc) == (422, "webhook_url_blocked"), url
    # 自架版允許內部位址，但正式模式的協定與連接埠規則照舊
    assert (
        ssrf.check_url(
            "https://192.168.1.10/h", mode="production", stub_host=None, allow_private=True
        ).host
        == "192.168.1.10"
    )
    # 測試替身主機不受協定、連接埠與位址規則限制
    assert (
        ssrf.check_url(
            "http://website-stub:8080/h", mode="production", stub_host="website-stub"
        ).port
        == 8080
    )


BLOCKED = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.1.1",
    "::1",
    "fe80::1",
    "::ffff:10.0.0.1",
    "fd00:ec2::254",
    "0.0.0.0",
]


@pytest.mark.parametrize("address", BLOCKED)
def test_blocked_addresses(address: str):
    target = ssrf.check_url("https://hooks.example.com/h", mode="production", stub_host=None)
    with pytest.raises(Problem) as exc:
        ssrf.resolve(target, allow_private=False, stub_host=None, resolver=fake_resolver(address))
    assert _code(exc) == (422, "webhook_url_blocked")
    assert exc.value.message.startswith("這個網址指向內部網路（")
    if address == "169.254.169.254":
        assert "雲端中繼資料" in exc.value.message
    # 自架版允許內部位址，雲端中繼資料與鏈結本地除外
    resolver = fake_resolver(address)
    if ssrf.blocked_category(address) in ssrf.ALWAYS_BLOCKED:
        with pytest.raises(Problem) as exc:
            ssrf.resolve(target, allow_private=True, stub_host=None, resolver=resolver)
        assert _code(exc) == (422, "webhook_url_blocked")
    else:
        assert ssrf.resolve(target, allow_private=True, stub_host=None, resolver=resolver) == [
            address
        ]


def test_mixed_and_stub_host():
    target = ssrf.check_url("https://hooks.example.com/h", mode="production", stub_host=None)
    mixed = fake_resolver("93.184.216.34", "10.0.0.1")
    with pytest.raises(Problem) as exc:
        ssrf.resolve(target, allow_private=False, stub_host=None, resolver=mixed)
    assert "私有網路" in exc.value.message
    public = fake_resolver("93.184.216.34", "93.184.216.34")
    assert ssrf.resolve(target, allow_private=False, stub_host=None, resolver=public) == [
        "93.184.216.34"
    ]

    stub = ssrf.check_url("http://website-stub:9000/h", mode="simulation", stub_host="website-stub")
    resolver = fake_resolver("172.18.0.5")
    assert ssrf.resolve(stub, allow_private=False, stub_host="website-stub", resolver=resolver) == [
        "172.18.0.5"
    ]
    assert resolver.calls == [("website-stub", 9000)]  # type: ignore[attr-defined]
    # 其他主機不因設定了替身主機而放行
    with pytest.raises(Problem) as exc:
        ssrf.resolve(
            target,
            allow_private=False,
            stub_host="website-stub",
            resolver=fake_resolver("10.0.0.1"),
        )
    assert _code(exc) == (422, "webhook_url_blocked")
    # 沒有位址：當成連線失敗
    with pytest.raises(OSError):
        ssrf.resolve(target, allow_private=False, stub_host=None, resolver=fake_resolver())


def test_categories_unwrap_embedded_ipv4():
    assert ssrf.blocked_category("93.184.216.34") is None
    assert ssrf.blocked_category("2606:2800:220:1:248:1893:25c8:1946") is None
    assert ssrf.blocked_category("::ffff:93.184.216.34") is None
    assert ssrf.blocked_category("::ffff:127.0.0.1") == "本機"
    # 6to4 包著 192.168.1.1、Teredo 用戶端是 10.0.0.1（取反後存放）、NAT64 包著 169.254.169.254
    assert ssrf.blocked_category("2002:c0a8:0101::1") == "私有網路"
    assert ssrf.blocked_category("2001:0:4136:e378:8000:63bf:f5ff:fffe") == "私有網路"
    assert ssrf.blocked_category("64:ff9b::a9fe:a9fe") == "雲端中繼資料"
    assert ssrf.blocked_category("224.0.0.1") == "多播"
    assert ssrf.blocked_category("ff02::1") == "多播"
    assert ssrf.blocked_category("fe80::1%eth0") == "鏈結本地"
    assert ssrf.blocked_category("100.64.1.1") == "電信共用位址"
    assert ssrf.blocked_category("192.0.2.1") == "保留位址"
    assert ssrf.blocked_category("not-an-ip") == "保留位址"


def test_metadata_blocked_even_when_private_allowed():
    target = ssrf.check_url("https://hooks.example.com/h", mode="production", stub_host=None)
    stub = ssrf.check_url("http://website-stub/h", mode="production", stub_host="website-stub")
    for address in ("169.254.169.254", "fd00:ec2::254", "::ffff:169.254.169.254", "169.254.1.1"):
        for t, stub_host in ((target, None), (stub, "website-stub")):
            with pytest.raises(Problem) as exc:
                ssrf.resolve(
                    t, allow_private=True, stub_host=stub_host, resolver=fake_resolver(address)
                )
            assert _code(exc) == (422, "webhook_url_blocked"), address
    # IP 字面值同樣擋下
    for url in ("https://169.254.169.254/", "https://[fd00:ec2::254]/"):
        with pytest.raises(Problem) as exc:
            ssrf.check_url(url, mode="production", stub_host=None, allow_private=True)
        assert "雲端中繼資料" in exc.value.message
    # 其他內部位址在自架版照常放行
    assert ssrf.resolve(
        target, allow_private=True, stub_host=None, resolver=fake_resolver("127.0.0.1")
    ) == ["127.0.0.1"]
    assert ssrf.blocked_category("168.63.129.16") == "雲端中繼資料"


def test_site_local_ipv6_blocked():
    assert ssrf.blocked_category("fec0::1") == "私有網路"
    assert ssrf.blocked_category("feff::1") == "私有網路"


def test_idn_and_malformed_hosts():
    target = ssrf.check_url("https://例子.台灣/hook", mode="production", stub_host=None)
    assert target.host == "例子.台灣".encode("idna").decode("ascii")
    assert target.host.startswith("xn--") and target.host.isascii()
    # 大小寫、結尾的點都正規化
    assert ssrf.check_url(
        "https://Hooks.Example.COM./h", mode="production", stub_host=None
    ).host == ("hooks.example.com")
    bad = [
        f"https://{'a' * 64}.com/",
        "https://exa mple.com/",
        "https://exa_mple.com/",
        "https://-example.com/",
        "https://example..com/",
        f"https://{'a.' * 127}com/",
        "https://exa%mple.com/",
    ]
    for url in bad:
        with pytest.raises(Problem) as exc:
            ssrf.check_url(url, mode="simulation", stub_host=None)
        assert _code(exc) == (422, "webhook_url_invalid"), url


def test_legacy_ipv4_literals_rejected():
    for url in (
        "https://2130706433/",
        "https://0x7f.1/",
        "https://0177.0.0.1/",
        "https://127.1/",
        "https://1572395042/",
    ):
        with pytest.raises(Problem) as exc:
            ssrf.check_url(url, mode="production", stub_host=None)
        assert _code(exc) == (422, "webhook_url_invalid"), url
    # 結尾帶點的內部位址也擋下（與解析一致）
    with pytest.raises(Problem) as exc:
        ssrf.check_url("https://127.0.0.1./", mode="production", stub_host=None)
    assert exc.value.code in ("webhook_url_invalid", "webhook_url_blocked")
    # 標準寫法的公開 IP 可以
    assert ssrf.check_url("https://93.184.216.34/", mode="production", stub_host=None).host == (
        "93.184.216.34"
    )
    assert (
        ssrf.check_url(
            "https://[2606:2800:220:1:248:1893:25c8:1946]/", mode="production", stub_host=None
        ).host
        == "2606:2800:220:1:248:1893:25c8:1946"
    )
