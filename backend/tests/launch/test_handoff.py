# ruff: noqa: F811  （fixture 由 test_platform_admin 匯入，測試函式的參數同名）
"""SP1 交接三項（子專案 6 Task 21，計畫裁定 17–19）與無效 API 金鑰的節流（preflight R-48）：
統一編號申請與釋出、事務所上限、邀請信額度用完時延後寄出與受邀人收件匣。"""

import re
import threading
import time
import uuid
from datetime import date, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.modules.auth import invite_mail, throttle
from src.modules.billing import subscription
from src.modules.company import tax_id_claims
from tests.job_helpers import run_due_once
from tests.launch.helpers import LaunchUser
from tests.launch.test_platform_admin import (  # noqa: F401  （fixture 與營運人員的輔助）
    FakeClock,
    Operator,
    _audit,
    _billing_hooks,
    _ok,
    _rows,
    _set_sub,
    _sub,
    app_client,
    fake_clock,
)
from tests.prod_helpers import COMPANY, CUSTOMERS, TAX_IDS, error

CLAIMS = "/api/v1/company/tax-id-claims"
TAKEN = "12345675"
FIRM = "/api/v1/firm"
INBOX = "/api/v1/auth/invitations"
INVITE_SUBJECT = "邀請你加入公司"


def _admin(client: TestClient, engine: Engine, fake: FakeClock) -> Operator:
    return Operator(client, engine, fake, "admin@platform.example", "admin").ready()


def _claim(user: LaunchUser, tax_id: str) -> int:
    res = user.post(CLAIMS, {"tax_id": tax_id}, company=None)
    assert res.status_code == 202, res.text
    return res.json()["id"]


def _company_body(tax_id: str, name: str = "乙公司") -> dict[str, str]:
    return {"tax_id": tax_id, "name": name, "industry": "retail"}


def _insert_bill(engine: Engine, company_id: str, status: str) -> uuid.UUID:
    bill_id = uuid.uuid4()
    today = date.today()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO billing_bill (id, company_id, period_start, period_end, plan_code, "
                "cycle, lines, amount_net, tax, total, status, due_date, paid_at, "
                "operator_company_id, issued_at, updated_at) VALUES (:id, :c, :s, :e, "
                "'standard', 'monthly', '[]', 1000, 50, 1050, :status, :s, "
                "CASE WHEN :status = 'paid' THEN now() END, :op, now(), now())"
            ),
            {
                "id": bill_id,
                "c": company_id,
                "s": today,
                "e": today + timedelta(days=30),
                "status": status,
                "op": uuid.uuid4(),
            },
        )
    return bill_id


# --- 統一編號申請 ------------------------------------------------------------------------


def test_tax_id_claim_and_release(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    a = LaunchUser(app_client.app, prod_engine, "squatter@example.com")
    company_a = a.ready(tax_id=TAKEN)
    a.create_customer("甲的客戶")
    # 選過方案、帳單沒付（修正回合 1 m-2：釋出時一併系統作廢）
    open_bill = _insert_bill(prod_engine, company_a, "open")
    b = LaunchUser(app_client.app, prod_engine, "real-owner@example.com")
    assert error(b.post(COMPANY, _company_body(TAKEN), company=None)) == (409, "tax_id_taken")

    note = "我們是登記的公司，負責人王小明"
    res = b.post(CLAIMS, {"tax_id": TAKEN, "note": note}, company=None)
    assert res.status_code == 202, res.text
    assert res.json()["message"] == tax_id_claims.RECEIVED_MESSAGE
    claim = res.json()["id"]
    res = b.post(CLAIMS, {"tax_id": TAKEN}, company=None)
    assert error(res) == (409, "tax_id_claim_exists")
    assert error(b.post(CLAIMS, {"tax_id": TAX_IDS[5]}, company=None)) == (422, "tax_id_not_taken")
    assert error(b.post(CLAIMS, {"tax_id": "123"}, company=None)) == (422, "tax_id_invalid")
    [created] = _audit(prod_engine, tax_id_claims.CREATED)
    assert created["detail"] == {"claim_id": claim}

    admin = _admin(app_client, prod_engine, fake_clock)
    page = _ok(admin.get("/tax-id-claims", status="open"))
    [listed] = page["items"]
    # T23 修正回合 1：預設篩選與能不能處理由後端給
    assert page["default_status"] == "open" and listed["can_decide"] is True
    assert (listed["id"], listed["claimant_email"], listed["note"]) == (claim, b.email, note)
    assert listed["holder"]["company_id"] == company_a and listed["holder"]["paid"] is False
    # T23：訂閱狀態的白話名稱由後端給（畫面照登）
    holder = listed["holder"]
    assert (
        holder["subscription_status_label"]
        == subscription.STATUS_LABELS[holder["subscription_status"]]
    )

    # 效果不可逆：要再輸入一次統一編號確認
    res = admin.post(f"/tax-id-claims/{claim}/release", {})
    assert error(res) == (422, "confirmation_required")
    res = admin.post(f"/tax-id-claims/{claim}/release", {"confirm_tax_id": TAX_IDS[0]})
    assert error(res) == (422, "confirmation_required")
    sent_before = len(outbox)
    _ok(admin.post(f"/tax-id-claims/{claim}/release", {"confirm_tax_id": TAKEN}))
    [decided] = _ok(admin.get("/tax-id-claims", status="released"))["items"]
    assert decided["can_decide"] is False

    sub = _sub(prod_engine, company_a)
    assert (sub["status"], sub["suspended_reason"]) == ("suspended", "tax_id_released")
    assert sub["purge_after"] - fake_clock.now == timedelta(days=90)
    [workspace] = _rows(
        prod_engine, "SELECT tax_id_released_at FROM workspace WHERE id = :c", c=company_a
    )
    assert workspace["tax_id_released_at"] is not None
    [released] = _audit(prod_engine, "tax_id_claims.release")
    assert released["company_id"] == uuid.UUID(company_a)
    assert released["detail"]["suspended"] is True and "note" not in released["detail"]
    assert released["detail"]["voided_bills"] == [str(open_bill)]
    [bill] = _rows(
        prod_engine, "SELECT status, voided_reason FROM billing_bill WHERE id = :i", i=open_bill
    )
    assert (bill["status"], bill["voided_reason"]) == ("void", "統一編號已釋出")

    # 原公司：仍可登入、查詢與匯出，寫入 403 read_only；不是平台停權，不能解除
    a.login()
    assert a.get(CUSTOMERS).status_code == 200
    assert a.post("/api/v1/company/export").status_code == 200
    assert error(a.post(CUSTOMERS, {"name": "釋出後的客戶"})) == (403, "read_only")
    assert error(admin.post(f"/companies/{company_a}/unsuspend")) == (409, "subscription_status")

    # 申請人可以用這個統一編號建立公司
    b.create_company(TAKEN, name="真正的乙公司")
    # 兩方都收到信
    mails = {m["to"]: m for m in outbox[sent_before:]}
    assert set(mails) == {a.email, b.email}
    assert TAKEN in mails[a.email]["body"] and "暫停使用" in mails[a.email]["body"]
    assert "已經釋出" in mails[b.email]["body"]
    # 已處理的申請不能再處理
    res = admin.post(f"/tax-id-claims/{claim}/release", {"confirm_tax_id": TAKEN})
    assert error(res) == (409, "tax_id_claim_closed")
    assert error(admin.post("/tax-id-claims/999999/reject")) == (404, "tax_id_claim_missing")


def test_release_blocked_for_paid_company(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    a = LaunchUser(app_client.app, prod_engine, "paid@example.com")
    company_a = a.ready(tax_id=TAKEN)
    _insert_bill(prod_engine, company_a, "paid")
    b = LaunchUser(app_client.app, prod_engine, "claimant@example.com")
    claim = _claim(b, TAKEN)
    admin = _admin(app_client, prod_engine, fake_clock)
    [listed] = _ok(admin.get("/tax-id-claims"))["items"]
    assert listed["holder"]["paid"] is True
    res = admin.post(f"/tax-id-claims/{claim}/release", {"confirm_tax_id": TAKEN})
    assert error(res) == (409, "tax_id_release_blocked")
    assert res.json()["error"]["message"] == "這家公司已付費，不能直接釋出，請依事故流程處理"
    assert _sub(prod_engine, company_a)["status"] == "trialing"
    [row] = _rows(prod_engine, "SELECT status FROM tax_id_claim WHERE id = :i", i=claim)
    assert row["status"] == "open"
    [failed] = _audit(prod_engine, "tax_id_claims.release.failed")
    assert failed["detail"]["code"] == "tax_id_release_blocked"


def test_release_waits_for_bill_being_paid(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    """最終審查 m-2：沖帳正在把帳單改成已付、還沒提交時按下釋出，釋出先鎖住公司的全部帳單，
    等付款提交後看到已付 → 409，公司不會被暫停刪除。"""
    a = LaunchUser(app_client.app, prod_engine, "paying@example.com")
    company_a = a.ready(tax_id=TAKEN)
    bill = _insert_bill(prod_engine, company_a, "open")
    b = LaunchUser(app_client.app, prod_engine, "claimant@example.com")
    claim = _claim(b, TAKEN)
    admin = _admin(app_client, prod_engine, fake_clock)
    out: dict[str, Any] = {}

    def release() -> None:
        out["res"] = admin.post(f"/tax-id-claims/{claim}/release", {"confirm_tax_id": TAKEN})

    with prod_engine.connect() as paying:
        paying.execute(
            text("UPDATE billing_bill SET status = 'paid', paid_at = now() WHERE id = :i"),
            {"i": bill},
        )
        thread = threading.Thread(target=release)
        thread.start()
        deadline = time.monotonic() + 20
        waiting = 0
        while time.monotonic() < deadline and not waiting:
            with prod_engine.connect() as conn:
                waiting = conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND cardinality(pg_blocking_pids(pid)) > 0"
                    )
                ).scalar_one()
            time.sleep(0.05)
        assert waiting, "釋出應該等正在付款的帳單"
        paying.commit()
    thread.join(60)
    assert error(out["res"]) == (409, "tax_id_release_blocked")
    assert _sub(prod_engine, company_a)["status"] == "trialing"
    [row] = _rows(prod_engine, "SELECT status FROM billing_bill WHERE id = :i", i=bill)
    assert row["status"] == "paid"


def test_claim_daily_limit_and_reject(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    a = LaunchUser(app_client.app, prod_engine, "holder@example.com")
    a.ready(tax_id=TAKEN)
    c = LaunchUser(app_client.app, prod_engine, "eager@example.com")
    admin = _admin(app_client, prod_engine, fake_clock)
    for _ in range(throttle.TAX_ID_CLAIM_LIMIT):
        claim = _claim(c, TAKEN)
        _ok(admin.post(f"/tax-id-claims/{claim}/reject"))
    assert error(c.post(CLAIMS, {"tax_id": TAKEN}, company=None)) == (429, "rate_limit")
    assert outbox[-1]["to"] == c.email and "無法釋出" in outbox[-1]["body"]
    statuses = {r["status"] for r in _rows(prod_engine, "SELECT status FROM tax_id_claim")}
    assert statuses == {"rejected"}
    # 隔天可以再申請
    fake_clock.advance(days=1, minutes=1)
    c.login()
    assert c.post(CLAIMS, {"tax_id": TAKEN}, company=None).status_code == 202


# --- 事務所上限 --------------------------------------------------------------------------


def _create_firm(user: LaunchUser, name: str) -> Any:
    return user.post(FIRM, {"name": name}, company=None)


def test_firm_limit(app_client: TestClient, prod_engine: Engine) -> None:
    """每個帳號建立的事務所最多 3 家（事務所沒有封存，preflight R-41 不測「封存後可以再建」）。"""
    boss = LaunchUser(app_client.app, prod_engine, "boss@firm.example.com")
    for i in range(3):
        assert _create_firm(boss, f"事務所{i}").status_code == 200
    res = _create_firm(boss, "第四家")
    assert error(res) == (409, "firm_limit")
    assert res.json()["error"]["message"] == "每個帳號最多建立 3 家記帳事務所"
    # 別的帳號不受影響
    other = LaunchUser(app_client.app, prod_engine, "other@firm.example.com")
    assert _create_firm(other, "別人的事務所").status_code == 200


# --- 邀請信延後與收件匣 --------------------------------------------------------------------


def _jobs(engine: Engine) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT payload, dedup_key, run_after, max_attempts, status, attempts, last_error, "
        "company_id FROM bg_job WHERE kind = :k ORDER BY id",
        k=invite_mail.KIND,
    )


def _exhaust_global(engine: Engine, email: str) -> None:
    """把收件人的全域邀請信額度直接填滿（另一個收件人用，不必再開 7 家事務所）。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO login_attempt (key_hash, scope, window_start, window_count, "
                "updated_at) VALUES (:k, 'invite_mail_email', :now, :n, :now)"
            ),
            {
                "k": throttle.key("invite_mail_email", email),
                "now": clock.utcnow(),
                "n": throttle.INVITE_MAIL_GLOBAL_LIMIT,
            },
        )


def _run_all(client: TestClient, engine: Engine) -> int:
    settings = client.app.state.settings  # type: ignore[attr-defined]
    ran = 0
    while run_due_once(engine, settings, invite_mail.KIND):
        ran += 1
    return ran


def test_invite_quota_exhaustion_deferred_and_inbox(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    invitee = LaunchUser(app_client.app, prod_engine, "invitee@example.com")
    # 7 家事務所各寄 5 封，用完收件人每小時 30 封的全域額度（每個帳號最多 3 家事務所）
    firms: list[tuple[LaunchUser, str]] = []
    for n in range(3):
        boss = LaunchUser(app_client.app, prod_engine, f"boss{n}@firm.example.com")
        for i in range(3 if n < 2 else 1):
            firms.append((boss, boss.ok(_create_firm(boss, f"事務所{n}-{i}"))["firm"]["id"]))
    responses = []
    for boss, firm_id in firms:
        for _ in range(throttle.INVITE_MAIL_LIMIT):
            res = boss.post(
                f"{FIRM}/{firm_id}/members/invite", {"email": invitee.email}, company=None
            )
            assert res.status_code == 202, res.text
            responses.append(res.json())
    assert len([m for m in outbox if m["to"] == invitee.email]) == 30
    assert responses[29] == {"status": "sent"}
    assert responses[30:] == [{"status": "sent", "mail_deferred": True}] * 5

    # C 公司（試用中）邀請同一個 email：照樣建立邀請，回應 mail_deferred，沒有立即寄出
    c = LaunchUser(app_client.app, prod_engine, "c-owner@example.com")
    company_c = c.ready(tax_id=TAX_IDS[2])
    with Session(prod_engine) as db:
        db.execute(
            text("UPDATE workspace SET company_name = '丙公司' WHERE id = :c"), {"c": company_c}
        )
        db.commit()
    sent_before = len(outbox)
    res = c.post(f"{COMPANY}/members/invite", {"email": invitee.email, "roles": ["sales"]})
    body = c.ok(res)
    assert body["mail_deferred"] is True
    invitation = body["result"]
    assert len(outbox) == sent_before
    jobs = _jobs(prod_engine)
    [job] = [j for j in jobs if j["dedup_key"] == f"invite-mail:{invitation}"]
    assert job["max_attempts"] == 24 and job["company_id"] is None
    assert job["payload"] == {"kind": "company", "id": invitation}
    assert job["run_after"] == invite_mail.next_hour(fake_clock.now)
    assert invitee.email not in str(job["payload"])
    # 額度還沒恢復時執行：改到下一個整點再試（不算失敗、不計執行次數、沒有錯誤訊息）
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET run_after = :now WHERE dedup_key = :k"),
            {"now": fake_clock.now - timedelta(seconds=5), "k": job["dedup_key"]},
        )
    settings = app_client.app.state.settings  # type: ignore[attr-defined]
    assert run_due_once(prod_engine, settings, invite_mail.KIND) == 1
    [job] = [j for j in _jobs(prod_engine) if j["dedup_key"] == f"invite-mail:{invitation}"]
    assert (job["status"], job["attempts"], job["last_error"]) == ("queued", 0, None)
    assert job["run_after"] == invite_mail.next_hour(fake_clock.now)
    assert len(outbox) == sent_before

    # 受邀人登入後在收件匣看到 C 公司的邀請並接受
    items = invitee.ok(invitee.get(INBOX, company=None))["invitations"]
    [mine] = [i for i in items if i["kind"] == "company"]
    assert (mine["id"], mine["company_or_firm_name"], mine["roles"]) == (
        invitation,
        "丙公司",
        ["sales"],
    )
    assert mine["inviter_name"] == "測試帳號"
    assert len([i for i in items if i["kind"] == "firm"]) == len(firms)
    stranger = LaunchUser(app_client.app, prod_engine, "stranger@example.com")
    res = stranger.post(f"{INBOX}/company/{invitation}/accept", company=None)
    assert error(res) == (404, "invitation_missing")
    assert error(invitee.post(f"{INBOX}/company/not-a-uuid/accept", company=None)) == (
        404,
        "invitation_missing",
    )
    res = invitee.post(f"{INBOX}/company/{invitation}/accept", company=None)
    assert invitee.ok(res)["company"]["id"] == company_c
    assert invitee.ok(res)["roles"] == ["sales"]
    # 接受後切換到這家公司並輪換 csrf（與以連結接受相同）
    invitee.csrf = res.json()["csrf"]
    assert error(invitee.post(f"{INBOX}/company/{invitation}/accept", company=None)) == (
        404,
        "invitation_missing",
    )
    # 事務所同仁的邀請也可以在收件匣接受
    firm_item = [i for i in invitee.ok(invitee.get(INBOX, company=None))["invitations"]][0]
    assert firm_item["kind"] == "firm"
    res = invitee.post(f"{INBOX}/firm/{firm_item['id']}/accept", company=None)
    assert invitee.ok(res)["role"] == "firm_staff"

    # C 公司付費中（active）：不受全域額度限制，邀請直接寄出
    second = "second@example.com"
    _exhaust_global(prod_engine, second)
    res = c.post(f"{COMPANY}/members/invite", {"email": second, "roles": ["sales"]})
    assert c.ok(res)["mail_deferred"] is True
    _set_sub(prod_engine, company_c, status="active")
    sent_before = len(outbox)
    res = c.post(f"{COMPANY}/members/invite", {"email": second, "roles": ["sales"]})
    assert "mail_deferred" not in c.ok(res)
    [mail] = outbox[sent_before:]
    assert (mail["to"], mail["subject"]) == (second, INVITE_SUBJECT)

    # 下一個整點之後補寄：已接受或已被新邀請取代的不寄；仍有效的換一組新權杖寄出
    fake_clock.advance(hours=1, minutes=1)
    sent_before = len(outbox)
    assert _run_all(app_client, prod_engine) >= 1
    resent = outbox[sent_before:]
    assert [m["to"] for m in resent] == [invitee.email]
    assert "事務所" in resent[0]["subject"]
    token = re.search(r"#token=([0-9a-f]{64})", resent[0]["body"])
    assert token is not None
    statuses = {j["status"] for j in _jobs(prod_engine)}
    assert statuses == {"done"}


def test_engagement_invite_responses_same_for_existing_owner(
    app_client: TestClient, prod_engine: Engine, outbox: list
) -> None:
    """修正回合 1 I-1：同一個事務所（公司）對已是公司老闆（事務所負責人）的 email 與不存在的
    email 各邀請 6 次（超過每小時 5 封的收件人額度），兩邊回應的順序完全相同：不需要寄信時照樣
    計入額度。"""
    firm_boss = LaunchUser(app_client.app, prod_engine, "boss@firm.example.com")
    firm_id = firm_boss.ok(_create_firm(firm_boss, "事務所"))["firm"]["id"]
    owner = LaunchUser(app_client.app, prod_engine, "owner@example.com")
    owner.ready(tax_id=TAX_IDS[0])
    times = throttle.INVITE_MAIL_LIMIT + 1

    def firm_side(email: str) -> list[tuple[int, Any]]:
        out = []
        for _ in range(times):
            res = firm_boss.post(
                f"{FIRM}/{firm_id}/engagements/invite", {"email": email}, company=None
            )
            out.append((res.status_code, res.json()))
        return out

    existing = firm_side(owner.email)
    assert existing == firm_side("nobody@example.com")
    assert existing[-1] == (202, {"status": "sent", "mail_deferred": True})

    def company_side(email: str) -> list[tuple[int, Any]]:
        out = []
        for _ in range(times):
            res = owner.post("/api/v1/company/engagements/invite", {"email": email})
            out.append((res.status_code, res.json()))
        return out

    existing = company_side(firm_boss.email)
    assert existing == company_side("nobody-firm@example.com")
    assert existing[-1] == (202, {"status": "sent", "mail_deferred": True})


def test_deferred_invite_gives_up_after_a_day(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    """修正回合 1 m-7：額度一直沒恢復時每小時整點再試；排入超過 24 小時就放棄這封信，工作正常結束
    （不算失敗）。"""
    c = LaunchUser(app_client.app, prod_engine, "c-owner@example.com")
    c.ready(tax_id=TAX_IDS[2])
    email = "late@example.com"
    _exhaust_global(prod_engine, email)
    res = c.post(f"{COMPANY}/members/invite", {"email": email, "roles": ["sales"]})
    assert c.ok(res)["mail_deferred"] is True
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE bg_job SET run_after = :now, created_at = :old WHERE kind = :k"),
            {
                "now": fake_clock.now - timedelta(seconds=5),
                "old": fake_clock.now - invite_mail.GIVE_UP,
                "k": invite_mail.KIND,
            },
        )
    sent_before = len(outbox)
    settings = app_client.app.state.settings  # type: ignore[attr-defined]
    assert run_due_once(prod_engine, settings, invite_mail.KIND) == 1
    [job] = _jobs(prod_engine)
    assert (job["status"], job["last_error"]) == ("done", None)
    assert len(outbox) == sent_before


def test_invalid_api_key_throttled_per_ip(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    """R-48：每個 IP 每分鐘 30 次無效金鑰（401）之後，在解析金鑰之前就回 429；不論金鑰格式或是否
    存在，401 的回應都相同；計數只有一列（以 IP 為鍵），一分鐘後恢復。"""
    client = TestClient(app_client.app)
    from src.platform.integrations import apikeys

    well_formed = apikeys.generate("live").token
    bodies = set()
    for i in range(throttle.AUTH_IP_LIMIT):
        token = well_formed if i % 2 else "not-a-key"
        res = client.get("/api/open/v1/orders", headers={"Authorization": f"Bearer {token}"})
        assert error(res) == (401, "api_key_invalid")
        bodies.add(res.text)
    assert len(bodies) == 1
    res = client.get("/api/open/v1/orders", headers={"Authorization": f"Bearer {well_formed}"})
    assert error(res) == (429, "rate_limit")
    rows = _rows(prod_engine, "SELECT window_count FROM login_attempt WHERE scope = 'api_key_ip'")
    assert [r["window_count"] for r in rows] == [throttle.AUTH_IP_LIMIT]
    fake_clock.advance(seconds=61)
    res = client.get("/api/open/v1/orders", headers={"Authorization": "Bearer not-a-key"})
    assert error(res) == (401, "api_key_invalid")


def test_subscription_release_tax_id_unit() -> None:
    """`release_tax_id` 不記停權前的狀態（`unsuspend` 一律拒絕），刪除日期是 90 天後。"""
    from src.modules.billing.entity import SubscriptionRow

    now = clock.utcnow()
    row = SubscriptionRow(
        company_id=uuid.uuid4(), plan_code="trial", status="trialing", updated_at=now
    )
    assert subscription.release_tax_id(row, now) == ("trialing", "suspended")
    assert row.suspended_from_status is None and row.purge_after == now + timedelta(days=90)


def test_api_key_ip_bucket() -> None:
    """修正回合 1 m-6：R-48 的節流以 IPv6 /64 為單位；IPv4 對映的 IPv6 當成 IPv4。"""
    assert throttle.ip_bucket("2001:db8:1:2:aaaa::1") == throttle.ip_bucket("2001:db8:1:2::ffff")
    assert throttle.ip_bucket("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert throttle.ip_bucket("2001:db8:1:3::1") != throttle.ip_bucket("2001:db8:1:2::1")
    assert throttle.ip_bucket("::ffff:203.0.113.9") == "203.0.113.9"
    assert throttle.ip_bucket("203.0.113.9") == "203.0.113.9"
    assert throttle.ip_bucket(throttle.UNKNOWN_IP) == throttle.UNKNOWN_IP
