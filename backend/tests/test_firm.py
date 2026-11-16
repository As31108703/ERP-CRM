"""記帳事務所、雙向委任、指派同仁與客戶清單（只在雲端正式模式）。"""

import re
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.auth import throttle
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
    assert res.status_code == 202, res.text
    m = _FIRM_TOKEN_RE.search(outbox[-1]["body"])
    assert m is not None, "邀請信沒有帶權杖的連結"
    res = staff.post(f"{FIRM}/invitations/accept", {"token": m.group(1)}, company=None)
    assert res.status_code == 200, res.text
    assert res.json()["role"] == "firm_staff"


def clients(user: User, firm_id: str) -> list[dict]:
    res = user.get(f"{FIRM}/{firm_id}/clients", company=None)
    assert res.status_code == 200, res.text
    return res.json()["clients"]


def firm_outgoing(user: User, firm_id: str) -> list[dict]:
    res = user.get(f"{FIRM}/{firm_id}/clients", company=None)
    assert res.status_code == 200, res.text
    return res.json()["outgoing"]


def company_engagements(owner: User) -> list[dict]:
    res = owner.get(ENGAGEMENTS)
    assert res.status_code == 200, res.text
    return res.json()["engagements"]


def company_outgoing(owner: User) -> list[dict]:
    res = owner.get(ENGAGEMENTS)
    assert res.status_code == 200, res.text
    return res.json()["outgoing"]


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
    # 事務所層級的操作寫入稽核紀錄：帶事務所 id 與客戶公司 id，公司的稽核頁看得到
    with Session(prod_engine) as db:
        row = db.execute(
            text(
                "SELECT firm_id, company_id, account_id FROM audit_log"
                " WHERE event = 'firm.engagement_assign'"
            )
        ).one()
    assert row.firm_id == uuid.UUID(firm_id)
    assert row.company_id == uuid.UUID(owner.company_id)
    assert row.account_id == boss.account_id
    events = [i["event"] for i in owner.get("/api/v1/company/audit").json()["items"]]
    assert "firm.engagement_assign" in events


def test_firm_invites_company(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, _staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    res = boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None)
    assert res.status_code == 202, res.text
    assert outbox[-1]["to"] == owner.email
    # 接受之前沒有存取權，發起方也看不到對方是誰：只有自己的寄出紀錄
    assert error(read_crm(boss, owner.company_id)) == (404, "company_missing")
    assert clients(boss, firm_id) == []
    [sent] = firm_outgoing(boss, firm_id)
    assert set(sent) == {"invite_id", "invitee_email", "sent_at", "status"}
    assert (sent["invitee_email"], sent["status"]) == (owner.email, "pending")
    # 收到邀請的一方看得到發起方（發起方自己選擇揭露）
    [eng] = company_engagements(owner)
    assert (eng["status"], eng["initiated_by"]) == ("pending", "firm")
    assert eng["firm"]["name"] == "大明記帳事務所"
    # 發起的一方不能自己接受（對它而言這筆委任尚不存在）
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eng['id']}/accept", company=None)
    assert error(res) == (404, "engagement_missing")
    res = owner.post(f"{ENGAGEMENTS}/{eng['id']}/accept")
    assert res.status_code == 200, res.text
    assert company_engagements(owner)[0]["status"] == "active"
    assert firm_outgoing(boss, firm_id)[0]["status"] == "accepted"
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
    # 結束後可以重新邀請（同一對只限制 pending 或 active）；新的邀請在對方接受前只出現在
    # 寄出紀錄
    res = owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})
    assert res.status_code == 202
    assert [e["status"] for e in company_engagements(owner)] == ["ended"]
    assert [o["status"] for o in company_outgoing(owner)] == ["pending"]
    assert [c["engagement_status"] for c in clients(boss, firm_id)] == ["pending"]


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


_FAKE = "00000000-0000-4000-8000-000000000001"
_SELF_HOSTED_ROUTES = [
    ("POST", FIRM),
    ("GET", f"{FIRM}/{_FAKE}"),
    ("GET", f"{FIRM}/{_FAKE}/clients"),
    ("POST", f"{FIRM}/invitations/accept"),
    ("POST", f"{FIRM}/{_FAKE}/members/invite"),
    ("DELETE", f"{FIRM}/{_FAKE}/members/{_FAKE}"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/invite"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/{_FAKE}/accept"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/{_FAKE}/decline"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/{_FAKE}/assign"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/{_FAKE}/end"),
    ("POST", f"{FIRM}/{_FAKE}/engagements/invites/{_FAKE}/revoke"),
    ("GET", ENGAGEMENTS),
    ("POST", f"{ENGAGEMENTS}/invite"),
    ("POST", f"{ENGAGEMENTS}/{_FAKE}/accept"),
    ("POST", f"{ENGAGEMENTS}/{_FAKE}/decline"),
    ("POST", f"{ENGAGEMENTS}/{_FAKE}/end"),
    ("POST", f"{ENGAGEMENTS}/invites/{_FAKE}/revoke"),
]


@pytest.mark.parametrize(("method", "path"), _SELF_HOSTED_ROUTES)
def test_firm_absent_in_self_hosted(
    selfhosted: TestClient, prod_engine: Engine, method: str, path: str
):
    user = User(selfhosted.app, prod_engine, "owner@example.com")
    user.create_company(TAX_IDS[0])
    if method == "GET":
        res = user.get(path)
    else:
        res = user.send(method, path, {"email": "a@example.com"})
    assert error(res) == (404, "not_available_in_production")


@pytest.mark.parametrize(("method", "path"), _SELF_HOSTED_ROUTES)
def test_firm_absent_in_simulation(client: TestClient, method: str, path: str):
    res = client.request(method, path, json={}, headers={"Origin": ORIGIN})
    assert error(res) == (404, "not_found")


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
    # 角色的白話名稱由後端給（Ruling T13-roles）
    assert sorted(m["role_label"] for m in body["members"]) == ["事務所同仁", "事務所負責人"]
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
    assert res.status_code == 202, res.text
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


# --- 修正回合 1 ----------------------------------------------------------------------

_FOOTER = "本信由平台代寄，若不認識寄件者請忽略"


def _normalized(payload: dict) -> dict:
    """把寄出紀錄中隨每次送出而不同的值（id、email、時間）換成佔位字串，只留結構。"""
    out = dict(payload)
    out["outgoing"] = [
        o | {"invite_id": "*", "invitee_email": "*", "sent_at": "*"} for o in payload["outgoing"]
    ]
    return out


def test_initiator_cannot_see_counterpart_before_acceptance(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """C1：對方接受之前，發起方的清單只有自己的寄出紀錄；不論 email 不存在、不是負責人，
    或是兩家公司／事務所的負責人，清單結構與筆數完全相同。"""
    User(cloud.app, prod_engine, "plain@example.com")
    multi = User(cloud.app, prod_engine, "multi@example.com")
    c1 = multi.create_company(TAX_IDS[3], name="多家甲")
    c2 = multi.create_company(TAX_IDS[4], name="多家乙")
    firm_multi = User(cloud.app, prod_engine, "firmmulti@example.com")
    f_a = create_firm(firm_multi, name="事務所甲")
    create_firm(firm_multi, name="事務所乙")
    kinds = ("nobody@example.com", "plain@example.com")

    # 事務所發起：三家事務所各寄給一種 email
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firms = [create_firm(boss, name=f"事務所{i}") for i in range(3)]
    for firm_id, email in zip(firms, (*kinds, multi.email), strict=True):
        res = boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": email}, company=None)
        assert (res.status_code, res.json()) == (202, {"status": "sent"})
    views = [boss.get(f"{FIRM}/{f}/clients", company=None).json() for f in firms]
    assert all(_normalized(v) == _normalized(views[0]) for v in views)
    assert views[0]["clients"] == [] and len(views[0]["outgoing"]) == 1
    assert [v["outgoing"][0]["invitee_email"] for v in views] == [*kinds, multi.email]
    # 收到邀請的一方（兩家公司）都看得到發起的事務所
    for cid in (c1, c2):
        [eng] = multi.get(ENGAGEMENTS, company=cid).json()["engagements"]
        assert (eng["status"], eng["firm"]["name"]) == ("pending", "事務所2")
    # 對方接受其中一家之後，發起方才看得到那一家公司
    res = multi.post(f"{ENGAGEMENTS}/{eng['id']}/accept", company=c2)
    assert res.status_code == 200, res.text
    assert [c["name"] for c in clients(boss, firms[2])] == ["多家乙"]
    assert firm_outgoing(boss, firms[2])[0]["status"] == "accepted"

    # 公司發起：同一位老闆的三家公司各寄給一種 email
    owner = User(cloud.app, prod_engine, "owner@example.com")
    companies = [owner.create_company(TAX_IDS[i], name=f"公司{i}") for i in range(3)]
    for cid, email in zip(companies, (*kinds, firm_multi.email), strict=True):
        res = owner.post(f"{ENGAGEMENTS}/invite", {"email": email}, company=cid)
        assert (res.status_code, res.json()) == (202, {"status": "sent"})
    views = [owner.get(ENGAGEMENTS, company=c).json() for c in companies]
    assert all(_normalized(v) == _normalized(views[0]) for v in views)
    assert views[0]["engagements"] == [] and len(views[0]["outgoing"]) == 1
    # 收到邀請的事務所看得到發起的公司
    assert [c["name"] for c in clients(firm_multi, f_a)] == ["公司2"]


def test_member_and_bookkeeper_acts_as_member(cloud: TestClient, prod_engine: Engine, outbox: list):
    """I1：同時是公司直接成員（業務）與被指派的事務所同仁時，角色是兩者的聯集，但不帶
    firm_id（以自己的公司角色操作，不是代表事務所）。"""
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    res = owner.post("/api/v1/company/members/invite", {"email": staff.email, "roles": ["sales"]})
    assert res.status_code == 200, res.text
    token = re.search(r"/accept-invite#token=([0-9a-f]{64})", outbox[-1]["body"]).group(1)
    res = staff.post("/api/v1/company/invitations/accept", {"token": token}, company=None)
    assert res.status_code == 200, res.text
    eid = engage_by_company(owner, boss, firm_id)
    assert assign(boss, firm_id, eid, staff).status_code == 200
    with Session(prod_engine) as db:
        roles, acting_firm = permissions.effective_roles(
            db, staff.account_id, uuid.UUID(owner.company_id)
        )
    assert roles == frozenset({"sales", "bookkeeper"})
    assert acting_firm is None


def test_invite_sender_cap(cloud: TestClient, prod_engine: Engine, outbox: list):
    """I2：每個發起帳號每小時 20 次（委任邀請與同仁邀請合計）；超過時回應相同，但不建立
    任何紀錄、不寄信。"""
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    limit = throttle.INVITE_SENDER_LIMIT
    for i in range(limit - 1):
        res = boss.post(
            f"{FIRM}/{firm_id}/engagements/invite", {"email": f"c{i}@example.com"}, company=None
        )
        assert (res.status_code, res.json()) == (202, {"status": "sent"})
    res = boss.post(f"{FIRM}/{firm_id}/members/invite", {"email": "s0@example.com"}, company=None)
    assert (res.status_code, res.json()) == (202, {"status": "sent"})
    sent = len(outbox)
    assert sent == limit
    # 第 21 次起：回應不變，什麼都不建立、不寄
    res = boss.post(
        f"{FIRM}/{firm_id}/engagements/invite", {"email": "over@example.com"}, company=None
    )
    assert (res.status_code, res.json()) == (202, {"status": "sent"})
    res = boss.post(f"{FIRM}/{firm_id}/members/invite", {"email": "s1@example.com"}, company=None)
    assert (res.status_code, res.json()) == (202, {"status": "sent"})
    assert len(outbox) == sent
    assert len(firm_outgoing(boss, firm_id)) == limit - 1
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM firm_invitation")).scalar_one() == 1
    # 公司端的委任邀請也計入同一位帳號（另一位帳號不受影響）
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    assert owner.post(f"{ENGAGEMENTS}/invite", {"email": "x@example.com"}).status_code == 202
    assert len(company_outgoing(owner)) == 1


def test_invite_mail_quota_separate_and_footer(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """I2：邀請信有自己的收件人額度，不會用掉收件人的驗證與重設密碼額度；信尾有代寄聲明，
    寄件者名稱只以純文字出現。"""
    victim = User(cloud.app, prod_engine, "victim@example.com")
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firms = [create_firm(boss, name="事務所0")]
    # 同一個事務所寄給同一個人：超過（事務所, 收件人）的額度就不寄
    for firm_id in firms * (throttle.INVITE_MAIL_LIMIT + 2):
        res = boss.post(
            f"{FIRM}/{firm_id}/engagements/invite", {"email": victim.email}, company=None
        )
        assert res.status_code == 202
    invites = [m for m in outbox if m["to"] == victim.email]
    assert len(invites) == throttle.INVITE_MAIL_LIMIT
    assert all(_FOOTER in m["body"] for m in invites)
    assert "「事務所0」" in invites[0]["body"]
    assert "http" not in invites[0]["body"].split("「事務所0」")[0]
    # 收件人自己的重設密碼信不受影響
    res = TestClient(cloud.app).post(
        "/api/v1/auth/password/forgot", json={"email": victim.email}, headers={"Origin": ORIGIN}
    )
    assert res.status_code == 202
    assert outbox[-1]["to"] == victim.email and "重設密碼" in outbox[-1]["subject"]
    # 其他邀請信也有代寄聲明：事務所同仁邀請、公司邀請事務所、公司成員邀請
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0])
    boss.post(f"{FIRM}/{firms[0]}/members/invite", {"email": "s@example.com"}, company=None)
    owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})
    owner.post("/api/v1/company/members/invite", {"email": "m@example.com", "roles": ["sales"]})
    assert all(_FOOTER in m["body"] for m in outbox[-3:])


def test_invite_revoke(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, _staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    assert owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email}).status_code == 202
    [sent] = company_outgoing(owner)
    res = owner.post(f"{ENGAGEMENTS}/invites/{sent['invite_id']}/revoke")
    assert res.status_code == 200, res.text
    assert company_outgoing(owner)[0]["status"] == "revoked"
    assert clients(boss, firm_id) == []
    # 事務所端撤回
    boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None)
    [sent] = firm_outgoing(boss, firm_id)
    res = boss.post(
        f"{FIRM}/{firm_id}/engagements/invites/{sent['invite_id']}/revoke", company=None
    )
    assert res.status_code == 200, res.text
    assert company_engagements(owner)[0]["status"] == "ended"
    # 別人的寄出紀錄
    res = owner.post(f"{ENGAGEMENTS}/invites/{sent['invite_id']}/revoke")
    assert error(res) == (404, "invite_missing")


def _second_session(cloud: TestClient, engine: Engine, user: User) -> User:
    other = User(cloud.app, engine, user.email, create=False)
    other.account_id, other.company_id = user.account_id, user.company_id
    return other


def test_concurrent_duplicate_invite_single_engagement(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    owner, boss, _staff, _firm_id = setup_parties(cloud, prod_engine, outbox)
    twin = _second_session(cloud, prod_engine, owner)
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda u: u.post(f"{ENGAGEMENTS}/invite", {"email": boss.email}), (owner, twin)
            )
        )
    assert [r.status_code for r in results] == [202, 202]
    with prod_engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM engagement WHERE status = 'pending'")
            ).scalar_one()
            == 1
        )
        assert conn.execute(text("SELECT count(*) FROM engagement_invite")).scalar_one() == 1


def test_concurrent_accept_and_end(cloud: TestClient, prod_engine: Engine, outbox: list):
    owner, boss, _staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    # 公司接受與事務所撤回（結束 pending）同時發生：只會有一個結果生效
    boss.post(f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None)
    [sent] = firm_outgoing(boss, firm_id)
    [eng] = company_engagements(owner)
    with ThreadPoolExecutor(2) as pool:
        accept = pool.submit(owner.post, f"{ENGAGEMENTS}/{eng['id']}/accept")
        revoke = pool.submit(
            boss.post,
            f"{FIRM}/{firm_id}/engagements/invites/{sent['invite_id']}/revoke",
            company=None,
        )
        accept_res, revoke_res = accept.result(), revoke.result()
    assert revoke_res.status_code == 200
    status = company_engagements(owner)[0]["status"]
    if accept_res.status_code == 200:
        assert status == "active"
    else:
        assert error(accept_res) == (409, "engagement_state") and status == "ended"
    # 雙方同時結束 active 的委任：一個成功、一個 409
    if status != "active":
        res = owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})
        assert res.status_code == 202
        pending = [c for c in clients(boss, firm_id) if c["engagement_status"] == "pending"]
        res = boss.post(
            f"{FIRM}/{firm_id}/engagements/{pending[0]['engagement_id']}/accept", company=None
        )
        assert res.status_code == 200
    [active] = [e for e in company_engagements(owner) if e["status"] == "active"]
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(owner.post, f"{ENGAGEMENTS}/{active['id']}/end")
        b = pool.submit(boss.post, f"{FIRM}/{firm_id}/engagements/{active['id']}/end", company=None)
        codes = sorted([a.result().status_code, b.result().status_code])
    assert codes == [200, 409]


def test_pending_firm_actions_hidden_from_initiating_company_audit(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """公司發起、事務所尚未接受時，事務所的預先指派與拒絕不出現在公司的稽核頁
    （否則公司在對方接受之前就得知對方是誰與其回應）；事務所範圍的紀錄仍然保留。"""
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    res = owner.post(f"{ENGAGEMENTS}/invite", {"email": boss.email})
    assert res.status_code == 202, res.text
    [pending] = [c for c in clients(boss, firm_id) if c["company_id"] == owner.company_id]
    eid = pending["engagement_id"]
    assert assign(boss, firm_id, eid, staff).status_code == 200
    res = boss.post(f"{FIRM}/{firm_id}/engagements/{eid}/decline", company=None)
    assert res.status_code == 200, res.text

    events = [i["event"] for i in owner.get("/api/v1/company/audit").json()["items"]]
    assert not any(e.startswith("firm.") for e in events)
    with Session(prod_engine) as db:
        rows = db.execute(
            text(
                "SELECT event, company_id, firm_id FROM audit_log"
                " WHERE event IN ('firm.engagement_assign', 'firm.engagement_decline')"
            )
        ).all()
    assert sorted(r.event for r in rows) == ["firm.engagement_assign", "firm.engagement_decline"]
    assert all(r.company_id is None and r.firm_id == uuid.UUID(firm_id) for r in rows)


# --- 最終修正波次 ----------------------------------------------------------------------


def test_invite_mail_quota_per_sender_and_recipient(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """F2：邀請信的收件人額度以（發起的公司或事務所, 收件 email）計：A 事務所寄滿之後，
    B 公司寄給同一個人仍寄得出。"""
    victim = "victim@example.com"
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firm_a = create_firm(boss, name="甲事務所")
    for _ in range(throttle.INVITE_MAIL_LIMIT + 2):
        res = boss.post(f"{FIRM}/{firm_a}/engagements/invite", {"email": victim}, company=None)
        assert res.status_code == 202
    assert sum(m["to"] == victim for m in outbox) == throttle.INVITE_MAIL_LIMIT
    # 同一個事務所的同仁邀請也計入同一個（事務所, 收件人）額度
    boss.post(f"{FIRM}/{firm_a}/members/invite", {"email": victim}, company=None)
    assert sum(m["to"] == victim for m in outbox) == throttle.INVITE_MAIL_LIMIT
    # B 公司：成員邀請與委任邀請都寄得出
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="乙公司")
    res = owner.post("/api/v1/company/members/invite", {"email": victim, "roles": ["sales"]})
    assert res.status_code == 200, res.text
    assert outbox[-1]["to"] == victim
    assert owner.post(f"{ENGAGEMENTS}/invite", {"email": victim}).status_code == 202
    assert sum(m["to"] == victim for m in outbox) == throttle.INVITE_MAIL_LIMIT + 2


def test_invite_mail_global_recipient_cap(cloud: TestClient, prod_engine: Engine):
    """F2：每個收件 email 另有全域每小時上限；單一發起方超過自己的額度後不再消耗全域額度。"""
    from src.core import clock

    now = clock.utcnow()
    key = "victim@example.com"
    with Session(prod_engine) as db:
        noisy = uuid.uuid4()
        for _ in range(throttle.INVITE_MAIL_GLOBAL_LIMIT * 2):
            throttle.allow_invite_mail(db, noisy, key, now)
        scopes = [uuid.uuid4() for _ in range(throttle.INVITE_MAIL_GLOBAL_LIMIT)]
        allowed = [
            throttle.allow_invite_mail(db, scope, key, now)
            for scope in scopes
            for _ in range(throttle.INVITE_MAIL_LIMIT)
        ]
        total = throttle.INVITE_MAIL_LIMIT + sum(allowed)
        assert total == throttle.INVITE_MAIL_GLOBAL_LIMIT
        # 其他收件人不受影響
        assert throttle.allow_invite_mail(db, uuid.uuid4(), "other@example.com", now)
        db.rollback()


def test_switch_into_client_company_audits_firm(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """F3：記帳士以委任身分切進客戶公司，company.switch 稽核紀錄帶事務所 id；
    F4：公司的稽核頁回傳事務所名稱。"""
    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    eid = engage_by_company(owner, boss, firm_id)
    assert assign(boss, firm_id, eid, staff).status_code == 200
    res = staff.post("/api/v1/company/switch", {"company_id": owner.company_id}, company=None)
    assert res.status_code == 200, res.text
    with prod_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT firm_id, company_id FROM audit_log"
                " WHERE event = 'company.switch' AND account_id = :a"
            ),
            {"a": staff.account_id},
        ).one()
    assert row.firm_id == uuid.UUID(firm_id)
    assert row.company_id == uuid.UUID(owner.company_id)
    # 公司自己的 owner 切換時不帶事務所
    assert owner.post("/api/v1/company/switch", {"company_id": owner.company_id}, company=None)
    items = owner.get("/api/v1/company/audit").json()["items"]
    switches = [i for i in items if i["event"] == "company.switch"]
    by_actor = {i["actor"]["id"]: i for i in switches}
    assert by_actor[str(staff.account_id)]["firm"] == {"id": firm_id, "name": "大明記帳事務所"}
    assert by_actor[str(owner.account_id)]["firm"] is None
    assign_item = next(i for i in items if i["event"] == "firm.engagement_assign")
    assert assign_item["firm"] == {"id": firm_id, "name": "大明記帳事務所"}


# --- 子專案 3 交接：記帳士可以寫入之後的公司列鎖與事務所身分 -------------------------------


def test_remove_member_locks_client_companies_in_id_order(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """移除同仁時，先依 id 排序鎖住他被指派的客戶公司列，才改 firm_member 的狀態
    （鎖的順序：公司列 → 事務所列，與結束委任相同）。"""
    from sqlalchemy import event

    owner, boss, staff, firm_id = setup_parties(cloud, prod_engine, outbox)
    other = User(cloud.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    for company_owner in (owner, other):
        eid = engage_by_company(company_owner, boss, firm_id)
        assert assign(boss, firm_id, eid, staff).status_code == 200
    expected = sorted([uuid.UUID(owner.company_id), uuid.UUID(other.company_id)])

    statements: list[tuple[str, object]] = []

    def collect(_conn, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))

    engine = cloud.app.state.engine
    event.listen(engine, "before_cursor_execute", collect)
    try:
        res = boss.send("DELETE", f"{FIRM}/{firm_id}/members/{staff.account_id}", company=None)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert res.status_code == 200, res.text

    def uuids(parameters: object) -> list[uuid.UUID]:
        values = parameters.values() if isinstance(parameters, dict) else parameters or ()
        return [v if isinstance(v, uuid.UUID) else uuid.UUID(str(v)) for v in values]

    locks = [
        i
        for i, (sql, _p) in enumerate(statements)
        if "FROM workspace" in sql and "FOR UPDATE" in sql
    ]
    updates = [
        i for i, (sql, _p) in enumerate(statements) if sql.lstrip().startswith("UPDATE firm_member")
    ]
    assert locks and updates
    first_lock = locks[0]
    assert uuids(statements[first_lock][1]) == expected
    assert first_lock < updates[0]
    # 事務所列在公司列之後才鎖
    firm_locks = [
        i for i, (sql, _p) in enumerate(statements) if "FROM firm " in sql and "FOR UPDATE" in sql
    ]
    assert firm_locks and first_lock < firm_locks[0]


def test_two_firms_same_company_uses_earliest_engagement(
    cloud: TestClient, prod_engine: Engine, outbox: list
):
    """同一人是兩家事務所的負責人、都受同一家公司委任：以記帳士身分寫入時，稽核紀錄的
    firm_id 是較早生效的委任；結束那份委任後，下一個請求改為另一家。"""
    owner = User(cloud.app, prod_engine, "owner@example.com")
    owner.create_company(TAX_IDS[0], name="好客商行")
    boss = User(cloud.app, prod_engine, "boss@firm.example.com")
    firm_a = create_firm(boss, name="甲記帳事務所")
    firm_b = create_firm(boss, name="乙記帳事務所")
    engagement_of: dict[str, str] = {}
    for firm_id in (firm_a, firm_b):
        res = boss.post(
            f"{FIRM}/{firm_id}/engagements/invite", {"email": owner.email}, company=None
        )
        assert res.status_code == 202, res.text
        [eng] = [e for e in company_engagements(owner) if e["firm"]["id"] == firm_id]
        res = owner.post(f"{ENGAGEMENTS}/{eng['id']}/accept")
        assert res.status_code == 200, res.text
        engagement_of[firm_id] = eng["id"]

    boss.company_id = owner.company_id
    settings_path = "/api/v1/accounting/settings"

    def write_as_bookkeeper(value: bool) -> uuid.UUID:
        version = boss.get(settings_path).json()["row_version"]
        res = boss.patch(
            settings_path, {"require_review_before_close": value}, record_version=version
        )
        assert res.status_code == 200, res.text
        with prod_engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT firm_id FROM audit_log WHERE event = 'accounting_setting.update'"
                    " AND account_id = :a ORDER BY id DESC LIMIT 1"
                ),
                {"a": boss.account_id},
            ).scalar_one()

    view = boss.view()
    assert view["roles"] == ["bookkeeper"] and view["nav_open_groups"] == ["accounting"]
    assert write_as_bookkeeper(True) == uuid.UUID(firm_a)
    res = owner.post(f"{ENGAGEMENTS}/{engagement_of[firm_a]}/end")
    assert res.status_code == 200, res.text
    assert write_as_bookkeeper(False) == uuid.UUID(firm_b)
