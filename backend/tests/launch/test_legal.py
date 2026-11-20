# ruff: noqa: F811  （fixture 由 test_platform_admin 匯入，測試函式的參數同名）
"""條款版本與同意紀錄（子專案 6 Task 21，細部設計 §5.6.7）：註冊與建立公司時的同意、發布後不能
修改、重大變更後的重新同意（不鎖資料），以及自架版沒有這些路由與檢查。"""

import re
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.core import clock
from tests.launch.helpers import LaunchUser
from tests.launch.test_platform_admin import (  # noqa: F401  （fixture 與營運人員的輔助）
    FakeClock,
    Operator,
    _audit,
    _billing_hooks,
    _ok,
    _rows,
    _set_sub,
    app_client,
    fake_clock,
)
from tests.prod_helpers import COMPANY, CUSTOMERS, PASSWORD, TAX_IDS, error

ORIGIN = {"Origin": "http://testserver"}
LEGAL = "/api/v1/legal"
ME = "/api/v1/auth/me"


def _admin(client: TestClient, engine: Engine, fake: FakeClock) -> Operator:
    return Operator(client, engine, fake, "admin@platform.example", "admin").ready()


def _publish(admin: Operator, kind: str, **extra: Any) -> int:
    body = {"kind": kind, "content_md": f"# {kind} 內容", **extra}
    return _ok(admin.post("/legal", body))["result"]["version"]


def _register(client: TestClient, email: str, **extra: Any) -> Any:
    body = {"email": email, "password": PASSWORD, "display_name": "王小明", **extra}
    return client.post("/api/v1/auth/register", json=body, headers=ORIGIN)


def _token(mail: dict[str, Any]) -> str:
    match = re.search(r"#token=([0-9a-f]{64})", mail["body"])
    assert match is not None
    return match.group(1)


def _acceptances(engine: Engine, email: str) -> list[dict[str, Any]]:
    return _rows(
        engine,
        "SELECT l.document_kind, l.version, l.company_id, l.ip FROM legal_acceptance l "
        "JOIN account a ON a.id = l.account_id WHERE a.email = :e ORDER BY l.document_kind",
        e=email,
    )


def test_register_requires_current_versions_only_when_published(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    client = TestClient(app_client.app)
    # 沒有生效的文件：註冊照舊，不寫同意紀錄
    assert _register(client, "first@example.com").status_code == 202
    assert _rows(prod_engine, "SELECT id FROM legal_acceptance") == []
    assert error(client.get(f"{LEGAL}/terms")) == (404, "legal_missing")
    assert client.get(LEGAL).json() == {"documents": []}

    admin = _admin(app_client, prod_engine, fake_clock)
    assert _publish(admin, "terms") == 1
    assert _publish(admin, "privacy") == 1
    page = client.get(f"{LEGAL}/terms").json()
    assert (page["kind"], page["version"], page["content_md"]) == ("terms", 1, "# terms 內容")
    assert page["label"] == "服務條款"
    assert error(client.get(f"{LEGAL}/unknown")) == (404, "legal_missing")

    # 不帶 accept、版本不符或型別不對：409，列出要同意的文件與版本
    for extra in (
        {},
        {"accept": {"terms": 1}},
        {"accept": {"terms": 1, "privacy": 2}},
        {"accept": {"terms": True, "privacy": 1}},
        {"accept": "all"},
    ):
        res = _register(client, "second@example.com", **extra)
        assert error(res) == (409, "legal_acceptance_required"), extra
        documents = res.json()["error"]["detail"]["documents"]
        assert {(d["kind"], d["version"]) for d in documents} == {("terms", 1), ("privacy", 1)}
    assert _rows(prod_engine, "SELECT id FROM account WHERE email = 'second@example.com'") == []

    res = _register(client, "second@example.com", accept={"terms": 1, "privacy": 1})
    assert res.status_code == 202, res.text
    first_token = _token(outbox[-1])
    # 修正回合 1 m-3：驗證 email 之前不寫同意紀錄；別人對這個未驗證的帳號重新註冊也不會留下
    # 記在這個帳號名下的紀錄
    assert _acceptances(prod_engine, "second@example.com") == []
    other = TestClient(app_client.app)
    res = _register(other, "second@example.com", accept={"terms": 1, "privacy": 1})
    assert res.status_code == 202, res.text
    assert _acceptances(prod_engine, "second@example.com") == []
    # 信箱的主人用自己那封信的連結驗證：寫入那次註冊的同意紀錄（只有一組）
    res = client.post("/api/v1/auth/verify", json={"token": first_token}, headers=ORIGIN)
    assert res.status_code == 200, res.text
    rows = _acceptances(prod_engine, "second@example.com")
    assert [(r["document_kind"], r["version"], r["company_id"]) for r in rows] == [
        ("privacy", 1, None),
        ("terms", 1, None),
    ]
    assert all(r["ip"] for r in rows)

    # 修正回合 1 m-4：同意紀錄不能改或刪，只能把 IP 清成 NULL（個資刪除時匿名化）
    for sql in (
        "UPDATE legal_acceptance SET version = 2",
        "UPDATE legal_acceptance SET ip = '1.2.3.4'",
        "UPDATE legal_acceptance SET ip = NULL, accepted_at = now() - interval '1 day'",
        "DELETE FROM legal_acceptance",
        "TRUNCATE legal_acceptance",
    ):
        with pytest.raises(DBAPIError, match="同意紀錄不能修改或刪除"):
            with prod_engine.begin() as conn:
                conn.execute(text(sql))
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE legal_acceptance SET ip = NULL"))
    assert [r["ip"] for r in _acceptances(prod_engine, "second@example.com")] == [None, None]


def test_published_document_immutable(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = _admin(app_client, prod_engine, fake_clock)
    assert _publish(admin, "terms") == 1
    # 資料庫層：UPDATE 與 DELETE 一律被 trigger 拒絕
    for sql in (
        "UPDATE legal_document SET content_md = '改過' WHERE kind = 'terms'",
        "DELETE FROM legal_document WHERE kind = 'terms'",
    ):
        with pytest.raises(DBAPIError, match="已發布的條款不能修改或刪除"):
            with prod_engine.begin() as conn:
                conn.execute(text(sql))
    # 平台 API：改舊版 409，沒有的版本 404；失敗也寫平台稽核
    res = admin.write("PATCH", "/legal/terms/1", {"content_md": "改過"})
    assert error(res) == (409, "legal_document_published")
    assert error(admin.write("PATCH", "/legal/terms/9", {})) == (404, "legal_missing")
    failed = _audit(prod_engine, "legal.change.failed")
    assert [f["detail"]["code"] for f in failed] == ["legal_document_published", "legal_missing"]
    # 只能發新版：版本自動加 1，公開頁顯示新版；重大變更要附差異摘要
    res = admin.post("/legal", {"kind": "terms", "content_md": "v2", "material_change": True})
    assert error(res) == (422, "summary_required")
    assert _publish(admin, "terms", material_change=True, summary="第 3 條改了") == 2
    assert TestClient(app_client.app).get(f"{LEGAL}/terms").json()["content_md"] == "# terms 內容"
    [published] = [a for a in _audit(prod_engine, "legal.publish") if a["detail"]["version"] == 2]
    assert published["detail"]["material_change"] is True
    assert "content_md" not in published["detail"]
    listed = _ok(admin.get("/legal"))["documents"]
    assert [(d["kind"], d["version"], d["current"]) for d in listed] == [
        ("terms", 2, True),
        ("terms", 1, False),
    ]
    # 營運客服不能發布
    ops = Operator(app_client, prod_engine, fake_clock, "ops@platform.example", "operator").ready()
    assert error(ops.post("/legal", {"kind": "terms", "content_md": "x"})) == (
        403,
        "platform_forbidden",
    )
    # 發布需要重新驗證
    fake_clock.advance(minutes=6)
    res = admin.post("/legal", {"kind": "privacy", "content_md": "x"})
    assert error(res) == (401, "platform_reauth_required")


def test_material_change_reaccept_without_lockout(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    admin = _admin(app_client, prod_engine, fake_clock)
    _publish(admin, "terms")
    _publish(admin, "privacy")
    owner = LaunchUser(app_client.app, prod_engine, "owner@example.com")
    owner.ready()
    owner.create_customer("客戶甲")
    # 修正回合 1 m-1：從沒同意過的帳號（例如條款發布前就註冊）即使不是重大變更也要求同意
    pending = owner.ok(owner.get(ME))["pending_legal"]
    assert [(p["kind"], p["version"], p["summary"]) for p in pending] == [
        ("terms", 1, None),
        ("privacy", 1, None),
    ]
    for kind in ("terms", "privacy"):
        res = owner.post(f"{LEGAL}/accept", {"kind": kind, "version": 1}, company=None)
        assert res.status_code == 200, res.text
    assert owner.ok(owner.get(ME))["pending_legal"] == []
    # 之後不是重大變更的新版本不要求重新同意
    _publish(admin, "privacy")
    assert owner.ok(owner.get(ME))["pending_legal"] == []

    # 重大變更的 v2 生效後：me 帶待同意的文件與差異摘要
    _publish(admin, "terms", material_change=True, summary="新增第 12 條：資料保存期限")
    # 尚未生效的重大變更不要求同意
    later = clock.iso(fake_clock.now + timedelta(hours=1))
    _publish(admin, "privacy", material_change=True, summary="新增委外清單", effective_at=later)
    [pending] = owner.ok(owner.get(ME))["pending_legal"]
    assert (pending["kind"], pending["version"], pending["summary"]) == (
        "terms",
        2,
        "新增第 12 條：資料保存期限",
    )
    # 登入的回應同樣帶著
    assert [p["kind"] for p in owner.login().json()["pending_legal"]] == ["terms"]

    # 沒有同意照樣可以查詢與申請匯出包（不鎖資料）
    assert owner.get(CUSTOMERS).status_code == 200
    res = owner.post("/api/v1/company/export")
    assert res.status_code == 200, res.text

    # 同意舊版本 409；同意目前版本後清空
    res = owner.post(f"{LEGAL}/accept", {"kind": "terms", "version": 1}, company=None)
    assert error(res) == (409, "legal_acceptance_required")
    res = owner.post(f"{LEGAL}/accept", {"kind": "terms", "version": 2}, company=None)
    assert owner.ok(res) == {"pending_legal": []}
    assert owner.ok(owner.get(ME))["pending_legal"] == []
    # 重複同意不重複記
    owner.post(f"{LEGAL}/accept", {"kind": "terms", "version": 2}, company=None)
    assert len(_acceptances(prod_engine, owner.email)) == 3

    # 隱私權政策的重大變更生效後才要求同意
    fake_clock.advance(hours=2)
    [pending] = owner.ok(owner.get(ME))["pending_legal"]
    assert (pending["kind"], pending["version"]) == ("privacy", 3)
    # 公司唯讀時照樣可以同意
    assert owner.company_id is not None
    _set_sub(prod_engine, owner.company_id, status="read_only", read_only_reason="trial_expired")
    assert error(owner.post(CUSTOMERS, {"name": "唯讀"})) == (403, "read_only")
    res = owner.post(f"{LEGAL}/accept", {"kind": "privacy", "version": 3}, company=None)
    assert owner.ok(res) == {"pending_legal": []}


def test_company_dpa_acceptance(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = _admin(app_client, prod_engine, fake_clock)
    _publish(admin, "dpa")
    owner = LaunchUser(app_client.app, prod_engine, "owner@example.com")
    body = {"tax_id": TAX_IDS[0], "name": "甲公司", "industry": "retail"}
    res = owner.post(COMPANY, body, company=None)
    assert error(res) == (409, "legal_acceptance_required")
    assert res.json()["error"]["detail"]["documents"][0]["kind"] == "dpa"
    assert error(owner.post(COMPANY, {**body, "accept_dpa": 2}, company=None)) == (
        409,
        "legal_acceptance_required",
    )
    # 統一編號等欄位的錯誤先於同意檢查
    assert error(owner.post(COMPANY, {**body, "tax_id": "1"}, company=None)) == (
        422,
        "tax_id_invalid",
    )
    assert _rows(prod_engine, "SELECT id FROM workspace WHERE tax_id IS NOT NULL") == []

    res = owner.post(COMPANY, {**body, "accept_dpa": 1}, company=None)
    company = owner.ok(res)["company"]["id"]
    owner.company_id, owner.csrf = company, res.json()["csrf"]
    [row] = _rows(
        prod_engine,
        "SELECT account_id, company_id, document_kind, version FROM legal_acceptance",
    )
    assert (str(row["company_id"]), row["account_id"], row["document_kind"], row["version"]) == (
        company,
        owner.account_id,
        "dpa",
        1,
    )

    # 重大變更：老闆看到自己公司待同意的條款，代表公司同意
    _publish(admin, "dpa", material_change=True, summary="新增複委託的雲端主機商")
    [pending] = owner.ok(owner.get(ME))["pending_legal"]
    assert (pending["kind"], pending["version"], pending["company_id"]) == ("dpa", 2, company)
    stranger = LaunchUser(app_client.app, prod_engine, "stranger@example.com")
    res = stranger.post(
        f"{LEGAL}/accept", {"kind": "dpa", "version": 2, "company_id": company}, company=None
    )
    assert error(res) == (404, "company_missing")
    res = owner.post(f"{LEGAL}/accept", {"kind": "dpa", "version": 2}, company=None)
    assert error(res) == (422, "payload_invalid")
    res = owner.post(
        f"{LEGAL}/accept", {"kind": "dpa", "version": 2, "company_id": company}, company=None
    )
    assert owner.ok(res) == {"pending_legal": []}


def test_summary_says_where_each_document_is_accepted(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    """T23：註冊頁與建立公司頁依 `scope` 顯示勾選框（前端不另記哪些文件屬於哪個畫面）。"""
    admin = _admin(app_client, prod_engine, fake_clock)
    for kind in ("terms", "privacy", "dpa"):
        _publish(admin, kind)
    documents = TestClient(app_client.app).get(LEGAL).json()["documents"]
    assert {
        d["kind"]: (d["scope"], d["request_field"], d["label"], d["version"]) for d in documents
    } == {
        "terms": ("account", "accept", "服務條款", 1),
        "privacy": ("account", "accept", "隱私權政策", 1),
        "dpa": ("company", "accept_dpa", "個資委託處理條款", 1),
    }
    # 409 列出的文件也帶同樣的欄位（畫面重新勾選後照樣知道要送哪個欄位）
    owner = LaunchUser(app_client.app, prod_engine, "owner@example.com")
    body = {"tax_id": TAX_IDS[0], "name": "甲公司", "industry": "retail"}
    res = owner.post(COMPANY, body, company=None)
    assert error(res) == (409, "legal_acceptance_required")
    [doc] = res.json()["error"]["detail"]["documents"]
    assert (doc["kind"], doc["scope"], doc["request_field"]) == ("dpa", "company", "accept_dpa")


def test_self_hosted_has_no_legal_routes(
    make_prod_client: Any, prod_engine: Engine, outbox: list
) -> None:
    client = make_prod_client(deployment="self_hosted")
    with prod_engine.begin() as conn:
        for kind in ("terms", "privacy", "dpa"):
            conn.execute(
                text(
                    "INSERT INTO legal_document (kind, version, effective_at, content_md, "
                    "material_change, summary, published_at) "
                    "VALUES (:k, 1, now(), 'x', TRUE, '摘要', now())"
                ),
                {"k": kind},
            )
    for method, path in (
        ("GET", LEGAL),
        ("GET", f"{LEGAL}/terms"),
        ("POST", f"{LEGAL}/accept"),
        ("POST", "/api/v1/platform/legal"),
        ("GET", "/api/v1/platform/incidents"),
        ("POST", "/api/v1/company/tax-id-claims"),
    ):
        res = client.request(method, path, json={}, headers=ORIGIN)
        assert res.status_code == 404, (method, path, res.text)
    owner = LaunchUser(client.app, prod_engine, f"owner-{uuid.uuid4().hex[:6]}@example.com")
    owner.ready()
    me = owner.ok(owner.get(ME))
    assert "pending_legal" not in me
    assert _rows(prod_engine, "SELECT id FROM legal_acceptance") == []
