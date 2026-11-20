"""正式模式的命令管線：公司範圍、權限、冪等收據、序號、速率與筆數上限。"""

import uuid

import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.modules.auth import service as auth_service
from src.modules.crm.entity import CrmRecordRow
from src.platform import commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from tests.prod_helpers import (
    CLOUD_MAIL,
    COMPANY,
    CUSTOMERS,
    ORIGIN,
    SITE,
    TAX_IDS,
    VIEW,
    User,
    error,
)
from tests.test_company import join


def _audit_router() -> APIRouter:
    """稽核紀錄的讀取路由在 Task 6 才加入；這裡以同一個讀取依賴模擬 `audit:read`。"""
    router = APIRouter(prefix="/api/v1/_test")

    @router.get("/audit")
    def audit(ctx: CommandContext = Depends(company_read("audit:read"))) -> dict[str, object]:
        return {"roles": sorted(ctx.roles)}

    def _echo(ctx: CommandContext, _body: dict) -> str:
        return str(ctx.workspace_id)

    @router.post("/echo-company")
    def echo(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action="test.company_echo", handler=_echo)

    return router


@pytest.fixture
def make_app(make_prod_client):
    """雲端正式模式的 app；`/_test/*` 的命令在 fixture 內登記到命令表（未登記的命令一律 404）。"""
    commands.register("test", Command("test.company_echo", "crm:write", "system"))

    def factory(**overrides):
        client = make_prod_client(
            **({"deployment": "cloud", "mail": CLOUD_MAIL, "public_url": SITE} | overrides)
        )
        client.app.include_router(_audit_router())
        return client.app

    yield factory
    commands._COMMANDS.pop("test.company_echo", None)


@pytest.fixture
def app(make_app):
    return make_app()


def _two_companies(app, engine) -> tuple[User, User]:
    a = User(app, engine, "a@example.com")
    a.create_company(TAX_IDS[0], name="甲")
    b = User(app, engine, "b@example.com")
    b.create_company(TAX_IDS[1], name="乙")
    return a, b


# --- 管線順序 ------------------------------------------------------------------------


def test_identity_check_order(app, prod_engine: Engine):
    """可用性 → 帳號 → 速率 → Origin＋CSRF → X-Company-Id。"""
    anon = TestClient(app, base_url="http://testserver")
    # 未登入：不論有沒有 Origin 都是 401
    assert error(anon.post(CUSTOMERS, json={})) == (401, "auth_required")
    assert error(anon.post(CUSTOMERS, json={}, headers={"Origin": ORIGIN})) == (
        401,
        "auth_required",
    )
    # 關閉的命令在任何身分檢查之前就是 404
    assert error(anon.post("/api/v1/crm/cases", json={})) == (404, "not_available_in_production")
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    # 已登入：Origin 與 CSRF 在公司之前檢查
    res = a.client.post(CUSTOMERS, json={"name": "甲"}, headers={"X-Company-Id": a.company_id})
    assert error(res) == (403, "origin_invalid")
    res = a.client.post(
        CUSTOMERS, json={"name": "甲"}, headers={"Origin": ORIGIN, "X-Company-Id": "x"}
    )
    assert error(res) == (403, "csrf_invalid")
    # 不會建立模擬模式的 session
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM workspace_session")).scalar_one() == 0


def test_company_header_required_and_checked(app, prod_engine: Engine):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    for company in (None, "", "not-a-uuid", "1234"):
        assert error(a.post(CUSTOMERS, {"name": "甲"}, company=company)) == (
            422,
            "company_required",
        )
        assert error(a.get(VIEW, company=company)) == (422, "company_required")
    # 不存在的公司與沒有權限的公司相同：404，不透露公司是否存在
    assert error(a.post(CUSTOMERS, {"name": "甲"}, company=uuid.uuid4())) == (
        404,
        "company_missing",
    )
    assert error(a.get(VIEW, company=uuid.uuid4())) == (404, "company_missing")


def test_cross_company_read_write_hidden(app, prod_engine: Engine):
    a, b = _two_companies(app, prod_engine)
    b_customer = b.create_customer("乙的客戶")
    # A 帶 B 的公司 id
    assert error(a.get(VIEW, company=b.company_id)) == (404, "company_missing")
    assert error(a.get(COMPANY, company=b.company_id)) == (404, "company_missing")
    assert error(a.get(f"{COMPANY}/members", company=b.company_id)) == (404, "company_missing")
    assert error(a.post(CUSTOMERS, {"name": "x"}, company=b.company_id)) == (404, "company_missing")
    assert error(a.patch(COMPANY, {"name": "x"}, company=b.company_id)) == (404, "company_missing")
    # A 在自己的公司修改 B 的客戶（帶 If-Match-Record，Task 5）：視為不存在
    res = a.patch(f"{CUSTOMERS}/{b_customer}", {"name": "改"}, record_version=1)
    assert error(res) == (404, "record_missing")
    with prod_engine.connect() as conn:
        name = conn.execute(
            text("SELECT name FROM crm_record WHERE id = :id"), {"id": b_customer}
        ).scalar_one()
        b_seq = conn.execute(
            text("SELECT seq FROM workspace WHERE id = :id"), {"id": b.company_id}
        ).scalar_one()
    assert name == "乙的客戶"
    assert b_seq == 1


def test_permission_matrix(app, prod_engine: Engine, outbox: list):
    owner = User(app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    sales = User(app, prod_engine, "sales@example.com")
    join(owner, sales, outbox, ["sales"])
    # crm:write 可以
    customer = sales.create_customer()
    res = sales.patch(f"{CUSTOMERS}/{customer}", {"name": "改名"}, record_version=1)
    assert res.status_code == 200, res.text
    # company:manage_members 不行
    res = sales.post(f"{COMPANY}/members/invite", {"email": "x@example.com", "roles": ["sales"]})
    assert error(res) == (403, "permission_denied")
    res = sales.patch(f"{COMPANY}/members/{owner.account_id}", {"roles": ["sales"]})
    assert error(res) == (403, "permission_denied")
    # audit:read 不行，owner 可以
    assert error(sales.get("/api/v1/_test/audit")) == (403, "permission_denied")
    assert owner.get("/api/v1/_test/audit").json() == {"roles": ["owner"]}
    # 讀取 company:read 可以
    assert sales.get(f"{COMPANY}/members").status_code == 200
    view = sales.view()
    assert "crm:write" in view["permissions"]
    assert "company:manage_members" not in view["permissions"]


def test_role_permissions_table():
    """細部設計 §5.5 的表格（子專案 2 §5.14 的列另由 tests/erp/test_modes.py 檢查；
    子專案 3 的會計權限另由 tests/erp/accounting/test_module.py 檢查；子專案 4 的電子發票權限
    另由 tests/erp/einvoice/test_module.py 檢查；子專案 5 的通路、物流與開發者權限另由
    tests/erp/channels/test_module.py 檢查；子專案 6 的搬遷權限另由
    tests/launch/test_migration_fields.py 檢查；方案與帳單、完整資料匯出與支援授權另由
    tests/launch/test_billing_subscription.py 檢查；系統授權另由 tests/launch/test_license.py
    檢查）。"""
    sp2 = frozenset(
        p
        for p in permissions.known_permissions()
        if p.split(":", 1)[0]
        in {"inventory", "purchasing", "sales", "retail", "manufacturing", "cost"}
        | {"accounting", "arap", "expense", "recon", "vat"}
        | {"einvoice"}
        | {"channels", "logistics", "developer"}
        | {"migration", "billing", "support", "license"}
        or p == "company:export"
    )
    table = {r: perms - sp2 for r, perms in permissions.ROLE_PERMISSIONS.items()}
    assert set(table) == {"owner", "accountant", "sales", "warehouse", "bookkeeper"}
    assert table["owner"] == {
        "crm:read",
        "crm:write",
        "company:read",
        "company:manage",
        "company:manage_members",
        "company:manage_engagements",
        "audit:read",
        "guide:write",
        "privacy:manage",  # SP6 Task 20
    }
    assert table["accountant"] == {
        "crm:read",
        "crm:write",
        "company:read",
        "company:manage_engagements",
        "audit:read",
        "guide:write",
        "privacy:manage",  # SP6 Task 20
    }
    assert table["sales"] == {"crm:read", "crm:write", "company:read", "guide:write"}
    assert table["warehouse"] == {"crm:read", "company:read", "guide:write"}
    assert table["bookkeeper"] == {"crm:read", "company:read", "audit:read"}


def test_warehouse_cannot_write_crm(app, prod_engine: Engine, outbox: list):
    owner = User(app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    keeper = User(app, prod_engine, "w@example.com")
    join(owner, keeper, outbox, ["warehouse"])
    assert error(keeper.post(CUSTOMERS, {"name": "甲"})) == (403, "permission_denied")
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM crm_record")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM receipt")).scalar_one() == 1  # 邀請


# --- 冪等收據與序號 --------------------------------------------------------------------


def test_idempotency_key_scoped_by_company(app, prod_engine: Engine):
    x = User(app, prod_engine, "x@example.com")
    company_x = x.create_company(TAX_IDS[0], name="X")
    company_y = x.create_company(TAX_IDS[1], name="Y")
    key = uuid.uuid4().hex
    first = x.post(CUSTOMERS, {"name": "客戶"}, company=company_x, key=key)
    assert first.status_code == 200, first.text
    assert first.json()["replayed"] is False
    # 同一把 key 在公司 Y：不回放 X 的收據，在 Y 建立新的客戶
    in_y = x.post(CUSTOMERS, {"name": "客戶"}, company=company_y, key=key)
    assert in_y.status_code == 200, in_y.text
    assert in_y.json()["replayed"] is False
    assert in_y.json()["result"] != first.json()["result"]
    # 在 X 重送：回放原本的收據
    again = x.post(CUSTOMERS, {"name": "客戶"}, company=company_x, key=key)
    assert again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]
    assert again.json()["receipt"] == first.json()["receipt"]
    # 相同的 key 不同的內容
    res = x.post(CUSTOMERS, {"name": "別的"}, company=company_x, key=key)
    assert error(res) == (409, "idempotency_conflict")
    with prod_engine.connect() as conn:
        counts = dict(
            conn.execute(
                text("SELECT workspace_id::text, count(*) FROM crm_record GROUP BY workspace_id")
            ).all()
        )
    assert counts == {company_x: 1, company_y: 1}
    # 收據查詢以 (工作階段, 公司, key) 為範圍
    res = x.get(f"/api/v1/workspace/receipts/{key}", company=company_x)
    assert res.json()["receipt"] == first.json()["receipt"]
    assert res.json()["receipt"]["simulation"] is False


def test_key_required(app, prod_engine: Engine):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    headers = a.headers()
    del headers["Idempotency-Key"]
    res = a.client.post(CUSTOMERS, json={"name": "甲"}, headers=headers)
    assert error(res) == (422, "key_required")
    # 正式模式不需要 If-Match-Version
    assert a.post(CUSTOMERS, {"name": "甲"}).status_code == 200


def test_seq_and_history(app, prod_engine: Engine):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    r1 = a.post(CUSTOMERS, {"name": "甲"})
    r2 = a.post(CUSTOMERS, {"name": "乙"})
    assert (r1.json()["version"], r2.json()["version"]) == (1, 2)
    assert r2.json()["receipt"]["expected_version"] == 1
    # 失敗的命令不增加序號、不寫 history
    res = a.patch(f"{CUSTOMERS}/{uuid.uuid4()}", {"name": "x"}, record_version=1)
    assert error(res) == (404, "record_missing")
    r3 = a.post(CUSTOMERS, {"name": "丙"})
    assert r3.json()["version"] == 3
    with prod_engine.connect() as conn:
        rows = conn.execute(text("SELECT action, seq, version FROM history ORDER BY seq")).all()
    assert rows == [("customer.create", 1, 1), ("customer.create", 2, 2), ("customer.create", 3, 3)]


def test_production_has_no_record_cap(app, prod_engine: Engine):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    now = clock.utcnow()
    with Session(prod_engine) as db:
        for i in range(501):
            db.add(
                CrmRecordRow(
                    workspace_id=uuid.UUID(a.company_id),
                    collection="customers",
                    name=f"客戶{i}",
                    created_at=now,
                    updated_at=now,
                )
            )
        db.commit()
    # 一次命令觸發一致性檢查：模擬模式的 500 筆上限不適用
    res = a.post(CUSTOMERS, {"name": "第 502 位"})
    assert res.status_code == 200, res.text


def test_record_limit_setting(make_app, prod_engine: Engine):
    a = User(make_app(record_limit=2), prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    a.create_customer("一")
    a.create_customer("二")
    assert error(a.post(CUSTOMERS, {"name": "三"})) == (422, "record_limit")


# --- 速率 ----------------------------------------------------------------------------


def test_rate_limit_per_account(make_app, prod_engine: Engine):
    app = make_app(rate_limit_per_minute=5)
    a = User(app, prod_engine, "a@example.com")
    b = User(app, prod_engine, "b@example.com")
    # 建立公司（1 次）之後再 4 次讀取，第 6 次超過
    a.create_company(TAX_IDS[0])
    for _ in range(4):
        assert a.get(VIEW).status_code == 200
    res = a.get(VIEW)
    assert error(res) == (429, "rate_limit")
    assert error(a.post(CUSTOMERS, {"name": "甲"})) == (429, "rate_limit")
    # 帳號速率在 Origin 與 CSRF 之前：來源錯誤的請求也是 429，不是 403
    headers = a.headers() | {"Origin": "http://evil.example", "x-csrf-token": "x"}
    res = a.client.post(CUSTOMERS, json={"name": "甲"}, headers=headers)
    assert error(res) == (429, "rate_limit")
    # 另一個帳號不受影響
    b.create_company(TAX_IDS[1])
    assert b.get(VIEW).status_code == 200


# --- 偏好寫入（新手引導） ----------------------------------------------------------------


def test_guide_preferences_in_production(app, prod_engine: Engine):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    assert error(a.post("/api/v1/guide/skip", company=None)) == (422, "company_required")
    res = a.post("/api/v1/guide/skip")
    assert res.status_code == 200, res.text
    assert res.json()["mode"] == "full"
    assert a.view()["guide"]["mode"] == "full"
    # 偏好寫入不增加序號
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT seq FROM workspace")).scalar_one() == 0
    assert error(a.post("/api/v1/guide/flow", {"flow": "sales"})) == (409, "guide_flow_invalid")


# --- 工作階段在請求途中被作廢 --------------------------------------------------------------


def test_session_revoked_between_lookup_and_touch(app, prod_engine: Engine, monkeypatch):
    """另一個請求先作廢工作階段（例如登出）：更新最後存取時間比對不到列，回 401 而不是 500。"""
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    real = auth_service._find_session

    def revoke_after_lookup(db, token, now):
        found = real(db, token, now)
        with prod_engine.begin() as conn:
            conn.execute(text("DELETE FROM auth_session"))
        return found

    monkeypatch.setattr(auth_service, "_find_session", revoke_after_lookup)
    assert error(a.get(VIEW)) == (401, "auth_required")
    assert error(a.post(CUSTOMERS, {"name": "甲"})) == (401, "auth_required")
    res = a.client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN, "x-csrf-token": a.csrf})
    assert error(res) == (401, "auth_required")


def test_test_routes_need_registered_command(app, prod_engine: Engine):
    """測試路由的命令在 fixture 內登記後，與一般命令一樣經過完整的公司管線。"""
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    res = a.post("/api/v1/_test/echo-company")
    assert res.status_code == 200, res.text
    assert res.json()["result"] == a.company_id


def test_production_receipts_expire_after_24_hours(app, prod_engine: Engine):
    """正式模式的收據保留 24 小時：過期的不再回放，由保留排程清除。"""
    from datetime import timedelta

    from src.platform import receipts

    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    key = uuid.uuid4().hex
    first = a.post(CUSTOMERS, {"name": "甲"}, key=key)
    assert first.status_code == 200, first.text
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE receipt SET created_at = created_at - interval '25 hours'"))
    # 過期的收據不回放：以同一把 key 重新執行
    again = a.post(CUSTOMERS, {"name": "甲"}, key=key)
    assert again.json()["replayed"] is False
    assert again.json()["result"] != first.json()["result"]
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE receipt SET created_at = created_at - interval '25 hours'"))
    with Session(prod_engine) as db:
        assert receipts.purge_production(db, clock.utcnow() + timedelta(seconds=1)) == 1
        db.commit()
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM receipt")).scalar_one() == 0


def _revoke_after_identity(monkeypatch, engine: Engine) -> None:
    """第 2–3 步（帳號與速率）提交之後，另一個請求作廢了這個工作階段（登出、改密碼）。"""
    from src.platform import pipeline

    real = pipeline._production_account

    def revoke(request, settings):
        found = real(request, settings)
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM auth_session"))
        return found

    monkeypatch.setattr(pipeline, "_production_account", revoke)


def test_session_revoked_after_identity_mutate(app, prod_engine: Engine, monkeypatch):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    _revoke_after_identity(monkeypatch, prod_engine)
    assert error(a.post(CUSTOMERS, {"name": "甲"})) == (401, "auth_required")
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM crm_record")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM receipt")).scalar_one() == 0
        assert conn.execute(text("SELECT seq FROM workspace")).scalar_one() == 0


def test_session_revoked_after_identity_preference(app, prod_engine: Engine, monkeypatch):
    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    _revoke_after_identity(monkeypatch, prod_engine)
    assert error(a.post("/api/v1/guide/skip")) == (401, "auth_required")
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT mode FROM guide_state")).scalar_one() == "guided"


def test_csrf_rechecked_under_company_lock(app, prod_engine: Engine, monkeypatch):
    """第 3 步之後 csrf 被輪換（例如另一個分頁切換公司）：鎖內以最新的 csrf 重新比對。"""
    from src.platform import pipeline

    a = User(app, prod_engine, "a@example.com")
    a.create_company(TAX_IDS[0])
    real = pipeline._production_account

    def rotate(request, settings):
        found = real(request, settings)
        with prod_engine.begin() as conn:
            conn.execute(text("UPDATE auth_session SET csrf = repeat('0', 64)"))
        return found

    monkeypatch.setattr(pipeline, "_production_account", rotate)
    assert error(a.post(CUSTOMERS, {"name": "甲"})) == (403, "csrf_invalid")
    assert error(a.post("/api/v1/guide/skip")) == (403, "csrf_invalid")


def test_removed_member_cannot_replay_receipt(app, prod_engine: Engine, outbox: list):
    owner = User(app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    member = User(app, prod_engine, "m@example.com")
    join(owner, member, outbox, ["sales"])
    key = uuid.uuid4().hex
    assert member.post(CUSTOMERS, {"name": "甲"}, key=key).status_code == 200
    assert owner.send("DELETE", f"{COMPANY}/members/{member.account_id}").status_code == 200
    # 同一把 key 重送：不回放收據，與其他請求一樣 404
    assert error(member.post(CUSTOMERS, {"name": "甲"}, key=key)) == (404, "company_missing")
