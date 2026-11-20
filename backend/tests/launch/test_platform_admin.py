"""平台管理後台（子專案 6 Task 11，細部設計 §5.5.7）：營運人員帳號與兩步驟登入、網域與 IP 白名單、
公司清單、角色權限表、方案與帳單操作、營運人員管理、方案設定與平台健康。

平台路由一律以 https 的 TestClient 呼叫：cookie `erpcrm_platform` 在 `APP__PUBLIC_URL` 是 https 時
帶 Secure，http 的用戶端不會送回。時間以 `fake_clock` 控制：每次產生驗證碼前往後 30 秒，同一個
時間步不會重複使用（`totp_last_step`）。
"""

import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlmodel import Session

from src import cli
from src.config.settings import AppConfig, Settings
from src.core import clock
from src.modules.auth import totp
from src.modules.billing import bills, limits_source, subscription
from src.modules.platform_admin import auth, operators
from src.modules.platform_admin.entity import CAPABILITIES
from src.platform import metrics
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import ITEMS, ErpUser
from tests.job_helpers import run_due_once
from tests.launch.helpers import seed_plans
from tests.prod_helpers import CLOUD_MAIL, PASSWORD, SITE, TAX_IDS, error

P = "/api/v1/platform"
HTTPS = "https://testserver"
ORIGIN = {"Origin": HTTPS}
OP_PASSWORD = "operator long password"
CONTACTS = "/api/v1/crm/contacts"
STANDARD_YEARLY = {"plan_code": "standard", "cycle": "yearly", "extra_seats": 0}


@dataclass
class FakeClock:
    now: datetime

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(clock.utcnow())
    monkeypatch.setattr(clock, "utcnow", lambda: fake.now)
    return fake


@pytest.fixture(autouse=True)
def _billing_hooks() -> Iterator[None]:
    """`billing` 的限制來源與換期的「已付」查詢（launch conftest 先換成測試來源，這裡裝回）。"""
    saved = list(subscription._PAID_CHECK)
    limits_source.install()
    bills.install()
    yield
    subscription._PAID_CHECK[:] = saved


# 平台管理後台預設關閉：測試的 app 以 `testserver` 為平台網域
PLATFORM_HOSTS = {"allowed_hosts": ["testserver"]}


def _cloud(make: Callable[..., TestClient], **overrides: Any) -> TestClient:
    settings = {
        "deployment": "cloud",
        "mail": CLOUD_MAIL,
        "public_url": SITE,
        "platform": PLATFORM_HOSTS,
    }
    return make(**(settings | overrides))


@pytest.fixture
def app_client(make_prod_client: Callable[..., TestClient], prod_engine: Engine) -> TestClient:
    """雲端正式模式，訂閱已啟用（營運公司 id 不存在也可以：只用來啟用試用與方案限制）。"""
    seed_plans(prod_engine)
    return _cloud(make_prod_client, billing={"operator_company_id": str(uuid.uuid4())})


def _settings(client: TestClient) -> Settings:
    return client.app.state.settings  # type: ignore[attr-defined]


class Operator:
    """一位營運人員：自己的 https TestClient（cookie）與 csrf。"""

    def __init__(
        self,
        client: TestClient,
        engine: Engine,
        fake: FakeClock,
        email: str,
        role: str,
        *,
        base_url: str = HTTPS,
        secret: str | None = None,
    ) -> None:
        app = client.app
        self.client = TestClient(app, base_url=base_url)
        self.engine = engine
        self.fake = fake
        self.email = email
        self.csrf = ""
        if secret is None:
            self.secret = totp.new_secret()
            with Session(engine) as db:
                row = operators.insert_operator(
                    db,
                    email=email,
                    name=f"{role} 人員",
                    password=OP_PASSWORD,
                    role=role,
                    secret_enc=auth.encrypt_totp(_settings(client), self.secret),
                    totp_last_step=None,
                    now=fake.now,
                )
                db.commit()
                self.id = row.id
        else:
            self.secret = secret

    def code(self) -> str:
        """下一個時間步的驗證碼（時鐘往後 30 秒）。"""
        self.fake.advance(seconds=30)
        return pyotp.TOTP(self.secret, interval=30).at(self.fake.now)

    def login(self, *, password: str = OP_PASSWORD, code: str | None = None) -> httpx.Response:
        res = self.client.post(
            f"{P}/auth/login",
            json={
                "email": self.email,
                "password": password,
                "totp": self.code() if code is None else code,
            },
            headers=ORIGIN,
        )
        if res.status_code == 200:
            self.csrf = res.json()["csrf"]
        return res

    def ready(self) -> "Operator":
        res = self.login()
        assert res.status_code == 200, res.text
        return self

    def get(self, path: str, **params: Any) -> httpx.Response:
        return self.client.get(f"{P}{path}", params=params)

    def write(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, key: str | None = None
    ) -> httpx.Response:
        headers = {
            **ORIGIN,
            "X-CSRF-Token": self.csrf,
            "Idempotency-Key": key or uuid.uuid4().hex,
        }
        return self.client.request(method, f"{P}{path}", json=body or {}, headers=headers)

    def post(self, path: str, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.write("POST", path, body, **kw)

    def reauth(self) -> httpx.Response:
        return self.client.post(
            f"{P}/auth/reauth",
            json={"totp": self.code()},
            headers={**ORIGIN, "X-CSRF-Token": self.csrf},
        )


def _ok(res: httpx.Response) -> Any:
    assert res.status_code == 200, res.text
    return res.json()


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _audit(engine: Engine, action: str) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT actor_kind, operator_id, company_id, detail FROM platform_audit_log "
        "WHERE action = :a ORDER BY id",
        a=action,
    )


def _set_sub(engine: Engine, company: str, **fields: Any) -> None:
    assignments = ", ".join(f"{k} = :{k}" for k in fields)
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE billing_subscription SET {assignments} WHERE company_id = :c"),
            {"c": company, **fields},
        )


def _sub(engine: Engine, company: str) -> dict[str, Any]:
    [row] = _rows(engine, "SELECT * FROM billing_subscription WHERE company_id = :c", c=company)
    return row


# --- 命令列：第一位管理員 ------------------------------------------------------------------


def _cli(
    argv: list[str],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdin: str,
) -> tuple[int, str, str]:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = cli.main(argv, settings=settings)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_first_admin_only_once(
    app_client: TestClient,
    prod_engine: Engine,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _settings(app_client)
    argv = ["platform-operator", "create", "--email", " Admin@Example.com ", "--name", "管理員"]
    # 沒有預設密碼：密碼太短（含空白）一律拒絕
    code, _out, err = _cli(argv, settings, monkeypatch, capsys, stdin="\n")
    assert code == 1 and "password_weak" in err

    code, out, err = _cli(argv, settings, monkeypatch, capsys, stdin=OP_PASSWORD + "\n")
    assert code == 0, err
    assert OP_PASSWORD not in out + err
    [uri] = [line for line in out.splitlines() if line.startswith("otpauth://")]
    [secret] = parse_qs(urlsplit(uri).query)["secret"]
    [row] = _rows(prod_engine, "SELECT email, role, totp_secret_enc FROM platform_operator")
    assert (row["email"], row["role"]) == ("admin@example.com", "admin")
    # 金鑰加密保存
    assert secret not in row["totp_secret_enc"]
    assert len(_audit(prod_engine, operators.BOOTSTRAP)) == 1

    # 第二次（不論 email）結束碼 1
    argv2 = ["platform-operator", "create", "--email", "two@example.com", "--name", "二"]
    code, _out, err = _cli(argv2, settings, monkeypatch, capsys, stdin=OP_PASSWORD + "\n")
    assert code == 1
    assert "已有平台管理員，請由管理員邀請" in err

    # 印出的設定網址可以直接登入
    admin = Operator(
        app_client, prod_engine, fake_clock, "admin@example.com", "admin", secret=secret
    )
    me = _ok(admin.login())
    assert (me["role"], me["display_name"]) == ("admin", "管理員")

    # 自架版不能建立
    self_hosted = settings.model_copy(
        update={"app": settings.app.model_copy(update={"deployment": "self_hosted"})}
    )
    code, _out, err = _cli(argv2, self_hosted, monkeypatch, capsys, stdin=OP_PASSWORD + "\n")
    assert code == 1 and "not_available" in err


# --- 登入與工作階段 ----------------------------------------------------------------------


def _cookie(res: httpx.Response) -> str:
    [header] = [v for v in res.headers.get_list("set-cookie") if v.startswith(auth.COOKIE)]
    return header


def test_login_requires_totp_and_separate_accounts(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "ops@example.com", "admin")
    # 正確密碼、錯的驗證碼：401，訊息不分哪一項錯
    wrong = admin.login(code="000000")
    assert error(wrong) == (401, "platform_auth_required")
    assert wrong.json()["error"]["message"] == "帳號、密碼或驗證碼不正確"
    assert error(admin.login(code="")) == (401, "platform_auth_required")
    assert error(admin.login(password="wrong password!!")) == (401, "platform_auth_required")
    assert len(_audit(prod_engine, auth.LOGIN_FAILED)) == 3

    # 一般帳號的 email／密碼不能登入平台（兩張帳號表沒有關聯）
    boss = ErpUser(app_client.app, prod_engine, "boss@example.com")
    boss.ready()
    res = admin.client.post(
        f"{P}/auth/login",
        json={"email": "boss@example.com", "password": PASSWORD, "totp": admin.code()},
        headers=ORIGIN,
    )
    assert error(res) == (401, "platform_auth_required")
    # 一般帳號的 cookie 對平台路由無效（同一個權杖放進平台 cookie 也一樣）
    auth_token = boss.client.cookies.get("erpcrm_auth")
    assert auth_token
    for cookie in (f"erpcrm_auth={auth_token}", f"{auth.COOKIE}={auth_token}"):
        res = TestClient(app_client.app, base_url=HTTPS).get(
            f"{P}/companies", headers={"Cookie": cookie}
        )
        assert error(res) == (401, "platform_auth_required")

    # 正確登入：cookie 的屬性
    ok = admin.login()
    assert ok.status_code == 200, ok.text
    header = _cookie(ok)
    for attribute in ("Path=/api/v1/platform", "HttpOnly", "SameSite=Strict", "Secure"):
        assert attribute in header
    token = re.search(r"erpcrm_platform=([0-9a-f]{64})", header).group(1)  # type: ignore[union-attr]
    assert set(ok.json()) == {
        "id",
        "email",
        "display_name",
        "role",
        "role_label",
        "capabilities",
        "csrf",
    }
    assert ok.json()["id"] == str(admin.id)
    assert ok.json()["capabilities"] == sorted(CAPABILITIES)
    assert ok.json()["role_label"] == "管理員"

    # 平台 cookie 呼叫一般路由一律 401（不論放在哪個 cookie 名稱）
    for cookie in (f"{auth.COOKIE}={token}", f"erpcrm_auth={token}"):
        res = TestClient(app_client.app).get("/api/v1/company", headers={"Cookie": cookie})
        assert error(res) == (401, "auth_required")

    # 同一組驗證碼不能再用一次
    code = admin.code()
    assert admin.login(code=code).status_code == 200
    assert error(admin.login(code=code)) == (401, "platform_auth_required")

    # 停用的營運人員不能登入
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE platform_operator SET disabled_at = now()"))
    assert error(admin.login()) == (401, "platform_auth_required")
    assert error(admin.get("/me")) == (401, "platform_auth_required")


def test_login_throttled(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "ops@example.com", "admin")
    for _ in range(5):
        assert error(admin.login(code="000000")) == (401, "platform_auth_required")
    # 第 5 次失敗後退避 30 秒：連正確的驗證碼也不比對（時鐘不往前）
    now_code = pyotp.TOTP(admin.secret, interval=30).at(fake_clock.now)
    assert error(admin.login(code=now_code)) == (429, "login_throttled")
    fake_clock.advance(minutes=1)
    assert admin.login().status_code == 200
    # 平台的計數與一般帳號分開：同一個 email 的一般帳號照常登入
    ErpUser(app_client.app, prod_engine, "ops@example.com")


def test_session_idle_and_max(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "ops@example.com", "admin").ready()
    fake_clock.advance(minutes=31)
    assert error(admin.get("/me")) == (401, "platform_auth_required")

    admin.ready()
    started = fake_clock.now
    while fake_clock.now - started < timedelta(hours=7, minutes=40):
        fake_clock.advance(minutes=20)
        assert admin.get("/me").status_code == 200
    fake_clock.now = started + timedelta(hours=8, minutes=1)
    assert error(admin.get("/me")) == (401, "platform_auth_required")

    # 登出之後同一個 cookie 無效
    admin.ready()
    res = admin.client.post(f"{P}/auth/logout", headers={**ORIGIN, "X-CSRF-Token": admin.csrf})
    assert res.status_code == 200
    assert "Max-Age=0" in _cookie(res)
    assert len(_audit(prod_engine, auth.LOGOUT)) == 1


def test_host_and_cidr_guard(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, fake_clock: FakeClock
) -> None:
    hosts = _cloud(make_prod_client, platform={"allowed_hosts": ["ops.example.com"]})
    for base in ("https://erp.example.com", "https://ops.example.com.evil.test"):
        res = TestClient(hosts.app, base_url=base).get(f"{P}/companies")
        assert error(res) == (404, "not_found")
        res = TestClient(hosts.app, base_url=base).post(
            f"{P}/auth/login", json={}, headers={"Origin": base}
        )
        assert error(res) == (404, "not_found")
    # 允許的網域：通過入口檢查（還沒登入 401）；埠號與大小寫不影響
    for base in ("https://ops.example.com", "https://OPS.example.com:8443"):
        res = TestClient(hosts.app, base_url=base).get(f"{P}/companies")
        assert error(res) == (401, "platform_auth_required")

    cidrs = _cloud(make_prod_client, platform={"allowed_cidrs": ["10.0.0.0/8"]})
    for ip in ("192.168.1.5", "testclient", "::ffff:192.168.1.5"):
        res = TestClient(cidrs.app, base_url=HTTPS, client=(ip, 50000)).get(f"{P}/companies")
        assert error(res) == (404, "not_found")
    for ip in ("10.1.2.3", "::ffff:10.0.0.9"):
        res = TestClient(cidrs.app, base_url=HTTPS, client=(ip, 50000)).get(f"{P}/companies")
        assert error(res) == (401, "platform_auth_required")

    # 名單格式不符時拒絕啟動，錯誤訊息不帶入輸入值
    for platform in (
        {"allowed_cidrs": ["secret-looking-value"]},
        {"allowed_hosts": ["https://secret-looking-value/"]},
    ):
        with pytest.raises(ValidationError) as exc:
            AppConfig(platform=platform)
        assert "secret-looking-value" not in str(exc.value)


def test_not_mounted_self_hosted_or_simulation(
    make_prod_client: Callable[..., TestClient], client: TestClient
) -> None:
    self_hosted = make_prod_client()
    for c in (self_hosted, client):
        assert error(c.get(f"{P}/companies")) == (404, "not_found")
        res = c.post(f"{P}/auth/login", json={}, headers={"Origin": "http://testserver"})
        assert error(res) == (404, "not_found")


# --- 公司清單 --------------------------------------------------------------------------


def test_company_list_has_no_business_data(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    company = owner.ready()
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶隱藏版", sale_price_minor=10000)
    customer = owner.create_customer("好客商行")
    contact = {"name": "王小明", "phone": "0912-345-678", "customer_id": customer}
    owner.ok(owner.post(CONTACTS, contact))
    owner.stock(item, main, "10")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "2"}])
    shipment = owner.ship(so)
    doc_no = owner.doc("/api/v1/sales/shipments", shipment)["doc_no"]
    other = ErpUser(app_client.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙商行")

    operator = Operator(app_client, prod_engine, fake_clock, "ops@example.com", "operator").ready()
    res = operator.get("/companies")
    body = _ok(res)
    dumped = res.text
    secrets = ("好客商行", "茉莉綠茶隱藏版", doc_no, "0912-345-678", "0912345678", "王小明")
    for secret in (*secrets, "owner@example.com"):
        assert secret not in dumped
    assert body["next_cursor"] is None
    by_id = {c["id"]: c for c in body["items"]}
    mine = by_id[company]
    assert set(mine) == {
        "id",
        "name",
        "tax_id",
        "plan_code",
        "plan_name",
        "status",
        "status_label",
        "read_only_reason",
        "members",
        "usage",
        "last_activity_at",
        "created_at",
    }
    assert (mine["name"], mine["tax_id"], mine["plan_code"], mine["status"]) == (
        "甲公司",
        TAX_IDS[0],
        "trial",
        "trialing",
    )
    assert mine["members"] == 1
    # 畫面照登的名稱：方案、訂閱狀態、篩選選項與各集合
    assert (mine["plan_name"], mine["status_label"]) == ("試用", "試用中")
    assert {"value": "suspended", "label": "已暫停"} in body["status_options"]
    assert len(body["status_options"]) == 7
    labels = {c["name"]: c["label"] for c in body["collections"]}
    assert set(labels) == set(mine["usage"])
    assert labels["inv_item"]
    # 建立公司時預設的「運費」服務商品也算一筆
    assert mine["usage"]["inv_item"] == 2
    assert mine["last_activity_at"] is not None
    [listed] = _audit(prod_engine, "companies.list")
    assert listed["actor_kind"] == "platform_operator"
    assert listed["detail"] == {"count": 2, "query": False, "status": None}

    # 搜尋：統一編號只留數字後前綴，或名稱子字串（不分大小寫）；狀態篩選
    assert [c["id"] for c in _ok(operator.get("/companies", q=TAX_IDS[0][:4]))["items"]] == [
        company
    ]
    assert [c["name"] for c in _ok(operator.get("/companies", q="乙"))["items"]] == ["乙商行"]
    assert _ok(operator.get("/companies", q="好客"))["items"] == []
    assert len(_ok(operator.get("/companies", status="trialing"))["items"]) == 2
    assert _ok(operator.get("/companies", status="active"))["items"] == []
    assert error(operator.get("/companies", status="bogus")) == (422, "payload_invalid")
    # 分頁
    first = _ok(operator.get("/companies", limit="1"))
    second = _ok(operator.get("/companies", limit="1", cursor=first["next_cursor"]))
    assert second["next_cursor"] is None
    assert {first["items"][0]["id"], second["items"][0]["id"]} == {company, other.company_id}

    # 公司詳情：訂閱、帳單、老闆的 email；仍然沒有業務資料
    res = operator.get(f"/companies/{company}")
    detail = _ok(res)
    assert detail["owners"] == [{"email": "owner@example.com"}]
    assert detail["subscription"]["status"] == "trialing"
    assert detail["bills"] == []
    for secret in secrets:
        assert secret not in res.text
    assert set(detail) == {
        *mine,
        "subscription",
        "bills",
        "owners",
        "collections",
        "cycle_options",
        "extend_trial_days",
    }
    assert detail["extend_trial_days"] == {"min": 1, "max": subscription.TRIAL_EXTEND_MAX_DAYS}
    assert detail["cycle_options"] == [
        {"value": "monthly", "label": "月繳"},
        {"value": "yearly", "label": "年繳"},
    ]
    assert error(operator.get(f"/companies/{uuid.uuid4()}")) == (404, "company_missing")
    [got] = _audit(prod_engine, "companies.get")
    assert got["company_id"] == uuid.UUID(company)


# --- 角色權限表 ------------------------------------------------------------------------


def test_role_matrix(app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock) -> None:
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    company = owner.ready()
    ops = {
        role: Operator(app_client, prod_engine, fake_clock, f"{role}@example.com", role).ready()
        for role in ("operator", "billing", "admin")
    }
    # 讀取的權限表逐格
    reads = {
        "/companies": {"operator", "billing", "admin"},
        f"/companies/{company}": {"operator", "billing", "admin"},
        "/health": {"operator", "admin"},
        "/bills": {"billing", "admin"},
        "/plans": {"admin"},
        "/operators": {"admin"},
    }
    for path, allowed in reads.items():
        for role, op in ops.items():
            res = op.get(path)
            if role in allowed:
                assert res.status_code == 200, (path, role, res.text)
            else:
                assert error(res) == (403, "platform_forbidden"), (path, role)
    assert len(_audit(prod_engine, "platform.forbidden")) == 6

    # billing：開立帳單 200；改方案 403
    assert _ok(ops["billing"].post("/bills/issue", {"company_id": company}))["replayed"] is False
    [job] = _rows(prod_engine, "SELECT payload FROM bg_job WHERE kind = 'billing.issue_bill'")
    assert job["payload"]["operator_id"] == str(ops["billing"].id)
    assert error(ops["billing"].post(f"/companies/{company}/plan", STANDARD_YEARLY)) == (
        403,
        "platform_forbidden",
    )
    # operator：改方案、開立帳單都 403
    for path, body in (
        (f"/companies/{company}/plan", STANDARD_YEARLY),
        ("/bills/issue", {"company_id": company}),
        (f"/companies/{company}/suspend", {"reason": "測試"}),
    ):
        assert error(ops["operator"].post(path, body)) == (403, "platform_forbidden")

    # admin：登入 5 分鐘後要重新驗證，重新驗證後 200
    admin = ops["admin"]
    fake_clock.advance(minutes=6)
    assert error(admin.post(f"/companies/{company}/plan", STANDARD_YEARLY)) == (
        401,
        "platform_reauth_required",
    )
    # 錯的驗證碼：401 totp_invalid，不放行
    bad = admin.client.post(
        f"{P}/auth/reauth", json={"totp": "000000"}, headers={**ORIGIN, "X-CSRF-Token": admin.csrf}
    )
    assert error(bad) == (401, "totp_invalid")
    assert _ok(admin.reauth())["reauth_until"]
    res = admin.post(f"/companies/{company}/plan", STANDARD_YEARLY)
    assert _ok(res) == {"result": {"company_id": company}, "replayed": False}
    assert _sub(prod_engine, company)["pending_plan_code"] == "standard"
    # 寫入要帶 csrf 與 Idempotency-Key
    no_csrf = admin.client.post(
        f"{P}/companies/{company}/plan",
        json=STANDARD_YEARLY,
        headers={**ORIGIN, "Idempotency-Key": uuid.uuid4().hex},
    )
    assert error(no_csrf) == (403, "csrf_invalid")
    no_key = admin.client.post(
        f"{P}/companies/{company}/plan",
        json=STANDARD_YEARLY,
        headers={**ORIGIN, "X-CSRF-Token": admin.csrf},
    )
    assert error(no_key) == (422, "key_required")
    cross = admin.client.post(
        f"{P}/companies/{company}/plan",
        json=STANDARD_YEARLY,
        headers={"Origin": "https://evil.test", "X-CSRF-Token": admin.csrf},
    )
    assert error(cross) == (403, "origin_invalid")

    # /me 的能力依角色
    assert _ok(ops["billing"].get("/me"))["capabilities"] == ["bills.manage", "companies.read"]
    assert _ok(ops["operator"].get("/me"))["capabilities"] == [
        "companies.read",
        "health.read",
        "support.view",
    ]


# --- 改方案、收款、停權、延長試用 ----------------------------------------------------------


@pytest.fixture
def einv_operator(make_prod_client: Callable[..., TestClient], prod_engine: Engine) -> EinvUser:
    """營運公司：建立時還沒有設定營運公司，電子發票以模擬加值中心啟用（同 Task 9 的測試）。"""
    client = _cloud(make_prod_client)
    user = EinvUser(client.app, prod_engine, "seller@example.com")
    user.ready_einvoice(tax_id=TAX_IDS[1])
    return user


def test_admin_plan_change_reactivates_flow(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    einv_operator: EinvUser,
    fake_clock: FakeClock,
) -> None:
    seed_plans(prod_engine)
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE billing_plan SET yearly_price = 12000, monthly_price = 1000 "
                "WHERE code IN ('standard', 'advanced')"
            )
        )
    cloud = _cloud(make_prod_client, billing={"operator_company_id": einv_operator.company_id})
    boss = ErpUser(cloud.app, prod_engine, "boss@example.com")
    company = boss.create_company("12345675", name="好客商行")
    _set_sub(prod_engine, company, status="read_only", read_only_reason="trial_expired")
    assert error(boss.post(ITEMS, {"name": "唯讀時的商品"})) == (403, "read_only")

    admin = Operator(cloud, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    _ok(admin.post(f"/companies/{company}/plan", STANDARD_YEARLY))
    [job] = _rows(
        prod_engine,
        "SELECT company_id, payload FROM bg_job WHERE kind = :k",
        k=subscription.ISSUE_BILL,
    )
    assert job["company_id"] is None  # 平台工作（R-21）
    assert (job["payload"]["company_id"], job["payload"]["operator_id"]) == (
        company,
        str(admin.id),
    )
    [changed] = _audit(prod_engine, "companies.plan")
    assert changed["company_id"] == uuid.UUID(company)
    assert changed["detail"]["plan_code"] == "standard"

    assert run_due_once(prod_engine, _settings(cloud), kind=subscription.ISSUE_BILL) == 1
    [bill] = _ok(admin.get(f"/companies/{company}"))["bills"]
    assert (bill["status"], bill["total"], bill["status_label"]) == ("open", 12600, "待付款")

    key = uuid.uuid4().hex
    pay = {"payment_ref": "匯款末五碼 12345"}
    paid = admin.post(f"/bills/{bill['id']}/mark-paid", pay, key=key)
    assert _ok(paid) == {"result": {"bill_id": bill["id"]}, "replayed": False}
    assert _sub(prod_engine, company)["status"] == "active"
    boss.ok(boss.post(ITEMS, {"name": "付款後的商品"}))
    [billing_paid] = _audit(prod_engine, "billing.bill_paid")
    assert billing_paid["operator_id"] == admin.id
    [mark] = _audit(prod_engine, "bills.mark_paid")
    assert mark["detail"]["key"] == key and "匯款" not in str(mark["detail"])

    # 同一把 Idempotency-Key 重送：回原本的結果；內容不同 409
    replay = admin.post(f"/bills/{bill['id']}/mark-paid", pay, key=key)
    assert _ok(replay) == {"result": {"bill_id": bill["id"]}, "replayed": True}
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert len(_audit(prod_engine, "billing.bill_paid")) == 1
    # 重送也留一筆平台稽核（標記為重送、不帶 result）
    assert [r["detail"].get("replayed") for r in _audit(prod_engine, "bills.mark_paid")] == [
        None,
        True,
    ]
    page = _ok(admin.get("/bills", company_id=company, limit="1"))
    assert [b["id"] for b in page["items"]] == [bill["id"]] and page["next_cursor"] is None
    # 帳單頁照登：公司名稱、狀態的白話名稱與篩選選項
    assert (page["items"][0]["company_name"], page["items"][0]["status_label"]) == (
        _ok(admin.get(f"/companies/{company}"))["name"],
        "已付款",
    )
    assert [o["label"] for o in page["status_options"]] == ["待付款", "已付款", "已作廢"]
    conflict = admin.post(f"/bills/{bill['id']}/mark-paid", {"payment_ref": "別的"}, key=key)
    assert error(conflict) == (409, "idempotency_conflict")
    # 已付的帳單再登記：409 bill_status，失敗也留一筆平台稽核
    again = admin.post(f"/bills/{bill['id']}/mark-paid", {"payment_ref": "再一次"})
    assert error(again) == (409, "bill_status")
    [failed] = _audit(prod_engine, "bills.mark_paid.failed")
    assert failed["detail"]["code"] == "bill_status"


def test_suspend_unsuspend_and_extend_trial(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    company = owner.ready()
    admin = Operator(app_client, prod_engine, fake_clock, "admin@example.com", "admin").ready()

    _ok(admin.post(f"/companies/{company}/suspend", {"reason": "大量註冊濫用"}))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["suspended_from_status"]) == ("suspended", "trialing")
    assert error(owner.post(ITEMS, {"name": "停權時的商品"})) == (403, "read_only")
    shown = _ok(admin.get(f"/companies/{company}"))["subscription"]
    assert (shown["status"], shown["suspended_reason"]) == ("suspended", "大量註冊濫用")
    assert error(admin.post(f"/companies/{company}/suspend", {"reason": "再一次"})) == (
        409,
        "subscription_status",
    )
    # 停權中不能改方案
    assert error(admin.post(f"/companies/{company}/plan", STANDARD_YEARLY)) == (
        409,
        "subscription_status",
    )
    _ok(admin.post(f"/companies/{company}/unsuspend"))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["suspended_from_status"], sub["suspended_reason"]) == (
        "trialing",
        None,
        None,
    )
    owner.ok(owner.post(ITEMS, {"name": "解除後的商品"}))
    [suspended] = _audit(prod_engine, "companies.suspend")
    assert suspended["detail"]["from"] == "trialing" and suspended["detail"]["to"] == "suspended"
    assert error(admin.post(f"/companies/{company}/unsuspend")) == (409, "subscription_status")

    # 延長試用：試用中往後延；試用到期轉唯讀的回到試用中
    before = _sub(prod_engine, company)["trial_ends_at"]
    _ok(admin.post(f"/companies/{company}/extend-trial", {"days": 10}))
    assert _sub(prod_engine, company)["trial_ends_at"] == before + timedelta(days=10)
    _set_sub(prod_engine, company, status="read_only", read_only_reason="trial_expired")
    _ok(admin.post(f"/companies/{company}/extend-trial", {"days": 7}))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["read_only_reason"], sub["purge_after"]) == ("trialing", None, None)
    owner.ok(owner.post(ITEMS, {"name": "延長後的商品"}))
    for days in (0, 31, "7", True):
        assert error(admin.post(f"/companies/{company}/extend-trial", {"days": days})) == (
            422,
            "payload_invalid",
        )
    _set_sub(prod_engine, company, status="active")
    assert error(admin.post(f"/companies/{company}/extend-trial", {"days": 3})) == (
        409,
        "subscription_status",
    )
    assert error(admin.post(f"/companies/{uuid.uuid4()}/suspend", {"reason": "x"})) == (
        404,
        "company_missing",
    )


# --- 營運人員管理 ----------------------------------------------------------------------


def test_operator_invite_accept_and_disable(
    app_client: TestClient,
    prod_engine: Engine,
    fake_clock: FakeClock,
    outbox: list[dict[str, str]],
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    invited = _ok(admin.post("/operators", {"email": "New.Staff@Example.com", "role": "billing"}))
    assert invited["result"]["mail_sent"] is True
    assert invited["result"]["mail_hint"] is None
    [mail] = outbox
    assert mail["to"] == "new.staff@example.com"
    # 邀請信寫角色的白話名稱，用「你」
    assert "（角色：帳務）" in mail["body"]
    assert "billing" not in mail["body"]
    assert "你受邀成為" in mail["body"] and "如果你不認識" in mail["body"]
    assert "您" not in mail["body"] and "您" not in mail["subject"]
    token = re.search(r"/platform/accept-invite#token=([0-9a-f]{64})", mail["body"]).group(1)  # type: ignore[union-attr]
    assert "otpauth" not in mail["body"]
    [audited] = _audit(prod_engine, operators.INVITED)
    assert audited["detail"]["invite_id"] == invited["result"]["invite_id"]
    assert "staff" not in str(audited["detail"])

    stranger = TestClient(app_client.app, base_url=HTTPS)
    setup = _ok(stranger.post(f"{P}/auth/accept/setup", json={"token": token}, headers=ORIGIN))
    assert (setup["email"], setup["role"], setup["role_label"]) == (
        "new.staff@example.com",
        "billing",
        "帳務",
    )
    [secret] = parse_qs(urlsplit(setup["secret_uri"]).query)["secret"]
    staff = Operator(
        app_client, prod_engine, fake_clock, "new.staff@example.com", "billing", secret=secret
    )
    body = {"token": token, "password": OP_PASSWORD, "display_name": "陳大文"}
    res = stranger.post(f"{P}/auth/accept", json={**body, "totp": "000000"}, headers=ORIGIN)
    assert error(res) == (422, "totp_invalid")
    res = stranger.post(f"{P}/auth/accept", json={**body, "totp": staff.code()}, headers=ORIGIN)
    assert _ok(res) == {"email": "new.staff@example.com", "role": "billing"}
    # 接受之後邀請不再保留 TOTP 金鑰的副本
    [kept] = _rows(prod_engine, "SELECT totp_secret_enc FROM platform_invite")
    assert kept["totp_secret_enc"] == ""
    # 連結只能用一次
    res = stranger.post(f"{P}/auth/accept", json={**body, "totp": staff.code()}, headers=ORIGIN)
    assert error(res) == (410, "token_invalid")
    me = _ok(staff.login())
    assert (me["display_name"], me["role"]) == ("陳大文", "billing")

    listed = _ok(admin.get("/operators"))
    assert [o["email"] for o in listed["operators"]] == [
        "admin@example.com",
        "new.staff@example.com",
    ]
    assert listed["invites"] == []
    assert [o["role_label"] for o in listed["operators"]] == ["管理員", "帳務"]
    assert [r["value"] for r in listed["role_options"]] == ["operator", "billing", "admin"]
    assert error(admin.post("/operators", {"email": "new.staff@example.com", "role": "admin"})) == (
        409,
        "operator_exists",
    )

    # 停用：工作階段立即失效；最後一位 admin 不能停用
    staff_id = next(o["id"] for o in listed["operators"] if o["role"] == "billing")
    _ok(admin.post(f"/operators/{staff_id}/disable"))
    assert error(staff.get("/me")) == (401, "platform_auth_required")
    assert error(admin.post(f"/operators/{admin.id}/disable")) == (409, "last_admin")
    # 停用的人送出的邀請一併作廢：另一位 admin 邀請後被停用，連結失效
    second = _ok(admin.post("/operators", {"email": "second@example.com", "role": "admin"}))
    second_token = re.search(r"#token=([0-9a-f]{64})", outbox[-1]["body"]).group(1)  # type: ignore[union-attr]
    other = Operator(app_client, prod_engine, fake_clock, "deputy@example.com", "admin").ready()
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE platform_invite SET invited_by = :o WHERE id = :i"),
            {"o": other.id, "i": second["result"]["invite_id"]},
        )
    _ok(admin.post(f"/operators/{other.id}/disable"))
    res = stranger.post(f"{P}/auth/accept/setup", json={"token": second_token}, headers=ORIGIN)
    assert error(res) == (410, "token_invalid")
    assert error(admin.post(f"/operators/{staff_id}/disable")) == (409, "operator_disabled")


# --- 方案設定與平台健康 ------------------------------------------------------------------


def test_plans_admin(app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    listed = _ok(admin.get("/plans"))
    codes = [p["code"] for p in listed["plans"]]
    assert {"trial", "standard", "advanced"} <= set(codes)
    # 可以放進方案的模組與白話名稱（畫面照登）
    modules = {m["code"]: m["label"] for m in listed["modules"]}
    assert {"sales", "inventory"} <= set(modules)
    assert all(modules.values())

    created = admin.post(
        "/plans",
        {
            "code": "pro_plus",
            "name": "專業加強方案",
            "monthly_price": 3000,
            "yearly_price": 30000,
            "modules": ["sales", "inventory"],
            "seats": 20,
        },
    )
    assert _ok(created)["result"] == {"code": "pro_plus"}
    again = admin.post(
        "/plans",
        {"code": "pro_plus", "name": "重複", "monthly_price": 0, "yearly_price": 0, "modules": []},
    )
    assert error(again) == (409, "plan_exists")
    res = admin.write("PATCH", "/plans/pro_plus", {"monthly_price": 3200, "active": False})
    _ok(res)
    plan = next(p for p in _ok(admin.get("/plans"))["plans"] if p["code"] == "pro_plus")
    assert (plan["monthly_price"], plan["active"], plan["seats"]) == (3200, False, 20)
    [updated] = _audit(prod_engine, "plans.update")
    assert updated["detail"]["changes"] == {"monthly_price": [3000, 3200], "active": [True, False]}

    for body, code in (
        ({"modules": ["no_such_module"]}, "payload_invalid"),
        ({"code": "renamed"}, "payload_invalid"),
        ({"monthly_price": -1}, "payload_invalid"),
        ({"unknown_field": 1}, "payload_invalid"),
    ):
        assert error(admin.write("PATCH", "/plans/pro_plus", body)) == (422, code)
    assert error(admin.write("PATCH", "/plans/trial", {"active": False})) == (
        409,
        "plan_trial_required",
    )
    assert error(admin.write("PATCH", "/plans/missing", {"active": False})) == (
        404,
        "plan_missing",
    )


def test_health_has_only_aggregates(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    # 錯誤率是程序內的計數：先清掉前面測試留下的
    metrics.reset_for_tests()
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    owner.ready()
    owner.create_customer("好客商行")
    operator = Operator(app_client, prod_engine, fake_clock, "ops@example.com", "operator").ready()
    res = operator.get("/health")
    body = _ok(res)
    assert set(body) == {"jobs", "consumers", "restore_drill", "error_rate_5m"}
    # 還沒有任何還原演練：沒有項目，但有提醒（Task 18）
    drill = body["restore_drill"]
    assert (drill["status"], drill["items"]) == ("none", [])
    assert len(drill["warnings"]) == 1
    # 程序內最近 5 分鐘的 5xx 比例（Task 17）：前面的請求都沒有 5xx
    assert body["error_rate_5m"] == 0
    for job in body["jobs"]:
        assert set(job) == {"kind", "queued", "oldest_age_seconds"}
    names = {c["name"] for c in body["consumers"]}
    assert names, "應列出已登記的事件讀取方"
    for consumer in body["consumers"]:
        assert set(consumer) == {"name", "max_lag", "failures_24h"}
        assert consumer["max_lag"] >= 0
    assert "好客商行" not in res.text and "owner@example.com" not in res.text
    assert len(_audit(prod_engine, "health.get")) == 1


# --- 預設關閉、方法不符、停權期間的帳單與日期、邀請信上限、Origin ------------------------------


def test_no_allowlist_means_closed(make_prod_client: Callable[..., TestClient]) -> None:
    from loguru import logger

    errors: list[str] = []
    sink = logger.add(lambda m: errors.append(str(m)), level="ERROR", format="{message}")
    try:
        closed = _cloud(make_prod_client, platform={})
    finally:
        logger.remove(sink)
    assert any("APP__PLATFORM__ALLOWED_HOSTS" in e for e in errors)
    c = TestClient(closed.app, base_url=HTTPS)
    assert error(c.get(f"{P}/companies")) == (404, "not_found")
    assert error(c.post(f"{P}/auth/login", json={}, headers=ORIGIN)) == (404, "not_found")
    res = c.get(f"{P}/auth/login")
    assert error(res) == (404, "not_found") and "allow" not in res.headers


def test_wrong_method_from_rejected_host_is_404(
    make_prod_client: Callable[..., TestClient],
) -> None:
    hosts = _cloud(make_prod_client, platform={"allowed_hosts": ["ops.example.com"]})
    outside = TestClient(hosts.app, base_url="https://erp.example.com")
    for method, path in (
        ("GET", "/auth/login"),
        ("DELETE", f"/companies/{uuid.uuid4()}/plan"),
        ("PUT", "/plans/standard"),
    ):
        res = outside.request(method, f"{P}{path}")
        assert error(res) == (404, "not_found"), (method, path)
        assert "allow" not in res.headers
        # 回應照樣帶安全標頭
        assert "x-content-type-options" in res.headers
    inside = TestClient(hosts.app, base_url="https://ops.example.com")
    assert inside.get(f"{P}/auth/login").status_code == 405


def test_platform_origin_from_allowed_hosts(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine, fake_clock: FakeClock
) -> None:
    """公司端設定了 APP__ALLOWED_ORIGINS，平台網域的寫入照樣通過 Origin 檢查。"""
    seed_plans(prod_engine)
    app = _cloud(
        make_prod_client,
        allowed_origins=[SITE],
        platform={"allowed_hosts": ["ops.example.com"]},
    )
    admin = Operator(
        app,
        prod_engine,
        fake_clock,
        "admin@example.com",
        "admin",
        base_url="https://ops.example.com",
    )
    res = admin.client.post(
        f"{P}/auth/login",
        json={"email": admin.email, "password": OP_PASSWORD, "totp": admin.code()},
        headers={"Origin": "https://ops.example.com"},
    )
    assert res.status_code == 200, res.text
    other = admin.client.post(
        f"{P}/auth/login",
        json={"email": admin.email, "password": OP_PASSWORD, "totp": admin.code()},
        headers={"Origin": "https://evil.example.com"},
    )
    assert error(other) == (403, "origin_invalid")


def test_invite_mail_throttled_is_reported(
    app_client: TestClient,
    prod_engine: Engine,
    fake_clock: FakeClock,
    outbox: list[dict[str, str]],
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    results = [
        _ok(admin.post("/operators", {"email": "x@example.com", "role": "operator"}))["result"]
        for _ in range(6)
    ]
    assert [r["mail_sent"] for r in results] == [True] * 5 + [False]
    # 沒寄出時附上畫面照登的說明
    assert [r["mail_hint"] for r in results] == [None] * 5 + [operators.MAIL_THROTTLED_HINT]
    assert len(outbox) == 5


def test_unsuspend_applies_bills_paid_while_suspended(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    einv_operator: EinvUser,
    fake_clock: FakeClock,
) -> None:
    """審查 I-3 情境 A：停權期間付清的帳單在解除停權時補套用，公司恢復付費中。"""
    seed_plans(prod_engine)
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE billing_plan SET yearly_price = 12000, monthly_price = 1000 "
                "WHERE code IN ('standard', 'advanced')"
            )
        )
    cloud = _cloud(make_prod_client, billing={"operator_company_id": einv_operator.company_id})
    boss = ErpUser(cloud.app, prod_engine, "boss@example.com")
    company = boss.create_company("12345675", name="好客商行")
    _set_sub(prod_engine, company, status="read_only", read_only_reason="trial_expired")
    admin = Operator(cloud, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    _ok(admin.post(f"/companies/{company}/plan", STANDARD_YEARLY))
    assert run_due_once(prod_engine, _settings(cloud), kind=subscription.ISSUE_BILL) == 1
    [bill] = _ok(admin.get(f"/companies/{company}"))["bills"]

    _ok(admin.post(f"/companies/{company}/suspend", {"reason": "調查中"}))
    _ok(admin.post(f"/bills/{bill['id']}/mark-paid", {"payment_ref": "匯款"}))
    # 停權中付款：帳單已付，訂閱仍停權
    assert _sub(prod_engine, company)["status"] == "suspended"
    assert error(boss.post(ITEMS, {"name": "停權中"})) == (403, "read_only")

    _ok(admin.post(f"/companies/{company}/unsuspend"))
    sub = _sub(prod_engine, company)
    assert (sub["status"], sub["plan_code"], sub["read_only_reason"]) == (
        "active",
        "standard",
        None,
    )
    [done] = _audit(prod_engine, "companies.unsuspend")
    assert done["detail"]["applied_bills"] == [bill["id"]]
    boss.ok(boss.post(ITEMS, {"name": "解除後的商品"}))


def test_unsuspend_shifts_grace_and_purge_dates(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    """審查 I-3 情境 B：停權跨過刪除日也不會在解除後立刻被刪除；日期依停權天數順延。"""
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    company = owner.ready()
    purge = fake_clock.now + timedelta(days=10)
    until = fake_clock.now + timedelta(days=10)
    _set_sub(
        prod_engine,
        company,
        status="cancelled",
        read_only_reason="cancelled",
        read_only_until=until,
        purge_after=purge,
    )
    admin = Operator(app_client, prod_engine, fake_clock, "admin@example.com", "admin").ready()
    _ok(admin.post(f"/companies/{company}/suspend", {"reason": "調查中"}))
    started = _sub(prod_engine, company)["suspended_at"]
    fake_clock.advance(days=30)
    admin.ready()
    _ok(admin.post(f"/companies/{company}/unsuspend"))
    sub = _sub(prod_engine, company)
    shift = fake_clock.now - started
    assert (sub["status"], sub["read_only_reason"]) == ("cancelled", "cancelled")
    assert sub["purge_after"] == purge + shift
    assert sub["read_only_until"] == until + shift
    assert sub["purge_after"] > fake_clock.now
    assert sub["suspended_at"] is None

    # 逾期寬限的公司：寬限到期日也順延
    _set_sub(prod_engine, company, status="past_due", read_only_reason=None, purge_after=None)
    grace = fake_clock.now + timedelta(days=3)
    _set_sub(prod_engine, company, grace_ends_at=grace)
    _ok(admin.post(f"/companies/{company}/suspend", {"reason": "再查"}))
    started = _sub(prod_engine, company)["suspended_at"]
    fake_clock.advance(days=5)
    admin.ready()
    _ok(admin.post(f"/companies/{company}/unsuspend"))
    sub = _sub(prod_engine, company)
    assert sub["status"] == "past_due"
    assert sub["grace_ends_at"] == grace + (fake_clock.now - started)
