"""老闆看板（藍圖「老闆看板」，`GET /api/v1/accounting/dashboard`，`arap:read`）。

`overview(db, company_id, today, *, keys)` → 只含 `keys` 中的數字，每個數字一句白話
（`sentences`）與卡片標題（`labels`）：

- `revenue_month`：本月（台北時間的日曆月）營收淨額，營業收入類別貸減借（扣掉退回、折讓）；
- `gross_margin: {amount, final}`：本月營收減營業成本；本月成本還沒結算（`costing.api.
  period_status` 不是 `closed`）時 `final = False`，句子是「成本還沒結算，毛利是暫估」；
- `cash_and_bank`：現金與銀行存款（系統角色 `cash`、`bank` 的科目與它們的下層）到今天（傳票
  日期）的餘額；
- `receivable: {total, overdue}`：應收帳齡（`arap.reports.aging`）的合計與已逾期部分；
- `payable: {total, due_30}`：應付帳款與其他應付款（系統角色 `ap`、`other_payable`）到今天的總帳
  餘額，與 30 天內到期（含已逾期）還沒付的金額（`arap.reports.forecast`）。

兩張欠款卡片的算法不同（T12 review m8，刻意如此）：應收取自帳齡（逐筆未沖項目，只算有往來對象的
客戶欠款，可以分出逾期）；應付取自總帳餘額，含沒有往來對象的「其他」應付（例如還沒付的費用），
因為帳齡不列沒有往來對象的項目，用帳齡會少算我們真正欠的錢。

哪些數字可以看由 router 依權限決定：`accounting:read` 看全部；只有 `arap:read` 的角色只有
`receivable`，另有 `purchasing:read` 時加上 `payable`（T11-I2：業務看不到我們欠供應商的錢）。
"""

import uuid
from datetime import date, timedelta
from typing import Any

from sqlmodel import Session

from src.modules.erp.accounting.arap import reports as arap_reports
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.ledger import common
from src.modules.erp.accounting.voucher.periods import period_of
from src.modules.erp.costing import api as costing_api

REVENUE_MONTH = "revenue_month"
GROSS_MARGIN = "gross_margin"
CASH_AND_BANK = "cash_and_bank"
RECEIVABLE = "receivable"
PAYABLE = "payable"
KEYS = (REVENUE_MONTH, GROSS_MARGIN, CASH_AND_BANK, RECEIVABLE, PAYABLE)
# 卡片標題
LABELS: dict[str, str] = {
    REVENUE_MONTH: "本月營收",
    GROSS_MARGIN: "本月毛利",
    CASH_AND_BANK: "現金與銀行存款",
    RECEIVABLE: arap_reports.VIEW_LABELS[arap_reports.AR],
    PAYABLE: "我們欠別人",
}
TENTATIVE = "成本還沒結算，毛利是暫估"
DUE_DAYS = 30


def _money(n: int) -> str:
    return f"{n:,}"


def _revenue_sentence(n: int) -> str:
    if n == 0:
        return "這個月還沒有營收"
    return f"這個月到目前賣了 {_money(n)} 元（已扣掉退貨和折讓，不含營業稅）"


def _margin_sentence(n: int, final: bool) -> str:
    if not final:
        return TENTATIVE
    if n < 0:
        return f"這個月賣出的貨比成本少賺了 {_money(-n)} 元"
    return f"這個月扣掉賣出的貨的成本，賺了 {_money(n)} 元毛利"


def _cash_sentence(n: int) -> str:
    return f"現金加上銀行存款，現在一共有 {_money(n)} 元"


def _receivable_sentence(total: int, overdue: int) -> str:
    if total <= 0:
        return "目前沒有客戶欠我們錢"
    if overdue <= 0:
        return f"客戶還欠我們 {_money(total)} 元，都還沒到約定付款日"
    return f"客戶還欠我們 {_money(total)} 元，其中 {_money(overdue)} 元已經過了約定付款日"


def _payable_sentence(total: int, due: int) -> str:
    if total <= 0:
        return "目前沒有欠別人錢"
    if due <= 0:
        return f"我們還欠別人 {_money(total)} 元，30 天內沒有要付的"
    return f"我們還欠別人 {_money(total)} 元，其中 {_money(due)} 元要在 30 天內付（含已經過期的）"


def _role_ids(db: Session, company_id: uuid.UUID, *names: str) -> list[uuid.UUID]:
    mapping = coa.role_map(db, company_id)
    return [mapping[n] for n in names if n in mapping]


def _through(
    db: Session, cal: common.Calendar, account_ids: list[uuid.UUID], today: date
) -> tuple[int, int]:
    """傳票日期到今天為止（含今天）的借貸合計；本月日期在今天之後的傳票不算。"""
    rows = common.before_date(db, cal, account_ids, today + timedelta(days=1)).values()
    return sum(d for d, _ in rows), sum(c for _, c in rows)


def overview(
    db: Session, company_id: uuid.UUID, today: date, *, keys: tuple[str, ...]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    sentences: dict[str, str] = {}
    month = period_of(today)
    needs_ledger = {REVENUE_MONTH, GROSS_MARGIN, CASH_AND_BANK, PAYABLE} & set(keys)
    if needs_ledger:
        cal, chart = common.Calendar(db, company_id), common.Chart(db, company_id)
        this_month = common.sums(db, company_id, [month] if month in cal.data_periods else [])
    if REVENUE_MONTH in keys:
        revenue = common.amount(chart, this_month, chart.roots(roles.REVENUE))
        out[REVENUE_MONTH] = revenue
        sentences[REVENUE_MONTH] = _revenue_sentence(revenue)
    if GROSS_MARGIN in keys:
        margin = common.amount(chart, this_month, chart.roots(roles.REVENUE, roles.COST))
        final = costing_api.period_status(db, company_id, month) == costing_api.CLOSED
        out[GROSS_MARGIN] = {"amount": margin, "final": final}
        sentences[GROSS_MARGIN] = _margin_sentence(margin, final)
    if CASH_AND_BANK in keys:
        ids = chart.expand(_role_ids(db, company_id, "cash", "bank"))
        cash = common.signed(common.DEBIT, *_through(db, cal, ids, today))
        out[CASH_AND_BANK] = cash
        sentences[CASH_AND_BANK] = _cash_sentence(cash)
    if RECEIVABLE in keys:
        aging = arap_reports.aging(db, company_id, arap_reports.AR, today)["totals"]
        total, overdue = aging["total"], aging["total"] - aging["current"]
        out[RECEIVABLE] = {"total": total, "overdue": overdue}
        sentences[RECEIVABLE] = _receivable_sentence(total, overdue)
    if PAYABLE in keys:
        ids = chart.expand(_role_ids(db, company_id, *arap_reports.SIDE_ROLES[arap_reports.AP]))
        payable = common.signed(common.CREDIT, *_through(db, cal, ids, today))
        due = arap_reports.forecast(db, company_id, today, DUE_DAYS)["total"]
        out[PAYABLE] = {"total": payable, "due_30": due}
        sentences[PAYABLE] = _payable_sentence(payable, due)
    out["sentences"] = sentences
    out["labels"] = {k: LABELS[k] for k in KEYS if k in keys}
    return out
