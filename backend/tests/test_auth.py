"""正式模式的帳號、登入、工作階段、兩步驟驗證、重設密碼與寄信。"""

import logging
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pyotp
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import Engine, text

from src.config.settings import MailConfig, Settings
from src.core import clock
from src.modules.auth import mailer
from tests.conftest import TEST_SECRET_KEY

AUTH = "/api/v1/auth"
ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "another long passphrase"
EMAIL = "owner@example.com"
VIEW = "/api/v1/workspace/view"
CUSTOMERS = "/api/v1/crm/customers"
_TOKEN_RE = re.compile(r"token=([0-9a-f]{64})")
# 沒有工作階段的五個路由：不檢查 CSRF，以 Origin 與節流保護
PRE_SESSION = {"register", "verify", "login", "password/forgot", "password/reset"}


class FakeClock:
    """以 monkeypatch 取代 `clock.utcnow`，測試可以讓時間前進。"""

    def __init__(self) -> None:
        self.now = clock.utcnow()

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(clock, "utcnow", fake)
    return fake


@pytest.fixture
def prod(make_prod_client, outbox) -> TestClient:
    return make_prod_client()


@pytest.fixture
def log_text(caplog: pytest.LogCaptureFixture) -> Iterator[Callable[[], str]]:
    """把 loguru 的輸出也導進 caplog，回傳取得全部日誌文字的函式。"""
    caplog.set_level(logging.DEBUG)
    sink = logger.add(caplog.handler, format="{message}", level="DEBUG")
    yield lambda: caplog.text
    logger.remove(sink)


def post(client: TestClient, path: str, body: dict | None = None, *, csrf: str | None = None):
    headers = dict(ORIGIN)
    if csrf is not None:
        headers["x-csrf-token"] = csrf
    return client.post(f"{AUTH}/{path}", json=body or {}, headers=headers)


def register(client: TestClient, email: str = EMAIL, password: str = PASSWORD):
    return post(
        client, "register", {"email": email, "password": password, "display_name": "王小明"}
    )


def token_from(mail: dict[str, str]) -> str:
    m = _TOKEN_RE.search(mail["body"])
    assert m is not None, "信件內容沒有帶權杖的連結"
    return m.group(1)


def verified_account(client: TestClient, outbox: list, email: str = EMAIL) -> None:
    assert register(client, email).status_code == 202
    assert post(client, "verify", {"token": token_from(outbox[-1])}).status_code == 200


def login(
    client: TestClient, email: str = EMAIL, password: str = PASSWORD, totp: str | None = None
):
    body: dict[str, str] = {"email": email, "password": password}
    if totp is not None:
        body["totp"] = totp
    return post(client, "login", body)


def logged_in(client: TestClient, outbox: list, email: str = EMAIL) -> str:
    """建立並驗證帳號後登入，回傳 csrf。"""
    verified_account(client, outbox, email)
    res = login(client, email)
    assert res.status_code == 200, res.text
    return res.json()["csrf"]


def error(res) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


def count(engine: Engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


# --- 註冊、驗證與登入 ---------------------------------------------------------------


def test_register_verify_login_flow(prod: TestClient, outbox: list):
    res = register(prod)
    assert (res.status_code, res.json()) == (202, {"status": "sent"})
    assert len(outbox) == 1
    assert outbox[0]["to"] == EMAIL
    token = token_from(outbox[0])
    assert "/verify#token=" in outbox[0]["body"]

    assert error(login(prod)) == (403, "email_unverified")

    res = post(prod, "verify", {"token": token})
    assert res.status_code == 200, res.text
    # 權杖只能用一次
    assert error(post(prod, "verify", {"token": token})) == (410, "token_invalid")

    res = login(prod)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["account"]["email"] == EMAIL
    assert body["account"]["display_name"] == "王小明"
    assert re.fullmatch(r"[0-9a-f]{64}", body["csrf"])
    assert body["companies"] == [] and body["firms"] == []
    assert body["active_company_id"] is None
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("erpcrm_auth=")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert "erpcrm_session" not in cookie

    me = prod.get(f"{AUTH}/me")
    assert me.status_code == 200, me.text
    assert me.json()["account"] == body["account"]
    assert me.json()["csrf"] == body["csrf"]


def test_register_existing_email_indistinguishable(prod: TestClient, outbox: list):
    first = register(prod)
    # 同一個 email 的大小寫與前後空白不同，仍視為已存在
    again = register(prod, "  Owner@EXAMPLE.com ")
    other = register(prod, "someone@example.com")
    assert first.status_code == again.status_code == other.status_code == 202
    assert first.content == again.content == other.content
    assert set(first.headers) == set(again.headers)
    assert count(prod.app.state.engine, "account") == 2


def test_login_wrong_password_generic(prod: TestClient, outbox: list):
    verified_account(prod, outbox)
    wrong = login(prod, password="not the password")
    missing = login(prod, email="nobody@example.com")
    assert error(wrong) == (401, "login_failed")
    assert wrong.content == missing.content
    assert wrong.json()["error"]["message"] == "帳號或密碼錯誤"


def test_login_throttled_after_5_failures(prod: TestClient, outbox: list, fake_clock: FakeClock):
    verified_account(prod, outbox)
    for _ in range(5):
        assert error(login(prod, password="not the password")) == (401, "login_failed")
    res = login(prod)
    assert error(res) == (429, "login_throttled")
    retry = res.json()["error"]["retry_after_ms"]
    assert 0 < retry <= 15 * 60 * 1000
    fake_clock.advance(milliseconds=retry - 1)
    assert error(login(prod)) == (429, "login_throttled")
    fake_clock.advance(milliseconds=1)
    assert login(prod).status_code == 200


def test_login_backoff_grows_and_caps(prod: TestClient, outbox: list, fake_clock: FakeClock):
    verified_account(prod, outbox)
    waits = []
    for _ in range(20):
        res = login(prod, password="not the password")
        if res.status_code == 429:
            retry = res.json()["error"]["retry_after_ms"]
            waits.append(retry)
            fake_clock.advance(milliseconds=retry)
    assert waits == sorted(waits)
    assert waits[-1] == 15 * 60 * 1000
    assert len(set(waits)) > 2


def test_unknown_email_throttled_too(prod: TestClient, outbox: list):
    for _ in range(5):
        assert error(login(prod, email="nobody@example.com")) == (401, "login_failed")
    assert error(login(prod, email="nobody@example.com")) == (429, "login_throttled")


def test_password_policy(prod: TestClient, outbox: list):
    res = register(prod, password="a" * 11)
    assert error(res) == (422, "password_weak")
    assert outbox == []
    assert register(prod, password="a" * 12).status_code == 202
    # 不限制字元種類，以字元而不是位元組計算
    assert register(prod, "b@example.com", password="密碼密碼密碼密碼密碼密碼").status_code == 202
    assert error(register(prod, "c@example.com", password="密碼" * 5 + "a")) == (
        422,
        "password_weak",
    )


def test_password_reset_invalidates_sessions(prod: TestClient, outbox: list, make_prod_client):
    logged_in(prod, outbox)
    assert prod.get(f"{AUTH}/me").status_code == 200

    other = make_prod_client()
    res = post(other, "password/forgot", {"email": "OWNER@example.com"})
    assert (res.status_code, res.json()) == (202, {"status": "sent"})
    token = token_from(outbox[-1])
    assert "/reset-password#token=" in outbox[-1]["body"]
    # 密碼強度不足時權杖不會被用掉
    assert error(post(other, "password/reset", {"token": token, "password": "short"})) == (
        422,
        "password_weak",
    )
    res = post(other, "password/reset", {"token": token, "password": NEW_PASSWORD})
    assert res.status_code == 200, res.text

    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(login(other)) == (401, "login_failed")
    assert login(other, password=NEW_PASSWORD).status_code == 200
    again = post(other, "password/reset", {"token": token, "password": PASSWORD})
    assert error(again) == (410, "token_invalid")


def test_forgot_unknown_email_indistinguishable(prod: TestClient, outbox: list):
    verified_account(prod, outbox)
    known = post(prod, "password/forgot", {"email": EMAIL})
    unknown = post(prod, "password/forgot", {"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.content == unknown.content
    assert [m["to"] for m in outbox].count("nobody@example.com") == 0


def test_mail_links_ignore_request_host(make_prod_client, outbox: list):
    """信件連結的網址只取自設定，不取自請求的 Host 或 X-Forwarded-Host：
    否則攻擊者替別人申請重設密碼時，可以讓連結指向自己的網站而拿到權杖。"""
    site = "https://erp.example.com"
    other = make_prod_client()
    verified_account(other, outbox)
    client = make_prod_client(allowed_origins=[site])
    res = client.post(
        f"{AUTH}/password/forgot",
        json={"email": EMAIL},
        headers={"Origin": site, "Host": "evil.example", "X-Forwarded-Host": "evil.example"},
    )
    assert res.status_code == 202
    assert outbox[-1]["body"].count(f"{site}/reset-password#token=") == 1
    assert "evil.example" not in outbox[-1]["body"]

    # 沒有設定網址時只給路徑；即使 Origin 與 X-Forwarded-Host 一致也不採用
    res = other.post(
        f"{AUTH}/password/forgot",
        json={"email": EMAIL},
        headers={"Origin": "http://evil.example", "X-Forwarded-Host": "evil.example"},
    )
    assert res.status_code == 202
    assert "evil.example" not in outbox[-1]["body"]
    assert "\n/reset-password#token=" in outbox[-1]["body"]


def test_reset_token_expires_after_one_hour(prod: TestClient, outbox: list, fake_clock: FakeClock):
    verified_account(prod, outbox)
    post(prod, "password/forgot", {"email": EMAIL})
    token = token_from(outbox[-1])
    fake_clock.advance(hours=1, seconds=1)
    res = post(prod, "password/reset", {"token": token, "password": NEW_PASSWORD})
    assert error(res) == (410, "token_invalid")


def test_verify_token_expires_after_48_hours(prod: TestClient, outbox: list, fake_clock: FakeClock):
    register(prod)
    token = token_from(outbox[-1])
    fake_clock.advance(hours=48, seconds=1)
    assert error(post(prod, "verify", {"token": token})) == (410, "token_invalid")


def test_tokens_stored_hashed(prod: TestClient, outbox: list):
    register(prod)
    token = token_from(outbox[-1])
    with prod.app.state.engine.connect() as conn:
        rows = conn.execute(text("SELECT token_hash FROM auth_token")).scalars().all()
    assert rows and token not in rows


# --- 工作階段 ------------------------------------------------------------------------


def test_session_idle_and_absolute_expiry(prod: TestClient, outbox: list, fake_clock: FakeClock):
    logged_in(prod, outbox)
    fake_clock.advance(hours=11, minutes=59)
    assert prod.get(f"{AUTH}/me").status_code == 200
    fake_clock.advance(hours=12, seconds=1)
    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")

    # 持續活動（每次間隔小於 12 小時）也在 7 天後失效
    assert login(prod).status_code == 200
    start = fake_clock.now
    while fake_clock.now + timedelta(hours=11) < start + timedelta(days=7):
        fake_clock.advance(hours=11)
        assert prod.get(f"{AUTH}/me").status_code == 200
    fake_clock.now = start + timedelta(days=7, seconds=1)
    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")


def test_logout_and_logout_all(prod: TestClient, outbox: list, make_prod_client):
    csrf = logged_in(prod, outbox)
    second = make_prod_client()
    second_csrf = login(second).json()["csrf"]
    third = make_prod_client()
    assert login(third).status_code == 200

    # 寫入需要 CSRF
    assert error(post(prod, "logout")) == (403, "csrf_invalid")
    res = post(prod, "logout-all", csrf=csrf)
    assert res.status_code == 200, res.text
    assert prod.get(f"{AUTH}/me").status_code == 200
    assert error(second.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(third.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(post(second, "logout", csrf=second_csrf)) == (401, "auth_required")

    res = post(prod, "logout", csrf=csrf)
    assert res.status_code == 200, res.text
    assert "erpcrm_auth=" in res.headers["set-cookie"]
    assert "Max-Age=0" in res.headers["set-cookie"]
    assert count(prod.app.state.engine, "auth_session") == 0


def test_password_change_invalidates_other_sessions(
    prod: TestClient, outbox: list, make_prod_client
):
    csrf = logged_in(prod, outbox)
    other = make_prod_client()
    assert login(other).status_code == 200

    wrong = post(
        prod, "password/change", {"current": "wrong password!", "password": NEW_PASSWORD}, csrf=csrf
    )
    assert error(wrong) == (401, "login_failed")
    weak = post(prod, "password/change", {"current": PASSWORD, "password": "short"}, csrf=csrf)
    assert error(weak) == (422, "password_weak")
    res = post(prod, "password/change", {"current": PASSWORD, "password": NEW_PASSWORD}, csrf=csrf)
    assert res.status_code == 200, res.text

    assert prod.get(f"{AUTH}/me").status_code == 200
    assert error(other.get(f"{AUTH}/me")) == (401, "auth_required")
    assert login(other, password=NEW_PASSWORD).status_code == 200


def test_pre_session_routes_require_origin(prod: TestClient, outbox: list):
    res = prod.post(f"{AUTH}/login", json={"email": EMAIL, "password": PASSWORD})
    assert error(res) == (403, "origin_invalid")
    res = prod.post(
        f"{AUTH}/register",
        json={"email": EMAIL, "password": PASSWORD, "display_name": "王"},
        headers={"Origin": "http://evil.example"},
    )
    assert error(res) == (403, "origin_invalid")
    assert outbox == []


def test_pre_session_routes_throttled_by_ip(prod: TestClient, outbox: list):
    codes = [
        post(prod, "password/forgot", {"email": f"u{i}@example.com"}).status_code for i in range(40)
    ]
    assert codes[0] == 202
    assert 429 in codes
    res = post(prod, "verify", {"token": "0" * 64})
    assert error(res) == (429, "rate_limit")
    assert res.json()["error"]["retry_after_ms"] > 0


def test_login_rotates_csrf_and_replaces_session(prod: TestClient, outbox: list):
    first = logged_in(prod, outbox)
    second = login(prod).json()["csrf"]
    assert first != second
    # 同一個瀏覽器重新登入時，舊的工作階段作廢
    assert count(prod.app.state.engine, "auth_session") == 1


def test_disabled_account_cannot_login_or_use_session(prod: TestClient, outbox: list):
    logged_in(prod, outbox)
    with prod.app.state.engine.begin() as conn:
        conn.execute(text("UPDATE account SET disabled_at = now()"))
    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(login(prod)) == (401, "login_failed")


# --- 兩步驟驗證 ----------------------------------------------------------------------


def _enable_totp(client: TestClient, csrf: str) -> tuple[str, list[str], str]:
    res = post(client, "totp/setup", csrf=csrf)
    assert res.status_code == 200, res.text
    uri = res.json()["secret_uri"]
    assert uri.startswith("otpauth://totp/")
    secret = pyotp.parse_uri(uri).secret
    code = pyotp.TOTP(secret).at(clock.utcnow())
    res = post(client, "totp/enable", {"code": code}, csrf=csrf)
    assert res.status_code == 200, res.text
    codes = res.json()["backup_codes"]
    return secret, codes, uri


def test_totp_enable_login_and_backup_code(
    prod: TestClient, outbox: list, fake_clock: FakeClock, make_prod_client
):
    csrf = logged_in(prod, outbox)
    assert error(post(prod, "totp/enable", {"code": "123456"}, csrf=csrf)) == (
        409,
        "totp_not_set_up",
    )
    secret, codes, _ = _enable_totp(prod, csrf)
    assert len(codes) == 10 and len(set(codes)) == 10
    assert prod.get(f"{AUTH}/me").json()["account"]["totp_enabled"] is True

    other = make_prod_client()
    assert error(login(other)) == (401, "totp_required")
    assert error(login(other, totp="000000")) == (401, "totp_invalid")
    # 啟用時用掉了當期的碼；兩期之後，前一期的碼仍在允許的誤差內
    fake_clock.advance(seconds=60)
    code = pyotp.TOTP(secret).at(fake_clock.now - timedelta(seconds=30))
    assert login(other, totp=code).status_code == 200
    # 同一組碼不能再用第二次
    assert error(login(make_prod_client(), totp=code)) == (401, "totp_invalid")
    # 誤差只容許前後一期
    fake_clock.advance(seconds=60)
    stale = pyotp.TOTP(secret).at(fake_clock.now - timedelta(seconds=60))
    assert error(login(make_prod_client(), totp=stale)) == (401, "totp_invalid")

    # 備用碼不分大小寫與連字號，每組只能用一次
    backup = codes[0]
    assert login(make_prod_client(), totp=backup.upper()).status_code == 200
    assert error(login(make_prod_client(), totp=backup)) == (401, "totp_invalid")
    assert login(make_prod_client(), totp=codes[1].replace("-", "")).status_code == 200


def test_totp_secret_encrypted_at_rest(prod: TestClient, outbox: list):
    csrf = logged_in(prod, outbox)
    secret, codes, _ = _enable_totp(prod, csrf)
    with prod.app.state.engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM account")).mappings().one()
    stored = " ".join(str(v) for v in row.values())
    assert secret not in stored
    assert all(c not in stored and c.replace("-", "") not in stored for c in codes)


def test_totp_disable_requires_password(prod: TestClient, outbox: list, make_prod_client):
    csrf = logged_in(prod, outbox)
    _enable_totp(prod, csrf)
    assert error(post(prod, "totp/setup", csrf=csrf)) == (409, "totp_already_enabled")
    assert error(post(prod, "totp/disable", {"password": "wrong password!"}, csrf=csrf)) == (
        401,
        "login_failed",
    )
    assert post(prod, "totp/disable", {"password": PASSWORD}, csrf=csrf).status_code == 200
    assert login(make_prod_client()).status_code == 200


# --- 身分混用與模式 ------------------------------------------------------------------


def test_simulation_cookie_rejected_in_production(
    prod: TestClient, outbox: list, client: TestClient
):
    """Review Focus 1：模擬模式的 cookie 不能在正式模式取得身分，也不能建立任何資料。"""
    sim_token = "a" * 64
    prod.cookies.set("erpcrm_session", sim_token)
    res = prod.get(VIEW)
    assert error(res) == (401, "auth_required")
    assert "erpcrm_session" not in res.headers.get("set-cookie", "")
    res = prod.post(CUSTOMERS, json={"name": "甲"}, headers={**ORIGIN, "x-csrf-token": "b" * 64})
    assert error(res) == (401, "auth_required")
    engine = prod.app.state.engine
    assert count(engine, "workspace_session") == 0
    assert count(engine, "auth_session") == 0

    # 反過來：模擬模式不認得 erpcrm_auth，只會得到一個全新的空白工作階段
    auth_token = "c" * 64
    client.cookies.set("erpcrm_auth", auth_token)
    res = client.get(VIEW)
    assert res.status_code == 200
    assert res.json()["workspace"] is None
    assert "erpcrm_session=" in res.headers["set-cookie"]
    assert auth_token not in res.headers["set-cookie"]


def test_auth_routes_absent_in_simulation(client: TestClient):
    res = client.post(f"{AUTH}/login", json={"email": EMAIL, "password": PASSWORD}, headers=ORIGIN)
    assert res.status_code == 404
    assert client.get(f"{AUTH}/me").status_code == 404


def _flatten(routes) -> Iterator[APIRoute]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            # include_router 之後的路由（各 router 的 prefix 已含在路徑裡）
            yield from _flatten(route.original_router.routes)


def _routes(app) -> list[tuple[str, str]]:
    out = []
    for route in _flatten(app.routes):
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/v1/"):
            continue
        if route.path.startswith("/api/v1/_test"):
            continue
        name = route.path.removeprefix(f"{AUTH}/")
        if name in PRE_SESSION:
            continue
        path = re.sub(r"\{[^}]+\}", "x", route.path)
        for method in route.methods:
            out.append((method, path))
    return sorted(out)


def test_production_routes_require_auth(prod: TestClient, outbox: list):
    """沒有登入時，正式模式的每個 /api/v1 路由不是 401 就是 404，且不建立任何 session。"""
    routes = _routes(prod.app)
    assert ("GET", f"{AUTH}/me") in routes
    assert len(routes) > 50
    for method, path in routes:
        res = prod.request(method, path, content=b"{}", headers=ORIGIN)
        assert error(res) in {(401, "auth_required"), (404, "not_available_in_production")}, (
            method,
            path,
            res.text,
        )
        assert "erpcrm_session" not in res.headers.get("set-cookie", "")
    assert count(prod.app.state.engine, "workspace_session") == 0


def test_logged_in_without_company(prod: TestClient, outbox: list):
    """公司在下一階段加入；在此之前已登入的帳號讀寫業務資料回 404 company_missing，
    也不會建立模擬模式的 session。"""
    csrf = logged_in(prod, outbox)
    assert error(prod.get(VIEW)) == (404, "company_missing")
    res = prod.post(CUSTOMERS, json={"name": "甲"}, headers={**ORIGIN, "x-csrf-token": csrf})
    assert error(res) == (404, "company_missing")
    res = prod.post(CUSTOMERS, json={"name": "甲"}, headers=ORIGIN)
    assert error(res) == (403, "csrf_invalid")
    assert count(prod.app.state.engine, "workspace_session") == 0


def test_account_rate_limit(prod: TestClient, outbox: list):
    logged_in(prod, outbox)
    with prod.app.state.engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET rate_count = 600, rate_start = :now"), {"now": clock.utcnow()}
        )
    res = prod.get(f"{AUTH}/me")
    assert error(res) == (429, "rate_limit")


# --- 寄信 ----------------------------------------------------------------------------


def test_mailer_disabled_logs_without_content(prod_settings: Settings, log_text):
    mailer.send(prod_settings, "someone@example.com", "主旨", "內容 token=" + "f" * 64)
    text_ = log_text()
    assert "寄信" in text_
    assert "f" * 64 not in text_ and "someone@example.com" not in text_ and "內容" not in text_


def test_mailer_smtp_uses_settings(prod_settings: Settings, monkeypatch: pytest.MonkeyPatch):
    sent: list = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self):
            sent.append(("starttls",))

        def login(self, user, password):
            sent.append(("login", user, password))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["From"], msg["Subject"]))

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    settings = prod_settings.model_copy(
        update={
            "mail": MailConfig(
                backend="smtp",
                host="mail.example.com",
                port=587,
                user="u",
                password="smtp-pass",
                sender="noreply@example.com",
            )
        }
    )
    mailer.send(settings, "a@example.com", "主旨", "內容")
    assert sent == [
        ("connect", "mail.example.com", 587),
        ("starttls",),
        ("login", "u", "smtp-pass"),
        ("send", "a@example.com", "noreply@example.com", "主旨"),
    ]


# --- 敏感值 --------------------------------------------------------------------------


def test_auth_responses_and_logs_hide_secrets(
    prod: TestClient, outbox: list, log_text, make_prod_client
):
    """Review Focus 5：跑完整個流程後，回應與日誌都不含密碼、權杖、TOTP 金鑰與備用碼。

    TOTP 金鑰只出現在 `totp/setup` 的 `secret_uri`、備用碼只出現在 `totp/enable`，
    這兩個回應本來就是交付它們的地方，其他回應一律不得出現。"""
    bodies: list[str] = []
    setup_body = enable_body = ""

    def keep(res):
        bodies.append(res.text)
        return res

    wrong = "wrong password!!"
    keep(register(prod))
    keep(register(prod))
    keep(
        post(prod, "register", {"email": "x@example.com", "password": "short", "display_name": "x"})
    )
    verify_token = token_from(outbox[0])
    keep(login(prod))
    keep(post(prod, "verify", {"token": verify_token}))
    keep(post(prod, "verify", {"token": verify_token}))
    keep(login(prod, password=wrong))
    res = keep(login(prod))
    csrf = res.json()["csrf"]
    session_token = prod.cookies.get("erpcrm_auth")
    assert session_token
    keep(prod.get(f"{AUTH}/me"))

    res = post(prod, "totp/setup", csrf=csrf)
    setup_body = res.text
    secret = pyotp.parse_uri(res.json()["secret_uri"]).secret
    keep(post(prod, "totp/enable", {"code": "000000"}, csrf=csrf))
    res = post(prod, "totp/enable", {"code": pyotp.TOTP(secret).now()}, csrf=csrf)
    enable_body = res.text
    codes = res.json()["backup_codes"]

    other = make_prod_client()
    keep(login(other))
    keep(login(other, totp="000000"))
    keep(login(other, totp=codes[0]))
    keep(login(make_prod_client(), totp=codes[0]))
    keep(post(prod, "password/change", {"current": wrong, "password": NEW_PASSWORD}, csrf=csrf))
    keep(post(prod, "password/change", {"current": PASSWORD, "password": NEW_PASSWORD}, csrf=csrf))
    keep(post(prod, "password/forgot", {"email": EMAIL}))
    reset_token = token_from(outbox[-1])
    keep(post(prod, "password/reset", {"token": reset_token, "password": "short"}))
    third = "third long password"
    keep(post(prod, "password/reset", {"token": reset_token, "password": third}))
    keep(post(prod, "password/reset", {"token": reset_token, "password": third}))
    keep(post(prod, "totp/disable", {"password": third}, csrf=csrf))

    passwords = [PASSWORD, NEW_PASSWORD, wrong, third, "short"]
    tokens = [verify_token, reset_token, session_token]
    secrets_ = [*passwords, *tokens, secret, TEST_SECRET_KEY, *codes]
    secrets_ += [c.replace("-", "") for c in codes]
    logs = log_text()
    assert logs, "沒有收到任何日誌，log 擷取可能失效"
    for value in secrets_:
        assert value not in logs, value
        for body in bodies:
            assert value not in body, value
    for value in [*passwords, *tokens, TEST_SECRET_KEY, *codes]:
        assert value not in setup_body
    for value in [*passwords, *tokens, TEST_SECRET_KEY, secret]:
        assert value not in enable_body
