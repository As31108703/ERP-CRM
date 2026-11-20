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
from src.modules.auth import mailer, throttle
from tests.conftest import TEST_SECRET_KEY

AUTH = "/api/v1/auth"
ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "another long passphrase"
EMAIL = "owner@example.com"
VIEW = "/api/v1/workspace/view"
CUSTOMERS = "/api/v1/crm/customers"
SITE = "https://erp.example.test"
CLOUD_MAIL = MailConfig(backend="smtp", host="smtp.example.test", sender="noreply@example.test")
DEVICE_COOKIE = "erpcrm_device"
_TOKEN_RE = re.compile(r"token=([0-9a-f]{64})")
# 測試開始時的真正 mailer.send（outbox fixture 會把它換掉）
REAL_SEND = mailer.send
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


@pytest.fixture(autouse=True)
def test_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """請求可用 `X-Test-IP` 標頭模擬不同的來源 IP（只在測試中）。"""
    real = throttle.client_ip
    monkeypatch.setattr(
        throttle, "client_ip", lambda request: request.headers.get("x-test-ip") or real(request)
    )


@pytest.fixture
def new_client(make_prod_client, outbox) -> Callable[..., TestClient]:
    """雲端正式模式的 client（自架版不開放註冊）。寄信由 outbox 攔截。"""

    def factory(**overrides: object) -> TestClient:
        return make_prod_client(
            **({"deployment": "cloud", "mail": CLOUD_MAIL, "public_url": SITE} | overrides)
        )

    return factory


@pytest.fixture
def prod(new_client) -> TestClient:
    return new_client()


@pytest.fixture
def log_text(caplog: pytest.LogCaptureFixture) -> Iterator[Callable[[], str]]:
    """把 loguru 的輸出也導進 caplog，回傳取得全部日誌文字的函式。"""
    caplog.set_level(logging.DEBUG)
    sink = logger.add(caplog.handler, format="{message}", level="DEBUG")
    yield lambda: caplog.text
    logger.remove(sink)


def post(
    client: TestClient,
    path: str,
    body: dict | None = None,
    *,
    csrf: str | None = None,
    ip: str | None = None,
):
    headers = dict(ORIGIN)
    if csrf is not None:
        headers["x-csrf-token"] = csrf
    if ip is not None:
        headers["x-test-ip"] = ip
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
    client: TestClient,
    email: str = EMAIL,
    password: str = PASSWORD,
    totp: str | None = None,
    ip: str | None = None,
):
    body: dict[str, str] = {"email": email, "password": password}
    if totp is not None:
        body["totp"] = totp
    return post(client, "login", body, ip=ip)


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


def _set_email_failures(engine: Engine, email: str, failures: int) -> None:
    """直接把某個 email 的跨 IP 失敗計數設成 failures（模擬許多 IP 分散嘗試）。"""
    key = throttle.key("login_email", email)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO login_attempt"
                " (key_hash, scope, window_start, window_count, updated_at)"
                " VALUES (:k, 'login_email', :now, :n, :now)"
                " ON CONFLICT (key_hash) DO UPDATE SET window_start = :now, window_count = :n"
            ),
            {"k": key, "now": clock.utcnow(), "n": failures},
        )


def test_lockout_keyed_on_email_and_ip(prod: TestClient, outbox: list):
    """IP A 不斷猜同一個 email，不會把從 IP B 登入的本人鎖在外面。"""
    verified_account(prod, outbox)
    for _ in range(5):
        assert error(login(prod, password="not the password", ip="10.0.0.1")) == (
            401,
            "login_failed",
        )
    assert error(login(prod, ip="10.0.0.1")) == (429, "login_throttled")
    assert login(prod, ip="10.0.0.2").status_code == 200


def test_ip_limit_spans_emails(prod: TestClient, outbox: list):
    """同一個 IP 換不同 email 猜，仍受每個 IP 的失敗計數限制。"""
    for i in range(5):
        res = login(prod, email=f"u{i}@example.com", password="x" * 12, ip="10.0.0.9")
        assert error(res) == (401, "login_failed")
    assert error(login(prod, email="u9@example.com", ip="10.0.0.9")) == (429, "login_throttled")


def test_email_global_cap_known_device(prod: TestClient, outbox: list, new_client):
    """跨 IP 的失敗超過每小時上限後，只有曾經登入成功的裝置（known device cookie）能登入。"""
    verified_account(prod, outbox)
    res = login(prod)
    assert res.status_code == 200
    device = res.headers.get_list("set-cookie")
    device_cookie = next(c for c in device if c.startswith(f"{DEVICE_COOKIE}="))
    assert "HttpOnly" in device_cookie and "SameSite=Strict" in device_cookie
    assert f"Max-Age={90 * 24 * 3600}" in device_cookie
    token = prod.cookies.get(DEVICE_COOKIE)
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    with prod.app.state.engine.connect() as conn:
        stored = conn.execute(text("SELECT token_hash FROM known_device")).scalars().all()
    assert len(stored) == 1 and token not in stored

    _set_email_failures(prod.app.state.engine, EMAIL, 50)
    # 新裝置：即使密碼正確也不能登入
    fresh = new_client()
    res = login(fresh, ip="10.0.0.3")
    assert error(res) == (429, "login_throttled")
    assert res.json()["error"]["retry_after_ms"] > 0
    # 曾登入成功的裝置仍可登入
    assert login(prod, ip="10.0.0.4").status_code == 200
    # 別的帳號的裝置 cookie 不算
    # 帳號 X 真正發出的已知裝置 cookie，不能拿來越過帳號 Y 的上限
    other = "other@example.com"
    verified_account(new_client(), outbox, other)
    _set_email_failures(prod.app.state.engine, other, 50)
    borrowed = new_client()
    borrowed.cookies.set(DEVICE_COOKIE, token, path="/api/v1/auth")
    assert error(login(borrowed, email=other, ip="10.0.0.5")) == (429, "login_throttled")
    # 同一個 cookie 對帳號 X 仍有效
    assert login(borrowed, ip="10.0.0.5").status_code == 200


def test_email_global_cap_unknown_email_identical(prod: TestClient, outbox: list, new_client):
    verified_account(prod, outbox)
    _set_email_failures(prod.app.state.engine, EMAIL, 50)
    _set_email_failures(prod.app.state.engine, "nobody@example.com", 50)
    known = login(new_client(), ip="10.0.0.6")
    unknown = login(new_client(), email="nobody@example.com", ip="10.0.0.7")
    assert error(known) == error(unknown) == (429, "login_throttled")
    assert set(known.json()["error"]) == set(unknown.json()["error"])
    assert known.json()["error"]["message"] == unknown.json()["error"]["message"]
    # 低於上限時，不存在的 email 與錯誤密碼的回應相同
    _set_email_failures(prod.app.state.engine, EMAIL, 49)
    _set_email_failures(prod.app.state.engine, "nobody@example.com", 49)
    known = login(new_client(), password="not the password", ip="10.0.0.6")
    unknown = login(new_client(), email="nobody@example.com", ip="10.0.0.7")
    assert known.content == unknown.content


def test_email_global_cap_decays(prod: TestClient, outbox: list, new_client, fake_clock):
    verified_account(prod, outbox)
    _set_email_failures(prod.app.state.engine, EMAIL, 50)
    assert error(login(new_client(), ip="10.0.0.8")) == (429, "login_throttled")
    fake_clock.advance(hours=2)
    assert login(new_client(), ip="10.0.0.8").status_code == 200


def test_password_reset_marks_known_device(prod: TestClient, outbox: list, new_client):
    """重設密碼成功證明擁有信箱：這個瀏覽器成為已知裝置，email 超過上限時仍能登入。"""
    verified_account(prod, outbox)
    browser = new_client()
    post(browser, "password/forgot", {"email": EMAIL})
    res = post(
        browser, "password/reset", {"token": token_from(outbox[-1]), "password": NEW_PASSWORD}
    )
    assert res.status_code == 200, res.text
    device = next(
        c for c in res.headers.get_list("set-cookie") if c.startswith(f"{DEVICE_COOKIE}=")
    )
    assert "HttpOnly" in device and "SameSite=Strict" in device
    assert browser.cookies.get(DEVICE_COOKIE)
    _set_email_failures(prod.app.state.engine, EMAIL, 50)
    assert error(login(new_client(), password=NEW_PASSWORD)) == (429, "login_throttled")
    assert login(browser, password=NEW_PASSWORD).status_code == 200


def _wrong_change(client: TestClient, csrf: str, ip: str):
    body = {"current": "wrong password!", "password": NEW_PASSWORD}
    return post(client, "password/change", body, csrf=csrf, ip=ip)


def test_reauth_failures_end_session_across_ips(prod: TestClient, outbox: list):
    """偷到工作階段的人換 IP 猜密碼：同一個工作階段累計 5 次再次驗證失敗就作廢，
    下一個請求（任何路由）回 401，必須重新登入。"""
    csrf = logged_in(prod, outbox)
    for i in range(5):
        assert error(_wrong_change(prod, csrf, f"10.1.0.{i}")) == (401, "login_failed")
    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(post(prod, "logout", csrf=csrf, ip="10.1.0.9")) == (401, "auth_required")
    assert count(prod.app.state.engine, "auth_session") == 0
    # 本人重新登入即可
    assert login(prod, ip="10.1.0.9").status_code == 200


def test_reauth_failures_cumulative_and_correct_password_works(prod: TestClient, outbox: list):
    csrf = logged_in(prod, outbox)
    for i in range(4):
        assert error(_wrong_change(prod, csrf, f"10.2.0.{i}")) == (401, "login_failed")
    # 前 4 次之內輸入正確密碼可以完成操作
    res = post(prod, "totp/setup", {"password": PASSWORD}, csrf=csrf, ip="10.2.0.8")
    assert res.status_code == 200, res.text
    assert prod.get(f"{AUTH}/me").status_code == 200
    # 成功不會把計數歸零：再錯一次就達到 5 次
    wrong = {"password": "wrong password!"}
    res = post(prod, "totp/setup", wrong, csrf=csrf, ip="10.2.0.9")
    assert error(res) == (401, "login_failed")
    assert error(prod.get(f"{AUTH}/me")) == (401, "auth_required")


def test_deadlock_is_not_500(
    prod: TestClient, outbox: list, monkeypatch: pytest.MonkeyPatch, log_text
):
    """資料庫偵測到死結時回 429 稍後再試，不是 500。"""
    import psycopg
    from sqlalchemy.exc import OperationalError

    def deadlock(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, psycopg.errors.DeadlockDetected())

    logged_in(prod, outbox)
    monkeypatch.setattr(throttle, "hit_ip", deadlock)
    res = login(prod)
    assert error(res) == (429, "rate_limit")
    assert "資料庫鎖衝突" in log_text()
    assert res.json()["error"]["retry_after_ms"] > 0
    monkeypatch.setattr(throttle, "hit_account", deadlock)
    assert error(prod.get(f"{AUTH}/me")) == (429, "rate_limit")
    assert error(prod.get(VIEW)) == (429, "rate_limit")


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


def test_password_reset_invalidates_sessions(prod: TestClient, outbox: list, new_client):
    logged_in(prod, outbox)
    assert prod.get(f"{AUTH}/me").status_code == 200

    other = new_client()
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


def test_mail_links_use_public_url(new_client, outbox: list):
    """信件連結的網址只取自 APP__PUBLIC_URL，不取自請求的 Host、X-Forwarded-Host 或 Origin：
    否則攻擊者替別人申請重設密碼時，可以讓連結指向自己的網站而拿到權杖。"""
    client = new_client()
    verified_account(client, outbox)
    assert outbox[-1]["body"].count(f"{SITE}/verify#token=") == 1
    res = client.post(
        f"{AUTH}/password/forgot",
        json={"email": EMAIL},
        headers={"Origin": "http://evil.example", "X-Forwarded-Host": "evil.example"},
    )
    assert res.status_code == 202
    assert outbox[-1]["body"].count(f"{SITE}/reset-password#token=") == 1
    assert "evil.example" not in outbox[-1]["body"]

    allowed = new_client(allowed_origins=["https://other.example.test"])
    res = allowed.post(
        f"{AUTH}/password/forgot",
        json={"email": EMAIL},
        headers={"Origin": "https://other.example.test"},
    )
    assert res.status_code == 202
    assert outbox[-1]["body"].count(f"{SITE}/reset-password#token=") == 1
    assert "other.example.test" not in outbox[-1]["body"]


def test_mail_greeting_does_not_echo_display_name(prod: TestClient, outbox: list):
    """使用者自填的名稱不放進信件：任何人都能以別人的 email 註冊，名稱可被拿來塞釣魚內容。"""
    name = "請立即匯款到 http://evil.example"
    body = {"email": EMAIL, "password": PASSWORD, "display_name": name}
    assert post(prod, "register", body).status_code == 202
    post(prod, "verify", {"token": token_from(outbox[-1])})
    post(prod, "password/forgot", {"email": EMAIL})
    assert len(outbox) == 2
    for mail in outbox:
        assert name not in mail["body"] and "evil.example" not in mail["body"]


@pytest.mark.parametrize("name", ["王\x00小明", "a\nb", "tab\there", "del\x7f"])
def test_display_name_rejects_control_characters(prod: TestClient, outbox: list, name: str):
    res = post(prod, "register", {"email": EMAIL, "password": PASSWORD, "display_name": name})
    assert error(res) == (422, "payload_invalid")
    assert outbox == []


def test_register_absent_in_self_hosted(make_prod_client, outbox: list):
    """自架版不開放註冊：成員只能透過邀請加入。不論 Origin 或內容，一律 404。"""
    client = make_prod_client()
    body = {"email": EMAIL, "password": PASSWORD, "display_name": "王"}
    for headers in (ORIGIN, {}, {"Origin": "http://evil.example"}):
        res = client.post(f"{AUTH}/register", json=body, headers=headers)
        assert error(res) == (404, "not_available_in_production")
    assert error(client.post(f"{AUTH}/register", content=b"x", headers=ORIGIN)) == (
        404,
        "not_available_in_production",
    )
    assert outbox == []
    assert count(client.app.state.engine, "account") == 0
    assert count(client.app.state.engine, "login_attempt") == 0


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


def test_logout_and_logout_all(prod: TestClient, outbox: list, new_client):
    csrf = logged_in(prod, outbox)
    second = new_client()
    second_csrf = login(second).json()["csrf"]
    third = new_client()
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


def test_password_change_invalidates_other_sessions(prod: TestClient, outbox: list, new_client):
    csrf = logged_in(prod, outbox)
    other = new_client()
    assert login(other).status_code == 200

    wrong = post(
        prod, "password/change", {"current": "wrong password!", "password": NEW_PASSWORD}, csrf=csrf
    )
    assert error(wrong) == (401, "login_failed")
    weak = post(prod, "password/change", {"current": PASSWORD, "password": "short"}, csrf=csrf)
    assert error(weak) == (422, "password_weak")
    old_token = prod.cookies.get("erpcrm_auth")
    res = post(prod, "password/change", {"current": PASSWORD, "password": NEW_PASSWORD}, csrf=csrf)
    assert res.status_code == 200, res.text
    # 目前的工作階段也輪換權杖與 csrf
    new_csrf = res.json()["csrf"]
    assert new_csrf != csrf
    assert prod.cookies.get("erpcrm_auth") != old_token

    assert prod.get(f"{AUTH}/me").json()["csrf"] == new_csrf
    assert error(post(prod, "logout-all", csrf=csrf)) == (403, "csrf_invalid")
    stale = new_client()
    stale.cookies.set("erpcrm_auth", old_token)
    assert error(stale.get(f"{AUTH}/me")) == (401, "auth_required")
    assert error(other.get(f"{AUTH}/me")) == (401, "auth_required")
    assert login(other, password=NEW_PASSWORD).status_code == 200


def test_change_password_returns_new_session_id(prod: TestClient, outbox: list):
    csrf = logged_in(prod, outbox)
    before = prod.get(f"{AUTH}/me").json()["session_id"]
    res = post(prod, "password/change", {"current": PASSWORD, "password": NEW_PASSWORD}, csrf=csrf)
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == {"status", "csrf", "session_id"}
    assert body["status"] == "changed"
    assert body["session_id"] != before
    assert prod.get(f"{AUTH}/me").json()["session_id"] == body["session_id"]
    # 回應不含密碼
    assert PASSWORD not in res.text and NEW_PASSWORD not in res.text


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


def _enable_totp(
    client: TestClient, csrf: str, password: str = PASSWORD
) -> tuple[str, list[str], str]:
    res = post(client, "totp/setup", {"password": password}, csrf=csrf)
    assert res.status_code == 200, res.text
    uri = res.json()["secret_uri"]
    assert uri.startswith("otpauth://totp/")
    secret = pyotp.parse_uri(uri).secret
    code = pyotp.TOTP(secret).at(clock.utcnow())
    res = post(client, "totp/enable", {"code": code, "password": password}, csrf=csrf)
    assert res.status_code == 200, res.text
    codes = res.json()["backup_codes"]
    return secret, codes, uri


def test_totp_enable_login_and_backup_code(
    prod: TestClient, outbox: list, fake_clock: FakeClock, new_client
):
    csrf = logged_in(prod, outbox)
    res = post(prod, "totp/enable", {"code": "123456", "password": PASSWORD}, csrf=csrf)
    assert error(res) == (409, "totp_not_set_up")
    secret, codes, _ = _enable_totp(prod, csrf)
    assert len(codes) == 10 and len(set(codes)) == 10
    assert prod.get(f"{AUTH}/me").json()["account"]["totp_enabled"] is True

    other = new_client()
    assert error(login(other)) == (401, "totp_required")
    assert error(login(other, totp="000000")) == (401, "totp_invalid")
    # 啟用時用掉了當期的碼；兩期之後，前一期的碼仍在允許的誤差內
    fake_clock.advance(seconds=60)
    code = pyotp.TOTP(secret).at(fake_clock.now - timedelta(seconds=30))
    assert login(other, totp=code).status_code == 200
    # 同一組碼不能再用第二次
    assert error(login(new_client(), totp=code)) == (401, "totp_invalid")
    # 誤差只容許前後一期
    fake_clock.advance(seconds=60)
    stale = pyotp.TOTP(secret).at(fake_clock.now - timedelta(seconds=60))
    assert error(login(new_client(), totp=stale)) == (401, "totp_invalid")

    # 備用碼不分大小寫與連字號，每組只能用一次
    backup = codes[0]
    assert login(new_client(), totp=backup.upper()).status_code == 200
    assert error(login(new_client(), totp=backup)) == (401, "totp_invalid")
    assert login(new_client(), totp=codes[1].replace("-", "")).status_code == 200


def test_totp_secret_encrypted_at_rest(prod: TestClient, outbox: list):
    csrf = logged_in(prod, outbox)
    secret, codes, _ = _enable_totp(prod, csrf)
    with prod.app.state.engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM account")).mappings().one()
    stored = " ".join(str(v) for v in row.values())
    assert secret not in stored
    assert all(c not in stored and c.replace("-", "") not in stored for c in codes)


def test_totp_disable_requires_password(prod: TestClient, outbox: list, new_client):
    csrf = logged_in(prod, outbox)
    _enable_totp(prod, csrf)
    res = post(prod, "totp/setup", {"password": PASSWORD}, csrf=csrf)
    assert error(res) == (409, "totp_already_enabled")
    assert error(post(prod, "totp/disable", {"password": "wrong password!"}, csrf=csrf)) == (
        401,
        "login_failed",
    )
    assert post(prod, "totp/disable", {"password": PASSWORD}, csrf=csrf).status_code == 200
    assert login(new_client()).status_code == 200


def test_totp_setup_and_enable_require_password(prod: TestClient, outbox: list, new_client):
    """偷到工作階段的人不能替帳號設定兩步驟驗證把本人鎖在外面：設定與啟用都要再輸入密碼，
    錯誤的密碼與登入共用失敗計數。"""
    csrf = logged_in(prod, outbox)
    assert error(post(prod, "totp/setup", csrf=csrf)) == (401, "login_failed")
    wrong = {"password": "wrong password!"}
    assert error(post(prod, "totp/setup", wrong, csrf=csrf)) == (401, "login_failed")
    res = post(prod, "totp/setup", {"password": PASSWORD}, csrf=csrf)
    secret = pyotp.parse_uri(res.json()["secret_uri"]).secret
    code = pyotp.TOTP(secret).at(clock.utcnow())
    res = post(prod, "totp/enable", {"code": code, "password": "wrong password!"}, csrf=csrf)
    assert error(res) == (401, "login_failed")
    res = post(prod, "totp/enable", {"code": code}, csrf=csrf)
    assert error(res) == (401, "login_failed")
    # 第 5 次錯誤：這個工作階段作廢（不分 IP 的計數），下一個請求 401
    assert error(post(prod, "totp/setup", wrong, csrf=csrf)) == (401, "login_failed")
    res = post(prod, "totp/enable", {"code": code, "password": PASSWORD}, csrf=csrf)
    assert error(res) == (401, "auth_required")
    # 從別的 IP 重新登入後，原本的 IP 仍在 email＋IP 的退避期間（與登入共用失敗計數）
    res = login(prod, ip="10.9.9.9")
    assert res.status_code == 200, res.text
    csrf = res.json()["csrf"]
    res = post(prod, "totp/setup", {"password": PASSWORD}, csrf=csrf)
    assert error(res) == (429, "login_throttled")
    assert prod.get(f"{AUTH}/me").json()["account"]["totp_enabled"] is False


def test_totp_enable_drops_other_sessions(prod: TestClient, outbox: list, new_client):
    csrf = logged_in(prod, outbox)
    other = new_client()
    assert login(other).status_code == 200
    _enable_totp(prod, csrf)
    assert prod.get(f"{AUTH}/me").status_code == 200
    assert error(other.get(f"{AUTH}/me")) == (401, "auth_required")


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
        # 沒有工作階段的路由（以邀請連結建立帳號也是，見 test_company）
        if name in PRE_SESSION or route.path == "/api/v1/company/invitations/signup":
            continue
        path = re.sub(r"\{[^}]+\}", "x", route.path)
        for method in route.methods:
            out.append((method, path))
    return sorted(out)


PLATFORM = "/api/v1/platform"


def test_production_routes_require_auth(new_client, outbox: list):
    """沒有登入時，正式模式的每個 /api/v1 路由不是 401 就是 404，且不建立任何 session。
    平台管理後台預設關閉（沒有白名單時一律 404），這裡設定白名單才檢查它的登入要求。"""
    prod = new_client(platform={"allowed_hosts": ["testserver"]})
    routes = _routes(prod.app)
    assert ("GET", f"{AUTH}/me") in routes
    assert len(routes) > 50
    # 平台管理後台（子專案 6 Task 11）的帳號另外一套：沒有平台工作階段一律 401
    # platform_auth_required；不需要工作階段的登入與接受邀請，空的內容一律被拒、不發 cookie
    platform_public = {
        f"{PLATFORM}/auth/login": (422, "payload_invalid"),
        f"{PLATFORM}/auth/accept": (410, "token_invalid"),
        f"{PLATFORM}/auth/accept/setup": (410, "token_invalid"),
    }
    # 平台支援人員（子專案 6 Task 12）：沒有支援工作階段時讀不到身分、空的入口權杖一律 410，
    # 結束支援是冪等的（只清 cookie）；都不發支援工作階段的 cookie
    support_public = {
        ("GET", "/api/v1/support/session"): (404, "support_grant_missing"),
        ("POST", "/api/v1/support/session/start"): (410, "token_invalid"),
    }
    for method, path in routes:
        res = prod.request(method, path, content=b"{}", headers=ORIGIN)
        assert re.search(r"erpcrm_support=[0-9a-f]", res.headers.get("set-cookie", "")) is None
        if path == "/api/v1/support/session/end":
            assert res.status_code == 200 and res.json() == {"status": "ok"}
        elif (method, path) == ("GET", "/api/v1/legal"):
            # 條款是公開頁（子專案 6 Task 21）：沒有生效的文件時是空清單
            assert res.status_code == 200 and res.json() == {"documents": []}
        elif (method, path) == ("GET", "/api/v1/legal/x"):
            assert error(res) == (404, "legal_missing"), res.text
        elif (method, path) in support_public:
            assert error(res) == support_public[(method, path)], (method, path, res.text)
        elif path.startswith(f"{PLATFORM}/"):
            expected = platform_public.get(path, (401, "platform_auth_required"))
            assert error(res) == expected, (method, path, res.text)
            assert "erpcrm_platform=" not in res.headers.get("set-cookie", "")
        else:
            assert error(res) in {
                (401, "auth_required"),
                (404, "not_available_in_production"),
            }, (method, path, res.text)
        assert "erpcrm_session" not in res.headers.get("set-cookie", "")
    assert count(prod.app.state.engine, "workspace_session") == 0


def test_logged_in_without_company(prod: TestClient, outbox: list):
    """已登入但沒有公司：沒有指定公司時 422 company_required，指定一家沒有存取權的公司時
    404 company_missing；業務資料不會被讀寫，也不會建立模擬模式的 session。"""
    csrf = logged_in(prod, outbox)
    assert error(prod.get(VIEW)) == (422, "company_required")
    other = {"X-Company-Id": "00000000-0000-4000-8000-000000000000"}
    assert error(prod.get(VIEW, headers=other)) == (404, "company_missing")
    headers = {**ORIGIN, "x-csrf-token": csrf, "Idempotency-Key": "k" * 16}
    res = prod.post(CUSTOMERS, json={"name": "甲"}, headers=headers)
    assert error(res) == (422, "company_required")
    res = prod.post(CUSTOMERS, json={"name": "甲"}, headers=headers | other)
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


class FakeSMTP:
    """記錄呼叫的 SMTP 替身。"""

    calls: list = []
    offers_starttls = True

    def __init__(self, host, port, timeout, **kwargs):
        FakeSMTP.calls.append(("connect", type(self).__name__, host, port, kwargs.get("context")))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        pass

    def has_extn(self, name):
        return name == "starttls" and FakeSMTP.offers_starttls

    def starttls(self, context=None):
        FakeSMTP.calls.append(("starttls", context))

    def login(self, user, password):
        FakeSMTP.calls.append(("login", user, password))

    def send_message(self, msg):
        FakeSMTP.calls.append(("send", msg["To"], msg["From"], msg["Subject"]))


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.calls = []
    FakeSMTP.offers_starttls = True
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def _smtp_settings(prod_settings: Settings, **mail: object) -> Settings:
    config = {
        "backend": "smtp",
        "host": "mail.example.com",
        "port": 587,
        "user": "u",
        "password": "smtp-pass",
        "sender": "noreply@example.com",
    } | mail
    return prod_settings.model_copy(update={"mail": MailConfig(**config)})


def _assert_verified_context(context) -> None:
    import ssl

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_mailer_starttls_verifies_certificate(prod_settings: Settings, fake_smtp):
    mailer.send(_smtp_settings(prod_settings), "a@example.com", "主旨", "內容")
    calls = fake_smtp.calls
    assert calls[0][:4] == ("connect", "FakeSMTP", "mail.example.com", 587)
    assert calls[1][0] == "starttls"
    _assert_verified_context(calls[1][1])
    assert calls[2:] == [
        ("login", "u", "smtp-pass"),
        ("send", "a@example.com", "noreply@example.com", "主旨"),
    ]


def test_mailer_starttls_never_falls_back(prod_settings: Settings, fake_smtp):
    fake_smtp.offers_starttls = False
    settings = _smtp_settings(prod_settings, user="", password="")
    with pytest.raises(mailer.MailError):
        mailer.send(settings, "a@example.com", "主旨", "內容")
    assert not any(c[0] in ("send", "login") for c in fake_smtp.calls)


def test_mailer_ssl_verifies_certificate(prod_settings: Settings, fake_smtp):
    mailer.send(_smtp_settings(prod_settings, tls="ssl", port=465), "a@example.com", "主旨", "內容")
    connect = fake_smtp.calls[0]
    assert connect[1:4] == ("FakeSMTPSSL", "mail.example.com", 465)
    _assert_verified_context(connect[4])
    assert ("starttls",) not in [c[:1] for c in fake_smtp.calls]


def test_mailer_plaintext_only_when_configured(prod_settings: Settings, fake_smtp):
    settings = _smtp_settings(prod_settings, tls="none", host="mailpit", port=1025, user="")
    mailer.send(settings, "a@example.com", "主旨", "內容")
    assert [c[0] for c in fake_smtp.calls] == ["connect", "send"]


# --- 敏感值 --------------------------------------------------------------------------


def test_auth_responses_and_logs_hide_secrets(
    prod: TestClient, outbox: list, log_text, new_client, monkeypatch: pytest.MonkeyPatch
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

    device_token = prod.cookies.get(DEVICE_COOKIE)
    assert device_token
    keep(post(prod, "totp/setup", {"password": wrong}, csrf=csrf))
    res = post(prod, "totp/setup", {"password": PASSWORD}, csrf=csrf)
    setup_body = res.text
    secret = pyotp.parse_uri(res.json()["secret_uri"]).secret
    keep(post(prod, "totp/enable", {"code": "000000", "password": PASSWORD}, csrf=csrf))
    now_code = pyotp.TOTP(secret).at(clock.utcnow())
    res = post(prod, "totp/enable", {"code": now_code, "password": PASSWORD}, csrf=csrf)
    enable_body = res.text
    codes = res.json()["backup_codes"]

    other = new_client()
    keep(login(other))
    keep(login(other, totp="000000"))
    keep(login(other, totp=codes[0]))
    keep(login(new_client(), totp=codes[0]))
    keep(post(prod, "password/change", {"current": wrong, "password": NEW_PASSWORD}, csrf=csrf))
    res = keep(
        post(prod, "password/change", {"current": PASSWORD, "password": NEW_PASSWORD}, csrf=csrf)
    )
    csrf = res.json()["csrf"]
    rotated_token = prod.cookies.get("erpcrm_auth")
    keep(post(prod, "password/forgot", {"email": EMAIL}))
    reset_token = token_from(outbox[-1])
    keep(post(prod, "password/reset", {"token": reset_token, "password": "short"}))
    third = "third long password"
    keep(post(prod, "password/reset", {"token": reset_token, "password": third}))
    keep(post(prod, "password/reset", {"token": reset_token, "password": third}))
    # 重設密碼作廢了所有工作階段：重新登入（以備用碼通過兩步驟驗證）後關閉 TOTP
    res = keep(login(prod, password=third, totp=codes[2]))
    assert res.status_code == 200, res.text
    csrf = res.json()["csrf"]
    last_token = prod.cookies.get("erpcrm_auth")
    keep(post(prod, "totp/disable", {"password": wrong}, csrf=csrf))
    res = keep(post(prod, "totp/disable", {"password": third}, csrf=csrf))
    assert res.status_code == 200, res.text

    # SMTP 失敗的例外訊息含收件者與信件內容（權杖）：日誌與回應都不能出現
    failed_tokens: list[str] = []

    def failing_smtp(_settings, msg) -> None:
        content = msg.get_content()
        failed_tokens.append(_TOKEN_RE.search(content).group(1))
        raise RuntimeError(f"550 <{msg['To']}> rejected: {content}")

    monkeypatch.setattr(mailer, "send", REAL_SEND)
    monkeypatch.setattr(mailer, "_send_smtp", failing_smtp)
    res = post(prod, "password/forgot", {"email": EMAIL})
    assert res.status_code == 202
    assert len(failed_tokens) == 1
    assert EMAIL not in res.text and failed_tokens[0] not in res.text
    assert EMAIL not in log_text()

    passwords = [PASSWORD, NEW_PASSWORD, wrong, third, "short"]
    tokens = [
        verify_token,
        reset_token,
        session_token,
        rotated_token,
        last_token,
        device_token,
        *failed_tokens,
    ]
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


# --- 最終修正波次 ----------------------------------------------------------------------


def _session_row(engine: Engine) -> tuple[str, str]:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT id, token_hash FROM auth_session")).one()
    return str(row.id), row.token_hash


def test_session_payload_has_session_id(prod: TestClient, outbox: list):
    """F6：login 與 me 回傳工作階段的 id（不是權杖），前端用它判斷暫存的寫入屬於哪個工作階段。"""
    verified_account(prod, outbox)
    res = login(prod)
    assert res.status_code == 200, res.text
    session_id, _hash = _session_row(prod.app.state.engine)
    assert res.json()["session_id"] == session_id
    assert prod.get(f"{AUTH}/me").json()["session_id"] == session_id
    assert prod.cookies.get("erpcrm_auth") != session_id
    # 重新登入換一個工作階段
    assert login(prod).json()["session_id"] != session_id


def test_logout_all_audited(prod: TestClient, outbox: list):
    """F5：登出其他裝置寫入 auth.logout_all 稽核事件。"""
    csrf = logged_in(prod, outbox)
    assert post(prod, "logout-all", csrf=csrf).status_code == 200
    with prod.app.state.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT account_id, company_id FROM audit_log WHERE event = 'auth.logout_all'")
        ).all()
    assert len(rows) == 1 and rows[0].account_id is not None and rows[0].company_id is None


def patch_me(client: TestClient, body: dict, *, csrf: str | None = None):
    headers = dict(ORIGIN)
    if csrf is not None:
        headers["x-csrf-token"] = csrf
    return client.patch(f"{AUTH}/me", json=body, headers=headers)


def test_update_display_name(prod: TestClient, outbox: list):
    """F7：PATCH /auth/me 修改顯示名稱，寫入 auth.profile_updated（只記已變更）。"""
    csrf = logged_in(prod, outbox)
    res = patch_me(prod, {"display_name": "  陳大文  "}, csrf=csrf)
    assert res.status_code == 200, res.text
    assert res.json()["account"]["display_name"] == "陳大文"
    assert prod.get(f"{AUTH}/me").json()["account"]["display_name"] == "陳大文"
    with prod.app.state.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT changes FROM audit_log WHERE event = 'auth.profile_updated'")
        ).all()
    assert [r.changes for r in rows] == [{"display_name": {"changed": True}}]
    # 名稱沒變也成功，但不寫稽核
    assert patch_me(prod, {"display_name": "陳大文"}, csrf=csrf).status_code == 200
    with prod.app.state.engine.connect() as conn:
        n = conn.execute(
            text("SELECT count(*) FROM audit_log WHERE event = 'auth.profile_updated'")
        ).scalar_one()
    assert n == 1


@pytest.mark.parametrize(
    "body", [{"display_name": ""}, {"display_name": "a\x00b"}, {"display_name": 1}, {}]
)
def test_update_display_name_validation(prod: TestClient, outbox: list, body: dict):
    csrf = logged_in(prod, outbox)
    assert error(patch_me(prod, body, csrf=csrf)) == (422, "payload_invalid")
    assert prod.get(f"{AUTH}/me").json()["account"]["display_name"] == "王小明"


def test_update_display_name_requires_session_and_csrf(prod: TestClient, outbox: list):
    assert error(patch_me(prod, {"display_name": "甲"})) == (401, "auth_required")
    logged_in(prod, outbox)
    assert error(patch_me(prod, {"display_name": "甲"})) == (403, "csrf_invalid")
    assert error(patch_me(prod, {"display_name": "甲"}, csrf="wrong")) == (403, "csrf_invalid")
    assert prod.get(f"{AUTH}/me").json()["account"]["display_name"] == "王小明"
