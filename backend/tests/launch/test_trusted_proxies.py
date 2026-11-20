"""用戶端 IP 與可信任的代理（子專案 6 Task 16 修正回合 1，I-2）。

鏈：使用者 →（可選）外層反向代理 → 前端 nginx → uvicorn → app。
- nginx 只信任環境變數 `TRUSTED_PROXIES` 列出的前一層（`frontend/trusted-proxies.sh` 產生 realip 與
  `$from_trusted_proxy`），預設空白＝不信任任何一層；X-Forwarded-Proto／Host 也只採用
  可信任的那一層；
- uvicorn（`--forwarded-allow-ips`）只信任 nginx 一層，取 X-Forwarded-For 最右邊的位址；
- app 只看 `request.client`（登入節流、稽核、平台後台的 IP 白名單）。

nginx 本身的行為（realip 的遞迴判斷）在實作時以拋棄式容器驗證過；這裡做設定層級的檢查，
以及 uvicorn ＋ app 這一段的實際請求。
"""

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src.modules.auth import throttle
from tests.prod_helpers import CLOUD_MAIL, PASSWORD, SITE, error, make_account

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "frontend" / "trusted-proxies.sh"
NGINX = REPO / "frontend" / "nginx.conf"
NGINX_IP = "172.31.182.10"
P = "/api/v1/platform"


def _generate(tmp_path: Path, value: str | None, cwd: Path | None = None) -> tuple[int, str, str]:
    out = tmp_path / "trusted_proxies.conf"
    env = {"PATH": os.environ["PATH"], "TRUSTED_PROXIES_CONF": str(out)}
    if value is not None:
        env["TRUSTED_PROXIES"] = value
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, check=False, cwd=cwd
    )
    content = out.read_text(encoding="utf-8") if out.exists() else ""
    return result.returncode, result.stderr, content


def test_generator_default_trusts_nobody(tmp_path: Path) -> None:
    for value in (None, "", "  "):
        code, err, conf = _generate(tmp_path, value)
        assert code == 0, err
        assert "set_real_ip_from" not in conf
        geo = re.search(r"geo \$realip_remote_addr \$from_trusted_proxy \{(.*?)\}", conf, re.S)
        assert geo is not None and geo.group(1).split() == ["default", "0;"]


def test_generator_lists_trusted_hops(tmp_path: Path) -> None:
    code, err, conf = _generate(tmp_path, "172.31.182.1, 10.0.0.0/8;fd00::/16")
    assert code == 0, err
    assert re.findall(r"set_real_ip_from (\S+);", conf) == [
        "172.31.182.1",
        "10.0.0.0/8",
        "fd00::/16",
    ]
    assert "real_ip_recursive on;" in conf and "real_ip_header X-Forwarded-For;" in conf
    for entry in ("172.31.182.1", "10.0.0.0/8", "fd00::/16"):
        assert f"    {entry} 1;" in conf


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "0.0.0.0/0",
        "::/0",
        "1.2.3.4;include /etc/passwd",
        "host.example",
        "/8",
        "1.2.3.4/",
        # 網段長度以數字判斷：/00 也是 0；拆成兩半的「全部」也不行（IPv4 至少 /8、IPv6 至少 /16）
        "0.0.0.0/00",
        "0.0.0.0/1,128.0.0.0/1",
        "10.0.0.0/7",
        "fd00::/8",
        "::/015",
        "1.2.3.4/33",
        "fd00::/129",
        "1.2.3.4/x8",
    ],
)
def test_generator_refuses_trust_all_and_garbage(tmp_path: Path, value: str) -> None:
    code, err, conf = _generate(tmp_path, value)
    assert code == 1
    assert "TRUSTED_PROXIES" in err
    assert conf == ""


def test_generator_prefix_boundaries(tmp_path: Path) -> None:
    for value in (
        "10.0.0.0/8",
        "10.0.0.0/08",
        "10.0.0.0/00000008",
        "1.2.3.4/32",
        "fd00::/16",
        "2001:db8::1/128",
    ):
        code, err, conf = _generate(tmp_path, value)
        assert code == 0, (value, err)
        assert f"set_real_ip_from {value};" in conf


def test_generator_does_not_glob(tmp_path: Path) -> None:
    """清單以空白切開時不做檔名展開（set -f）：目前目錄有 `10.0.0.1` 這個檔案時，`10.0.0.?`
    與 `*` 不會被展開成它。"""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "10.0.0.1").write_text("")
    for value in ("10.0.0.?", "*", "10.0.0.[0-9]"):
        code, err, conf = _generate(tmp_path, value, cwd=cwd)
        assert code == 1, (value, conf)
        assert "10.0.0.1" not in conf


def _map_rules(conf: str, variable: str) -> tuple[list[tuple[str, str]], str]:
    match = re.search(
        r'map "\$from_trusted_proxy:\$\S+" \$' + variable + r" \{(.*?)\n\}", conf, re.S
    )
    assert match is not None, variable
    rules = re.findall(r'"~(.+?)" \$(\w+);', match.group(1))
    [default] = re.findall(r"default \$(\w+);", match.group(1))
    return rules, default


def _apply(rules: list[tuple[str, str]], default: str, value: str) -> str:
    for pattern, var in rules:
        found = re.match(pattern.replace("(?<", "(?P<"), value)
        if found is not None:
            return found.group(var)
    return f"${default}"


def test_nginx_forwarded_headers_only_from_trusted_hop() -> None:
    conf = NGINX.read_text(encoding="utf-8")
    # 產生的設定在 http 區塊開頭載入（在使用 $from_trusted_proxy 的 map 之前）
    include = conf.index("include /etc/nginx/trusted_proxies.conf;")
    assert include < conf.index("$from_trusted_proxy:")
    for variable, fallback in (("forwarded_proto", "scheme"), ("forwarded_host", "http_host")):
        rules, default = _map_rules(conf, variable)
        assert default == fallback
        assert _apply(rules, default, "1:https") in ("https",)
        assert _apply(rules, default, "1:erp.example.com") == "erp.example.com"
        # 不是可信任的代理送來的、或沒有標頭：用 nginx 自己的值
        assert _apply(rules, default, "0:https") == f"${fallback}"
        assert _apply(rules, default, "1:") == f"${fallback}"
    # 每個代理到後端的 location 都送 nginx 判斷後的值
    blocks = re.findall(r"location [^{]*\{(.*?)\n    \}", conf, re.S)
    proxied = [b for b in blocks if "proxy_pass" in b]
    assert proxied
    for block in proxied:
        assert "proxy_set_header X-Forwarded-Proto $forwarded_proto;" in block
        assert "proxy_set_header X-Forwarded-Host $forwarded_host;" in block
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in block
    assert "$http_x_forwarded_proto;" not in conf.split("map ", 1)[0]
    # 映像把產生腳本放進 nginx 的啟動腳本目錄，建置時先產生預設（不信任任何一層）
    dockerfile = (REPO / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "/docker-entrypoint.d/15-trusted-proxies.sh" in dockerfile
    assert "RUN TRUSTED_PROXIES= /docker-entrypoint.d/15-trusted-proxies.sh" in dockerfile


def _compose(name: str) -> dict[str, Any]:
    return yaml.safe_load((REPO / name).read_text(encoding="utf-8"))


def _allow_ips(service: dict[str, Any]) -> str:
    command = service["command"]
    return command[command.index("--forwarded-allow-ips") + 1]


def test_composes_trust_one_hop_and_configurable_proxies() -> None:
    for file, backend, frontend, var in (
        ("docker-compose.selfhosted.yaml", "backend-self", "frontend-self", "SELF_TRUSTED_PROXIES"),
        ("docker-compose.production.yaml", "backend-prod", "frontend-prod", "PROD_TRUSTED_PROXIES"),
    ):
        services = _compose(file)["services"]
        front = services[frontend]
        [network] = front["networks"].values()
        # uvicorn 只信任前端 nginx 這一層（同一個位址設定）
        assert _allow_ips(services[backend]) == network["ipv4_address"]
        assert "*" not in _allow_ips(services[backend])
        # 外層代理由 nginx 依環境變數判斷，預設空白
        assert front["environment"]["TRUSTED_PROXIES"] == f"${{{var}:-}}"
    self_hosted = _compose("docker-compose.selfhosted.yaml")
    front = self_hosted["services"]["frontend-self"]
    assert front["networks"]["self"]["ipv4_address"] == "${SELF_FRONTEND_IP:-172.31.182.10}"
    assert self_hosted["networks"]["self"]["ipam"]["config"][0]["subnet"] == (
        "${SELF_SUBNET:-172.31.182.0/24}"
    )
    # 預設只綁本機
    assert front["ports"] == ["${FRONTEND_SELF_BIND:-127.0.0.1}:${FRONTEND_SELF_PORT:-18082}:80"]


# --- uvicorn ＋ app：平台白名單與登入節流看到真正的用戶端 ------------------------------------


def _behind_nginx(app: Any, peer: str) -> TestClient:
    """模擬 uvicorn `--proxy-headers --forwarded-allow-ips <nginx>`：連線來源是 `peer`。"""
    return TestClient(
        ProxyHeadersMiddleware(app, trusted_hosts=[NGINX_IP]), base_url=SITE, client=(peer, 50000)
    )


def _login_ip_counted(engine: Engine, ip: str) -> bool:
    with engine.connect() as conn:
        return (
            conn.execute(
                text("SELECT 1 FROM login_attempt WHERE key_hash = :k"),
                {"k": throttle.key("login_ip", ip)},
            ).first()
            is not None
        )


def test_client_ip_through_trusted_nginx(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    app = make_prod_client(
        deployment="cloud",
        mail=CLOUD_MAIL,
        public_url=SITE,
        platform={"allowed_cidrs": ["1.2.3.0/24"]},
    ).app
    # nginx 判斷出用戶端 1.2.3.4 後送出的鏈（前面是用戶端自己帶的、可能偽造的值）
    chain = {"X-Forwarded-For": "9.9.9.9, 1.2.3.4, 1.2.3.4"}
    via_nginx = _behind_nginx(app, NGINX_IP)
    res = via_nginx.get(f"{P}/companies", headers=chain)
    assert error(res) == (401, "platform_auth_required")
    res = via_nginx.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "wrong-password-123"},
        headers=chain | {"Origin": SITE},
    )
    assert res.status_code == 401, res.text
    assert _login_ip_counted(prod_engine, "1.2.3.4")
    assert not _login_ip_counted(prod_engine, "9.9.9.9")
    assert not _login_ip_counted(prod_engine, NGINX_IP)

    # 不是 nginx 的連線（例如直接連到後端）帶的 X-Forwarded-For 一律不採用
    direct = _behind_nginx(app, "5.6.7.8")
    res = direct.get(f"{P}/companies", headers={"X-Forwarded-For": "1.2.3.4"})
    assert error(res) == (404, "not_found")
    res = direct.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "wrong-password-123"},
        headers={"X-Forwarded-For": "1.2.3.4", "Origin": SITE},
    )
    assert res.status_code == 401, res.text
    assert _login_ip_counted(prod_engine, "5.6.7.8")


# --- cookie 的 Secure：對外網址是 https 時一律加上（N-3） ------------------------------------


def _set_cookies(res: Any) -> list[str]:
    return res.headers.get_list("set-cookie")


@pytest.mark.parametrize(
    ("public_url", "base", "secure"),
    [
        # 從對外網址進來，但前面的代理沒有設定成可信任（請求看起來是 http）：仍然 Secure
        ("https://erp.example.test", "http://erp.example.test", True),
        ("https://erp.example.test", "http://ERP.example.test:80", True),
        # 直接以 http 連本機或內網位址：不加，才能在 http 上登入
        ("https://erp.example.test", "http://localhost:18082", False),
        ("http://localhost:18082", "http://localhost:18082", False),
        (None, "http://erp.example.test", False),
    ],
)
def test_cookie_secure_follows_public_url(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    public_url: str | None,
    base: str,
    secure: bool,
) -> None:
    """N-3：對外網址是 https、請求的主機就是它時，cookie 一律 Secure（不依賴 X-Forwarded-Proto）；
    本機 http 的設定照舊，而且登入後下一個請求帶得回 cookie。"""
    app = make_prod_client(public_url=public_url).app
    client = TestClient(app, base_url=base)
    make_account(prod_engine, "owner@example.com")
    res = client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": PASSWORD},
        headers={"Origin": base.lower().replace(":80", "")},
    )
    assert res.status_code == 200, res.text
    [auth] = [c for c in _set_cookies(res) if c.startswith("erpcrm_auth=")]
    assert ("; Secure" in auth) is secure
    if not secure:
        # http 上登入後可以繼續使用
        assert client.get("/api/v1/auth/me").status_code == 200
