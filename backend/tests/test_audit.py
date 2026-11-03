"""正式模式的稽核紀錄（細部設計 §5.8）：命令與驗證事件寫入、個資遮蔽、只能新增、讀取權限。"""

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.platform import audit
from tests.prod_helpers import (
    CLOUD_MAIL,
    COMPANY,
    CUSTOMERS,
    ORIGIN,
    PASSWORD,
    SITE,
    TAX_IDS,
    User,
    error,
)

AUDIT = f"{COMPANY}/audit"
UA = "audit-test-agent/1.0"
_TOKEN_RE = re.compile(r"/accept-invite#token=([0-9a-f]{64})")


@pytest.fixture
def cloud(make_prod_client) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


def _rows(engine: Engine, where: str = "TRUE", **params) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT * FROM audit_log WHERE {where} ORDER BY id"), params
        ).mappings()
        return [dict(r) for r in rows]


def _owner_with_customer(app, engine: Engine, email: str = "owner@example.com") -> tuple[User, str]:
    owner = User(app, engine, email)
    owner.client.headers["user-agent"] = UA
    owner.create_company(TAX_IDS[0])
    res = owner.post(CUSTOMERS, {"name": "舊", "phone": "0912-345-678"})
    assert res.status_code == 200, res.text
    return owner, res.json()["result"]


def _join(owner: User, member: User, outbox: list, roles: list[str]) -> None:
    res = owner.post(f"{COMPANY}/members/invite", {"email": member.email, "roles": roles})
    assert res.status_code == 200, res.text
    token = _TOKEN_RE.search(outbox[-1]["body"]).group(1)  # type: ignore[union-attr]
    res = member.post(f"{COMPANY}/invitations/accept", {"token": token}, company=None)
    assert res.status_code == 200, res.text
    member.company_id = owner.company_id
    member.csrf = res.json()["csrf"]


# --- diff ------------------------------------------------------------------------------


def test_diff_masks_personal_fields():
    out = audit.diff(
        {"name": "甲", "phone": "1", "notes": None},
        {"name": "乙", "phone": "2", "notes": None},
        frozenset({"phone"}),
    )
    assert out == {"name": {"from": "甲", "to": "乙"}, "phone": {"changed": True}}
    assert audit.diff({"a": 1}, {"a": 1}, frozenset()) == {}
    # 新增欄位視為從 null 變更
    assert audit.diff({}, {"name": "甲", "email": None}, frozenset()) == {
        "name": {"from": None, "to": "甲"}
    }


# --- 命令 ------------------------------------------------------------------------------


def test_command_writes_audit_with_diff(cloud: TestClient, prod_engine: Engine):
    owner, cid = _owner_with_customer(cloud.app, prod_engine)
    res = owner.patch(f"{CUSTOMERS}/{cid}", {"name": "新"})
    assert res.status_code == 200, res.text
    rows = _rows(prod_engine, "event = 'customer.update'")
    assert len(rows) == 1
    row = rows[0]
    assert row["changes"] == {"name": {"from": "舊", "to": "新"}}
    assert row["company_id"] is not None and str(row["company_id"]) == owner.company_id
    assert str(row["account_id"]) == str(owner.account_id)
    assert row["target_kind"] == "customer"
    assert row["target_id"] == cid
    assert row["ip"] == "testclient"
    assert row["user_agent"] == UA
    # 建立客戶也記一筆，含新的值
    created = _rows(prod_engine, "event = 'customer.create'")
    assert len(created) == 1
    assert created[0]["changes"]["name"] == {"from": None, "to": "舊"}
    # 讀取 API 的格式
    items = owner.get(AUDIT).json()["items"]
    update = next(i for i in items if i["event"] == "customer.update")
    assert update["actor"] == {"id": str(owner.account_id), "display_name": "測試帳號"}
    assert update["firm"] is None
    assert update["event_kind"] == "update"
    assert update["event_label"] is None
    assert update["target_kind"] == "customer"
    assert update["target_id"] == cid
    assert update["changes"] == {"name": {"from": "舊", "to": "新"}}
    assert update["ip"] == "testclient"
    assert update["user_agent"] == UA
    assert update["at"].endswith("Z")


def test_personal_fields_masked(cloud: TestClient, prod_engine: Engine):
    owner, cid = _owner_with_customer(cloud.app, prod_engine)
    res = owner.patch(f"{CUSTOMERS}/{cid}", {"phone": "0987-654-321", "notes": "備註"})
    assert res.status_code == 200, res.text
    rows = _rows(prod_engine, "event = 'customer.update'")
    assert len(rows) == 1
    assert rows[0]["changes"] == {
        "phone": {"changed": True},
        "notes": {"from": None, "to": "備註"},
    }
    # 建立時的電話也只記「已變更」；任何一筆紀錄都不含新舊電話號碼
    dump = json.dumps([{k: str(v) for k, v in r.items()} for r in _rows(prod_engine)])
    assert "0912-345-678" not in dump and "0987-654-321" not in dump
    assert "0912" not in owner.get(AUDIT).text
    # 聯絡人的姓名也是個資
    contact = owner.post("/api/v1/crm/contacts", {"name": "王小明", "email": "w@example.com"})
    assert contact.status_code == 200, contact.text
    row = _rows(prod_engine, "event = 'contact.create'")[0]
    assert row["changes"] == {"name": {"changed": True}, "email": {"changed": True}}
    assert "王小明" not in owner.get(AUDIT).text


def test_audit_append_only(cloud: TestClient, prod_engine: Engine):
    _owner_with_customer(cloud.app, prod_engine)
    assert _rows(prod_engine)
    for stmt in (
        "UPDATE audit_log SET event = 'x'",
        "UPDATE audit_log SET changes = NULL WHERE id = (SELECT min(id) FROM audit_log)",
        "DELETE FROM audit_log",
    ):
        with prod_engine.begin() as conn, pytest.raises(DBAPIError, match="只能新增"):
            conn.execute(text(stmt))
    assert _rows(prod_engine)


def test_failed_command_not_audited(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, cid = _owner_with_customer(cloud.app, prod_engine)
    sales = User(cloud.app, prod_engine, "sales@example.com")
    _join(owner, sales, outbox, ["sales"])
    before = len(_rows(prod_engine))
    res = owner.patch(f"{CUSTOMERS}/{cid}", {"bogus": 1})
    assert res.status_code == 422
    res = owner.post(CUSTOMERS, {"name": 5})
    assert res.status_code == 422
    # 權限不足（403）也不會留下紀錄
    assert error(sales.patch(COMPANY, {"name": "改名"})) == (403, "permission_denied")
    assert len(_rows(prod_engine)) == before
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT company_name FROM workspace")).scalar_one() == "甲公司"


def test_replayed_command_not_audited_twice(cloud: TestClient, prod_engine: Engine):
    owner, cid = _owner_with_customer(cloud.app, prod_engine)
    for _ in range(2):
        res = owner.patch(f"{CUSTOMERS}/{cid}", {"name": "新"}, key="same-key-123")
        assert res.status_code == 200, res.text
    assert len(_rows(prod_engine, "event = 'customer.update'")) == 1


# --- 驗證事件 --------------------------------------------------------------------------


def _login(client: TestClient, email: str, password: str):
    return client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={"Origin": ORIGIN, "user-agent": UA},
    )


def test_auth_events_audited(cloud: TestClient, prod_engine: Engine):
    owner, _ = _owner_with_customer(cloud.app, prod_engine)
    wrong = "this is the wrong password"
    assert error(_login(owner.client, owner.email, wrong)) == (401, "login_failed")
    # 不存在的帳號也記一筆，但沒有帳號 id，也不記輸入的 email
    assert error(_login(owner.client, "nobody@example.com", wrong)) == (401, "login_failed")
    res = _login(owner.client, owner.email, PASSWORD)
    assert res.status_code == 200, res.text
    owner.csrf = res.json()["csrf"]
    new_password = "another long password"
    res = owner.client.post(
        "/api/v1/auth/password/change",
        json={"current": PASSWORD, "password": new_password},
        headers={"Origin": ORIGIN, "x-csrf-token": owner.csrf},
    )
    assert res.status_code == 200, res.text

    failed = _rows(prod_engine, "event = 'auth.login_failed'")
    assert len(failed) == 2
    assert str(failed[0]["account_id"]) == str(owner.account_id)
    assert failed[1]["account_id"] is None
    assert all(r["company_id"] is None for r in failed)
    assert failed[0]["user_agent"] == UA and failed[0]["ip"] == "testclient"
    # User() 建立時登入一次，這裡再登入一次
    assert len(_rows(prod_engine, "event = 'auth.login'")) == 2
    assert len(_rows(prod_engine, "event = 'auth.password_changed'")) == 1
    dump = json.dumps([{k: str(v) for k, v in r.items()} for r in _rows(prod_engine)])
    for secret in (wrong, PASSWORD, new_password, "nobody@example.com", owner.csrf):
        assert secret not in dump

    # 公司的稽核紀錄看得到成員的驗證事件，固定的中文說明
    items = owner.get(AUDIT).json()["items"]
    kinds = {(i["event"], i["event_kind"], i["event_label"]) for i in items}
    assert ("auth.login_failed", "auth", "登入失敗") in kinds
    assert ("auth.login", "auth", "登入") in kinds
    assert ("auth.password_changed", "auth", "修改密碼") in kinds
    # 不存在帳號的登入失敗不屬於任何公司
    assert sum(i["event"] == "auth.login_failed" for i in items) == 1


def test_logout_audited(cloud: TestClient, prod_engine: Engine):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    res = owner.client.post(
        "/api/v1/auth/logout", json={}, headers={"Origin": ORIGIN, "x-csrf-token": owner.csrf}
    )
    assert res.status_code == 200, res.text
    assert len(_rows(prod_engine, "event = 'auth.logout'")) == 1


def test_company_account_operations_audited(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="甲公司")
    member = User(cloud.app, prod_engine, "member@example.com")
    _join(owner, member, outbox, ["sales"])
    res = owner.patch(COMPANY, {"name": "甲公司二"})
    assert res.status_code == 200, res.text
    res = owner.patch(f"{COMPANY}/members/{member.account_id}", {"roles": ["sales", "warehouse"]})
    assert res.status_code == 200, res.text
    res = member.post(f"{COMPANY}/switch", {"company_id": owner.company_id}, company=None)
    assert res.status_code == 200, res.text
    res = owner.send("DELETE", f"{COMPANY}/members/{member.account_id}")
    assert res.status_code == 200, res.text
    res = owner.post(f"{COMPANY}/members/invite", {"email": "x@example.com", "roles": ["sales"]})
    invitation_id = res.json()["result"]
    res = owner.send("DELETE", f"{COMPANY}/invitations/{invitation_id}")
    assert res.status_code == 200, res.text

    rows = _rows(prod_engine, "company_id = :c", c=owner.company_id)
    events = [r["event"] for r in rows]
    for event in (
        "company.create",
        "company.update",
        "company.invite",
        "company.accept",
        "company.member_update",
        "company.switch",
        "company.member_remove",
        "company.invitation_revoke",
    ):
        assert event in events, event
    by = {r["event"]: r for r in rows}
    assert by["company.create"]["changes"]["company_name"] == {"from": None, "to": "甲公司"}
    assert by["company.update"]["changes"] == {"company_name": {"from": "甲公司", "to": "甲公司二"}}
    assert by["company.update"]["target_kind"] == "company"
    assert by["company.member_update"]["target_kind"] == "member"
    assert by["company.member_update"]["target_id"] == str(member.account_id)
    assert by["company.member_update"]["changes"] == {
        "roles": {"from": ["sales"], "to": ["sales", "warehouse"]}
    }
    assert by["company.member_remove"]["changes"] == {"status": {"from": "active", "to": "removed"}}
    assert str(by["company.accept"]["account_id"]) == str(member.account_id)
    # 受邀人的 email 是個資，只記已變更
    assert by["company.invite"]["changes"]["email"] == {"changed": True}
    assert by["company.invitation_revoke"]["target_kind"] == "invitation"
    dump = json.dumps([{k: str(v) for k, v in r.items()} for r in rows])
    assert "member@example.com" not in dump and "x@example.com" not in dump


# --- 讀取 ------------------------------------------------------------------------------


def test_audit_read_permission_and_scope(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, _ = _owner_with_customer(cloud.app, prod_engine)
    sales = User(cloud.app, prod_engine, "sales@example.com")
    _join(owner, sales, outbox, ["sales"])
    assert error(sales.get(AUDIT)) == (403, "permission_denied")

    other = User(cloud.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    other.create_customer("乙的客戶")
    items = owner.get(AUDIT).json()["items"]
    assert items
    assert not any(i["actor"] and i["actor"]["id"] == str(other.account_id) for i in items)
    assert "乙的客戶" not in owner.get(AUDIT).text
    # 指定其他公司：不是成員回 404
    assert error(owner.get(AUDIT, company=other.company_id)) == (404, "company_missing")
    other_items = other.get(AUDIT).json()["items"]
    assert any(i["event"] == "customer.create" for i in other_items)
    assert not any(i["actor"] and i["actor"]["id"] == str(owner.account_id) for i in other_items)


def test_audit_paging_and_filters(cloud: TestClient, prod_engine: Engine):
    owner, cid = _owner_with_customer(cloud.app, prod_engine)
    for i in range(5):
        res = owner.patch(f"{CUSTOMERS}/{cid}", {"notes": f"n{i}"})
        assert res.status_code == 200, res.text
    total = owner.get(AUDIT).json()["items"]
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        q = f"{AUDIT}?limit=2" + (f"&cursor={cursor}" if cursor else "")
        body = owner.get(q).json()
        pages += 1
        seen += [json.dumps(i, sort_keys=True) for i in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(total) == len(set(seen))
    assert pages == -(-len(total) // 2)
    # 新的在前
    ats = [i["at"] for i in total]
    assert ats == sorted(ats, reverse=True)
    # 依動作、人員篩選
    only = owner.get(f"{AUDIT}?event=customer.update").json()["items"]
    assert len(only) == 5 and {i["event"] for i in only} == {"customer.update"}
    mine = owner.get(f"{AUDIT}?account={owner.account_id}").json()["items"]
    assert len(mine) == len(total)
    assert owner.get(f"{AUDIT}?account=00000000-0000-0000-0000-000000000000").json()["items"] == []
    # 日期範圍
    assert owner.get(f"{AUDIT}?from=2999-01-01").json()["items"] == []
    assert len(owner.get(f"{AUDIT}?to=2999-01-01").json()["items"]) == len(total)
    # limit 夾在 1–200
    assert len(owner.get(f"{AUDIT}?limit=0").json()["items"]) == 1
    assert len(owner.get(f"{AUDIT}?limit=9999").json()["items"]) == len(total)
    # 錯誤的參數
    assert error(owner.get(f"{AUDIT}?cursor=garbage")) == (422, "cursor_invalid")
    assert error(owner.get(f"{AUDIT}?account=nope")) == (422, "filter_invalid")
    assert error(owner.get(f"{AUDIT}?from=yesterday")) == (422, "filter_invalid")


def test_cli_and_signup_and_reset_audited(
    make_prod_client, prod_settings, prod_engine: Engine, monkeypatch, capsys
):
    """自架版：命令列建立公司與邀請、以邀請連結建立帳號、重設密碼都留下紀錄。"""
    import io

    from src import cli

    client = make_prod_client()

    def run(argv: list[str], stdin: str = "") -> str:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        assert cli.main(argv, settings=prod_settings) == 0
        return capsys.readouterr().out

    owner = ["create-owner", "--email", "boss@example.com", "--name", "老闆", "--company", "甲"]
    run([*owner, "--tax-id", TAX_IDS[0]], stdin=PASSWORD + "\n")
    out = run(["invite-link", "keeper@example.com", "--role", "sales"])
    token = re.search(r"token=([0-9a-f]{64})", out).group(1)  # type: ignore[union-attr]
    res = client.post(
        f"{COMPANY}/invitations/signup",
        json={"token": token, "password": PASSWORD, "display_name": "業務"},
        headers={"Origin": ORIGIN},
    )
    assert res.status_code == 200, res.text
    out = run(["reset-password", "keeper@example.com"])
    reset = re.search(r"token=([0-9a-f]{64})", out).group(1)  # type: ignore[union-attr]
    res = client.post(
        "/api/v1/auth/password/reset",
        json={"token": reset, "password": "a brand new password"},
        headers={"Origin": ORIGIN},
    )
    assert res.status_code == 200, res.text

    events = [r["event"] for r in _rows(prod_engine)]
    for event in ("company.create", "company.invite", "company.signup", "auth.password_reset"):
        assert event in events, event
    signup = _rows(prod_engine, "event = 'company.signup'")[0]
    assert signup["company_id"] is not None and signup["account_id"] is not None
    assert signup["changes"]["roles"] == {"from": None, "to": ["sales"]}
    dump = json.dumps([{k: str(v) for k, v in r.items()} for r in _rows(prod_engine)])
    for secret in (token, reset, PASSWORD, "a brand new password", "keeper@example.com"):
        assert secret not in dump


def test_simulation_mode_never_audits(client: TestClient, db_engine: Engine):
    """模擬模式不寫稽核紀錄（§9 第 1 點）。"""
    from tests.helpers import ApiClient

    api = ApiClient(client)
    api.setup()
    api.ok("POST", "/api/v1/crm/customers", {"name": "客戶"})
    with db_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one() == 0


def test_retention_keeps_audit_log(cloud: TestClient, prod_engine: Engine):
    """保留排程（模擬 session 清除與正式模式的登入資料清除）不碰稽核紀錄。"""
    from datetime import timedelta

    from sqlmodel import Session

    from src.core import clock
    from src.modules.auth import service as auth_service
    from src.modules.workspace import retention

    _owner_with_customer(cloud.app, prod_engine)
    count = len(_rows(prod_engine))
    later = clock.utcnow() + timedelta(days=30)
    retention.run_purge(prod_engine, later, public_demo=False, production=True)
    with Session(prod_engine) as db:
        auth_service.purge(db, later)
        db.commit()
    assert len(_rows(prod_engine)) == count
