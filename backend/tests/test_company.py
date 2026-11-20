"""正式模式的公司、成員、邀請與角色。"""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core.problem import Problem
from src.modules.company import tax_id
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
    make_account,
)

_TOKEN_RE = re.compile(r"/accept-invite#token=([0-9a-f]{64})")


@pytest.fixture
def cloud(make_prod_client) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def selfhosted(make_prod_client) -> TestClient:
    return make_prod_client()


def invite_token(mail: dict[str, str]) -> str:
    m = _TOKEN_RE.search(mail["body"])
    assert m is not None, "邀請信沒有帶權杖的連結"
    return m.group(1)


def invite(owner: User, outbox: list, email: str, roles: list[str]) -> str:
    res = owner.post(f"{COMPANY}/members/invite", {"email": email, "roles": roles})
    assert res.status_code == 200, res.text
    return invite_token(outbox[-1])


def accept(user: User, token: str):
    return user.post(f"{COMPANY}/invitations/accept", {"token": token}, company=None)


def join(owner: User, member: User, outbox: list, roles: list[str]) -> None:
    res = accept(member, invite(owner, outbox, member.email, roles))
    assert res.status_code == 200, res.text
    member.company_id = owner.company_id
    member.csrf = res.json()["csrf"]


# --- 統一編號 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("22099131", True),
        ("53100003", True),
        ("04595257", True),
        # 第 7 碼為 7：4×7=28，2+8=10 可以視為 1 或 0
        ("12345671", True),
        ("10458574", True),
        ("12345675", True),
        ("22099132", False),
        # 總和加 1 可被 5 整除，但第 7 碼不是 7：不合法
        ("22099130", False),
        ("12345672", False),
        ("2209913", False),
        ("220991311", False),
        ("2209913A", False),
        ("２２０９９１３１", False),
        ("", False),
        (" 22099131", False),
    ],
)
def test_tax_id_checksum(value: str, valid: bool):
    if valid:
        assert tax_id.validate(value) == value
    else:
        with pytest.raises(Problem) as exc:
            tax_id.validate(value)
        assert (exc.value.status, exc.value.code) == (422, "tax_id_invalid")


def test_tax_id_rejects_non_string():
    with pytest.raises(Problem):
        tax_id.validate(22099131)  # type: ignore[arg-type]


# --- 建立公司 ------------------------------------------------------------------------


def test_create_company_and_owner(cloud: TestClient, prod_engine: Engine):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="甲公司")
    view = owner.view()
    assert view["mode"] == "production"
    assert view["roles"] == ["owner"]
    assert view["company"] == {
        "id": owner.company_id,
        "name": "甲公司",
        "tax_id": TAX_IDS[0],
        "industry": "retail",
    }
    # 只開放 production_ready 的模組，不含任何模擬專用模組
    assert view["modules"] == [
        "inventory",
        "purchasing",
        "sales",
        "retail",
        "crm",
        "accounting",
        "einvoice",
        "channels",
        "logistics",
        "developer",
        "settlement_inbox",
    ]
    assert "company:manage_members" in view["permissions"]
    assert view["csrf"] == owner.csrf
    guide = view["guide"]
    assert guide["stage"] == "setup"
    assert [s["id"] for s in guide["steps"]] == [
        "workspace",
        "company-profile",
        "migration",
        "invite",
        "customer",
        "item",
        "supplier",
        "acc_bank",
        "acc_opening",
    ]
    assert guide["steps"][0]["done"] is True
    assert not any(s["done"] for s in guide["steps"][1:])
    # 不建立示範資料，也不回傳快照或報表
    assert "workspace" not in view and "report" not in view
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM crm_record")).scalar_one() == 0
        row = conn.execute(text("SELECT session_id, seq FROM workspace")).one()
    assert row == (None, 0)
    # 登入資訊列出公司，並記住目前的公司
    me = owner.client.get("/api/v1/auth/me").json()
    assert me["companies"] == [
        {
            "id": owner.company_id,
            "name": "甲公司",
            "tax_id": TAX_IDS[0],
            "roles": ["owner"],
            "role_labels": ["老闆"],
        }
    ]
    assert me["active_company_id"] == owner.company_id


def test_create_company_validation(cloud: TestClient, prod_engine: Engine):
    owner = User(cloud.app, prod_engine, "owner@example.com")

    def create(body):
        return owner.post(COMPANY, body, company=None)

    base = {"tax_id": TAX_IDS[0], "name": "甲公司", "industry": "retail"}
    assert error(create(base | {"tax_id": "22099132"})) == (422, "tax_id_invalid")
    assert error(create(base | {"name": "  "})) == (422, "name_invalid")
    # 正式模式只提供零售與製造範本
    assert error(create(base | {"industry": "service"})) == (422, "industry_invalid")
    res = create(base | {"industry": "manufacturing"})
    assert res.status_code == 200, res.text
    assert res.json()["company"]["industry"] == "manufacturing"
    # 製造公司的正式模式模組含 manufacturing（子專案 2 第二段）
    owner.company_id = res.json()["company"]["id"]
    assert owner.view()["modules"] == [
        "inventory",
        "purchasing",
        "sales",
        "manufacturing",
        "crm",
        "accounting",
        "einvoice",
        "channels",
        "logistics",
        "developer",
        "settlement_inbox",
    ]
    # 製造公司的引導多出「建立並啟用一個 BOM」，商品步驟要同時建立原料與成品（第二段 Task 9）
    steps = owner.view()["guide"]["steps"]
    assert [s["id"] for s in steps] == [
        "workspace",
        "company-profile",
        "migration",
        "invite",
        "customer",
        "item",
        "supplier",
        "bom",
        "acc_bank",
        "acc_opening",
    ]
    assert next(s["title"] for s in steps if s["id"] == "item") == "建立原料與成品"
    # 需要 Origin 與 CSRF
    res = owner.client.post(COMPANY, json=base | {"tax_id": TAX_IDS[1]}, headers={"Origin": ORIGIN})
    assert error(res) == (403, "csrf_invalid")
    res = TestClient(cloud.app).post(COMPANY, json=base, headers={"Origin": ORIGIN})
    assert error(res) == (401, "auth_required")


def test_tax_id_unique(cloud: TestClient, prod_engine: Engine):
    a = User(cloud.app, prod_engine, "a@example.com")
    b = User(cloud.app, prod_engine, "b@example.com")
    a.create_company(TAX_IDS[0])
    res = b.post(COMPANY, {"tax_id": TAX_IDS[0], "name": "乙", "industry": "retail"}, company=None)
    assert error(res) == (409, "tax_id_taken")
    # 雲端版一個帳號可以有多家公司
    a.create_company(TAX_IDS[1], name="甲二")
    companies = a.client.get("/api/v1/auth/me").json()["companies"]
    assert sorted(c["tax_id"] for c in companies) == sorted(TAX_IDS[:2])


def test_self_hosted_single_company(selfhosted: TestClient, prod_engine: Engine):
    owner = User(selfhosted.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    other = User(selfhosted.app, prod_engine, "other@example.com")
    res = other.post(
        COMPANY, {"tax_id": TAX_IDS[1], "name": "乙", "industry": "retail"}, company=None
    )
    assert error(res) == (409, "single_company")
    res = owner.post(
        COMPANY, {"tax_id": TAX_IDS[2], "name": "丙", "industry": "retail"}, company=None
    )
    assert error(res) == (409, "single_company")


# --- 邀請與成員 ----------------------------------------------------------------------


def test_invite_accept_roles(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    token = invite(owner, outbox, "Sales@Example.com", ["sales"])
    mail = outbox[-1]
    assert mail["to"] == "Sales@Example.com"
    assert f"{SITE}/accept-invite#token=" in mail["body"]
    # 權杖不出現在回應中；待接受的邀請列在 GET /invitations
    assert token not in owner.get(f"{COMPANY}/members").text
    pending = owner.get(f"{COMPANY}/invitations")
    assert token not in pending.text
    assert [i["email"] for i in pending.json()["invitations"]] == ["Sales@Example.com"]
    assert [i["role_labels"] for i in pending.json()["invitations"]] == [["業務"]]

    stranger = User(cloud.app, prod_engine, "stranger@example.com")
    assert error(accept(stranger, token)) == (403, "invitation_email_mismatch")

    # email 以 casefold 比對
    member = User(cloud.app, prod_engine, "sales@example.com")
    old_csrf = member.csrf
    res = accept(member, token)
    assert res.status_code == 200, res.text
    assert res.json()["company"]["id"] == owner.company_id
    assert res.json()["roles"] == ["sales"]
    # 接受邀請會切換目前的公司並輪換 csrf
    assert res.json()["csrf"] != old_csrf
    member.csrf = res.json()["csrf"]
    member.company_id = owner.company_id
    assert member.view()["roles"] == ["sales"]
    # 權杖只能用一次
    assert error(accept(member, token)) == (410, "token_invalid")
    assert error(accept(stranger, "0" * 64)) == (410, "token_invalid")

    members = owner.get(f"{COMPANY}/members").json()["members"]
    assert {(m["email"], tuple(m["roles"])) for m in members} == {
        ("owner@example.com", ("owner",)),
        ("sales@example.com", ("sales",)),
    }


def test_invite_validation(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    path = f"{COMPANY}/members/invite"
    assert error(owner.post(path, {"email": "x@example.com", "roles": []})) == (
        422,
        "roles_invalid",
    )
    assert error(owner.post(path, {"email": "x@example.com", "roles": ["admin"]})) == (
        422,
        "roles_invalid",
    )
    # 雲端版的記帳士只能經由事務所委任取得
    assert error(owner.post(path, {"email": "x@example.com", "roles": ["bookkeeper"]})) == (
        422,
        "roles_invalid",
    )
    assert error(owner.post(path, {"email": "nope", "roles": ["sales"]})) == (
        422,
        "payload_invalid",
    )
    assert error(owner.post(path, {"email": "owner@example.com", "roles": ["sales"]})) == (
        409,
        "member_exists",
    )
    assert outbox == []


def test_self_hosted_invitation_signup(selfhosted: TestClient, prod_engine: Engine, outbox: list):
    """自架版不開放註冊：被邀請的人以邀請連結設定密碼，帳號直接視為已驗證並加入公司。"""
    owner = User(selfhosted.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    token = invite(owner, outbox, "keeper@example.com", ["bookkeeper"])
    # 自架版沒有寄信網址時連結只有路徑
    assert outbox[-1]["body"].count("/accept-invite#token=") == 1

    guest = TestClient(selfhosted.app, base_url="http://testserver")
    body = {"token": token, "password": PASSWORD, "display_name": "記帳士"}
    res = guest.post(f"{COMPANY}/invitations/signup", json=body)
    assert error(res) == (403, "origin_invalid")
    res = guest.post(
        f"{COMPANY}/invitations/signup",
        json=body | {"password": "short"},
        headers={"Origin": ORIGIN},
    )
    assert error(res) == (422, "password_weak")
    res = guest.post(f"{COMPANY}/invitations/signup", json=body, headers={"Origin": ORIGIN})
    assert res.status_code == 200, res.text
    assert res.json()["companies"][0]["roles"] == ["bookkeeper"]
    # 已登入：可以直接讀取公司
    res = guest.get("/api/v1/workspace/view", headers={"X-Company-Id": owner.company_id})
    assert res.status_code == 200, res.text
    assert res.json()["roles"] == ["bookkeeper"]
    # 之後以密碼登入
    keeper = User(selfhosted.app, prod_engine, "keeper@example.com", create=False)
    keeper.company_id = owner.company_id
    assert keeper.view()["roles"] == ["bookkeeper"]
    # 權杖只能用一次
    res = guest.post(f"{COMPANY}/invitations/signup", json=body, headers={"Origin": ORIGIN})
    assert error(res) == (410, "token_invalid")


def test_invitation_signup_existing_account(
    selfhosted: TestClient, prod_engine: Engine, outbox: list
):
    """email 已有帳號時不能以邀請連結改密碼，必須登入後接受。"""
    owner = User(selfhosted.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    make_account(prod_engine, "sales@example.com")
    token = invite(owner, outbox, "sales@example.com", ["sales"])
    guest = TestClient(selfhosted.app, base_url="http://testserver")
    res = guest.post(
        f"{COMPANY}/invitations/signup",
        json={"token": token, "password": "a different password", "display_name": "乙"},
        headers={"Origin": ORIGIN},
    )
    assert error(res) == (409, "account_exists")
    member = User(selfhosted.app, prod_engine, "sales@example.com", create=False)
    assert accept(member, token).status_code == 200


def test_unverified_account_verified_by_invitation(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """尚未驗證的帳號：邀請權杖證明擁有信箱，套用這次設定的密碼並標記為已驗證。"""
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    guest = TestClient(cloud.app, base_url="http://testserver")
    body = {"email": "new@example.com", "password": "someone elses pass", "display_name": "冒"}
    assert (
        guest.post("/api/v1/auth/register", json=body, headers={"Origin": ORIGIN}).status_code
        == 202
    )
    token = invite(owner, outbox, "new@example.com", ["warehouse"])
    res = guest.post(
        f"{COMPANY}/invitations/signup",
        json={"token": token, "password": PASSWORD, "display_name": "倉管"},
        headers={"Origin": ORIGIN},
    )
    assert res.status_code == 200, res.text
    # 先前註冊時設定的密碼不能登入，邀請時設定的可以
    res = guest.post(
        "/api/v1/auth/login",
        json={"email": "new@example.com", "password": "someone elses pass"},
        headers={"Origin": ORIGIN},
    )
    assert error(res) == (401, "login_failed")
    member = User(cloud.app, prod_engine, "new@example.com", create=False)
    member.company_id = owner.company_id
    assert member.view()["roles"] == ["warehouse"]


def test_update_member_roles(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    member = User(cloud.app, prod_engine, "m@example.com")
    join(owner, member, outbox, ["sales"])
    path = f"{COMPANY}/members/{member.account_id}"
    res = owner.patch(path, {"roles": ["sales", "accountant"]})
    assert res.status_code == 200, res.text
    # 每次請求重新計算，不需要重新登入
    assert member.view()["roles"] == ["accountant", "sales"]
    # 角色的白話名稱與可指派的角色由後端給（Ruling T13-roles：前端不另存角色名稱表）
    assert member.view()["role_labels"] == ["會計", "業務"]
    listing = owner.get(f"{COMPANY}/members").json()
    mine = next(m for m in listing["members"] if m["account_id"] == str(member.account_id))
    assert mine["role_labels"] == ["會計", "業務"]
    assert [(o["value"], o["label"]) for o in listing["role_options"]] == [
        ("owner", "老闆"),
        ("accountant", "會計"),
        ("sales", "業務"),
        ("warehouse", "倉管"),
    ]
    assert all(o["hint"] for o in listing["role_options"])
    # 說明跟著目前的權限（Fix round 1 M-4）：倉管管庫存與工單，不是只能看客戶
    hints = {o["value"]: o["hint"] for o in listing["role_options"]}
    assert "庫存" in hints["warehouse"] and "工單" in hints["warehouse"]
    assert "記帳" in hints["accountant"]
    me = owner.client.get("/api/v1/auth/me").json()
    [company] = [c for c in me["companies"] if c["id"] == owner.company_id]
    assert company["role_labels"] == ["老闆"]
    audit_items = owner.get(f"{COMPANY}/audit").json()["items"]
    update = next(i for i in audit_items if i["event"] == "company.member_update")
    assert update["value_labels"] == {"sales": "業務", "accountant": "會計"}
    assert error(owner.patch(f"{COMPANY}/members/{owner.company_id}", {"roles": ["sales"]})) == (
        404,
        "member_missing",
    )
    assert error(owner.patch(f"{COMPANY}/members/not-a-uuid", {"roles": ["sales"]})) == (
        404,
        "member_missing",
    )


def test_last_owner_protected(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    path = f"{COMPANY}/members/{owner.account_id}"
    assert error(owner.patch(path, {"roles": ["sales"]})) == (409, "last_owner")
    assert error(owner.send("DELETE", path)) == (409, "last_owner")
    assert owner.view()["roles"] == ["owner"]

    # 有第二位 owner 之後就可以降級
    second = User(cloud.app, prod_engine, "second@example.com")
    join(owner, second, outbox, ["owner"])
    res = owner.patch(path, {"roles": ["sales"]})
    assert res.status_code == 200, res.text
    assert error(second.patch(f"{COMPANY}/members/{second.account_id}", {"roles": ["sales"]})) == (
        409,
        "last_owner",
    )


def test_removed_member_loses_access_immediately(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    member = User(cloud.app, prod_engine, "m@example.com")
    join(owner, member, outbox, ["sales"])
    assert member.create_customer()
    res = owner.send("DELETE", f"{COMPANY}/members/{member.account_id}")
    assert res.status_code == 200, res.text
    # 下一個請求就失去存取權（讀取與寫入都是 404，不透露公司存在）
    assert error(member.get("/api/v1/workspace/view")) == (404, "company_missing")
    assert error(member.post(CUSTOMERS, {"name": "乙"})) == (404, "company_missing")
    assert error(member.post("/api/v1/guide/skip")) == (404, "company_missing")
    # 紀錄保留，狀態改為 removed
    with prod_engine.connect() as conn:
        status = conn.execute(
            text("SELECT status FROM membership WHERE account_id = :a"), {"a": member.account_id}
        ).scalar_one()
    assert status == "removed"
    assert member.client.get("/api/v1/auth/me").json()["companies"] == []
    # 重新邀請後恢復
    join(owner, member, outbox, ["warehouse"])
    assert member.view()["roles"] == ["warehouse"]


def test_switch_company(cloud: TestClient, prod_engine: Engine):
    a = User(cloud.app, prod_engine, "a@example.com")
    first = a.create_company(TAX_IDS[0], name="甲")
    second = a.create_company(TAX_IDS[1], name="乙")
    old_csrf = a.csrf
    res = a.post(f"{COMPANY}/switch", {"company_id": first}, company=None)
    assert res.status_code == 200, res.text
    # 切換公司時輪換 csrf
    res_switch_csrf = res.json()["csrf"]
    assert res_switch_csrf != old_csrf
    # 舊的 csrf 立即失效
    a.company_id = first
    res = a.client.post(
        CUSTOMERS,
        json={"name": "甲"},
        headers=a.headers() | {"x-csrf-token": old_csrf},
    )
    assert error(res) == (403, "csrf_invalid")
    a.csrf = res_switch_csrf
    assert a.post(CUSTOMERS, {"name": "甲"}).status_code == 200
    assert a.client.get("/api/v1/auth/me").json()["active_company_id"] == first
    b = User(cloud.app, prod_engine, "b@example.com")
    assert error(b.post(f"{COMPANY}/switch", {"company_id": second}, company=None)) == (
        404,
        "company_missing",
    )
    assert error(b.post(f"{COMPANY}/switch", {"company_id": "x"}, company=None)) == (
        404,
        "company_missing",
    )


def test_company_read_and_update(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="甲")
    res = owner.patch(COMPANY, {"name": "甲股份有限公司"})
    assert res.status_code == 200, res.text
    body = owner.get(COMPANY).json()
    assert body["company"]["name"] == "甲股份有限公司"
    assert body["company"]["tax_id"] == TAX_IDS[0]
    # 統一編號不能修改（一個統一編號就是一家公司）
    assert error(owner.patch(COMPANY, {"tax_id": TAX_IDS[1]})) == (422, "payload_invalid")
    assert error(owner.patch(COMPANY, {})) == (422, "payload_invalid")
    member = User(cloud.app, prod_engine, "m@example.com")
    join(owner, member, outbox, ["accountant"])
    assert member.get(COMPANY).status_code == 200
    assert error(member.patch(COMPANY, {"name": "乙"})) == (403, "permission_denied")


def test_production_guide_unlocks_after_setup(cloud: TestClient, prod_engine: Engine, outbox):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])

    def steps():
        guide = owner.view()["guide"]
        return guide["stage"], [s["done"] for s in guide["steps"]]

    assert owner.patch(COMPANY, {"name": "甲公司"}).status_code == 200
    assert steps() == ("setup", [True, True] + [False] * 7)
    # 從舊系統搬資料（子專案 6）：沒有舊資料時選「沒有期初餘額」後直接完成開帳
    res = owner.post("/api/v1/accounting/opening/skip", {})
    assert res.status_code == 200, res.text
    version = owner.get("/api/v1/migration/status").json()["opening_version"]
    res = owner.post("/api/v1/migration/complete", {}, record_version=version)
    assert res.status_code == 200, res.text
    assert steps() == ("setup", [True] * 3 + [False] * 6)
    invite(owner, outbox, "s@example.com", ["sales"])
    assert steps() == ("setup", [True] * 4 + [False] * 5)
    owner.create_customer()
    assert steps() == ("setup", [True] * 5 + [False] * 4)
    res = owner.post("/api/v1/inventory/items", {"name": "茉莉綠茶"})
    assert res.status_code == 200, res.text
    assert steps() == ("setup", [True] * 6 + [False] * 3)
    res = owner.post("/api/v1/purchasing/suppliers", {"name": "茶葉行", "profile": {}})
    assert res.status_code == 200, res.text
    # 會計的兩步：新增銀行帳戶、期初餘額（上面已選「沒有期初餘額」，新增銀行帳戶後兩步都完成；
    # 步驟依序判定，前一步沒完成時後面的也顯示未完成）
    assert steps() == ("setup", [True] * 7 + [False, False])
    body = {"bank_code": "012", "account_no": "1234-5678-9012", "display_name": "活存"}
    res = owner.post("/api/v1/accounting/bank-accounts", body)
    assert res.status_code == 200, res.text
    # 八個設定步驟完成後進入第二段：選擇要練習的業務流程
    assert steps() == ("choose", [True] * 9)
    # GET /guide 與 view 相同
    assert owner.get("/api/v1/guide").json()["stage"] == "choose"
    # 還沒走完業務流程不能結束引導；略過後進入完整模式
    assert error(owner.post("/api/v1/guide/finish")) == (409, "guide_incomplete")
    res = owner.post("/api/v1/guide/skip")
    assert res.status_code == 200, res.text
    assert res.json()["mode"] == "full"
    # 重新開始時以目前的 seq 為起點，之前的紀錄不算（依序判定：前面的步驟沒完成，
    # 會計兩步即使目前狀態已完成也顯示為未完成，見 test_guide_accounting 的重新開始）
    res = owner.post("/api/v1/guide/restart")
    assert res.status_code == 200, res.text
    assert res.json()["stage"] == "setup"
    assert [s["done"] for s in res.json()["steps"]] == [True] + [False] * 8


def test_production_templates_use_twd(cloud: TestClient):
    """正式模式的範本不沿用模擬幣設定，也不列出模擬專用模組的相依。"""
    items = cloud.get("/api/templates").json()["items"]
    for item in items:
        assert item["default_config"] == {
            "currency": "TWD",
            "simulation": False,
            "real_finance": False,
        }
        assert "wallets" not in item["modules"]
        assert item["module_dependencies"] == {
            "purchasing": ["inventory", "crm"],
            "sales": ["inventory", "crm"],
            "retail": ["inventory", "sales"],
            "manufacturing": ["inventory", "purchasing"],
            "accounting": ["crm"],
            "einvoice": ["sales"],
            "channels": ["sales"],
            "logistics": ["sales", "channels"],
            "developer": ["channels"],
            "settlement_inbox": ["accounting", "channels"],
        }


def test_invitation_revoke_and_pending_list(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    sales = User(cloud.app, prod_engine, "sales@example.com")
    join(owner, sales, outbox, ["sales"])
    token = invite(owner, outbox, "x@example.com", ["warehouse"])
    pending = owner.get(f"{COMPANY}/invitations").json()["invitations"]
    assert [(i["email"], i["roles"]) for i in pending] == [("x@example.com", ["warehouse"])]
    invitation_id = pending[0]["id"]
    # 待接受的邀請（含 email）只給能管理成員的角色
    assert error(sales.get(f"{COMPANY}/invitations")) == (403, "permission_denied")
    assert error(sales.send("DELETE", f"{COMPANY}/invitations/{invitation_id}")) == (
        403,
        "permission_denied",
    )
    res = owner.send("DELETE", f"{COMPANY}/invitations/{invitation_id}")
    assert res.status_code == 200, res.text
    assert owner.get(f"{COMPANY}/invitations").json()["invitations"] == []
    assert error(owner.send("DELETE", f"{COMPANY}/invitations/{invitation_id}")) == (
        404,
        "invitation_missing",
    )
    assert error(owner.send("DELETE", f"{COMPANY}/invitations/not-a-uuid")) == (
        404,
        "invitation_missing",
    )
    invitee = User(cloud.app, prod_engine, "x@example.com")
    assert error(accept(invitee, token)) == (410, "token_invalid")


def test_invitation_void_when_inviter_loses_permission(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """邀請人已不能管理成員（被降級、移除或停用）時，他寄出的邀請不能再使用。"""
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    second = User(cloud.app, prod_engine, "second@example.com")
    join(owner, second, outbox, ["owner"])
    token = invite(second, outbox, "x@example.com", ["sales"])
    assert (
        owner.patch(f"{COMPANY}/members/{second.account_id}", {"roles": ["sales"]}).status_code
        == 200
    )
    invitee = User(cloud.app, prod_engine, "x@example.com")
    assert error(accept(invitee, token)) == (410, "token_invalid")
    # 以邀請連結建立帳號也一樣：邀請人的帳號被停用
    token = invite(owner, outbox, "y@example.com", ["sales"])
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET disabled_at = now() WHERE id = :id"), {"id": owner.account_id}
        )
    guest = TestClient(cloud.app, base_url="http://testserver")
    res = guest.post(
        f"{COMPANY}/invitations/signup",
        json={"token": token, "password": PASSWORD, "display_name": "乙"},
        headers={"Origin": ORIGIN},
    )
    assert error(res) == (410, "token_invalid")


def test_disabled_owner_does_not_count(cloud: TestClient, prod_engine: Engine, outbox: list):
    """停用帳號的 owner 不算有效的 owner：不能因此降級最後一位可用的 owner。"""
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    second = User(cloud.app, prod_engine, "second@example.com")
    join(owner, second, outbox, ["owner"])
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE account SET disabled_at = now() WHERE id = :id"), {"id": second.account_id}
        )
    path = f"{COMPANY}/members/{owner.account_id}"
    assert error(owner.patch(path, {"roles": ["sales"]})) == (409, "last_owner")
    assert error(owner.send("DELETE", path)) == (409, "last_owner")


def test_cloud_ignores_direct_bookkeeper_role(cloud: TestClient, prod_engine: Engine, outbox):
    """雲端版的記帳士只能經由事務所委任取得：直接寫進 membership_role 的 bookkeeper 不算。"""
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    member = User(cloud.app, prod_engine, "m@example.com")
    join(owner, member, outbox, ["sales"])
    keeper = User(cloud.app, prod_engine, "k@example.com")
    with prod_engine.begin() as conn:
        params = {"c": owner.company_id, "m": member.account_id, "k": keeper.account_id}
        conn.execute(
            text(
                "INSERT INTO membership (company_id, account_id, status, joined_at) "
                "VALUES (:c, :k, 'active', now())"
            ),
            params,
        )
        conn.execute(
            text(
                "INSERT INTO membership_role (company_id, account_id, role) "
                "VALUES (:c, :k, 'bookkeeper'), (:c, :m, 'bookkeeper')"
            ),
            params,
        )
    assert member.view()["roles"] == ["sales"]
    keeper.company_id = owner.company_id
    assert error(keeper.get("/api/v1/workspace/view")) == (404, "company_missing")
    assert keeper.client.get("/api/v1/auth/me").json()["companies"] == []
    me = member.client.get("/api/v1/auth/me").json()
    assert me["companies"][0]["roles"] == ["sales"]


def test_member_invite_sender_cap(cloud: TestClient, prod_engine: Engine, outbox: list):
    """F1：公司成員邀請也計入發起帳號每小時的邀請上限；第 21 封回 429 rate_limit
    （邀請人是 owner，不需要隱藏是否被擋下），不建立邀請、不寄信。"""
    from src.modules.auth import throttle

    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    path = f"{COMPANY}/members/invite"
    for i in range(throttle.INVITE_SENDER_LIMIT):
        res = owner.post(path, {"email": f"m{i}@example.com", "roles": ["sales"]})
        assert res.status_code == 200, (i, res.text)
    sent = len(outbox)
    res = owner.post(path, {"email": "over@example.com", "roles": ["sales"]})
    assert error(res) == (429, "rate_limit")
    assert len(outbox) == sent
    with prod_engine.connect() as conn:
        n = conn.execute(text("SELECT count(*) FROM invitation")).scalar_one()
    assert n == throttle.INVITE_SENDER_LIMIT
