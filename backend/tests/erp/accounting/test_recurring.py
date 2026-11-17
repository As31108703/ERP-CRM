"""定期傳票（Task 21，細部設計 §5.3）：從已過帳的傳票建立，每月到期日由每日工作產生草稿。"""

import json
from datetime import UTC, datetime, time

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.modules.erp import jobs as erp_jobs
from src.platform import jobs
from tests.erp.accounting.helpers import VOUCHERS, AccUser
from tests.erp.accounting.year_helpers import RECURRING, pin
from tests.prod_helpers import error

NOV20 = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
DEC5 = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)  # 台北 12/05 07:00


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """登入前就固定時間（之後才不會被當成閒置過久）。"""
    pin(monkeypatch, NOV20)


def _run(engine: Engine, settings: Settings) -> tuple[str, str | None]:
    with Session(engine) as db:
        job_id = jobs.insert_job(db, erp_jobs.RECURRING_KIND, {}, company_id=None)
        db.commit()
    assert jobs.run_once(engine, settings, kind=erp_jobs.RECURRING_KIND) == 1
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT status, last_error FROM bg_job WHERE id = :i"), {"i": job_id}
        ).one()


def _drafts(engine: Engine, company: str) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, kind, status, voucher_date, period, prepared_by_kind FROM acc_voucher"
                " WHERE company_id = :c AND source_kind = 'recurring'"
            ),
            {"c": company},
        ).all()
    return [dict(r._mapping) for r in rows]


def test_monthly_draft_once(
    acc_owner: AccUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    owner = acc_owner
    company = owner.books("2026-10-01")
    assert erp_jobs.RECURRING_KIND == "accounting.recurring"
    assert jobs._SCHEDULES[erp_jobs.RECURRING_KIND].daily_at == time(6, 0)
    assert jobs._SCHEDULES[erp_jobs.ACCOUNTING_CONSISTENCY_KIND].daily_at == time(3, 15)
    lines = [("depreciation", 1000, 0), ("1432", 0, 1000)]
    source = owner.post_voucher("2026-11-05", lines, "每月提列折舊")
    # 已過帳的傳票頁有「建立定期傳票」的連結
    link = [a for a in owner.voucher(source)["secondary_actions"] if a["verb"] == "recurring"]
    assert link == [
        {
            "verb": "recurring",
            "label": "建立定期傳票",
            "to": f"/erp/accounting/recurring?from_voucher_id={source}",
        }
    ]
    draft = owner.draft_voucher("2026-11-06", lines)
    assert all(a["verb"] != "recurring" for a in owner.voucher(draft)["secondary_actions"])
    body = {"from_voucher_id": draft, "name": "每月折舊", "day_of_month": 5}
    assert error(owner.post(RECURRING, body)) == (422, "voucher_not_posted")
    res = owner.post(RECURRING, {**body, "from_voucher_id": source, "day_of_month": 29})
    assert error(res) == (422, "payload_invalid")
    assert "1 到 28" in res.json()["error"]["message"]
    assert error(owner.post(RECURRING, {**body, "from_voucher_id": source, "name": " "})) == (
        422,
        "payload_invalid",
    )
    rid = owner.ok(owner.post(RECURRING, {**body, "from_voucher_id": source}))["result"]
    data = owner.ok(owner.get(RECURRING))
    assert data["create_actions"] == [{"verb": "create", "label": "建立定期傳票"}]
    [item] = data["items"]
    assert item["id"] == rid and item["name"] == "每月折舊"
    assert (item["summary"], item["day_of_month"], item["next_run_on"]) == (
        "每月提列折舊",
        5,
        "2026-12-05",
    )
    assert item["source_voucher"]["id"] == source and item["source_voucher"]["doc_no"]
    assert [a["verb"] for a in item["actions"]] == ["update", "archive"]

    # 還沒到期：不產生
    assert _run(prod_engine, prod_settings) == ("done", None)
    assert _drafts(prod_engine, company) == []
    # 到 12/5 執行兩次只產生一張草稿（工作的時間取自 clock）
    pin(monkeypatch, DEC5)
    assert _run(prod_engine, prod_settings) == ("done", None)
    assert _run(prod_engine, prod_settings) == ("done", None)
    [made] = _drafts(prod_engine, company)
    assert (made["kind"], made["status"], str(made["voucher_date"]), made["period"]) == (
        "recurring",
        "draft",
        "2026-12-05",
        "202612",
    )
    assert made["prepared_by_kind"] == "system"
    # 回到建立時的時間再用網頁（登入的工作階段閒置 12 小時就過期）
    pin(monkeypatch, NOV20)
    detail = owner.voucher(str(made["id"]))
    assert [(line["debit"], line["credit"]) for line in detail["lines"]] == [(1000, 0), (0, 1000)]
    [item] = owner.ok(owner.get(RECURRING))["items"]
    assert item["next_run_on"] == "2027-01-05"
    with prod_engine.connect() as conn:
        runs = (
            conn.execute(
                text("SELECT yyyymm FROM acc_recurring_run WHERE recurring_id = :r"), {"r": rid}
            )
            .scalars()
            .all()
        )
    assert runs == ["202612"]

    # 修改每月幾號：已產生過的月份不再產生
    res = owner.patch(
        f"{RECURRING}/{rid}",
        {"name": "每月折舊（辦公設備）", "day_of_month": 20},
        record_version=item["row_version"],
    )
    assert res.status_code == 200, res.text
    [item] = owner.ok(owner.get(RECURRING))["items"]
    assert (item["name"], item["next_run_on"]) == ("每月折舊（辦公設備）", "2027-01-20")
    stale = owner.post(f"{RECURRING}/{rid}/archive", {}, record_version=1)
    assert error(stale) == (409, "record_stale")
    res = owner.post(f"{RECURRING}/{rid}/archive", {}, record_version=item["row_version"])
    assert res.status_code == 200, res.text
    assert owner.ok(owner.get(RECURRING))["items"] == []
    # 草稿可以照常過帳
    assert owner.post(f"{VOUCHERS}/{made['id']}/post", {}).status_code == 200


def test_accounting_consistency_job(
    acc_owner: AccUser, prod_engine: Engine, prod_settings: Settings
):
    """每日 03:15 的會計一致性檢查：帳對得起來時完成；餘額表與明細不符時工作失敗，紀錄只有筆數。"""
    acc_owner.books("2026-10-01")
    acc_owner.post_voucher("2026-11-05", [("cash", 300, 0), ("sales_revenue", 0, 300)])

    def run() -> tuple[str, str | None]:
        with Session(prod_engine) as db:
            job_id = jobs.insert_job(db, erp_jobs.ACCOUNTING_CONSISTENCY_KIND, {}, company_id=None)
            db.commit()
        assert jobs.run_once(prod_engine, prod_settings, kind=erp_jobs.ACCOUNTING_CONSISTENCY_KIND)
        with prod_engine.connect() as conn:
            return conn.execute(
                text("SELECT status, last_error FROM bg_job WHERE id = :i"), {"i": job_id}
            ).one()

    assert run() == ("done", None)
    bump = "UPDATE acc_balance SET debit_total = debit_total + {n} WHERE debit_total > 0"
    with prod_engine.begin() as conn:
        conn.execute(text(bump.format(n=1)))
    status, last_error = run()
    assert status == "failed" and "會計帳不一致" in (last_error or "")
    assert "300" not in (last_error or "")
    with prod_engine.begin() as conn:
        conn.execute(text(bump.format(n=-1)))


def test_sources_and_failures(
    acc_owner: AccUser,
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
):
    """只有使用者自己記、還沒沖回的傳票能設成定期傳票（I-2）；每日工作某一張失敗時記下白話原因、
    繼續處理其他的（M-4）。"""
    owner = acc_owner
    company = owner.books("2026-10-01")
    lines = [("depreciation", 1000, 0), ("1432", 0, 1000)]
    # 沖回後原傳票與沖回傳票都不行
    reversed_id = owner.post_voucher("2026-11-03", lines, "打錯的折舊")
    res = owner.verb(VOUCHERS, reversed_id, "reverse", {"reason": "打錯了"})
    assert res.status_code == 200, res.text
    reversal = owner.voucher(reversed_id)["reversed_by"]["id"]
    for voucher_id in (reversed_id, reversal):
        doc = owner.voucher(voucher_id)
        assert all(a["verb"] != "recurring" for a in doc["secondary_actions"])
        body = {"from_voucher_id": voucher_id, "name": "不行", "day_of_month": 5}
        res = owner.post(RECURRING, body)
        assert error(res) == (422, "voucher_not_recurring")
        assert "系統產生的傳票" in res.json()["error"]["message"]

    good = owner.post_voucher("2026-11-05", lines, "每月提列折舊")
    bad = owner.post_voucher("2026-11-06", lines, "每月提列折舊（壞掉）")
    ids = {
        name: owner.ok(
            owner.post(RECURRING, {"from_voucher_id": src, "name": name, "day_of_month": 5})
        )["result"]
        for name, src in (("好的", good), ("壞的", bad))
    }
    # 明細壞掉（不是命令的錯誤）：只有這一張失敗，另一張照常產生，工作本身完成
    with prod_engine.begin() as conn:
        saved = conn.execute(
            text("SELECT lines FROM acc_recurring WHERE id = :i"), {"i": ids["壞的"]}
        ).scalar_one()
        conn.execute(
            text("UPDATE acc_recurring SET lines = '[{\"x\": 1}]' WHERE id = :i"),
            {"i": ids["壞的"]},
        )
    pin(monkeypatch, DEC5)
    assert _run(prod_engine, prod_settings) == ("done", None)
    assert len(_drafts(prod_engine, company)) == 1
    pin(monkeypatch, NOV20)
    items = {i["name"]: i for i in owner.ok(owner.get(RECURRING))["items"]}
    assert items["好的"]["warnings"] == []
    assert items["壞的"]["warnings"] == [
        {
            "code": "recurring_failed",
            "label": "上次產生草稿失敗，請檢查這筆定期傳票的科目與金額設定",
        }
    ]
    assert items["壞的"]["next_run_on"] == "2026-12-05"
    # 修好後下次執行就產生，警告消失
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_recurring SET lines = CAST(:l AS jsonb) WHERE id = :i"),
            {"i": ids["壞的"], "l": json.dumps(saved)},
        )
    pin(monkeypatch, DEC5)
    assert _run(prod_engine, prod_settings) == ("done", None)
    assert len(_drafts(prod_engine, company)) == 2
    pin(monkeypatch, NOV20)
    items = {i["name"]: i for i in owner.ok(owner.get(RECURRING))["items"]}
    assert items["壞的"]["warnings"] == [] and items["壞的"]["next_run_on"] == "2027-01-05"
