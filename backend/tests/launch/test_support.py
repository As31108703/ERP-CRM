"""支援授權與平台支援人員的唯讀身分（子專案 6 Task 12，細部設計 §5.5.7，preflight R-27）。

營運人員以自己的 https TestClient（同一個瀏覽器）登入平台、進入授權、在主網站兌換入口權杖，
之後帶 cookie `erpcrm_support`、`X-Support-Grant` 與 `X-Company-Id` 讀取。時間以 `fake_clock`
控制（`clock.utcnow`）。
"""

import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.auth import totp
from src.modules.platform_admin import auth, operators
from src.modules.support import identity, service
from src.platform import permissions
from tests.erp.helpers import SALES_ORDERS, SHIPMENTS, ErpUser
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser
from tests.prod_helpers import CLOUD_MAIL, CUSTOMERS, SITE, TAX_IDS, error

P = "/api/v1/platform"
HTTPS = "https://testserver"
ORIGIN = {"Origin": HTTPS}
OP_PASSWORD = "operator long password"
GRANTS = "/api/v1/company/support-grants"
AUDIT = "/api/v1/company/audit"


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


def _cloud(make: Callable[..., TestClient], **overrides: Any) -> TestClient:
    settings = {
        "deployment": "cloud",
        "mail": CLOUD_MAIL,
        "public_url": SITE,
        "platform": {"allowed_hosts": ["testserver"]},
    }
    return make(**(settings | overrides))


@pytest.fixture
def app_client(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return _cloud(make_prod_client)


def _settings(client: TestClient) -> Settings:
    return client.app.state.settings  # type: ignore[attr-defined]


class Operator:
    """營運人員的瀏覽器（https）：平台登入、進入授權、兌換入口與支援身分的讀取。"""

    def __init__(
        self,
        client: TestClient,
        engine: Engine,
        fake: FakeClock,
        email: str,
        role: str = "operator",
    ) -> None:
        self.client = TestClient(client.app, base_url=HTTPS)
        self.fake = fake
        self.secret = totp.new_secret()
        with Session(engine) as db:
            row = operators.insert_operator(
                db,
                email=email,
                name=f"支援{email[0]}",
                password=OP_PASSWORD,
                role=role,
                secret_enc=auth.encrypt_totp(_settings(client), self.secret),
                totp_last_step=None,
                now=fake.now,
            )
            db.commit()
            self.id = row.id
            self.name = row.display_name
        res = self.client.post(
            f"{P}/auth/login",
            json={
                "email": email,
                "password": OP_PASSWORD,
                "totp": pyotp.TOTP(self.secret, interval=30).at(fake.now),
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200, res.text
        self.csrf = res.json()["csrf"]
        self.grant: int | None = None
        self.company: str | None = None

    def enter(self, grant: int | str) -> httpx.Response:
        return self.client.post(
            f"{P}/support/grants/{grant}/enter",
            headers={**ORIGIN, "X-CSRF-Token": self.csrf},
        )

    def start(self, token: str) -> httpx.Response:
        return self.client.post(
            "/api/v1/support/session/start", json={"token": token}, headers=ORIGIN
        )

    def join(self, grant: int) -> dict[str, Any]:
        """進入授權並兌換入口：之後的讀取帶這個授權與公司。"""
        res = self.enter(grant)
        assert res.status_code == 200, res.text
        out = res.json()
        assert out["url"].startswith("/?support_token=")
        assert out["app_url"] == f"{SITE}{out['url']}"
        [token] = parse_qs(urlsplit(out["url"]).query)["support_token"]
        started = self.start(token)
        assert started.status_code == 200, started.text
        self.grant, self.company = grant, out["company_id"]
        return started.json()

    def get(
        self, path: str, *, grant: Any = None, company: Any = None, **params: Any
    ) -> httpx.Response:
        headers = {
            "X-Support-Grant": str(grant if grant is not None else self.grant),
            "X-Company-Id": str(company if company is not None else self.company),
        }
        return self.client.get(path, headers=headers, params=params)


def _ok(res: httpx.Response) -> Any:
    assert res.status_code == 200, res.text
    return res.json()


def _rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def _grant(owner: ErpUser, hours: int = 24, operator: Any = None) -> int:
    body: dict[str, Any] = {"hours": hours}
    if operator is not None:
        body["operator_id"] = str(operator)
    res = owner.post(GRANTS, body)
    assert res.status_code == 200, res.text
    return int(res.json()["result"])


def _shipment(owner: ErpUser) -> str:
    main = owner.main_warehouse()
    item = owner.item("茉莉綠茶", sale_price_minor=10000)
    customer = owner.create_customer("客戶甲")
    owner.stock(item, main, "10")
    so = owner.confirmed_order(customer, [{"item_id": item, "qty": "3"}])
    return owner.create_doc(SHIPMENTS, {"source_kind": "sal_order", "source_id": so})


def _viewed(engine: Engine, company: str) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT * FROM audit_log WHERE company_id = :c AND event = 'support.viewed' ORDER BY id",
        c=company,
    )


@pytest.fixture
def owner(app_client: TestClient, prod_engine: Engine) -> LaunchUser:
    return LaunchUser(app_client.app, prod_engine, "owner@example.com")


# --- 授權必須有效 ----------------------------------------------------------------------------


def test_support_access_requires_live_grant(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    company = owner.ready()
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    other_op = Operator(app_client, prod_engine, fake_clock, "b@example.com")

    # 沒有授權：沒有支援工作階段，也進不去
    res = op.get(SHIPMENTS, grant=1, company=company)
    assert error(res) == (404, "support_grant_missing")
    assert error(op.enter(1)) == (404, "support_grant_missing")
    assert error(op.enter("abc")) == (404, "support_grant_missing")
    [failed] = _rows(
        prod_engine,
        "SELECT detail FROM platform_audit_log WHERE action = :a",
        a=identity.ENTER_FAILED,
    )[:1]
    assert failed["detail"] == {"code": "support_grant_missing"}

    grant = _grant(owner, hours=1)
    # 平台後台列出可以進入的授權
    listed = _ok(op.client.get(f"{P}/support/grants"))
    assert listed == [
        {
            "id": grant,
            "company_id": company,
            "company_name": "甲公司",
            "expires_at": listed[0]["expires_at"],
        }
    ]
    started = op.join(grant)
    assert (started["grant_id"], started["company_id"]) == (grant, company)
    assert _ok(op.get(SHIPMENTS))["items"] == []

    # 入口權杖只能用一次
    res = op.enter(grant)
    [token] = parse_qs(urlsplit(res.json()["url"]).query)["support_token"]
    assert op.start(token).status_code == 200
    assert error(op.start(token)) == (410, "token_invalid")
    # 超過 60 秒的入口失效
    res = op.enter(grant)
    [late] = parse_qs(urlsplit(res.json()["url"]).query)["support_token"]
    fake_clock.advance(seconds=61)
    assert error(op.start(late)) == (410, "token_invalid")

    # 平台 cookie 本身不能讀公司資料；支援 cookie 沒有標頭時也不是任何身分
    assert error(op.client.get(SHIPMENTS, headers={"X-Company-Id": company})) == (
        401,
        "auth_required",
    )
    # 支援身分沒有 `/auth/me` 與公司清單，改用 `/support/session`
    assert op.client.get("/api/v1/auth/me").status_code == 401
    session = _ok(op.client.get("/api/v1/support/session"))
    assert session["company_id"] == company and session["operator_name"] == op.name
    assert session["permissions"] == sorted(
        permissions.permissions_of(frozenset({permissions.PLATFORM_SUPPORT}))
    )
    view = _ok(op.get("/api/v1/workspace/view"))
    assert view["roles"] == ["platform_support"] and view["csrf"] == ""

    # 別家公司：授權屬於 A，X-Company-Id 是 B；B 的授權配上 A 的工作階段
    boss = ErpUser(app_client.app, prod_engine, "boss@example.com")
    other = boss.ready(tax_id=TAX_IDS[1])
    other_grant = _grant(boss)
    assert error(op.get(SHIPMENTS, company=other)) == (404, "support_grant_missing")
    assert error(op.get(SHIPMENTS, grant=other_grant, company=other)) == (
        404,
        "support_grant_missing",
    )
    assert error(op.get(SHIPMENTS, grant=other_grant)) == (404, "support_grant_missing")

    # 指定給另一位營運人員：不在清單、進不去
    assigned = _grant(owner, operator=other_op.id)
    assert [g["id"] for g in _ok(op.client.get(f"{P}/support/grants"))] == [grant, other_grant]
    assert assigned in [g["id"] for g in _ok(other_op.client.get(f"{P}/support/grants"))]
    assert error(op.enter(assigned)) == (404, "support_grant_missing")
    assert error(op.get(SHIPMENTS, grant=assigned)) == (404, "support_grant_missing")
    other_op.join(assigned)
    assert other_op.get(SHIPMENTS).status_code == 200

    # 指定的營運人員必須存在、有支援能力
    billing = Operator(app_client, prod_engine, fake_clock, "c@example.com", role="billing")
    for bad in (billing.id, uuid.uuid4(), "not-a-uuid"):
        res = owner.post(GRANTS, {"hours": 1, "operator_id": str(bad)})
        assert error(res) == (422, "operator_invalid")
    for hours in (2, "24", True, None):
        assert error(owner.post(GRANTS, {"hours": hours})) == (422, "hours_invalid")

    # 撤銷：立刻 404
    res = owner.post(f"{GRANTS}/{assigned}/revoke", {})
    assert res.status_code == 200, res.text
    assert error(other_op.get(SHIPMENTS)) == (404, "support_grant_missing")
    assert error(owner.post(f"{GRANTS}/{assigned}/revoke", {})) == (409, "support_grant_closed")
    assert error(boss.post(f"{GRANTS}/{grant}/revoke", {})) == (404, "support_grant_missing")

    # 到期：建立後 1 小時 404（前面已過了 61 秒；每 30 分鐘內有讀取，不會閒置失效）
    fake_clock.advance(minutes=29)
    assert op.get(SHIPMENTS).status_code == 200
    fake_clock.advance(minutes=29)
    assert op.get(SHIPMENTS).status_code == 200
    fake_clock.advance(minutes=1)
    assert error(op.get(SHIPMENTS)) == (404, "support_grant_missing")
    # 營運人員重新登入後也進不去
    op2 = Operator(app_client, prod_engine, fake_clock, "e@example.com")
    assert error(op2.enter(grant)) == (404, "support_grant_missing")
    assert grant not in [g["id"] for g in _ok(op2.client.get(f"{P}/support/grants"))]
    owner.login()
    statuses = {g["id"]: g["status"] for g in _ok(owner.get(GRANTS))["grants"]}
    assert statuses[grant] == "expired" and statuses[assigned] == "revoked"


def test_support_session_ends_with_operator(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    owner.ready()
    grant = _grant(owner)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)
    assert op.get(SHIPMENTS).status_code == 200
    # 閒置 30 分鐘失效
    fake_clock.advance(minutes=31)
    assert error(op.get(SHIPMENTS)) == (404, "support_grant_missing")

    # 平台登出：支援工作階段一併結束
    op2 = Operator(app_client, prod_engine, fake_clock, "b@example.com")
    op2.join(grant)
    res = op2.client.post(f"{P}/auth/logout", headers={**ORIGIN, "X-CSRF-Token": op2.csrf})
    assert res.status_code == 200
    assert error(op2.get(SHIPMENTS)) == (404, "support_grant_missing")

    # 營運人員被停用：立刻 404（每個請求都檢查）
    op3 = Operator(app_client, prod_engine, fake_clock, "c@example.com")
    op3.join(grant)
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE platform_operator SET disabled_at = now() WHERE id = :id"), {"id": op3.id}
        )
    assert error(op3.get(SHIPMENTS)) == (404, "support_grant_missing")

    # 結束支援：cookie 清除、工作階段刪除
    op4 = Operator(app_client, prod_engine, fake_clock, "d@example.com")
    op4.join(grant)
    res = op4.client.post("/api/v1/support/session/end", headers=ORIGIN)
    assert res.status_code == 200
    assert error(op4.get(SHIPMENTS)) == (404, "support_grant_missing")
    assert op4.client.get("/api/v1/support/session").status_code == 404


# --- 每一次查看都記錄 ---------------------------------------------------------------------------


def test_every_support_read_audited(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    company = owner.ready()
    shipment = _shipment(owner)
    doc_no = owner.doc(SHIPMENTS, shipment)["doc_no"]
    grant = _grant(owner)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)
    assert _viewed(prod_engine, company) == []

    listed = _ok(op.get(SHIPMENTS, q=doc_no))
    assert [r["id"] for r in listed["items"]] == [shipment]
    detail = _ok(op.get(f"{SHIPMENTS}/{shipment}"))
    # 沒有任何能執行的動作
    assert detail["next_action"] is None and detail["secondary_actions"] == []

    first, second = _viewed(prod_engine, company)
    for row in (first, second):
        assert row["actor_kind"] == "platform_operator"
        assert row["platform_operator_id"] == op.id
        assert row["support_grant_id"] == grant
        assert row["account_id"] is None
    assert (first["target_kind"], first["target_id"]) == ("shipment", None)
    assert first["changes"] == {"route": SHIPMENTS, "grant_id": grant}
    assert (second["target_kind"], second["target_id"]) == ("shipment", shipment)
    assert second["changes"] == {
        "route": f"{SHIPMENTS}/{{doc_id}}",
        "grant_id": grant,
        "doc_no": doc_no,
    }
    # 不記查詢字串與回應內容
    assert all("?" not in r["changes"]["route"] for r in (first, second))
    # 平台稽核也各一筆
    platform = _rows(
        prod_engine,
        "SELECT company_id, operator_id, detail FROM platform_audit_log WHERE action = :a "
        "ORDER BY id",
        a=identity.VIEWED,
    )
    assert [(p["company_id"], p["operator_id"]) for p in platform] == [
        (uuid.UUID(company), op.id)
    ] * 2
    assert platform[1]["detail"] == {
        "grant_id": grant,
        "route": f"{SHIPMENTS}/{{doc_id}}",
        "target_kind": "shipment",
        "target_id": shipment,
    }

    # 老闆在稽核紀錄看到是誰、依哪一個授權、看了什麼
    items = _ok(owner.get(f"{AUDIT}?event=support.viewed"))["items"]
    assert len(items) == 2
    top = items[0]
    assert top["platform_operator"] == {"id": str(op.id), "display_name": op.name}
    assert top["support_grant_id"] == grant
    assert (top["actor"], top["actor_kind"]) == (None, "platform_operator")
    assert (top["target_label"], top["changes"]["doc_no"]) == ("出貨單", doc_no)
    assert top["event_label"] == "平台支援人員查看"
    # 其他身分的列沒有這兩個值
    created = _ok(owner.get(f"{AUDIT}?event=support_grant.create"))["items"]
    assert created[0]["platform_operator"] is None and created[0]["support_grant_id"] is None
    assert created[0]["event_label"] == "允許平台支援人員查看"

    # 被拒絕的讀取不算查看，但公司與平台的稽核都記下（老闆看得到支援人員試過什麼）
    assert error(op.get(AUDIT)) == (403, "permission_denied")
    assert error(op.get("/api/v1/migration/templates/item.xlsx")) == (403, "support_read_only")
    assert len(_viewed(prod_engine, company)) == 2
    denied = _rows(
        prod_engine, "SELECT detail FROM platform_audit_log WHERE action = :a", a=identity.DENIED
    )
    assert [d["detail"]["code"] for d in denied] == ["permission_denied", "support_read_only"]
    rows = _rows(
        prod_engine,
        "SELECT * FROM audit_log WHERE company_id = :c AND event = :e ORDER BY id",
        c=company,
        e=identity.DENIED,
    )
    assert [(r["actor_kind"], r["platform_operator_id"], r["support_grant_id"]) for r in rows] == [
        ("platform_operator", op.id, grant)
    ] * 2
    assert rows[0]["changes"] == {"route": AUDIT, "grant_id": grant, "code": "permission_denied"}
    owner.login()
    shown = _ok(owner.get(f"{AUDIT}?event={identity.DENIED}"))["items"]
    assert shown[0]["event_label"] == "平台支援人員查看被拒絕"
    assert shown[0]["platform_operator"]["display_name"] == op.name


def test_support_rate_is_per_grant(
    app_client: TestClient,
    prod_engine: Engine,
    owner: LaunchUser,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """速率以授權計：換一個工作階段、換一位營運人員都共用同一個計數。"""
    company = owner.ready()
    grant = _grant(owner)
    monkeypatch.setattr(identity, "RATE_PER_GRANT", 3)
    first = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    second = Operator(app_client, prod_engine, fake_clock, "b@example.com")
    first.join(grant)
    second.join(grant)
    assert first.get(SHIPMENTS).status_code == 200
    assert second.get(SHIPMENTS).status_code == 200
    first.join(grant)  # 新的工作階段
    assert first.get(SHIPMENTS).status_code == 200
    res = second.get(SHIPMENTS)
    assert error(res) == (429, "rate_limit")
    assert error(first.get(SHIPMENTS)) == (429, "rate_limit")
    # 超過上限的請求不計數、不寫稽核
    assert len(_viewed(prod_engine, company)) == 3
    fake_clock.advance(seconds=61)
    assert second.get(SHIPMENTS).status_code == 200


# --- 寫入一律拒絕 -----------------------------------------------------------------------------


def test_support_writes_rejected(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    company = owner.ready()
    shipment = _shipment(owner)
    grant = _grant(owner)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)

    def count() -> int:
        return _rows(prod_engine, "SELECT count(*) AS n FROM crm_record")[0]["n"]

    before = count()
    headers = {
        **ORIGIN,
        "X-Support-Grant": str(grant),
        "X-Company-Id": company,
        "Idempotency-Key": uuid.uuid4().hex,
    }
    res = op.client.post(CUSTOMERS, json={"name": "支援人員新增"}, headers=headers)
    assert error(res) == (403, "support_read_only")
    assert res.json()["error"]["message"] == "平台支援人員只能查看，不能修改資料"
    assert count() == before
    # 各種寫入：修改、狀態轉換、上傳、建立授權、帳號路由、company_read 的 POST
    for method, path in (
        ("PATCH", f"{SHIPMENTS}/{shipment}"),
        ("POST", f"{SHIPMENTS}/{shipment}/post"),
        ("POST", SALES_ORDERS),
        ("POST", "/api/v1/imports/sales.store_sales/upload"),
        ("POST", GRANTS),
        ("POST", f"{GRANTS}/{grant}/revoke"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/einvoice/verify"),
        ("POST", "/api/v1/company/export"),
        ("DELETE", CUSTOMERS),
    ):
        res = op.client.request(method, path, json={}, headers=headers)
        assert error(res) == (403, "support_read_only"), (method, path)
    # Origin 檢查在前
    res = op.client.post(CUSTOMERS, json={}, headers={**headers, "Origin": "https://evil.test"})
    assert error(res) == (403, "origin_invalid")
    # 不帶標頭：支援 cookie 不是任何寫入身分
    res = op.client.post(CUSTOMERS, json={"name": "x"}, headers={**ORIGIN, "X-Company-Id": company})
    assert error(res) == (401, "auth_required")
    assert count() == before
    # 管線本身也擋（不經過入口檢查的呼叫）
    with pytest.raises(Exception) as caught:
        from starlette.requests import Request

        from src.platform import pipeline

        scope = {
            "type": "http",
            "method": "POST",
            "path": CUSTOMERS,
            "headers": [
                (b"x-support-grant", b"1"),
                (b"origin", HTTPS.encode()),
                (b"host", b"testserver"),
            ],
            "scheme": "https",
            "server": ("testserver", 443),
            "app": app_client.app,
        }
        pipeline.reject_support_write(Request(scope), _settings(app_client))
    assert getattr(caught.value, "code", None) == "support_read_only"

    # 下載與匯出：檔案回應一律 403，不送出內容
    res = op.get("/api/v1/migration/templates/item.xlsx")
    assert error(res) == (403, "support_read_only")
    assert "content-disposition" not in res.headers
    # 公司的匯出包、成員管理等管理權限一律沒有
    assert error(op.get("/api/v1/company/exports")) == (403, "permission_denied")
    assert error(op.get(GRANTS)) == (403, "permission_denied")
    assert len(_viewed(prod_engine, company)) == 0


def test_support_no_audit_read(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    owner.ready()
    grant = _grant(owner)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)
    assert error(op.get(AUDIT)) == (403, "permission_denied")

    # 權限由權限表機械推得：只有 `:read`，沒有 audit:read；不是可指派的角色
    support = permissions.permissions_of(frozenset({permissions.PLATFORM_SUPPORT}))
    assert "audit:read" not in support and "company:read" in support
    assert all(p.endswith(":read") for p in support)
    expected = {p for p in permissions.known_permissions() if p.endswith(":read")} - {"audit:read"}
    assert support == expected
    for deployment in ("cloud", "self_hosted"):
        assert permissions.PLATFORM_SUPPORT not in permissions.assignable_roles(deployment)
    res = owner.patch(
        f"/api/v1/company/members/{owner.account_id}", {"roles": ["platform_support"]}
    )
    assert res.status_code in (409, 422), res.text


def test_revoke_during_inflight_read_no_deadlock(
    app_client: TestClient,
    prod_engine: Engine,
    owner: LaunchUser,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支援讀取與撤銷同時進行：兩者都先鎖授權列、再鎖支援工作階段列，撤銷等讀取提交，
    不會互相鎖死（死結會被轉成 429）；撤銷提交之後的讀取一律 404。"""
    owner.ready()
    grant = _grant(owner)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)
    paused, release = threading.Event(), threading.Event()
    original = identity.resolve

    def held(*args: Any, **kwargs: Any) -> Any:
        # 讀取已經鎖住授權列、還沒鎖工作階段列：在這裡停住，讓撤銷進來
        if not paused.is_set():
            paused.set()
            assert release.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(identity, "resolve", held)
    results: dict[str, httpx.Response] = {}

    def read() -> None:
        results["read"] = op.get(SHIPMENTS)

    def revoke() -> None:
        results["revoke"] = owner.post(f"{GRANTS}/{grant}/revoke", {})

    reader = threading.Thread(target=read)
    reader.start()
    assert paused.wait(30)
    revoker = threading.Thread(target=revoke)
    revoker.start()
    # 等撤銷真的卡在鎖上（以 Event 的逾時當計時器，最多 30 秒）
    blocked = threading.Event()
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(600):
        with prod_engine.connect() as conn:
            if conn.execute(waiting).scalar():
                break
        blocked.wait(0.05)
    else:
        pytest.fail("撤銷沒有等授權列的鎖")
    release.set()
    reader.join(30)
    revoker.join(30)
    assert not reader.is_alive() and not revoker.is_alive()
    # 讀取在撤銷之前通過檢查：照常回應；撤銷等它提交後成功，兩邊都不是 429
    assert results["read"].status_code == 200, results["read"].text
    assert results["revoke"].status_code == 200, results["revoke"].text
    assert error(op.get(SHIPMENTS)) == (404, "support_grant_missing")


# --- 通知信與到期 ----------------------------------------------------------------------------


def test_grant_lifecycle_mails(
    app_client: TestClient,
    prod_engine: Engine,
    owner: LaunchUser,
    fake_clock: FakeClock,
    outbox: list[dict[str, str]],
) -> None:
    owner.ready()
    settings = _settings(app_client)
    outbox.clear()
    grant = _grant(owner, hours=24)
    [created] = outbox
    assert created["to"] == "owner@example.com"
    assert "已允許平台支援人員查看公司資料" in created["subject"]
    assert f"#{grant}" in created["body"]
    assert service.EXPLAIN.format(hours=24) in created["body"]
    # 說明句講清楚支援人員看得到成本與會計資料（M-1）
    assert "成本" in service.EXPLAIN and "會計" in service.EXPLAIN
    [job] = _rows(
        prod_engine, "SELECT run_after, payload FROM bg_job WHERE kind = :k", k=service.EXPIRED_KIND
    )
    assert job["payload"] == {"grant_id": grant}
    # 一個已兌換的工作階段與一個沒有兌換的入口
    early = Operator(app_client, prod_engine, fake_clock, "z@example.com")
    early.join(grant)
    assert early.enter(grant).status_code == 200
    sessions = "SELECT count(*) AS n FROM support_session WHERE grant_id = :g"
    assert _rows(prod_engine, sessions, g=grant)[0]["n"] == 2
    # 到期前不執行
    assert run_due_once(prod_engine, settings, service.EXPIRED_KIND) == 0
    fake_clock.advance(hours=24, seconds=1)
    assert run_due_once(prod_engine, settings, service.EXPIRED_KIND) == 1
    # 到期工作刪除依這個授權的所有支援工作階段
    assert _rows(prod_engine, sessions, g=grant)[0]["n"] == 0
    expired = outbox[1]
    assert "支援授權已到期" in expired["subject"] and f"#{grant}" in expired["body"]

    # 撤銷：寄撤銷信、支援人員立刻 404；到期工作不再寄（老闆的工作階段已過期，重新登入）
    owner.login()
    second = _grant(owner, hours=1)
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(second)
    assert op.get(SHIPMENTS).status_code == 200
    outbox.clear()
    assert owner.post(f"{GRANTS}/{second}/revoke", {}).status_code == 200
    [revoked] = outbox
    assert "支援授權已撤銷" in revoked["subject"]
    assert error(op.get(SHIPMENTS)) == (404, "support_grant_missing")
    assert _rows(prod_engine, "SELECT count(*) AS n FROM support_session")[0]["n"] == 0
    fake_clock.advance(hours=2)
    assert run_due_once(prod_engine, settings, service.EXPIRED_KIND) == 1
    assert len(outbox) == 1


def test_grant_allowed_while_read_only(
    app_client: TestClient, prod_engine: Engine, owner: LaunchUser, fake_clock: FakeClock
) -> None:
    owner.ready()
    owner.set_limits(write_allowed=False, read_only_reason="trial_expired")
    assert error(owner.post(CUSTOMERS, {"name": "新客戶"})) == (403, "read_only")
    grant = _grant(owner, hours=72)
    view = _ok(owner.get(GRANTS))
    assert view["explain"] == service.EXPLAIN
    assert [o["value"] for o in view["hours_options"]] == [1, 24, 72]
    assert view["hours_options"][2]["explain"] == service.EXPLAIN.format(hours=72)
    [row] = view["grants"]
    assert (row["id"], row["hours"], row["status"], row["operator_name"]) == (
        grant,
        72,
        "active",
        None,
    )
    # 唯讀公司的支援人員照樣可以查看
    op = Operator(app_client, prod_engine, fake_clock, "a@example.com")
    op.join(grant)
    assert op.get(SHIPMENTS).status_code == 200
    assert owner.post(f"{GRANTS}/{grant}/revoke", {}).status_code == 200


# --- 只在雲端正式模式 --------------------------------------------------------------------------


def test_support_only_in_cloud(make_prod_client: Callable[..., TestClient]) -> None:
    client = make_prod_client(deployment="self_hosted")
    assert client.get(GRANTS).status_code == 404
    assert client.post("/api/v1/support/session/start", json={}).status_code == 404
    res = client.get(SHIPMENTS, headers={"X-Support-Grant": "1", "X-Company-Id": str(uuid.uuid4())})
    assert error(res) == (404, "support_grant_missing")


# --- 入口權杖不進存取日誌（nginx） ------------------------------------------------------------

NGINX = Path(__file__).resolve().parents[3] / "frontend" / "nginx.conf"


def _nginx_map(conf: str, variable: str) -> Callable[[str], str]:
    """nginx `map … $variable` 的正規表示式規則（依序，第一個符合的生效），換成 Python 語法。"""
    match = re.search(r"map \S+ \$" + variable + r" \{(.*?)\n\}", conf, re.DOTALL)
    assert match is not None, variable
    rules = re.findall(r'"~(.+?)" "(.+?)";', match.group(1))
    assert rules

    def apply(value: str) -> str:
        for pattern, replacement in rules:
            found = re.match(pattern.replace("(?<", "(?P<"), value)
            if found is not None:
                return re.sub(r"\$\{(\w+)\}", lambda g: found.group(g.group(1)), replacement)
        return value

    return apply


def test_support_token_not_logged_by_nginx() -> None:
    conf = NGINX.read_text(encoding="utf-8")
    request_uri = _nginx_map(conf, "log_request_uri")
    referer = _nginx_map(conf, "log_referer")
    token = "ab" * 32
    for raw, masked in (
        (f"/?support_token={token}", "/?support_token=***"),
        (f"/?support_token={token}&x=1", "/?support_token=***&x=1"),
        (f"/index.html?a=1&support_token={token}", "/index.html?a=1&support_token=***"),
    ):
        assert request_uri(raw) == masked
        assert referer(f"https://app.example{raw}") == f"https://app.example{masked}"
    # 既有的遮蔽照舊，其他網址不變
    assert request_uri("/api/hooks/ecpay/abc?x=1") == "/api/hooks/ecpay/***?x=1"
    assert request_uri("/?a=support_token") == "/?a=support_token"
    # 日誌格式記遮蔽後的 Referer；SPA 頁面不送 Referer
    [log_format] = re.findall(r"log_format masked_hooks (.*?);", conf, re.DOTALL)
    assert "$log_referer" in log_format and "$http_referer" not in log_format
    spa = re.search(r"location / \{(.*?)\n    \}", conf, re.DOTALL)
    assert spa is not None
    assert 'add_header Referrer-Policy "no-referrer" always;' in spa.group(1)
