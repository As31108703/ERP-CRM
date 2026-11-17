"""記帳士客戶清單的會計待辦摘要、排序與分頁、首頁提醒（Task 20）。"""

import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.company.tax_id import validate as valid_tax_id
from src.modules.erp.accounting import api
from src.modules.erp.accounting.closing import checks as closing_checks
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.voucher import service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.accounting.workspace import pending_summary
from tests.erp.accounting.closing_helpers import NOV, drop_module, pin_clock, setup_books
from tests.erp.accounting.helpers import ACC, AccUser, emit_test_event
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import error
from tests.test_firm import FIRM, add_staff, assign, create_firm

REMINDERS = f"{ACC}/reminders"


def post_auto(
    engine: Engine,
    settings: Settings,
    company: str,
    n: int,
    *,
    day: date = date(2026, 11, 5),
    tag: str = "t",
    event_type: str = "sales.shipment_posted",
) -> list[uuid.UUID]:
    """直接過帳 `n` 張自動傳票（現金／銷貨收入 100 元，確認狀態 pending）。"""
    cid = uuid.UUID(company)
    out = []
    with erp_ctx(engine, settings, company) as ctx:
        ctx.actor_kind = "system"
        cash = coa.role_account(ctx.db, cid, "cash")
        revenue = coa.role_account(ctx.db, cid, "sales_revenue")
        for i in range(n):
            out.append(
                service.create_and_post(
                    ctx,
                    VoucherIn(
                        voucher_date=day,
                        summary=f"出貨入帳 {i + 1}",
                        lines=[LineIn(cash, debit=100), LineIn(revenue, credit=100)],
                        kind="auto",
                        source_kind="business_event",
                        source_id=f"{tag}-{i}",
                        source_event_type=event_type,
                    ),
                )
            )
    return out


def summary(engine: Engine, company: str) -> pending_summary.PendingSummary:
    with Session(engine) as db:
        return api.pending_summary(db, uuid.UUID(company))


@pytest.mark.usefixtures("without_einvoice_hooks")
def test_summary_counts(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    """情境第 7 步：46 張待確認、銀行未比對 0、11 月已結帳、11512 期尚未準備。"""
    company = setup_books(acc_owner)
    post_auto(prod_engine, prod_settings, company, 46)
    acc_owner.lock_period(NOV)
    pending_summary.register("invoice_anomalies", "發票異常", lambda _db, _cid: 2)
    try:
        s = summary(prod_engine, company)
    finally:
        pending_summary.unregister("invoice_anomalies")
    assert s.pending_review == 46
    assert s.bank_unmatched == 0 and s.posting_failed == 0 and s.open_questions == 0
    assert (s.last_locked, s.last_locked_label) == ("202611", "11 月")
    assert s.next_period == "202612"
    assert s.vat is not None
    assert s.vat["due_date"] == "2027-01-15"
    assert (s.vat["period"], s.vat["period_label"]) == ("11512", "11–12 月")
    assert (s.vat["status"], s.vat["status_label"]) == ("open", "尚未準備")
    assert isinstance(s.vat["days_left"], int)
    # ruling T22-C2：extra 是 [{key, label, count}]，名稱由登記的模組給
    assert s.extra == [{"key": "invoice_anomalies", "label": "發票異常", "count": 2}]
    # 沒有登記時 extra 是空的
    assert summary(prod_engine, company).extra == []
    with Session(prod_engine) as db:
        full = closing_month.close_progress(db, uuid.UUID(company))
    assert s.close_step == full["step"]
    assert 1 <= s.close_step <= s.close_steps_total


def test_close_progress_light_matches_full(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """Task 13 m10：輕量版的 `step` 與完整計算相同；沒有停下來時 `steps_total` 也相同。"""
    pin_clock(monkeypatch)  # 2027-01-10：11 月已經結束
    acc_owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = setup_books(acc_owner)
    cid = uuid.UUID(company)

    def both() -> tuple[dict[str, Any], dict[str, Any]]:
        with Session(prod_engine) as db:
            return closing_month.close_progress_light(db, cid), closing_month.close_progress(
                db, cid
            )

    # 傳票草稿：停在第 1 步，總步驟數是登記的步驟數（後面的步驟不計算）
    draft = acc_owner.draft_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    light, full = both()
    assert light["step"] == full["step"] == 1
    assert light["steps_total"] == len(closing_month._STEPS) >= full["steps_total"]
    # 草稿過帳後：零售業有庫存，停在成本結算（第 2 個步驟）
    assert acc_owner.post(f"{ACC}/vouchers/{draft}/post", {}).status_code == 200
    light, full = both()
    assert light["step"] == full["step"] == 2
    # 沒有庫存模組：11 月已經結束、沒有擋下的步驟，全部都算過，與完整計算完全相同
    # （數字檢查與結帳用輕量檢查，不算提醒與損益摘要）
    drop_module(prod_engine, company, "inventory")
    light, full = both()
    assert light == full
    assert full["step"] == full["steps_total"]
    # 11、12 月已結帳：1 月還沒結束，結帳那一步擋下（輕量檢查不算本月摘要）
    acc_owner.lock_period(NOV)
    acc_owner.lock_period("202612")
    light, full = both()
    assert light == full
    assert full["next"] == "202701" and full["step"] == full["steps_total"]


def test_close_progress_light_numbers_blocking_matches_full(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    """Re-review m1：第 7 步必須的檢查（試算不平衡）擋下時，輕量版與完整計算相同。"""
    pin_clock(monkeypatch)
    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = setup_books(owner)
    drop_module(prod_engine, company, "inventory")
    monkeypatch.setattr(
        closing_checks, "_trial_balance", lambda *_a: closing_checks.Reason("試算不平衡（測試）")
    )
    with Session(prod_engine) as db:
        light = closing_month.close_progress_light(db, uuid.UUID(company))
        full = closing_month.close_progress(db, uuid.UUID(company))
        views = closing_month.steps(db, uuid.UUID(company), full["next"])
    assert light == full
    assert views[full["step"] - 1].key == closing_month.NUMBERS


def _fail_log(engine: Engine, settings: Settings, company: str, days: int) -> None:
    event_id = emit_test_event(engine, settings, company, "test.unknown", {})
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO acc_posting_log (company_id, event_id, seq, event_type, status,"
                " code, message, attempts, created_at, updated_at)"
                " SELECT company_id, id, seq, event_type, 'failed', 'posting_error', '測試',"
                " 1, now() - make_interval(days => :d), now()"
                " FROM evt_business_event WHERE id = :e"
            ),
            {"d": days, "e": event_id},
        )


def test_overdue_entries_45_days(acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings):
    company = setup_books(acc_owner)
    _fail_log(prod_engine, prod_settings, company, 47)
    _fail_log(prod_engine, prod_settings, company, 10)
    old = acc_owner.draft_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    acc_owner.draft_voucher("2026-11-06", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_voucher SET created_at = now() - interval '50 days' WHERE id = :v"),
            {"v": old},
        )
    s = summary(prod_engine, company)
    assert s.posting_failed == 2
    # 47 天前的入帳失敗與 50 天前的草稿；10 天前的入帳失敗與新的草稿不算
    assert s.overdue_entries == 2
    assert s.extra == [
        {"key": "posting_failed", "label": "入帳失敗", "count": 2},
        {"key": "overdue_entries", "label": "超過 45 天未處理", "count": 2},
    ]


# --- 記帳士客戶清單 ---------------------------------------------------------------------------


def _tax_ids(n: int) -> list[str]:
    out = []
    candidate = 10000000
    while len(out) < n:
        candidate += 7
        value = f"{candidate:08d}"
        try:
            valid_tax_id(value)
        except Exception:
            continue
        out.append(value)
    return out


def _engage(engine: Engine, company: str, firm_id: str) -> str:
    with engine.begin() as conn:
        return str(
            conn.execute(
                text(
                    "INSERT INTO engagement (company_id, firm_id, status, initiated_by,"
                    " activated_at) VALUES (:c, :f, 'active', 'company', now()) RETURNING id"
                ),
                {"c": company, "f": firm_id},
            ).scalar_one()
        )


def _set_opening(engine: Engine, company: str, day: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE erp_company_setting SET opening_date = :d WHERE company_id = :c"),
            {"d": day, "c": company},
        )


def _page(user: AccUser, firm_id: str, query: str) -> dict[str, Any]:
    res = user.get(f"{FIRM}/{firm_id}/clients?{query}", company=None)
    assert res.status_code == 200, res.text
    return res.json()


def test_firm_clients_include_accounting_sorted_paged(
    acc_owner: AccUser,
    erp_app: TestClient,
    prod_engine: Engine,
    prod_settings: Settings,
    outbox: list,
):
    boss = AccUser(erp_app.app, prod_engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    companies: list[str] = []
    engagements: list[str] = []
    for n, tax_id in enumerate(_tax_ids(25), start=1):
        companies.append(acc_owner.create_company(tax_id, name=f"客戶{n:02d}"))
        engagements.append(_engage(prod_engine, companies[-1], firm_id))
    # 截止日：開帳日較早的公司第一個營業稅期較早
    _set_opening(prod_engine, companies[24], "2026-07-01")  # 11508，9 月 15 日截止
    _set_opening(prod_engine, companies[12], "2026-09-01")  # 11510，11 月 15 日截止
    # 待處理最多：客戶08 有 3 張待確認傳票
    post_auto(prod_engine, prod_settings, companies[7], 3)
    # 沒有啟用會計的公司沒有 accounting
    drop_module(prod_engine, companies[1], "accounting")

    first = _page(boss, firm_id, "page=1")
    assert (first["page"], first["pages"], first["sort"]) == (1, 2, "name")
    assert [s["value"] for s in first["sorts"]] == ["name", "deadline", "pending"]
    assert all(s["label"] for s in first["sorts"])
    assert [c["name"] for c in first["clients"]] == [f"客戶{n:02d}" for n in range(1, 21)]
    row = first["clients"][0]["accounting"]
    assert row["pending_review"] == 0 and row["last_locked"] is None
    assert row["last_locked_label"] is None and isinstance(row["extra"], list)
    assert row["vat"]["due_date"] == "2027-01-15" and row["vat"]["period_label"] == "11–12 月"
    assert first["clients"][1]["accounting"] is None
    second = _page(boss, firm_id, "page=2")
    assert (second["page"], second["pages"]) == (2, 2)
    assert [c["name"] for c in second["clients"]] == [f"客戶{n:02d}" for n in range(21, 26)]
    # 超過最後一頁時給最後一頁
    assert _page(boss, firm_id, "page=9")["page"] == 2

    by_deadline = _page(boss, firm_id, "sort=deadline&page=1")
    assert by_deadline["sort"] == "deadline"
    names = [c["name"] for c in by_deadline["clients"]]
    assert names[:2] == ["客戶25", "客戶13"]
    dues = [c["accounting"]["vat"]["due_date"] for c in by_deadline["clients"] if c["accounting"]]
    assert dues == sorted(dues)
    # 沒有會計的公司排在最後
    last = _page(boss, firm_id, "sort=deadline&page=2")["clients"]
    assert last[-1]["name"] == "客戶02"

    by_pending = _page(boss, firm_id, "sort=pending&page=1")
    assert by_pending["clients"][0]["name"] == "客戶08"
    assert by_pending["clients"][0]["accounting"]["pending_review"] == 3
    # 不認得的排序用「依名稱」
    assert _page(boss, firm_id, "sort=nope&page=1")["sort"] == "name"
    # 沒帶 page：全部列出、不含摘要（指派同仁的頁面不顯示摘要）
    everything = _page(boss, firm_id, "")
    assert len(everything["clients"]) == 25 and "page" not in everything
    assert all("accounting" not in c for c in everything["clients"])
    res = boss.get(f"{FIRM}/{firm_id}/clients?page=0", company=None)
    assert error(res) == (422, "query_invalid")

    # firm_staff 只看到被指派的公司（可見範圍不變）
    staff = AccUser(erp_app.app, prod_engine, "staff@firm.example.com")
    add_staff(boss, staff, firm_id, outbox)
    assert assign(boss, firm_id, engagements[3], staff).status_code == 200
    assert assign(boss, firm_id, engagements[7], staff).status_code == 200
    mine = _page(staff, firm_id, "page=1")
    assert [c["name"] for c in mine["clients"]] == ["客戶04", "客戶08"]
    assert mine["pages"] == 1 and "outgoing" not in mine
    assert mine["clients"][1]["accounting"]["pending_review"] == 3


def test_client_list_queries_bounded_per_page(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    """I1：一頁的查詢數不隨頁面以外的客戶數增加（摘要只算顯示的那一頁，排序值是批次查詢）。"""
    boss = AccUser(erp_app.app, prod_engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    tax_ids = _tax_ids(27)

    def add(numbers: range) -> None:
        for n in numbers:
            company = acc_owner.create_company(tax_ids[n - 1], name=f"客戶{n:02d}")
            _engage(prod_engine, company, firm_id)

    def queries(query: str) -> int:
        count = 0

        def counter(*_args: Any) -> None:
            nonlocal count
            count += 1

        event.listen(Engine, "before_cursor_execute", counter)
        try:
            _page(boss, firm_id, query)
        finally:
            event.remove(Engine, "before_cursor_execute", counter)
        return count

    add(range(1, 22))
    queries("page=1")  # 第一次讀取的準備（例如期間列）不算
    before = {q: queries(q) for q in ("page=1", "sort=deadline&page=1", "sort=pending&page=1")}
    add(range(22, 28))
    after = {q: queries(q) for q in before}
    assert after == before
    # 沒帶 page 的清單不算摘要：比一頁的少
    assert queries("") < before["page=1"]


# --- 首頁提醒 ---------------------------------------------------------------------------------


def test_reminders_vat_due(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    pin_clock(monkeypatch)  # 2027-01-10：11512 期 1 月 15 日截止，還有 5 天
    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = setup_books(owner)
    res = owner.get(REMINDERS)
    assert res.status_code == 200, res.text
    assert res.json() == [
        {
            "code": "vat_due",
            "label": "401（11–12 月）還沒申報，1 月 15 日截止，還有 5 天",
            "to": "/erp/accounting/vat/11512",
        }
    ]
    # 看不到營業稅的身分：200 空清單，不是 403（ruling T22-C8）
    clerk = AccUser(erp_app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, clerk, company, "warehouse")
    res = clerk.get(REMINDERS)
    assert res.status_code == 200 and res.json() == []
