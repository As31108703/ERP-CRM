"""損益表、資產負債表、權益變動表（Task 12），含會計年度不從 1 月開始與決算調整期。"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session

from src.modules.erp.accounting.ledger import statements
from src.modules.erp.accounting.voucher import service
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from tests.erp.accounting.helpers import ACC_SETTINGS, AccUser
from tests.erp.accounting.ledger_helpers import REPORTS, assert_drills_sum, drill_sum, url
from tests.erp.helpers import erp_ctx


def _income_data(owner: AccUser) -> str:
    """2025 年 10 月開帳；2025 年 11 月銷貨 50,000（去年同期）；2026 年 11 月：銷貨收入 100,000、
    退回 2,000、折讓 1,000、銷貨成本 60,000、租金 20,000、利息收入 500。"""
    company = owner.books(opening="2025-10-01")
    owner.post_voucher("2025-10-01", [("cash", 300000, 0), ("3111", 0, 300000)], "股東投入資本")
    owner.post_voucher("2025-11-05", [("cash", 50000, 0), ("sales_revenue", 0, 50000)], "去年銷貨")
    for lines, summary in (
        ([("cash", 100000, 0), ("sales_revenue", 0, 100000)], "門市銷貨"),
        ([("sales_return", 2000, 0), ("cash", 0, 2000)], "客人退貨"),
        ([("sales_allowance", 1000, 0), ("cash", 0, 1000)], "給客人折讓"),
        ([("cogs", 60000, 0), ("cash", 0, 60000)], "銷貨成本"),
        ([("6112", 20000, 0), ("cash", 0, 20000)], "店面租金"),
        ([("cash", 500, 0), ("interest_income", 0, 500)], "存款利息"),
    ):
        owner.post_voucher("2026-11-15", lines, summary)
    return company


def _rows(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["key"]: r for r in report["rows"]}


def test_income_statement_sections(acc_owner: AccUser):
    company = _income_data(acc_owner)
    with Session(acc_owner.engine) as db:
        data = statements.income_statement(
            db,
            uuid.UUID(company),
            period_from="202611",
            period_to="202611",
            compare_last_year=True,
            include_adjustments=True,
        )
    by_key = {s["key"]: s for s in data["sections"]}
    assert by_key["revenue"]["total"]["amount"] == 97000
    assert by_key["gross_profit"]["amount"] == 37000
    assert by_key["operating_income"]["amount"] == 17000
    assert by_key["pretax_income"]["amount"] == 17500
    assert data["net_income"] == 17500
    assert by_key["revenue"]["total"]["last_year"] == 50000
    assert data["net_income_last_year"] == 50000
    # 營業收入中與段落方向相反的科目（退回、折讓）以「減：」列出，金額為正
    labels = {line["label"]: line["amount"] for line in by_key["revenue"]["lines"]}
    assert labels["4111 銷貨收入"] == 100000
    assert labels["減：4113 銷貨退回"] == 2000
    assert any(k.startswith("減：4114") and v == 1000 for k, v in labels.items())

    out = acc_owner.ok(
        acc_owner.get(
            url(
                f"{REPORTS}/income",
                to="202611",
                compare_last_year="true",
                include_adjustments="true",
                **{"from": "202611"},
            )
        )
    )
    assert out["title"] == "損益表"
    assert out["period_label"] == "2026 年 11 月"
    assert [c["key"] for c in out["columns"]] == ["label", "amount", "last_year"]
    assert out["columns"][2]["label"] == "去年同期（2025 年 11 月）"
    rows = _rows(out)
    assert rows["revenue"]["kind"] == "section"
    assert rows["revenue_total"]["cells"] == {"amount": 97000, "last_year": 50000}
    assert rows["gross_profit"]["cells"]["amount"] == 37000
    assert rows["net_income"]["kind"] == "total"
    assert rows["net_income"]["cells"]["amount"] == 17500
    # 每個數字（含去年同期）都能追查，追查的傳票淨額加總等於該數字
    assert assert_drills_sum(acc_owner, out) >= 20
    # 不比較去年時沒有那一欄
    plain = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/income", to="202611", **{"from": "202611"})))
    assert [c["key"] for c in plain["columns"]] == ["label", "amount"]


def test_balance_sheet_always_balances(acc_owner: AccUser):
    company = _income_data(acc_owner)
    # 2026 年決算調整期補記 1,000 租金（傳票日期是會計年度最後一天）
    acc_owner.post_voucher(
        "2026-12-31", [("6112", 1000, 0), ("cash", 0, 1000)], "年底補記租金", period="202613"
    )
    retained = acc_owner.acc_account_id("retained_earnings")
    current_pl = acc_owner.acc_account_id("current_pl")
    with Session(acc_owner.engine) as db:
        sheet = statements.balance_sheet(db, uuid.UUID(company), "202611", include_adjustments=True)
        income = statements.income_statement(
            db,
            uuid.UUID(company),
            period_from="202601",
            period_to="202611",
            compare_last_year=False,
            include_adjustments=True,
        )
    assert sheet["check"]["balanced"] is True
    equity = {line["account"]["id"]: line for line in sheet["equity"]["lines"]}
    # 本期損益＝本會計年度至今損益；累積盈虧含以前年度還沒年結的損益（2025 年的 50,000）
    assert equity[current_pl]["amount"] == income["net_income"] == 17500
    assert equity[retained]["amount"] == 50000

    out = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202611")))
    assert out["check"] == {
        "assets": 300000 + 50000 + 17500,
        "liabilities_equity": 300000 + 50000 + 17500,
        "balanced": True,
    }
    assert out["period_label"] == "2026 年 11 月底"
    rows = _rows(out)
    # 累積盈虧由兩組追查組成：保留盈餘科目全部期間、以前年度的損益科目
    retained_drills = rows[retained]["drills"]["amount"]
    assert len(retained_drills) == 2
    assert retained_drills[1]["period_from"] == "202510"
    assert retained_drills[1]["period_to"] == "202513"
    assert assert_drills_sum(acc_owner, out) > 0

    # 到年度最後一個月：含決算調整時本期損益扣掉調整的 1,000；不含時排除 202613
    with_adj = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202612")))
    without = acc_owner.ok(
        acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202612", include_adjustments="false"))
    )
    assert _rows(with_adj)[current_pl]["cells"]["amount"] == 16500
    assert _rows(without)[current_pl]["cells"]["amount"] == 17500
    assert with_adj["check"]["balanced"] is True and without["check"]["balanced"] is True
    assert with_adj["period_label"] == "2026 年 12 月底（含決算調整）"
    assert without["period_label"] == "2026 年 12 月底（不含決算調整）"
    assert all(e["period_to"] == "202612" for e in _rows(without)[current_pl]["drills"]["amount"])
    assert assert_drills_sum(acc_owner, with_adj) > 0
    assert assert_drills_sum(acc_owner, without) > 0
    # 損益表的全年：含決算調整 16,500，不含 17,500
    year = url(f"{REPORTS}/income", to="202612", **{"from": "202601"})
    assert _rows(acc_owner.ok(acc_owner.get(year)))["net_income"]["cells"]["amount"] == 16500
    year_without = url(
        f"{REPORTS}/income", to="202612", include_adjustments="false", **{"from": "202601"}
    )
    net = _rows(acc_owner.ok(acc_owner.get(year_without)))["net_income"]["cells"]["amount"]
    assert net == 17500


def test_equity_changes(acc_owner: AccUser):
    company = _income_data(acc_owner)
    with Session(acc_owner.engine) as db:
        data = statements.equity_changes(db, uuid.UUID(company), 2026)
    by_code = {r["account"]["code"]: r for r in data["rows"]}
    assert (by_code["3111"]["opening"], by_code["3111"]["change"]) == (300000, 0)
    retained = acc_owner.role_account("retained_earnings")["code"]
    current = acc_owner.role_account("current_pl")["code"]
    # 2025 年的損益還沒年結：放在累積盈虧的期初；2026 年的損益是本期損益的本期增減
    assert (by_code[retained]["opening"], by_code[retained]["closing"]) == (50000, 50000)
    assert (by_code[current]["opening"], by_code[current]["change"]) == (0, 17500)
    assert data["total"] == {
        **data["total"],
        "opening": 350000,
        "change": 17500,
        "closing": 367500,
    }
    assert data["period_label"] == "2026 年度（2026 年 1 月 至 2026 年 12 月）"

    out = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/equity", fiscal_year="2026")))
    assert out["title"] == "權益變動表"
    assert [c["key"] for c in out["columns"]] == ["label", "opening", "change", "closing"]
    assert out["rows"][-1]["cells"] == {"opening": 350000, "change": 17500, "closing": 367500}
    assert assert_drills_sum(acc_owner, out) > 0
    assert acc_owner.get(url(f"{REPORTS}/equity", fiscal_year="26")).status_code == 422


def test_fiscal_year_from_july_and_adjustment_period(acc_owner: AccUser):
    """7 月制：2026 年度是 2025-07～2026-06，決算調整期 202613 排在 202606 之後、202607 之前
    （字串比大小會把它放錯，Task 4 review M7）。"""
    company = acc_owner.books(opening="2025-08-01")
    version = acc_owner.acc_settings()["row_version"]
    res = acc_owner.patch(ACC_SETTINGS, {"fiscal_start_month": 7}, record_version=version)
    assert res.status_code == 200, res.text
    acc_owner.post_voucher("2025-08-01", [("cash", 100000, 0), ("3111", 0, 100000)], "資本")
    acc_owner.post_voucher("2026-06-15", [("cash", 1000, 0), ("sales_revenue", 0, 1000)], "6 月")
    acc_owner.post_voucher(
        "2026-06-30", [("6112", 300, 0), ("cash", 0, 300)], "年底調整", period="202613"
    )
    acc_owner.post_voucher("2026-07-10", [("cash", 5000, 0), ("sales_revenue", 0, 5000)], "7 月")

    def net(**query: str) -> int:
        out = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/income", **query)))
        assert assert_drills_sum(acc_owner, out) > 0
        return _rows(out)["net_income"]["cells"]["amount"]

    assert net(**{"from": "202507", "to": "202606"}) == 700
    assert net(**{"from": "202507", "to": "202606", "include_adjustments": "false"}) == 1000
    assert net(**{"from": "202607", "to": "202607"}) == 5000
    # 跨年度不含決算調整：追查拆成兩段，避開 202613
    out = acc_owner.ok(
        acc_owner.get(
            url(f"{REPORTS}/income", to="202607", include_adjustments="false", **{"from": "202606"})
        )
    )
    entries = _rows(out)["net_income"]["drills"]["amount"]
    assert [(e["period_from"], e["period_to"]) for e in entries] == [
        ("202606", "202606"),
        ("202607", "202607"),
    ]
    assert _rows(out)["net_income"]["cells"]["amount"] == 6000
    assert drill_sum(acc_owner, entries) == 6000

    # 2027 年度的 7 月：以前年度（2026 年度含調整）的損益 700 在累積盈虧
    sheet = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202607")))
    rows = _rows(sheet)
    assert rows[acc_owner.acc_account_id("retained_earnings")]["cells"]["amount"] == 700
    assert rows[acc_owner.acc_account_id("current_pl")]["cells"]["amount"] == 5000
    assert sheet["check"]["balanced"] is True
    assert assert_drills_sum(acc_owner, sheet) > 0
    # 試算表累計到 7 月含 202613
    tb = acc_owner.ok(
        acc_owner.get(
            url(f"{REPORTS}/trial-balance", basis="cumulative", to="202607", **{"from": "202607"})
        )
    )
    cash = _rows(tb)[acc_owner.acc_account_id("cash")]
    assert cash["cells"]["closing"] == 100000 + 1000 - 300 + 5000
    assert assert_drills_sum(acc_owner, tb) > 0

    with Session(acc_owner.engine) as db:
        equity = statements.equity_changes(db, uuid.UUID(company), 2026)
    assert equity["period_label"] == "2026 年度（2025 年 7 月 至 2026 年 6 月）"
    current = acc_owner.role_account("current_pl")["code"]
    assert {r["account"]["code"]: r["change"] for r in equity["rows"]}[current] == 700


def _close_year(
    owner: AccUser, engine: Engine, settings: Any, company: str, year: int, net: dict[str, int]
) -> None:
    """模擬年結（Task 21）：`yyyy13` 兩張 `kind = "closing"` 傳票，損益類科目的年度淨額轉到
    本期損益，再把本期損益轉到累積盈虧。`net` 是（角色或代碼 → 依正常餘額方向的淨額）。"""

    def acc(role: str) -> uuid.UUID:
        return uuid.UUID(owner.acc_account_id(role))

    lines = []
    profit = 0
    for role, amount in net.items():
        credit_normal = role in ("sales_revenue", "interest_income")
        profit += amount if credit_normal else -amount
        lines.append(
            LineIn(account_id=acc(role), debit=amount, credit=0)
            if credit_normal
            else LineIn(account_id=acc(role), debit=0, credit=amount)
        )
    lines.append(LineIn(account_id=acc("current_pl"), debit=0, credit=profit))
    with erp_ctx(engine, settings, company) as ctx:
        ctx.actor_kind = "system"
        for seq, voucher_lines in (
            (1, lines),
            (
                2,
                [
                    LineIn(account_id=acc("current_pl"), debit=profit, credit=0),
                    LineIn(account_id=acc("retained_earnings"), debit=0, credit=profit),
                ],
            ),
        ):
            service.create_and_post(
                ctx,
                VoucherIn(
                    voucher_date=date(year, 12, 31),
                    summary=f"{year} 年度結帳",
                    lines=voucher_lines,
                    kind="closing",
                    source_kind="closing",
                    source_id=str(year),
                    source_seq=seq,
                    period=f"{year}13",
                ),
            )


def test_closing_vouchers_do_not_zero_statements(
    acc_owner: AccUser, prod_engine: Engine, prod_settings
):
    """年結的結帳傳票不影響損益數字（T12 review I2）：全年度損益表仍是真正的淨利，去年同期
    也是；資產負債表仍平衡；試算表含結帳傳票（損益科目淨額為 0），追查仍加總相符。"""
    company = _income_data(acc_owner)
    _close_year(acc_owner, prod_engine, prod_settings, company, 2025, {"sales_revenue": 50000})
    _close_year(
        acc_owner,
        prod_engine,
        prod_settings,
        company,
        2026,
        {
            "sales_revenue": 100000,
            "interest_income": 500,
            "sales_return": 2000,
            "sales_allowance": 1000,
            "cogs": 60000,
            "6112": 20000,
        },
    )
    income = acc_owner.ok(
        acc_owner.get(
            url(f"{REPORTS}/income", to="202612", compare_last_year="true", **{"from": "202601"})
        )
    )
    net = _rows(income)["net_income"]["cells"]
    assert net == {"amount": 17500, "last_year": 50000}
    assert _rows(income)["revenue_total"]["cells"]["amount"] == 97000
    assert assert_drills_sum(acc_owner, income) > 0

    retained = acc_owner.acc_account_id("retained_earnings")
    current_pl = acc_owner.acc_account_id("current_pl")
    sheet = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202612")))
    assert sheet["check"]["balanced"] is True
    rows = _rows(sheet)
    assert rows[current_pl]["cells"]["amount"] == 17500
    assert rows[retained]["cells"]["amount"] == 50000
    assert assert_drills_sum(acc_owner, sheet) > 0
    later = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/balance-sheet", as_of="202701")))
    assert later["check"]["balanced"] is True
    assert _rows(later)[retained]["cells"]["amount"] == 67500

    equity = acc_owner.ok(acc_owner.get(url(f"{REPORTS}/equity", fiscal_year="2026")))
    by_key = _rows(equity)
    assert by_key[current_pl]["cells"]["change"] == 17500
    assert by_key[retained]["cells"]["opening"] == 50000
    assert assert_drills_sum(acc_owner, equity) > 0

    # 試算表是真實的帳：含結帳傳票，銷貨收入累計到 202613 淨額為 0；追查把 202613 單獨拆開
    tb = acc_owner.ok(
        acc_owner.get(
            url(f"{REPORTS}/trial-balance", basis="cumulative", to="202612", **{"from": "202601"})
        )
    )
    assert tb["balanced"] is True
    revenue = _rows(tb)[acc_owner.acc_account_id("sales_revenue")]
    assert revenue["cells"]["closing"] == 0
    assert ("202613", "202613") in {
        (e["period_from"], e["period_to"]) for e in revenue["drills"]["closing"]
    }
    assert assert_drills_sum(acc_owner, tb) > 0
