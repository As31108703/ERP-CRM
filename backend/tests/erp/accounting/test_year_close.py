"""年結、決算調整期與重新開啟年度（Task 21，細部設計 §5.9）。"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.erp.accounting.closing_helpers import CLOSING
from tests.erp.accounting.closing_helpers import reopen as reopen_month
from tests.erp.accounting.helpers import VOUCHERS, AccUser
from tests.erp.accounting.ledger_helpers import REPORTS, url
from tests.erp.accounting.year_helpers import (
    DEPRECIATION,
    MONTHS_2025,
    RECURRING,
    YEARS,
    books_2025,
    close_year,
    lock_months,
    pin,
    post_depreciation,
    ready_2025,
    reopen_year,
    step,
    year,
)
from tests.prod_helpers import error


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin(monkeypatch)


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient], tmp_path: Path) -> TestClient:
    return make_prod_client(storage_dir=str(tmp_path))


def _row(report: dict[str, Any], key: str) -> dict[str, Any]:
    [found] = [r for r in report["rows"] if r["key"] == key]
    return found


def _net_income(owner: AccUser, frm: str, to: str, adjustments: bool = True) -> int:
    report = owner.ok(
        owner.get(
            url(
                f"{REPORTS}/income",
                to=to,
                include_adjustments=str(adjustments).lower(),
                **{"from": frm},
            )
        )
    )
    return _row(report, "net_income")["cells"]["amount"]


def _nets(engine: Engine, company: str, prefix: str) -> dict[str, tuple[str, int]]:
    """各科目在 `prefix` 開頭的期間的淨額（借減貸），只列損益類科目。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.code, a.category, SUM(b.debit_total - b.credit_total) AS net"
                " FROM acc_balance b JOIN acc_account a"
                " ON a.company_id = b.company_id AND a.id = b.account_id"
                " WHERE b.company_id = :c AND b.period LIKE :p"
                " AND a.category IN ('revenue', 'cost', 'expense', 'non_operating', 'income_tax')"
                " GROUP BY a.code, a.category"
            ),
            {"c": company, "p": f"{prefix}%"},
        ).all()
    return {r.code: (r.category, int(r.net)) for r in rows}


def _credit_balance(engine: Engine, company: str, account_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(credit_total - debit_total), 0) FROM acc_balance"
                    " WHERE company_id = :c AND account_id = :a"
                ),
                {"c": company, "a": account_id},
            ).scalar_one()
        )


def _closing_vouchers(engine: Engine, company: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, kind, source_kind, source_seq, period, voucher_date, status,"
                " reversed_by_voucher_id FROM acc_voucher"
                " WHERE company_id = :c AND source_kind = 'closing' ORDER BY source_seq"
            ),
            {"c": company},
        ).all()
    return [dict(r._mapping) for r in rows]


def test_adjustment_period_while_next_year_runs(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    books_2025(owner, prod_engine)
    # 平常未付的費用也記在其他應付款：不算決算調整的應計費用
    owner.post_voucher("2025-06-20", [("6112", 500, 0), ("other_payable", 0, 500)], "六月水費")
    lock_months(owner, MONTHS_2025)
    # 12 月已結帳，決算調整期仍可記帳；日期一律是年度最後一天
    voucher_id = post_depreciation(owner, date="2025-12-15")
    voucher = owner.voucher(voucher_id)
    assert (voucher["voucher_date"], voucher["period"]) == ("2025-12-31", "202513")
    # 同時記 2026 年 1 月的帳
    owner.post_voucher("2026-01-05", [("cash", 500, 0), ("sales_revenue", 0, 500)], "一月營收")
    # 12 月本身仍鎖定
    res = owner.try_post_voucher("2025-12-20", [("6112", 100, 0), ("cash", 0, 100)])
    assert error(res) == (409, "period_locked")
    # 決算調整期的日期要在那個年度內
    body = owner.voucher_body("2026-01-05", DEPRECIATION)
    body["period"] = "202513"
    assert error(owner.post(VOUCHERS, body)) == (422, "payload_invalid")
    # 損益表：不含決算調整時沒有折舊
    assert _net_income(owner, "202501", "202512", adjustments=False) == 96500
    assert _net_income(owner, "202501", "202512") == 84500
    # 決算調整期不在月結處理
    assert error(owner.post(f"{CLOSING}/202513/lock", {})) == (409, "adjustment_period")
    data = year(owner, 2025)
    assert data["ready"] is True
    assert step(data, "months")["status"] == "done"
    adjustments = step(data, "adjustments")
    # 折舊已記；呆帳、所得稅等只是提醒
    texts = [r["text"] for r in adjustments["reasons"]]
    assert adjustments["status"] == "warn"
    assert not any("折舊" in t for t in texts)
    assert any("所得稅費用" in t for t in texts) and any("呆帳" in t for t in texts)
    assert any("應計費用" in t for t in texts)
    assert adjustments["fix"] == {
        "label": "記一張決算調整傳票",
        "to": "/erp/accounting/vouchers/new?period=202513",
    }
    # 應計費用只看決算調整期：記了就不再提醒
    owner.post_voucher(
        "2025-12-31", [("6112", 800, 0), ("other_payable", 0, 800)], "應計水費", period="202513"
    )
    texts = [r["text"] for r in step(year(owner, 2025), "adjustments")["reasons"]]
    assert not any("應計費用" in t for t in texts)


def test_close_entries_and_balance_sheet(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = ready_2025(owner, prod_engine)
    retained = owner.acc_account_id("retained_earnings")
    current_pl = owner.acc_account_id("current_pl")
    data = year(owner, 2025)
    assert [s["key"] for s in data["steps"]] == ["months", "adjustments", "preview", "confirm"]
    assert data["status"] == "open" and data["status_label"] == "還沒年結"
    assert data["fiscal_year_label"] == "2025 年度"
    assert [a["verb"] for a in data["actions"]] == ["close"]
    preview = data["preview"]
    assert [c["key"] for c in preview["columns"]] == ["account", "amount", "to"]
    last = preview["rows"][-1]["cells"]
    assert (last["account"], last["amount"], last["to"]) == ("本期淨利", 85000, "累積盈虧")
    by_account = {r["cells"]["account"]: r["cells"]["amount"] for r in preview["rows"]}
    assert by_account["4111 銷貨收入"] == 100000
    assert by_account["6125 折舊"] == 12000

    res = close_year(owner, 2025)
    assert res.status_code == 200, res.text
    assert res.json()["result"] == "2025"
    vouchers = _closing_vouchers(prod_engine, company)
    assert [(v["kind"], v["source_seq"], v["period"]) for v in vouchers] == [
        ("closing", 1, "202513"),
        ("closing", 2, "202513"),
    ]
    assert all(str(v["voucher_date"]) == "2025-12-31" for v in vouchers)
    # 損益類科目 2025 年度淨額全為 0；累積盈虧增加 85,000、本期損益為 0
    assert all(net == 0 for _cat, net in _nets(prod_engine, company, "2025").values())
    assert _credit_balance(prod_engine, company, retained) == 85000
    assert _credit_balance(prod_engine, company, current_pl) == 0
    # 報表不含結帳傳票：2025 損益表仍是 85,000
    assert _net_income(owner, "202501", "202512") == 85000
    # 2026 年從 0 開始
    owner.post_voucher("2026-01-05", [("cash", 1000, 0), ("sales_revenue", 0, 1000)], "一月營收")
    assert _net_income(owner, "202601", "202601") == 1000
    sheet = owner.ok(owner.get(url(f"{REPORTS}/balance-sheet", as_of="202601")))
    assert sheet["check"]["balanced"] is True
    assert _row(sheet, retained)["cells"]["amount"] == 85000
    assert _row(sheet, current_pl)["cells"]["amount"] == 1000
    # 年結後：決算調整期鎖定、狀態與封存包
    res = owner.try_post_voucher("2025-12-31", DEPRECIATION)
    assert error(res) == (409, "period_locked")
    body = owner.voucher_body("2025-12-31", DEPRECIATION)
    body["period"] = "202513"
    draft = owner.create_doc(VOUCHERS, body)
    assert error(owner.post(f"{VOUCHERS}/{draft}/post", {})) == (409, "period_locked")
    data = year(owner, 2025)
    assert data["status"] == "closed" and data["status_label"] == "已年結"
    assert data["closed_at"] is not None and data["archive_ready"] is True
    assert data["retention"] == {"vouchers_until": "2030-12-31", "books_until": "2035-12-31"}
    assert all(s["status"] == "done" for s in data["steps"])
    assert data["preview"]["rows"][-1]["cells"]["amount"] == 85000
    assert [a["verb"] for a in data["actions"]] == ["reopen"]
    [listed] = [y for y in owner.ok(owner.get(YEARS)) if y["fiscal_year"] == 2025]
    assert listed["archive_ready"] is True
    assert listed["archive_file_name"].endswith("_2025_年度封存包.zip")
    # 結帳傳票不能直接沖回或調整
    closing = owner.voucher(str(vouchers[0]["id"]))
    assert closing["kind"] == "closing"
    # 結帳傳票沒有任何動作，也不能設成定期傳票
    assert closing["secondary_actions"] == [] and closing["next_action"] is None
    body = {"from_voucher_id": str(vouchers[0]["id"]), "name": "不行", "day_of_month": 5}
    assert error(owner.post(RECURRING, body)) == (422, "voucher_not_recurring")
    assert [w["code"] for w in closing["warnings"]] == ["closing_voucher_locked"]
    res = owner.verb(VOUCHERS, str(vouchers[0]["id"]), "reverse", {"reason": "試試看"})
    assert error(res) == (409, "closing_voucher_locked")
    # 12 月不能單獨重新開啟（決算調整期已鎖定，是最近一個已結帳的期間）
    assert error(reopen_month(owner, "202512")) == (409, "reopen_not_latest")
    assert error(close_year(owner, 2025)) == (409, "year_closed")


def test_not_ready_and_reopen(acc_owner: AccUser, prod_engine: Engine):
    owner = acc_owner
    company = books_2025(owner, prod_engine, opening="2024-12-01")
    owner.post_voucher("2024-12-10", [("cash", 2000, 0), ("sales_revenue", 0, 2000)], "十二月營收")
    lock_months(owner, ["202412"])
    # 2025 年度要先年結 2024 年度
    assert "2024 年度還沒年結" in year(owner, 2025)["actions"][0]["hint"]
    assert close_year(owner, 2024).status_code == 200
    lock_months(owner, MONTHS_2025[:10])
    data = year(owner, 2025)
    assert data["ready"] is False
    months = step(data, "months")
    assert months["status"] == "blocked"
    assert months["reasons"][0]["text"] == "還有 2 個月份沒結帳：11 月、12 月"
    assert months["reasons"][0]["link"] == "/erp/accounting/closing/202511"
    assert data["actions"][0]["hint"].startswith("還不能年結：")
    res = close_year(owner, 2025)
    assert error(res) == (409, "year_not_ready")
    assert "11 月、12 月" in res.json()["error"]["message"]
    lock_months(owner, MONTHS_2025[10:])
    # 決算調整期有草稿
    body = owner.voucher_body("2025-12-31", DEPRECIATION)
    body["period"] = "202513"
    draft = owner.create_doc(VOUCHERS, body)
    assert step(year(owner, 2025), "adjustments")["status"] == "blocked"
    res = close_year(owner, 2025)
    assert error(res) == (409, "year_not_ready")
    assert "決算調整期還有 1 張傳票草稿" in res.json()["error"]["message"]
    assert owner.post(f"{VOUCHERS}/{draft}/post", {}).status_code == 200
    assert close_year(owner, 2025).status_code == 200
    retained = owner.acc_account_id("retained_earnings")
    assert _credit_balance(prod_engine, company, retained) == 2000 + 85000

    # 只能重新開啟最近一個已年結的年度
    res = reopen_year(owner, 2024)
    assert error(res) == (409, "reopen_not_latest")
    assert error(reopen_year(owner, 2025, "  ")) == (422, "reason_required")
    assert reopen_year(owner, 2025).status_code == 200
    vouchers = [v for v in _closing_vouchers(prod_engine, company) if v["period"] == "202513"]
    originals = [v for v in vouchers if v["kind"] == "closing"]
    reversals = [v for v in vouchers if v["kind"] == "reversal"]
    assert len(originals) == 2 and all(v["reversed_by_voucher_id"] for v in originals)
    # 沖回傳票記在原日期與決算調整期（T12-m-R1），報表照樣不含
    assert len(reversals) == 2
    assert all(str(v["voucher_date"]) == "2025-12-31" for v in reversals)
    assert _credit_balance(prod_engine, company, retained) == 2000
    assert _net_income(owner, "202501", "202512") == 85000
    data = year(owner, 2025)
    assert data["status"] == "open" and data["archive_ready"] is False
    # 決算調整期可以再記帳，月份仍鎖定
    post_depreciation(owner)
    assert error(owner.try_post_voucher("2025-12-20", DEPRECIATION)) == (409, "period_locked")
    assert all(
        r["status"] == "locked" for r in owner.ok(owner.get(CLOSING)) if r["period"] in MONTHS_2025
    )
    # 再年結：結帳傳票取下一號，淨利少了 12,000
    assert close_year(owner, 2025).status_code == 200
    seqs = [
        v["source_seq"]
        for v in _closing_vouchers(prod_engine, company)
        if v["period"] == "202513" and v["kind"] == "closing" and not v["reversed_by_voucher_id"]
    ]
    assert seqs == [5, 6]
    assert _credit_balance(prod_engine, company, retained) == 2000 + 73000
    with prod_engine.connect() as conn:
        changes = (
            conn.execute(
                text(
                    "SELECT changes FROM audit_log WHERE target_kind = 'acc_year'"
                    " AND target_id = '2025' ORDER BY id"
                )
            )
            .scalars()
            .all()
        )
    assert [c["status"]["to"] for c in changes] == ["closed", "open", "closed"]
    assert changes[1]["reason"]["to"] == "補記漏掉的折舊"
    # 不認得的年度
    assert error(owner.get(f"{YEARS}/2023")) == (404, "record_missing")
    assert error(owner.get(f"{YEARS}/2099")) == (404, "record_missing")


def test_preview_with_existing_current_pl_balance(acc_owner: AccUser, prod_engine: Engine):
    """本期損益原本就有餘額、年度沒有損益：只有第二張結帳傳票，預覽在年結前後都一致（M-1）。"""
    owner = acc_owner
    company = books_2025(owner, prod_engine, opening="2024-12-01")
    owner.post_voucher("2024-12-10", [("cash", 3000, 0), ("current_pl", 0, 3000)], "期初損益")
    lock_months(owner, ["202412"])

    def cells(data: dict) -> list[tuple[str, str, int]]:
        return [
            (r["key"], r["cells"]["account"], r["cells"]["amount"]) for r in data["preview"]["rows"]
        ]

    expected = [
        ("current_pl_balance", "本期損益原有的餘額", 3000),
        ("net_income", "本期淨利", 0),
    ]
    assert cells(year(owner, 2024)) == expected
    assert close_year(owner, 2024).status_code == 200
    vouchers = [v for v in _closing_vouchers(prod_engine, company) if v["period"] == "202413"]
    assert len(vouchers) == 1  # 沒有損益：只有本期損益轉入累積盈虧那一張
    assert cells(year(owner, 2024)) == expected
    retained = owner.acc_account_id("retained_earnings")
    assert _credit_balance(prod_engine, company, retained) == 3000


def test_voucher_period_options(acc_owner: AccUser, prod_engine: Engine):
    """Task 23a（T21 carry）：傳票編輯器的期別選項由後端給（跟日期同一個月＋還沒鎖定的決算調整
    期）；年結後那個決算調整期不再出現。清單的期別篩選選項含決算調整期。"""
    owner = acc_owner
    ready_2025(owner, prod_engine)
    options = owner.ok(owner.get("/api/v1/accounting/voucher-periods"))["items"]
    # 決算調整期帶固定的傳票日期（會計年度最後一天），前端選了就送這一天
    assert options == [
        {"value": "", "label": "跟傳票日期同一個月"},
        {"value": "202613", "label": "2026 年決算調整期", "voucher_date": "2026-12-31"},
        {"value": "202513", "label": "2025 年決算調整期", "voucher_date": "2025-12-31"},
    ]
    # Fix round 1 I-1：照編輯器的做法用選項的日期與期別新增，後端接受並記在 202513
    option = options[2]
    body = owner.voucher_body(option["voucher_date"], DEPRECIATION)
    body["period"] = option["value"]
    created = owner.ok(owner.post(VOUCHERS, body))["result"]
    owner.ok(owner.post(f"{VOUCHERS}/{created}/post", {}))
    voucher = owner.voucher(created)
    assert (voucher["voucher_date"], voucher["period"]) == ("2025-12-31", "202513")
    listing = owner.ok(owner.get(f"{VOUCHERS}?period=202513"))
    assert {"value": "202513", "label": "2025 年決算調整期"} in listing["periods"]
    assert any(p["value"] == "202601" for p in listing["periods"])
    assert {i["period"] for i in listing["items"]} == {"202513"}
    assert close_year(owner, 2025).status_code == 200
    options = owner.ok(owner.get("/api/v1/accounting/voucher-periods"))["items"]
    assert [o["value"] for o in options] == ["", "202613"]
