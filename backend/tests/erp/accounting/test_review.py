"""傳票確認（依來源分組、警示排在最前面、整批確認）、詢問客戶與回覆（Task 20）。"""

import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from src.config.settings import Settings
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.recon import fees, payout_match
from src.modules.erp.accounting.voucher import service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from tests.erp.accounting.closing_helpers import NOV, setup_books
from tests.erp.accounting.helpers import ACC, AccUser
from tests.erp.accounting.test_pending_summary import post_auto, summary
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import TAX_IDS, error
from tests.test_firm import create_firm, engage_by_company

REVIEW = f"{ACC}/review"
QUESTIONS = f"{ACC}/questions"
ASKED = "這筆 8,000 元的支出是什麼？"


@pytest.fixture
def bookkeeper(acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine) -> tuple[AccUser, str]:
    """公司（開帳日 2026-11-01）委任事務所，回傳（事務所負責人, 事務所 id）。"""
    company = setup_books(acc_owner)
    boss = AccUser(erp_app.app, prod_engine, "boss@firm.example.com")
    firm_id = create_firm(boss)
    engage_by_company(acc_owner, boss, firm_id)
    boss.company_id = company
    return boss, firm_id


def _post(
    engine: Engine,
    settings: Settings,
    company: str,
    lines: list[tuple[str, int, int]],
    **fields: Any,
) -> uuid.UUID:
    cid = uuid.UUID(company)
    with erp_ctx(engine, settings, company) as ctx:
        ctx.actor_kind = "system"
        body = [
            LineIn(coa.role_account(ctx.db, cid, role), debit=d, credit=c) for role, d, c in lines
        ]
        return service.create_and_post(
            ctx,
            VoucherIn(
                voucher_date=date(2026, 11, 20),
                summary=fields.pop("summary", "測試"),
                lines=body,
                kind="auto",
                source_id=uuid.uuid4().hex,
                **fields,
            ),
        )


def _review(user: AccUser, period: str | None = NOV) -> dict[str, Any]:
    res = user.get(f"{REVIEW}?period={period}" if period else REVIEW)
    assert res.status_code == 200, res.text
    return res.json()


def test_groups_and_warnings_first(
    acc_owner: AccUser,
    bookkeeper: tuple[AccUser, str],
    prod_engine: Engine,
    prod_settings: Settings,
):
    boss, firm_id = bookkeeper
    company = acc_owner.company_id
    assert company is not None
    post_auto(prod_engine, prod_settings, company, 40)
    fee = _post(
        prod_engine,
        prod_settings,
        company,
        [("platform_fee", 300, 0), ("cash", 0, 300)],
        source_kind=payout_match.SOURCE_KIND,
        warnings=[fees.OTHER_WARNING],
        summary="平台扣款",
    )
    manual = acc_owner.post_voucher("2026-11-21", [("cash", 500, 0), ("sales_revenue", 0, 500)])
    assert summary(prod_engine, company).pending_review == 42

    data = _review(boss)
    assert (data["period"], data["period_label"]) == (NOV, "2026 年 11 月")
    assert {"value": NOV, "label": "2026 年 11 月"} in data["periods"]
    assert data["actions"] == [{"verb": "review", "label": "整批確認"}]
    # 沒給期間：最早有待確認傳票的月份
    assert _review(boss, None)["period"] == NOV
    groups = {g["source_group"]: g for g in data["groups"]}
    assert groups["shipment"]["label"] == "出貨"
    assert len(groups["shipment"]["clean_ids"]) == 40 and groups["shipment"]["warnings"] == []
    assert [i["voucher_id"] for i in groups["shipment"]["items"]] == groups["shipment"]["clean_ids"]
    warned = [w for g in data["groups"] for w in g["warnings"]]
    assert {w["voucher_id"] for w in warned} == {str(fee), manual}
    assert groups["payout"]["clean_ids"] == [] and groups["manual"]["clean_ids"] == []
    [fee_out] = groups["payout"]["warnings"]
    codes = [r["code"] for r in fee_out["reasons"]]
    assert codes[0] == fees.OTHER_WARNING and all(r["label"] for r in fee_out["reasons"])
    [manual_out] = groups["manual"]["warnings"]
    assert [r["code"] for r in manual_out["reasons"]] == ["manual_voucher"]
    # ruling T22-I2：有警示的傳票有自己的確認按鈕；沒有警示的只有調整與詢問
    assert [a["verb"] for a in manual_out["actions"]] == ["review", "adjust", "question"]
    assert manual_out["actions"][0]["label"] == "確認這張"
    assert manual_out["actions"][1]["to"] == f"/erp/accounting/vouchers/{manual}"
    item = groups["shipment"]["items"][0]
    assert [a["verb"] for a in item["actions"]] == ["adjust", "question"]
    assert item["amount"] == 100 and item["doc_no"] and item["voucher_date"] == "2026-11-05"
    for text_ in (r["label"] for w in warned for r in w["reasons"]):
        assert not any(word in text_ for word in ("借方", "貸方", "借貸", "分錄", "科目代碼"))

    # 整批確認沒有警示的 40 張
    res = boss.post(REVIEW, {"voucher_ids": groups["shipment"]["clean_ids"]})
    assert res.status_code == 200, res.text
    assert summary(prod_engine, company).pending_review == 2
    with prod_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT firm_id, account_id, changes FROM audit_log WHERE event = 'voucher.review'"
            )
        ).all()
        reviewed = conn.execute(
            text(
                "SELECT count(*) FROM acc_voucher WHERE review_status = 'reviewed'"
                " AND reviewer_firm_id = :f AND reviewed_by = :a AND reviewed_at IS NOT NULL"
            ),
            {"f": firm_id, "a": boss.account_id},
        ).scalar_one()
    [(audit_firm, audit_account, changes)] = rows
    assert str(audit_firm) == firm_id and audit_account == boss.account_id
    assert len(changes["voucher_ids"]["to"]) == 40
    assert reviewed == 40
    # 單張確認有警示的傳票
    assert boss.post(REVIEW, {"voucher_ids": [manual]}).status_code == 200
    after = _review(boss)
    assert {g["source_group"] for g in after["groups"]} == {"payout"}
    # 不屬於這家公司（或不存在）的傳票 404；草稿 409
    assert error(boss.post(REVIEW, {"voucher_ids": [str(uuid.uuid4())]})) == (
        404,
        "record_missing",
    )
    draft = acc_owner.draft_voucher("2026-11-22", [("cash", 1, 0), ("sales_revenue", 0, 1)])
    assert error(boss.post(REVIEW, {"voucher_ids": [draft]})) == (409, "voucher_not_posted")
    assert error(boss.post(REVIEW, {"voucher_ids": []})) == (422, "payload_invalid")


def test_rounding_and_rare_expense_reasons(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    company = setup_books(acc_owner)
    rounding = _post(
        prod_engine,
        prod_settings,
        company,
        [("cash", 150, 0), ("rounding", 0, 150)],
        source_kind="business_event",
        source_event_type="sales.shipment_posted",
    )
    small = _post(
        prod_engine,
        prod_settings,
        company,
        [("cash", 50, 0), ("rounding", 0, 50)],
        source_kind="business_event",
        source_event_type="sales.shipment_posted",
    )
    # 一個很少用的費用類科目（不是尾差科目）
    [rare_code] = [
        a["code"]
        for a in acc_owner.accounts()
        if a["category"] == "expense"
        and a["postable"]
        and not a["archived"]
        and not a["requires_party"]
        and "rounding" not in a["system_roles"]
    ][:1]
    rare = acc_owner.post_voucher("2026-11-21", [(rare_code, 800, 0), ("cash", 0, 800)])
    data = _review(acc_owner)
    reasons = {
        w["voucher_id"]: [r["code"] for r in w["reasons"]]
        for g in data["groups"]
        for w in g["warnings"]
    }
    # M2：尾差科目不算「一年用不到 3 次」（尾差只看金額是否超過 100 元）；小額尾差可以整批確認
    assert reasons == {
        str(rounding): ["rounding_over_limit"],
        rare: ["manual_voucher", "rare_expense_account"],
    }
    [shipment] = [g for g in data["groups"] if g["source_group"] == "shipment"]
    assert shipment["clean_ids"] == [str(small)]
    [over] = shipment["warnings"]
    assert "150" in over["reasons"][0]["label"]


def test_question_and_reply(
    acc_owner: AccUser,
    bookkeeper: tuple[AccUser, str],
    erp_app: TestClient,
    prod_engine: Engine,
):
    boss, firm_id = bookkeeper
    voucher = acc_owner.post_voucher(
        "2026-11-08", [("cash", 0, 8000), ("sales_revenue", 8000, 0)], summary="支出"
    )
    res = boss.post(QUESTIONS, {"voucher_id": voucher, "text": f"  {ASKED} "})
    assert res.status_code == 200, res.text
    question_id = res.json()["result"]
    assert acc_owner.voucher(voucher)["review_status"] == "question"
    # 等客戶回覆的傳票不在確認清單
    assert _review(boss)["groups"] == []

    res = acc_owner.get(f"{QUESTIONS}?status=open")
    assert res.status_code == 200, res.text
    [item] = res.json()["items"]
    assert item["id"] == question_id and item["text"] == ASKED
    assert item["asked_by_label"].startswith("記帳士")
    assert item["link"]["to"] == f"/erp/accounting/vouchers/{voucher}"
    assert item["replies"] == [] and item["actions"] == [{"verb": "reply", "label": "回覆記帳士"}]
    assert summary(prod_engine, acc_owner.company_id or "").open_questions == 1
    with prod_engine.connect() as conn:
        [(firm,)] = conn.execute(
            text("SELECT firm_id FROM acc_question WHERE id = :q"), {"q": question_id}
        ).all()
    assert str(firm) == firm_id

    # 倉管也看得到（`expense:write`），但沒有傳票的連結（看不到傳票）
    clerk = AccUser(erp_app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, clerk, acc_owner.company_id or "", "warehouse")
    [seen] = clerk.ok(clerk.get(f"{QUESTIONS}?status=open"))["items"]
    assert seen["link"] is None and seen["actions"][0]["verb"] == "reply"

    res = acc_owner.post(f"{QUESTIONS}/{question_id}/reply", {"text": "是付給房東的押金"})
    assert res.status_code == 200, res.text
    assert acc_owner.voucher(voucher)["review_status"] == "pending"
    assert acc_owner.ok(acc_owner.get(f"{QUESTIONS}?status=open"))["items"] == []
    [answered] = acc_owner.ok(acc_owner.get(QUESTIONS))["items"]
    assert [r["text"] for r in answered["replies"]] == ["是付給房東的押金"]
    assert summary(prod_engine, acc_owner.company_id or "").open_questions == 0
    # 回到確認清單
    assert [w["voucher_id"] for g in _review(boss)["groups"] for w in g["warnings"]] == [voucher]

    # 只能新增：UPDATE 與 DELETE 被拒絕
    for sql in (
        "UPDATE acc_question SET text = '改掉' WHERE id = :q",
        "DELETE FROM acc_question WHERE parent_id = :q",
    ):
        with pytest.raises(DBAPIError), prod_engine.begin() as conn:
            conn.execute(text(sql), {"q": question_id})

    # 格式錯誤與找不到
    assert error(boss.post(QUESTIONS, {"voucher_id": voucher, "text": " "})) == (
        422,
        "payload_invalid",
    )
    assert error(boss.post(QUESTIONS, {"voucher_id": str(uuid.uuid4()), "text": "?"})) == (
        404,
        "record_missing",
    )
    assert error(acc_owner.post(f"{QUESTIONS}/{uuid.uuid4()}/reply", {"text": "x"})) == (
        404,
        "record_missing",
    )
    assert error(acc_owner.get(f"{QUESTIONS}?status=closed")) == (422, "query_invalid")


def test_cross_company_question_hidden(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    other = AccUser(erp_app.app, prod_engine, "other@example.com")
    other.create_company(TAX_IDS[1], name="乙公司")
    other.set_opening("2026-11-01")
    theirs = other.post_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    asked = other.ok(other.post(QUESTIONS, {"voucher_id": theirs, "text": "這是什麼？"}))["result"]
    setup_books(acc_owner)
    res = acc_owner.post(QUESTIONS, {"voucher_id": theirs, "text": "這是什麼？"})
    assert error(res) == (404, "record_missing") and "乙公司" not in res.text
    assert error(acc_owner.post(f"{QUESTIONS}/{asked}/reply", {"text": "x"})) == (
        404,
        "record_missing",
    )
    assert error(acc_owner.post(REVIEW, {"voucher_ids": [theirs]})) == (404, "record_missing")
    assert acc_owner.ok(acc_owner.get(QUESTIONS))["items"] == []


def test_batch_review_skips_vouchers_waiting_on_client(
    acc_owner: AccUser, bookkeeper: tuple[AccUser, str]
):
    """M3：畫面開著時另一位記帳士詢問了其中一張，整批確認不會把它標為已確認。"""
    boss, _firm_id = bookkeeper
    lines = [("cash", 100, 0), ("sales_revenue", 0, 100)]
    asked = acc_owner.post_voucher("2026-11-05", lines)
    other = acc_owner.post_voucher("2026-11-06", lines)
    stale = [i["voucher_id"] for g in _review(boss)["groups"] for i in g["warnings"]]
    assert set(stale) == {asked, other}
    question = boss.ok(boss.post(QUESTIONS, {"voucher_id": asked, "text": "這是什麼？"}))
    res = boss.post(REVIEW, {"voucher_ids": stale})
    assert res.status_code == 200, res.text
    # 回應的 result 是這次實際確認的張數（等客戶回覆的那張不算，Task 23a）
    assert res.json()["result"] == "1"
    [warning] = res.json()["warnings"]
    assert warning["code"] == "review_skipped_question"
    assert acc_owner.voucher(asked)["doc_no"] in warning["label"]
    assert acc_owner.voucher(asked)["review_status"] == "question"
    assert acc_owner.voucher(other)["review_status"] == "reviewed"
    # 客戶回覆後回到待確認
    reply = acc_owner.post(f"{QUESTIONS}/{question['result']}/reply", {"text": "是樣品"})
    assert reply.status_code == 200, reply.text
    assert acc_owner.voucher(asked)["review_status"] == "pending"


def test_accountant_cannot_review_without_permission(
    acc_owner: AccUser, erp_app: TestClient, prod_engine: Engine
):
    company = setup_books(acc_owner)
    voucher = acc_owner.post_voucher("2026-11-05", [("cash", 100, 0), ("sales_revenue", 0, 100)])
    clerk = AccUser(erp_app.app, prod_engine, "wh@example.com")
    add_member(prod_engine, clerk, company, "warehouse")
    assert error(clerk.post(REVIEW, {"voucher_ids": [voucher]})) == (403, "permission_denied")
    assert error(clerk.post(QUESTIONS, {"voucher_id": voucher, "text": "?"})) == (
        403,
        "permission_denied",
    )
    assert error(clerk.get(REVIEW)) == (403, "permission_denied")
    # 會計（accounting:review）可以確認
    accountant = AccUser(erp_app.app, prod_engine, "acct@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    assert accountant.post(REVIEW, {"voucher_ids": [voucher]}).status_code == 200
    assert acc_owner.voucher(voucher)["review_status"] == "reviewed"
