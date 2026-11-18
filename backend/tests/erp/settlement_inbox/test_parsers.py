"""撥款報表解析（Task 14）：各平台報表 → 子專案 3 的 `PayoutStatementIn`。不經資料庫。"""

from datetime import date

import pytest

from src.modules.erp.accounting.recon.api import FEE_KINDS, FeeIn
from src.modules.settlement_inbox.parsers import (
    PARSERS,
    momo_store_h101,
    momo_store_h102,
    shopee_income,
)
from src.modules.settlement_inbox.parsers.base import (
    net_matches,
    other_notice,
    statement_key,
)
from tests.erp.settlement_inbox import fixture_builder as fb
from tests.erp.settlement_inbox.helpers import (
    expected_with_sha,
    outcome_of,
    parse_bytes,
    parse_fixture,
    statement_json,
    xlsx,
)


def test_parsers_declare_fee_columns():
    for parser in PARSERS.values():
        assert parser.FEE_COLUMNS, parser.__name__
        assert set(parser.FEE_COLUMNS.values()) <= set(FEE_KINDS)
        assert parser.KNOWN_COLUMNS == parser.REPORT.known_columns


def test_shopee_income_golden():
    parsed, sheet = parse_fixture("shopee_income")
    assert all(p.error is None for p in parsed)
    assert sum(len(p.row_nos) for p in parsed) == 38
    assert [statement_json(p) for p in parsed] == expected_with_sha(
        "shopee_income", sheet.file_sha256
    )
    assert [p.statement.payout_date for p in parsed] == [date(2026, 11, 15), date(2026, 11, 22)]  # type: ignore[union-attr]
    # 費用欄 → fee_kind（轉接器規格）
    assert shopee_income.FEE_COLUMNS["成交手續費"] == "commission"
    assert shopee_income.FEE_COLUMNS["金流服務費"] == "payment_fee"
    assert shopee_income.FEE_COLUMNS["運費補助"] == "shipping_subsidy"
    # 運費補助是平台補給商家：負數
    line = next(x for x in parsed[0].statement.lines if x.line_seq == 5)  # type: ignore[union-attr]
    assert FeeIn("shipping_subsidy", -30) in line.fees
    assert FeeIn("commission", (500 + 37 * 4) * 6 // 100) in line.fees
    # 退款
    refund = parsed[1].statement.lines[-1]  # type: ignore[union-attr]
    assert (refund.line_kind, refund.gross, refund.net) == ("refund", -400, -368)


def test_statement_key_rules():
    sha = "ab" * 32
    assert statement_key("SP-20261115-01", sha, date(2026, 11, 15)) == "SP-20261115-01"
    assert statement_key("  SP-1 ", sha, date(2026, 11, 15)) == "SP-1"
    assert statement_key(None, sha, date(2026, 11, 15)) == f"file:{sha}:2026-11-15"
    assert statement_key("", sha, date(2026, 11, 15)) == f"file:{sha}:2026-11-15"


def test_h101_monthly_settlement_split():
    parsed, _sheet = parse_fixture("momo_store_h101")
    [one] = parsed
    stmt = one.statement
    assert stmt is not None
    assert stmt.kind == "monthly_settlement"
    assert [(s.label, s.issue_via) for s in stmt.invoice_split] == [
        ("代收金額", "system"),
        ("mo 點／mo 幣折抵", "platform_value_center"),
        ("抵用券", "system"),
    ]
    collected_total = sum(row[5] for row in fb._H101_DATA)
    assert sum(s.amount for s in stmt.invoice_split) == collected_total
    assert (stmt.period_from, stmt.period_to) == (date(2026, 10, 1), date(2026, 10, 31))
    # 入帳金額 E = A + B − C − D：每列 gross − fees = net
    assert all(x.gross - sum(f.amount for f in x.fees) == x.net for x in stmt.lines)
    assert momo_store_h101.FEE_COLUMNS == {"代扣運費": "shipping_fee", "手續費": "commission"}
    assert statement_json(one) == fb.expected_of("momo_store_h101")[0]


def _with_extra(
    kind: str, columns: dict[str, dict[int, str]], net_delta: dict[int, int] | None = None
) -> list[list[str]]:
    """在報表最後加幾欄（欄名 → {第 n 個資料列（從 0 起算）: 值}），`net_delta` 調整淨額欄。"""
    table = fb.report_table(kind)
    net_col = table[0].index(fb.REPORTS[kind][0].columns["net"]) if net_delta else -1
    out = [[*table[0], *columns]]
    for n, row in enumerate(table[1:]):
        row = list(row)
        if net_delta and n in net_delta:
            row[net_col] = str(int(row[net_col]) + net_delta[n])
        out.append([*row, *(values.get(n, "") for values in columns.values())])
    return out


def _all_lines(outcome):
    return [x for p in outcome.settlements for x in p.statement.lines]


def test_unknown_fee_column_goes_other():
    """真的新增的費用欄：整欄是整數金額，而且正好補上 `gross − Σ宣告費用 − net` 的殘差。"""
    # 第 1、3 列多扣 30、12 元「活動費」，淨額跟著少；文字欄（備註）不是費用
    table = _with_extra(
        "shopee_income",
        {"活動費": {0: "30", 2: "12"}, "備註": {0: "測試", 1: "測試"}},
        net_delta={0: -30, 2: -12},
    )
    outcome = outcome_of(xlsx(table), "shopee_income_extra.xlsx")
    lines = _all_lines(outcome)
    assert FeeIn("other", 30) in lines[0].fees and lines[0].detail == {"欄位": "活動費"}
    assert FeeIn("other", 12) in lines[2].fees
    # 值是 0（空白）的列沒有 other；所有列都對得起來
    assert all(f.fee_kind != "other" for f in lines[1].fees) and lines[1].detail == {}
    assert all(net_matches(x) for x in lines)
    assert outcome.other_fees == ["活動費"] and outcome.ignored == []
    assert outcome.notices() == ["平台報表多了一欄『活動費』，已先歸到『其他費用』，請確認"]
    assert other_notice("活動費") == "平台報表多了一欄『活動費』，已先歸到『其他費用』，請確認"


@pytest.mark.parametrize(
    "name,values",
    [
        ("數量", {n: str(1 + n % 3) for n in range(38)}),  # 整數，但對不上殘差
        ("費率", {n: "0.06" for n in range(38)}),  # 有小數：不是金額
        ("物流編號", {n: str(8800012345 + n) for n in range(38)}),  # 數字編號
    ],
)
def test_unknown_numeric_column_not_fee(name: str, values: dict[int, str]):
    outcome = outcome_of(xlsx(_with_extra("shopee_income", {name: values})), "x.xlsx")
    assert all(p.error is None for p in outcome.settlements)
    lines = _all_lines(outcome)
    assert all(f.fee_kind != "other" for x in lines for f in x.fees)
    assert all(net_matches(x) for x in lines)
    assert outcome.other_fees == [] and outcome.ignored == [name]
    assert outcome.notices() == [f"平台報表多了一欄『{name}』，沒有算進費用，請確認"]


def test_unknown_column_against_residual_with_rounding_row():
    """一列另有四捨五入差（費用欄是 0）不影響判斷；費用欄有值的列都要正好等於殘差。"""
    table = _with_extra("pchome_24h_settlement", {"活動費": {0: "20"}}, net_delta={0: -20, 3: 1})
    outcome = outcome_of(xlsx(table), "pchome_extra.xlsx")
    lines = _all_lines(outcome)
    assert FeeIn("other", 20) in lines[0].fees
    assert [x.line_seq for x in lines if not net_matches(x)] == [5]
    # 值與殘差不同 → 不是費用
    table = _with_extra("pchome_24h_settlement", {"活動費": {0: "20"}}, net_delta={0: -25})
    outcome = outcome_of(xlsx(table), "pchome_extra2.xlsx")
    assert outcome.other_fees == [] and outcome.ignored == ["活動費"]


def test_h102_never_folds_unknown_columns():
    # 淨額由扣款金額推算：即使看起來像費用也不併進去，只給提示
    table = _with_extra("momo_store_h102", {"手續費": {0: "15"}})
    outcome = outcome_of(xlsx(table), "momo_store_h102_extra.xlsx")
    lines = _all_lines(outcome)
    assert [x.net for x in lines] == [-amount for _name, amount in fb._H102_DATA]
    assert all(f.fee_kind == "other" and len(x.fees) == 1 for x in lines for f in x.fees)
    assert outcome.other_fees == [] and outcome.ignored == ["手續費"]


def test_numeric_and_date_cells_golden():
    """XLSX 的數字格與日期格（不是文字格）解析結果相同。"""
    from datetime import datetime

    from openpyxl import Workbook

    table = fb.report_table("pchome_24h_settlement")
    date_col = table[0].index("結帳日期")
    wb = Workbook()
    ws = wb.active
    ws.append(table[0])
    for row in table[1:]:
        cells: list[object] = []
        for i, value in enumerate(row):
            if i == date_col:
                cells.append(datetime.fromisoformat(value))
            elif value.lstrip("-").isdigit() and not value.startswith("2026") and i > 2:
                cells.append(int(value))
            else:
                cells.append(value)
        ws.append(cells)
    import io

    buf = io.BytesIO()
    wb.save(buf)
    parsed, sheet, _kind = parse_bytes(buf.getvalue(), "pchome_numeric.xlsx")
    assert [statement_json(p) for p in parsed] == expected_with_sha(
        "pchome_24h_settlement", sheet.file_sha256
    )


def test_amount_not_integer_is_row_error():
    table = fb.report_table("pchome_24h_settlement")
    table[2][table[0].index("銷售金額")] = "899.5"
    parsed, _sheet, _kind = parse_bytes(xlsx(table), "pchome_bad.xlsx")
    [error] = [p for p in parsed if p.error is not None]
    assert error.row_nos == [3]
    assert error.error.code == "amount_not_integer"  # type: ignore[union-attr]
    assert error.error.params["field_label"] == "銷售金額"  # type: ignore[union-attr]
    # 壞的列不算進撥款資料
    statements = [p.statement for p in parsed if p.statement is not None]
    assert sum(len(s.lines) for s in statements) == 5


@pytest.mark.parametrize(
    "kind", ["momo_store_h102", "momo_supplier_settlement", "pchome_24h_settlement"]
)
def test_h102_momo_supplier_pchome_golden(kind: str):
    parsed, sheet = parse_fixture(kind)
    assert all(p.error is None for p in parsed)
    assert [statement_json(p) for p in parsed] == expected_with_sha(kind, sheet.file_sha256)
    if kind == "momo_store_h102":
        assert momo_store_h102.FEE_COLUMNS == {"扣款金額": "other"}
        assert {x.line_kind for p in parsed for x in p.statement.lines} == {"adjustment"}  # type: ignore[union-attr]
        assert parsed[0].statement.statement_key.startswith("file:")  # type: ignore[union-attr]
