"""產生平台撥款報表的測試檔（`tests/fixtures/channels/`，Task 14）。

欄名一律取自各轉接器的撥款報表常數（`shopee.INCOME`、`momo_store.H101`／`H102`、
`momo_supplier.SETTLEMENT`、`pchome_24h.SETTLEMENT`）：取得樣本、校正欄名之後重新執行
`uv run python -m tests.erp.settlement_inbox.fixture_builder [shopee_income …]`（不給參數時全部
重產）。每份報表的資料以「欄位鍵 → 值」寫在這裡，期望結果（`*_expected.json`）由同一份資料以
報表規格的算式直接寫出（不經過解析器）；沒有撥款編號的報表，`statement_key` 寫成
`file:{sha256}:<撥款日>`，測試以實際檔案的 sha256 代入。金額全是假資料、沒有個資。

- `shopee_income`：38 列、兩個撥款日（2026-11-15 20 列、2026-11-22 18 列），沒有撥款編號欄；
  第 38 列是退款（負數）。
- `momo_store_h101`：一份 2026 年 10 月的月結對帳單（對帳單號 M202610001）6 列，含退貨一列。
- `momo_store_h102`：2026-11-12 扣款 4 列，沒有扣款單號欄。
- `momo_supplier_settlement`：付款單號 P20261120A 一份 5 列。
- `pchome_24h_settlement`：兩份（S2611-01、S2611-02）各 3 列。
"""

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.modules.channels.adapters import momo_store, momo_supplier, pchome_24h, shopee
from src.modules.channels.adapters.settlement_report import SettlementReport, fee_key

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "channels"
SHA = "{sha256}"


def header(report: SettlementReport, omit: tuple[str, ...] = ()) -> list[str]:
    cols = [label for key, label in report.columns.items() if key not in omit]
    return cols + list(report.fee_columns)


def table(
    report: SettlementReport, rows: list[dict[str, Any]], omit: tuple[str, ...] = ()
) -> list[list[str]]:
    """欄位鍵（費用欄用 `fee:<欄名>`）→ 值的列 → 表格（第一列是表頭）。"""
    keys = [k for k in report.columns if k not in omit] + [fee_key(n) for n in report.fee_columns]
    return [header(report, omit), *[[str(r.get(k, "")) for k in keys] for r in rows]]


def xlsx_bytes(rows: list[list[str]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "settlement"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _fee(kind: str, amount: int) -> dict[str, Any]:
    return {"fee_kind": kind, "amount": amount, "tax_included": True}


def _line(
    seq: int, kind: str, gross: int, fees: list[dict[str, Any]], net: int, order: str | None
) -> dict[str, Any]:
    return {
        "line_seq": seq,
        "line_kind": kind,
        "gross": gross,
        "fees": fees,
        "net": net,
        "channel_order_no": order,
        "detail": {},
    }


# --- 蝦皮我的進帳 --------------------------------------------------------------------------------


def _shopee() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {"2026-11-15": [], "2026-11-22": []}
    for i in range(1, 39):
        date = "2026-11-15" if i <= 20 else "2026-11-22"
        order = f"2611{i:02d}ABCD{i:04d}"
        if i == 38:  # 退款：訂單金額與手續費都是負數
            gross, commission, payment, service, ship, subsidy, coupon, coins = (
                -400, -24, -8, 0, 0, 0, 0, 0,
            )  # fmt: skip
        else:
            gross = 500 + 37 * i
            commission, payment = gross * 6 // 100, gross * 2 // 100
            service = 10 if i % 5 == 0 else 0
            ship = 60 if i % 2 == 0 else 0
            subsidy = 30 if i % 4 == 0 else 0
            coupon = 20 if i % 7 == 0 else 0
            coins = 5 if i % 9 == 0 else 0
        net = gross - commission - payment - service - ship + subsidy - coupon - coins
        rows.append(
            {
                "payout_date": date,
                "order_id": order,
                "gross": gross,
                "net": net,
                "fee:成交手續費": commission,
                "fee:金流服務費": payment,
                "fee:活動服務費": service,
                "fee:運費": ship,
                "fee:運費補助": subsidy,
                "fee:賣家優惠券": coupon,
                "fee:蝦幣回饋": coins,
            }
        )
        fees = [
            _fee(kind, amount)
            for kind, amount in (
                ("commission", commission),
                ("payment_fee", payment),
                ("service_fee", service),
                ("shipping_fee", ship),
                ("shipping_subsidy", -subsidy),
                ("voucher_subsidy", coupon),
                ("voucher_subsidy", coins),
            )
            if amount != 0
        ]
        kind = "refund" if gross < 0 else "order"
        groups[date].append(_line(i + 1, kind, gross, fees, net, order))
    expected = [
        _statement("payout", f"file:{SHA}:{d}", d, d, d, lines) for d, lines in groups.items()
    ]
    return rows, expected


def _statement(
    kind: str,
    key: str,
    start: str,
    end: str,
    payout_date: str | None,
    lines: list[dict[str, Any]],
    split: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "statement_key": key,
        "period_from": start,
        "period_to": end,
        "payout_date": payout_date,
        "net_amount": sum(line["net"] for line in lines),
        "invoice_split": split or [],
        "lines": lines,
    }


# --- mo店+ H101 對帳明細表 ------------------------------------------------------------------------

# (訂單編號, 商品貨款 A, 代收運費 B, 代扣運費 C, 手續費 D, 代收金額, mo幣折抵, 抵用券)
_H101_DATA = [
    ("20261003001", 1200, 0, 0, 120, 1200, 0, 0),
    ("20261005002", 880, 80, 80, 88, 960, 100, 0),
    ("20261011003", 2500, 0, 0, 250, 2500, 0, 200),
    ("20261018004", 450, 60, 60, 45, 510, 50, 50),
    ("20261025005", 3200, 0, 0, 320, 3200, 300, 0),
    ("20261003001", -600, 0, 0, -60, -600, 0, 0),  # 退貨
]


def _h101() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows, lines = [], []
    for i, (order, a, b, c, d, collected, points, coupon) in enumerate(_H101_DATA, start=2):
        e = a + b - c - d
        rows.append(
            {
                "payout_id": "M202610001",
                "period_from": "2026-10-01",
                "period_to": "2026-10-31",
                "payout_date": "2026-11-10",
                "order_id": order,
                "goods": a,
                "shipping_collected": b,
                "net": e,
                "collected": collected,
                "points": points,
                "coupon": coupon,
                "fee:代扣運費": c,
                "fee:手續費": d,
            }
        )
        fees = [_fee(k, v) for k, v in (("shipping_fee", c), ("commission", d)) if v != 0]
        lines.append(_line(i, "refund" if a + b < 0 else "order", a + b, fees, e, order))
    collected = sum(r[5] for r in _H101_DATA)
    points = sum(r[6] for r in _H101_DATA)
    coupon = sum(r[7] for r in _H101_DATA)
    split = [
        {"label": "代收金額", "amount": collected - points - coupon, "issue_via": "system"},
        {"label": "mo 點／mo 幣折抵", "amount": points, "issue_via": "platform_value_center"},
        {"label": "抵用券", "amount": coupon, "issue_via": "system"},
    ]
    expected = [
        _statement(
            "monthly_settlement",
            "M202610001",
            "2026-10-01",
            "2026-10-31",
            "2026-11-10",
            lines,
            split,
        )
    ]
    return rows, expected


# --- mo店+ H102 扣款明細表 ------------------------------------------------------------------------

_H102_DATA = [("廣告費", 1500), ("延遲出貨罰款", 300), ("倉儲費", 420), ("退款補償", -100)]


def _h102() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows, lines = [], []
    for i, (name, amount) in enumerate(_H102_DATA, start=2):
        rows.append({"payout_date": "2026-11-12", "deduction_name": name, "fee:扣款金額": amount})
        line = _line(i, "adjustment", 0, [_fee("other", amount)], -amount, None)
        line["detail"] = {"欄位": name}
        lines.append(line)
    d = "2026-11-12"
    return rows, [_statement("payout", f"file:{SHA}:{d}", d, d, d, lines)]


# --- momo 購物網供應商、PChome 24h ----------------------------------------------------------------

# (訂單編號, 貨款金額, 物流處理費, 行銷活動費)
_SUPPLIER_DATA = [
    ("M26111800001", 2400, 50, 0),
    ("M26111800002", 1180, 50, 120),
    ("M26111800003", 990, 0, 0),
    ("M26111800004", 3600, 80, 360),
    ("M26111800005", -990, 0, 0),
]
# (結帳單號, 結帳日期, 訂單編號, 銷售金額, 平台服務費, 金流手續費, 物流費)
_PCHOME_DATA = [
    ("S2611-01", "2026-11-05", "20261101123456", 1500, 150, 30, 0),
    ("S2611-01", "2026-11-05", "20261102123457", 899, 90, 18, 65),
    ("S2611-01", "2026-11-05", "20261103123458", 2390, 239, 48, 0),
    ("S2611-02", "2026-11-19", "20261110123459", 650, 65, 13, 65),
    ("S2611-02", "2026-11-19", "20261112123460", 4200, 420, 84, 0),
    ("S2611-02", "2026-11-19", "20261115123461", -899, -90, -18, 0),
]


def _supplier() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows, lines = [], []
    for i, (order, gross, logistics, marketing) in enumerate(_SUPPLIER_DATA, start=2):
        net = gross - logistics - marketing
        rows.append(
            {
                "payout_id": "P20261120A",
                "payout_date": "2026-11-20",
                "order_id": order,
                "gross": gross,
                "net": net,
                "fee:物流處理費": logistics,
                "fee:行銷活動費": marketing,
            }
        )
        fees = [_fee(k, v) for k, v in (("shipping_fee", logistics), ("ad_fee", marketing)) if v]
        lines.append(_line(i, "refund" if gross < 0 else "order", gross, fees, net, order))
    d = "2026-11-20"
    return rows, [_statement("payout", "P20261120A", d, d, d, lines)]


def _pchome() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for i, (key, d, order, gross, svc, pay, ship) in enumerate(_PCHOME_DATA, start=2):
        net = gross - svc - pay - ship
        rows.append(
            {
                "payout_id": key,
                "payout_date": d,
                "order_id": order,
                "gross": gross,
                "net": net,
                "fee:平台服務費": svc,
                "fee:金流手續費": pay,
                "fee:物流費": ship,
            }
        )
        fees = [
            _fee(k, v)
            for k, v in (("commission", svc), ("payment_fee", pay), ("shipping_fee", ship))
            if v
        ]
        line = _line(i, "refund" if gross < 0 else "order", gross, fees, net, order)
        groups.setdefault((key, d), []).append(line)
    expected = [_statement("payout", key, d, d, d, lines) for (key, d), lines in groups.items()]
    return rows, expected


# 種類 → (報表格式, 產生資料, 表頭省略的欄位鍵)
REPORTS: dict[str, tuple[SettlementReport, Callable[[], Any], tuple[str, ...]]] = {
    "shopee_income": (shopee.INCOME, _shopee, ("payout_id",)),
    "momo_store_h101": (momo_store.H101, _h101, ()),
    "momo_store_h102": (momo_store.H102, _h102, ("payout_id",)),
    "momo_supplier_settlement": (momo_supplier.SETTLEMENT, _supplier, ()),
    "pchome_24h_settlement": (pchome_24h.SETTLEMENT, _pchome, ()),
}


def report_table(kind: str) -> list[list[str]]:
    report, data, omit = REPORTS[kind]
    rows, _expected = data()
    return table(report, rows, omit)


def report_path(kind: str) -> Path:
    return FIXTURES / f"{kind}.xlsx"


def expected_of(kind: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / f"{kind}_expected.json").read_text("utf-8"))


def build(kinds: list[str] | None = None) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for kind in kinds or list(REPORTS):
        report, data, omit = REPORTS[kind]
        rows, expected = data()
        report_path(kind).write_bytes(xlsx_bytes(table(report, rows, omit)))
        text = json.dumps(expected, ensure_ascii=False, indent=2) + "\n"
        (FIXTURES / f"{kind}_expected.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    import sys

    build(sys.argv[1:])
