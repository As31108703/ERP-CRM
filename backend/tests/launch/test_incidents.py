# ruff: noqa: F811  （fixture 由 test_platform_admin 匯入，測試函式的參數同名）
"""個資事故工具（子專案 6 Task 21，細部設計 §5.6.6）：72 小時截止與倒數、受影響公司與通知信草稿、
寄給受影響帳號的通知（需要重新驗證）、匯出（沒有任何公司業務資料）與平台稽核。"""

import json
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from src.core import clock
from src.modules.platform_admin import incidents
from tests.launch.helpers import LaunchUser
from tests.launch.test_platform_admin import (  # noqa: F401  （fixture 與營運人員的輔助）
    FakeClock,
    Operator,
    _audit,
    _billing_hooks,
    _ok,
    _rows,
    app_client,
    fake_clock,
)
from tests.prod_helpers import TAX_IDS, error

SUBJECT = "【星軌 ERP】個資事故通知"


def test_deadline_and_drafts(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock, outbox: list
) -> None:
    a = LaunchUser(app_client.app, prod_engine, "a-owner@example.com")
    company_a = a.ready(tax_id=TAX_IDS[0])
    a.create_customer("極機密客戶王大明")
    b = LaunchUser(app_client.app, prod_engine, "b-owner@example.com")
    company_b = b.ready(tax_id=TAX_IDS[1])
    admin = Operator(app_client, prod_engine, fake_clock, "admin@platform.example", "admin").ready()

    now = fake_clock.now
    body = {
        "detected_at": clock.iso(now - timedelta(hours=11)),
        "aware_at": clock.iso(now - timedelta(hours=10)),
        "discovery": "監控發現異常大量匯出（data.exported）",
        "data_categories": ["姓名", "email", "姓名"],
        "estimated_records": 120,
        "measures": "已停用相關金鑰並重設密碼",
    }
    assert error(admin.post("/incidents", {**body, "aware_at": "昨天"})) == (422, "payload_invalid")
    assert error(admin.post("/incidents", {"discovery": "x"})) == (422, "payload_invalid")
    incident = _ok(admin.post("/incidents", body))["result"]["incident_id"]

    [item] = _ok(admin.get("/incidents"))["items"]
    assert item["hours_left"] == 62
    assert item["deadline_at"] == clock.iso(now + timedelta(hours=62))
    assert (item["status"], item["status_label"]) == ("open", "處理中")
    assert item["data_categories"] == ["姓名", "email"]
    # T23 修正回合 1：倒數文字與是否逾期由後端給（畫面照登）
    assert (item["deadline_text"], item["overdue"]) == ("還剩 62 小時", False)
    # T23：明細也帶狀態的選項（畫面照登）；匯出的 JSON 不含畫面用的選項
    options = _ok(admin.get(f"/incidents/{incident}"))["status_options"]
    assert [(o["value"], o["label"]) for o in options] == [
        ("open", "處理中"),
        ("notified", "已通知"),
        ("closed", "已結案"),
    ]

    res = admin.post(f"/incidents/{incident}/companies", {"company_ids": [company_a, company_b]})
    assert _ok(res)["result"] == {"incident_id": incident}
    # 重複加入略過；不存在的公司 404
    _ok(admin.post(f"/incidents/{incident}/companies", {"company_ids": [company_a]}))
    res = admin.post(
        f"/incidents/{incident}/companies",
        {"company_ids": ["00000000-0000-4000-8000-000000000000"]},
    )
    assert error(res) == (404, "company_missing")

    drafts = _ok(admin.get(f"/incidents/{incident}/notice-drafts"))["drafts"]
    assert len(drafts) == 2
    by_company = {d["company_id"]: d for d in drafts}
    assert by_company[company_a]["to"] == [a.email]
    assert by_company[company_b]["to"] == [b.email]
    for draft in drafts:
        assert draft["subject"] == SUBJECT
        for part in ("異常大量匯出", "姓名、email", "約 120 筆", "已停用相關金鑰", "通知當事人"):
            assert part in draft["body"], part
        # 修正回合 1 m-5：時間以臺北時間顯示
        aware = (now - timedelta(hours=10)).astimezone(clock.TAIPEI).strftime("%Y/%m/%d %H:%M")
        assert f"知悉時間：{aware}（臺北時間）" in draft["body"]

    _ok(admin.post(f"/incidents/{incident}/events", {"note": "已通報主管機關"}))
    exported = _ok(admin.get(f"/incidents/{incident}/export"))
    text_ = json.dumps(exported, ensure_ascii=False)
    assert "極機密客戶王大明" not in text_
    assert {c["id"] for c in exported["incident"]["companies"]} == {company_a, company_b}
    assert "status_options" not in exported["incident"]
    notes = [e["note"] for e in exported["incident"]["events"]]
    assert notes[0] == "建立事故紀錄" and notes[-1] == "已通報主管機關"
    assert "加入受影響公司 2 家" in notes

    # 寄給受影響的帳號（我們是蒐集者時）：需要重新驗證；時間線只記封數
    fake_clock.advance(minutes=6)
    accounts = {"account_ids": [str(a.account_id)]}
    res = admin.post(f"/incidents/{incident}/notify-accounts", accounts)
    assert error(res) == (401, "platform_reauth_required")
    _ok(admin.reauth())
    sent_before = len(outbox)
    _ok(admin.post(f"/incidents/{incident}/notify-accounts", accounts))
    [mail] = outbox[sent_before:]
    assert (mail["to"], mail["subject"]) == (a.email, SUBJECT)
    assert "已停用相關金鑰" in mail["body"] and "異常大量匯出" in mail["body"]
    events = _ok(admin.get(f"/incidents/{incident}"))["events"]
    assert events[-1]["note"] == "寄出事故通知給 1 個帳號"
    assert a.email not in json.dumps(events, ensure_ascii=False)

    # 結案後不再倒數
    _ok(admin.write("PATCH", f"/incidents/{incident}", {"status": "closed"}))
    detail = _ok(admin.get(f"/incidents/{incident}"))
    assert (detail["status"], detail["hours_left"]) == ("closed", None)
    assert detail["events"][-1]["note"].startswith("更新：status")

    # 每個動作都寫平台稽核，且不含事故內容或 email
    for action in (
        "incidents.create",
        "incidents.list",
        "incidents.companies",
        "incidents.notice_drafts",
        "incidents.event",
        "incidents.export",
        "incidents.notify_accounts",
        "incidents.update",
    ):
        rows = _audit(prod_engine, action)
        assert rows, action
        dumped = json.dumps([r["detail"] for r in rows], ensure_ascii=False)
        assert "異常大量匯出" not in dumped and a.email not in dumped

    # 只有 admin
    ops = Operator(app_client, prod_engine, fake_clock, "ops@platform.example", "operator").ready()
    assert error(ops.get("/incidents")) == (403, "platform_forbidden")
    assert error(admin.get("/incidents/999999")) == (404, "incident_missing")


def test_overdue_hours_negative(
    app_client: TestClient, prod_engine: Engine, fake_clock: FakeClock
) -> None:
    admin = Operator(app_client, prod_engine, fake_clock, "admin@platform.example", "admin").ready()
    now = fake_clock.now
    body = {
        "detected_at": clock.iso(now - timedelta(hours=80)),
        "aware_at": clock.iso(now - timedelta(hours=75)),
        "discovery": "支援授權外的存取嘗試（support_grant_missing）",
    }
    incident = _ok(admin.post("/incidents", body))["result"]["incident_id"]
    detail = _ok(admin.get(f"/incidents/{incident}"))
    assert detail["hours_left"] == -3
    assert detail["companies"] == [] and detail["measures"] == ""
    rows = _rows(prod_engine, "SELECT created_by FROM incident WHERE id = :i", i=incident)
    assert rows[0]["created_by"] == admin.id


def test_deadline_text_around_the_deadline() -> None:
    """T23 修正回合 1：`hours_left` 無條件進位，0 與 -1 已經逾期；文字以逾期的整小時數說明。"""
    aware = clock.utcnow()
    deadline = aware + incidents.DEADLINE
    cases = [
        (deadline - timedelta(minutes=30), "還剩 1 小時", False),
        (deadline, "已逾期不到 1 小時", True),
        (deadline + timedelta(minutes=59), "已逾期不到 1 小時", True),
        (deadline + timedelta(hours=1, minutes=59), "已逾期 1 小時", True),
        (deadline + timedelta(hours=5), "已逾期 5 小時", True),
    ]
    for now, text_, overdue in cases:
        assert incidents.deadline_text(aware, now) == (text_, overdue), now
