"""記帳事務所、雙向委任、指派同仁與客戶清單（只在雲端正式模式）。"""

import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.platform import permissions
from tests.prod_helpers import CLOUD_MAIL, ORIGIN, SITE, TAX_IDS, User, error

FIRM = "/api/v1/firm"
ENGAGEMENTS = "/api/v1/company/engagements"
RECORDS = "/api/v1/crm/records"
CUSTOMERS = "/api/v1/crm/customers"
_FIRM_TOKEN_RE = re.compile(r"/accept-firm-invite#token=([0-9a-f]{64})")


@pytest.fixture
def cloud(make_prod_client) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def selfhosted(make_prod_client) -> TestClient:
    return make_prod_client()


# --- 輔助 ----------------------------------------------------------------------------


def create_firm(user: User, name: str = "大明記帳事務所", tax_id: str | None = None) -> str:
    body: dict = {"name": name}
    if tax_id is not None:
        body["tax_id"] = tax_id
    res = user.post(FIRM, body, company=None)
    assert res.status_code == 200, res.text
    assert res.json()["role"] == "firm_owner"
    return res.json()["firm"]["id"]


def add_staff(owner: User, staff: User, firm_id: str, outbox: list) -> None:
    res = owner.post(f"{FIRM}/{firm_id}/members/invite", {"email": staff.email}, company=None)
    assert res.status_code == 200, res.text
    m = _FIRM_TOKEN_RE.search(outbox[-1]["body"])
    assert m is not None, "邀請信沒有帶權杖的連結"
    res = staff.post(f"{FIRM}/invitations/accept", {"token": m.group(1)}, company=None)
    assert res.status_code == 200, res.text
    assert res.json()["role"] == "firm_staff"


def clients(user: User, firm_id: str) -> list[dict]:
    res = user.get(f"{FIRM}/{firm_id}/clients", company=None)
    assert res.status_code == 200, res.text
    return res.json()["clients"]


def company_engagements(owner: User) -> list[dict]:
    res = owner.get(ENGAGEMENTS)
    assert res.status_code == 200, res.text
    return res.json()["engagements"]


def read_crm(user: User, company_id: str):
    return user.client.get(
        RECORDS, params={"collection": "customers"}, headers={"X-Company-Id": company_id}
    )


def engage_by_company(owner: User, firm_owner: User, firm_id: str) -> str:
    """公司邀請事務所，事務所接受；回傳委任 id。"""
    res = owner.post(f"{ENGAGEMENTS}/invite", {"email": firm_owner.email})
    assert res.status_code == 202, res.text
    pending = [c for c in clients(firm_owner, firm_id) if c["company_id"] == owner.company_id]
    assert len(pending) == 1 and pending[0]["engagement_status"] == "pending"
    assert pending[0]["initiated_by"] == "company"
    eid = pending[0]["engagement_id"]
    res = firm_owner.post(f"{FIRM}/{firm_id}/engagements/{eid}/accept", company=None)
    assert res.status_code == 200, res.text
    return eid


def assign(firm_owner: User, firm_id: str, eid: str, *staff: User):
    return firm_owner.post(
        f"{FIRM}/{firm_id}/engagements/{eid}/assign",
        {"account_ids": [str(s.account_id) for s in staff]},
        company=None,
    )


def setup_parties(cloud: TestClient, engine: Engine, outbox: list):
    owner = User(cloud.app, engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="好客商行")
    boss = User(cloud.app, engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    staff = User(cloud.app, engine, "staff@firm.example.com")
    add_staff(boss, staff, firm_id, outbox)
    return owner, boss, staff, firm_id


# --- brief 指定的測試 ----------------------------------------------------------------


def test_company_invites_firm_and_assign(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    owner.create_customer("客戶甲")
    eid = engage_by_company(owner, boss, firm_id)
    # 1. 接受後委任生效
    [eng] = company_engagements(owner)
    assert eng["id"] == eid and eng["status"] == "active" and eng["firm"]["id"] == firm_id
    res = assign(boss, firm_id, eid, staff)
    assert res.status_code == 200, res.text
    # 2. 被指派的同仁以 bookkeeper 讀取 crm
    res = read_crm(staff, owner.company_id)
    assert res.status_code == 200, res.text
    assert [r["name"] for r in res.json()["items"]] == ["客戶甲"]
    staff.company_id = owner.company_id
    assert staff.view()["roles"] == ["bookkeeper"]
    # 3. 寫入 crm 回 403
    assert error(staff.post(CUSTOMERS, {"name": "不該寫入"})) == (403, "permission_denied")
    # 4. 以事務所身分操作：有效角色帶事務所 id（稽核紀錄的 firm_id 取自這裡）
    with Session(prod_engine) as db:
        roles, acting_firm = permissions.effective_roles(
            db, staff.account_id, uuid.UUID(owner.company_id)
        )
    assert roles == frozenset({"bookkeeper"})
    assert acting_firm == uuid.UUID(firm_id)
    # 公司自己的成員沒有事務所 id
    with Session(prod_engine) as db:
        _roles, own_firm = permissions.effective_roles(
            db, owner.account_id, uuid.UUID(owner.company_id)
        )
    assert own_firm is None
    pytest.skip("等 Task 6 合併後接上稽核")


def test_firm_invites_company(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, _staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    res = boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None)
    assert res.status_code == 202, res.text
    assert outbox[-1]["to"] == owner.email
    # 接受之前沒有存取權
    assert error(read_crm(boss, owner.company_id)) == (404, "company_missing")
    [eng] = company_engagements(owner)
    assert (eng["status"], eng["initiated_by"]) == ("pending", "firm")
    assert eng["firm"]["name"] == "大明記帳事務所"
    # 發起的一方不能自己接受
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eng['id']}/accept", company=None)
    assert error(res) == (409, "engagement_state")
    res = owner.post(f"{ENGAGEMENTS}/{eng['id']}/accept")
    assert res.status_code == 200, res.text
    assert company_engagements(owner)[0]["status"] == "active"
    # firm_owner 不需要指派就能存取
    assert read_crm(boss, owner.company_id).status_code == 200
    [client] = clients(boss, firm_id)
    assert client == client | {
        "company_id": owner.company_id,
        "name": "好客商行",
        "tax_id": TAX_IDS[0],
        "engagement_status": "active",
    }


def test_unassigned_staff_no_access(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    engage_by_company(owner, boss, firm_id)
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")
    assert read_crm(boss, owner.company_id).status_code == 200


def test_ended_engagement_revokes_next_request(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    eid = engage_by_company(owner, boss, firm_id)
    assert assign(boss, firm_id, eid, staff).status_code == 200
    assert read_crm(staff, owner.company_id).status_code == 200
    res = owner.post(f"{ENGAGEMENTS}/{eid}/end")
    assert res.status_code == 200, res.text
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")
    assert error(read_crm(boss, owner.company_id)) == (404, "company_missing")
    [eng] = company_engagements(owner)
    assert eng["status"] == "ended" and eng["ended_at"] is not None
    # 結束後可以重新邀請（同一對只限制 pending 或 active）
    res = owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})
    assert res.status_code == 202
    assert sorted(e["status"] for e in company_engagements(owner)) == ["ended", "pending"]


def test_firm_ends_engagement(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    eid = engage_by_company(owner, boss, firm_id)
    assert assign(boss, firm_id, eid, staff).status_code == 200
    # 同仁不能結束委任
    res = staff.post(f"{FIRM}/{firm_id}/engagements/{eid}/end", company=None)
    assert error(res) == (403, "permission_denied")
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eid}/end", company=None)
    assert res.status_code == 200, res.text
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")
    assert error(read_crm(boss, owner.company_id)) == (404, "company_missing")
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eid}/end", company=None)
    assert error(res) == (409, "engagement_state")


def test_staff_removed_from_firm_loses_all_clients(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    other = User(cloud.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    e1 = engage_by_company(owner, boss, firm_id)
    e2 = engage_by_company(other, boss, firm_id)
    assert assign(boss, firm_id, e1, staff).status_code == 200
    assert assign(boss, firm_id, e2, staff).status_code == 200
    assert read_crm(staff, owner.company_id).status_code == 200
    assert read_crm(staff, other.company_id).status_code == 200
    res = boss.send("DELETE", f"{FIRM}/{firm_id}/members/{staff.account_id}", company=None)
    assert res.status_code == 200, res.text
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")
    assert error(read_crm(staff, other.company_id)) == (404, "company_missing")
    # 也看不到事務所與客戶清單
    assert error(staff.get(f"{FIRM}/{firm_id}/clients", company=None)) == (404, "firm_missing")
    me = staff.client.get("/api/v1/auth/me").json()
    assert me["firms"] == []
    # firm_owner 不能被移除
    res = boss.send("DELETE", f"{FIRM}/{firm_id}/members/{boss.account_id}", company=None)
    assert error(res) == (409, "last_owner")


def test_engagement_invite_indistinguishable(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)

    def invite_firm(email: str):
        return owner.post(f"{ENGAGEMENTS}/invite", {"email": email})

    def invite_company(email: str):
        return boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": email}, company=None)

    # 公司邀請事務所：不存在的 email、存在但不是 firm_owner（同仁）、正確的 firm_owner
    responses = [invite_firm(e) for e in ("nobody@example.com", staff.email, boss.email)]
    assert {r.status_code for r in responses} == {202}
    assert all(r.json() == responses[0].json() for r in responses)
    assert all(set(r.headers) == set(responses[0].headers) for r in responses)
    # 三封信都會寄出（對方是 firm_owner 時是委任通知，否則是加入邀請）
    assert [m["to"] for m in outbox[-3:]] == ["nobody@example.com", staff.email, boss.email]
    # 事務所邀請公司：不存在的 email、存在但不是公司老闆、正確的公司老闆
    responses += [invite_company(e) for e in ("ghost@example.com", staff.email, owner.email)]
    assert all(r.status_code == 202 and r.json() == responses[0].json() for r in responses)
    with prod_engine.connect() as conn:
        count = conn.execute(text("SELECT count(*) FROM engagement")).scalar_one()
    # 公司已邀請過這家事務所（pending），事務所再邀請同一家公司不新增
    assert count == 1
    # 重複送出：仍是 202，不新增
    assert invite_firm(boss.email).json() == responses[0].json()
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM engagement")).scalar_one() == 1


def test_clients_list(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    other = User(cloud.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    e1 = engage_by_company(owner, boss, firm_id)
    engage_by_company(other, boss, firm_id)
    assert assign(boss, firm_id, e1, staff).status_code == 200
    owner_view = clients(boss, firm_id)
    assert sorted(c["name"] for c in owner_view) == ["乙公司", "好客商行"]
    staff_view = clients(staff, firm_id)
    assert [
        {k: c[k] for k in ("company_id", "name", "tax_id", "engagement_status")} for c in staff_view
    ] == [
        {
            "company_id": owner.company_id,
            "name": "好客商行",
            "tax_id": TAX_IDS[0],
            "engagement_status": "active",
        }
    ]
    # 指派以整份清單取代：清空後同仁就看不到
    assert assign(boss, firm_id, e1).status_code == 200
    assert clients(staff, firm_id) == []
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")


def test_firm_absent_in_self_hosted(selfhosted: TestClient, prod_engine: Engine):
    user = User(selfhosted.app, prod_engine, "owner@example.com")
    user.create_company(TAX_IDS[0])
    assert error(user.post(FIRM, {"name": "事務所"}, company=None)) == (
        404,
        "not_available_in_production",
    )
    fake = str(uuid.uuid4())
    for path in (f"{FIRM}/{fake}", f"{FIRM}/{fake}/clients", ENGAGEMENTS):
        assert error(user.get(path)) == (404, "not_available_in_production"), path
    for path in (f"{ENGAGEMENTS}/invite", f"{FIRM}/invitations/accept"):
        assert error(user.post(path, {"email": "a@example.com"})) == (
            404,
            "not_available_in_production",
        ), path


# --- 其他 ----------------------------------------------------------------------------


def test_firm_create_read_and_me(cloud: TestClient, prod_engine: Engine, outbox: list):
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    res = boss.post(FIRM, {"name": "  ", "tax_id": None}, company=None)
    assert error(res) == (422, "name_invalid")
    res = boss.post(FIRM, {"name": "事務所", "tax_id": "22099132"}, company=None)
    assert error(res) == (422, "tax_id_invalid")
    firm_id = create_firm(boss, tax_id=TAX_IDS[2])
    staff = User(cloud.app, prod_engine, "staff@firm.example.com")
    add_staff(boss, staff, firm_id, outbox)
    res = boss.get(f"{FIRM}/{firm_id}", company=None)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["firm"] == body["firm"] | {
        "id": firm_id,
        "name": "大明記帳事務所",
        "tax_id": TAX_IDS[2],
    }
    assert body["role"] == "firm_owner"
    assert sorted((m["email"], m["role"]) for m in body["members"]) == [
        ("boss@firm.example.com", "firm_owner"),
        ("staff@firm.example.com", "firm_staff"),
    ]
    me = staff.client.get("/api/v1/auth/me").json()
    assert me["firms"] == [
        {"id": firm_id, "name": "大明記帳事務所", "tax_id": TAX_IDS[2], "role": "firm_staff"}
    ]
    # 不是成員：與事務所不存在相同
    stranger = User(cloud.app, prod_engine, "stranger@example.com")
    assert error(stranger.get(f"{FIRM}/{firm_id}", company=None)) == (404, "firm_missing")
    assert error(stranger.get(f"{FIRM}/{uuid.uuid4()}", company=None)) == (404, "firm_missing")
    # 同仁不能邀請
    res = staff.post(f"{FIRM}/{firm_id}/members/invite", {"email": "x@example.com"}, company=None)
    assert error(res) == (403, "permission_denied")


def test_firm_invitation_email_bound_and_single_use(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    res = boss.post(
        f"{FIRM}/{firm_id}/members/invite", {"email": "Staff@Firm.example.com"}, company=None
    )
    assert res.status_code == 200, res.text
    token = _FIRM_TOKEN_RE.search(outbox[-1]["body"]).group(1)
    # 權杖只存雜湊
    with prod_engine.connect() as conn:
        stored = conn.execute(text("SELECT token_hash FROM firm_invitation")).scalar_one()
    assert token not in stored
    wrong = User(cloud.app, prod_engine, "wrong@example.com")
    res = wrong.post(f"{FIRM}/invitations/accept", {"token": token}, company=None)
    assert error(res) == (403, "invitation_email_mismatch")
    # 公司邀請的接受路由不接受事務所的權杖
    staff = User(cloud.app, prod_engine, "staff@firm.example.com")
    res = staff.post("/api/v1/company/invitations/accept", {"token": token}, company=None)
    assert error(res) == (410, "token_invalid")
    res = staff.post(f"{FIRM}/invitations/accept", {"token": token}, company=None)
    assert res.status_code == 200, res.text
    res = staff.post(f"{FIRM}/invitations/accept", {"token": token}, company=None)
    assert error(res) == (410, "token_invalid")
    # 已是成員時再邀請：409
    res = boss.post(f"{FIRM}/{firm_id}/members/invite", {"email": staff.email}, company=None)
    assert error(res) == (409, "member_exists")


def test_engagement_decline_and_permissions(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    # 公司裡的業務沒有 company:manage_engagements
    res = owner.post(
        "/api/v1/company/members/invite", {"email": "sales@example.com", "roles": ["sales"]}
    )
    assert res.status_code == 200, res.text
    token = re.search(r"#token=([0-9a-f]{64})", outbox[-1]["body"]).group(1)
    sales = User(cloud.app, prod_engine, "sales@example.com")
    res = sales.post("/api/v1/company/invitations/accept", {"token": token}, company=None)
    assert res.status_code == 200, res.text
    sales.company_id, sales.csrf = owner.company_id, res.json()["csrf"]
    assert error(sales.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})) == (
        403,
        "permission_denied",
    )
    assert error(sales.get(ENGAGEMENTS)) == (403, "permission_denied")
    # 事務所發起，公司拒絕
    res = boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None)
    assert res.status_code == 202
    [eng] = company_engagements(owner)
    res = owner.post(f"{ENGAGEMENTS}/{eng['id']}/decline")
    assert res.status_code == 200, res.text
    assert company_engagements(owner)[0]["status"] == "declined"
    assert error(owner.post(f"{ENGAGEMENTS}/{eng['id']}/accept")) == (409, "engagement_state")
    assert error(read_crm(boss, owner.company_id)) == (404, "company_missing")
    # 公司發起，事務所拒絕；同仁不能處理
    assert owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email}).status_code == 202
    pending = [c for c in clients(boss, firm_id) if c["engagement_status"] == "pending"]
    eid = pending[0]["engagement_id"]
    res = staff.post(f"{FIRM}/{firm_id}/engagements/{eid}/decline", company=None)
    assert error(res) == (403, "permission_denied")
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eid}/decline", company=None)
    assert res.status_code == 200, res.text
    # 別家公司或不存在的委任
    assert error(owner.post(f"{ENGAGEMENTS}/{uuid.uuid4()}/end")) == (404, "engagement_missing")
    other_firm = User(cloud.app, prod_engine, "other@firm.example.com")
    other_id = create_firm(other_firm, name="別家事務所")
    res = other_firm.post(f"{FIRM}/{other_id}/engagements/{eid}/end", company=None)
    assert error(res) == (404, "engagement_missing")


def test_assign_requires_active_staff(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    eid = engage_by_company(owner, boss, firm_id)
    stranger = User(cloud.app, prod_engine, "stranger@example.com")
    assert error(assign(boss, firm_id, eid, stranger)) == (422, "assignees_invalid")
    assert error(assign(staff, firm_id, eid, staff)) == (403, "permission_denied")
    res = boss.post(
        f"{FIRM}/{firm_id}/engagements/{eid}/assign", {"account_ids": "x"}, company=None
    )
    assert error(res) == (422, "assignees_invalid")


def test_open_engagement_unique_index(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, _staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    insert = text(
        "INSERT INTO engagement (company_id, firm_id, status, initiated_by) "
        "VALUES (:c, :f, 'pending', 'company') ON CONFLICT DO NOTHING RETURNING id"
    )
    params = {"c": owner.company_id, "f": firm_id}
    with prod_engine.begin() as conn:
        assert conn.execute(insert, params).first() is not None
        assert conn.execute(insert, params).first() is None


def test_firm_routes_need_origin_and_csrf(cloud: TestClient, prod_engine: Engine):
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    res = boss.client.post(FIRM, json={"name": "事務所"}, headers={"Origin": ORIGIN})
    assert error(res) == (403, "csrf_invalid")
    res = TestClient(cloud.app).post(FIRM, json={"name": "事務所"}, headers={"Origin": ORIGIN})
    assert error(res) == (401, "auth_required")


def test_inactive_firm_member_loses_access_even_if_assigned(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """存取權以事務所成員資格為準：即使指派紀錄還在，成員資格不是 active 就沒有存取權。"""
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    eid = engage_by_company(owner, boss, firm_id)
    assert assign(boss, firm_id, eid, staff).status_code == 200
    assert read_crm(staff, owner.company_id).status_code == 200
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE firm_member SET status = 'removed', removed_at = now() "
                "WHERE account_id = :a"
            ),
            {"a": staff.account_id},
        )
        assert conn.execute(text("SELECT count(*) FROM engagement_assignment")).scalar_one() == 1
    assert error(read_crm(staff, owner.company_id)) == (404, "company_missing")
