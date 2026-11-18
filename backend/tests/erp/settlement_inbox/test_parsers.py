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
    other_fee_names,
    other_notice,
    statement_key,
)
from tests.erp.settlement_inbox import fixture_builder as fb
from tests.erp.settlement_inbox.helpers import (
    expected_with_sha,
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


def _with_extra(kind: str, name: str, values: dict[int, str]) -> list[list[str]]:
    """在報表最後加一欄 `name`，第 n 個資料列（從 0 起算）填 values[n]。"""
    table = fb.report_table(kind)
    out = [[*table[0], name]]
    for n, row in enumerate(table[1:]):
        out.append([*row, values.get(n, "")])
    return out


def test_unknown_fee_column_goes_other():
    table = _with_extra("shopee_income", "活動費", {0: "30", 1: "0"})
    # 文字欄（不是數字）不算費用
    table = [[*r, "備註" if i == 0 else "測試"] for i, r in enumerate(table)]
    parsed, sheet, kind = parse_bytes(xlsx(table), "shopee_income_extra.xlsx")
    line = parsed[0].statement.lines[0]  # type: ignore[union-attr]
    assert FeeIn("other", 30) in line.fees
    assert line.detail == {"欄位": "活動費"}
    # 值是 0 的列沒有 other
    second = parsed[0].statement.lines[1]  # type: ignore[union-attr]
    assert all(f.fee_kind != "other" for f in second.fees) and second.detail == {}
    report = PARSERS[kind].REPORT
    from tests.erp.settlement_inbox.helpers import sheet_of

    _k, _s, rows = sheet_of(xlsx(table), "x.xlsx")
    assert other_fee_names(report, sheet, rows) == ["活動費"]
    assert other_notice("活動費") == "平台報表多了一欄『活動費』，已先歸到『其他費用』，請確認"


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
