"""傳票的白話名稱與訊息（後端定義，前端照登，不另存對照表）。

- 狀態、確認狀態、種類的白話名稱（輸出的 `*_label`、`GET /erp/options` 的 `voucher_statuses`
  等都取自這裡）；
- 提醒（`warnings`）：傳票只存代碼，輸出時轉成 `[{code, label}]`。產生提醒的模組（例如入帳規則）
  以 `register_warning(code, label)` 登記自己的代碼，這裡不知道它們的存在；
- 期間鎖定的訊息：`voucher_locked`（傳票）、`doc_locked`（子專案 2 的單據）、`opening_locked`
  （開帳傳票）。
"""

from datetime import date

from src.core import clock
from src.modules.erp.accounting.voucher.entity import AccPeriodRow

DRAFT = "draft"
POSTED = "posted"
VOIDED = "voided"
STATUS_LABELS: dict[str, str] = {DRAFT: "草稿", POSTED: "已過帳", VOIDED: "已作廢"}

PENDING = "pending"
REVIEWED = "reviewed"
QUESTION = "question"
REVIEW_STATUS_LABELS: dict[str, str] = {
    PENDING: "待確認",
    REVIEWED: "已確認",
    QUESTION: "記帳士有疑問",
}

AUTO = "auto"
MANUAL = "manual"
OPENING = "opening"
REVERSAL = "reversal"
CLOSING = "closing"
VAT_SETTLEMENT = "vat_settlement"
RECURRING = "recurring"
KIND_LABELS: dict[str, str] = {
    AUTO: "自動傳票",
    MANUAL: "手動傳票",
    OPENING: "開帳傳票",
    REVERSAL: "沖回傳票",
    CLOSING: "結帳傳票",
    VAT_SETTLEMENT: "營業稅結轉",
    RECURRING: "定期傳票",
}

PARTY_KINDS = ("customer", "supplier", "channel")
# 往來對象種類的白話名稱（例如月結提醒「客戶 好客商行 溢付…」「通路 momo 溢付…」）
PARTY_KIND_LABELS: dict[str, str] = {"customer": "客戶", "supplier": "供應商", "channel": "通路"}
# 沖回、調整、作廢草稿的原因上限（字）
REASON_MAX = 150

# 提醒代碼 → 白話（由產生提醒的模組登記）
_WARNINGS: dict[str, str] = {}

BOOKKEEPER = "bookkeeper"


def options(labels: dict[str, str]) -> list[dict[str, str]]:
    return [{"value": value, "label": label} for value, label in labels.items()]


def register_warning(code: str, label: str) -> None:
    """登記提醒代碼的白話說明。同名重複登記時取代原本的設定。"""
    _WARNINGS[code] = label


def is_warning(code: str) -> bool:
    return code in _WARNINGS


def warnings_out(codes: list[str]) -> list[dict[str, str]]:
    return [{"code": c, "label": _WARNINGS.get(c, c)} for c in codes]


def yuan(n: int) -> str:
    """整數元加千分位，例如 10500 → 「10,500」。"""
    return f"{n:,}"


def month_label(period: str, *, base_year: int | None = None) -> str:
    """`202611` → 「11 月」；年份與 `base_year` 不同時帶年份（「2027 年 1 月」）；
    `yyyy13` → 「2026 年決算調整期」。"""
    year, month = int(period[:4]), int(period[4:])
    if month == 13:
        return f"{year} 年決算調整期"
    if base_year is not None and year != base_year:
        return f"{year} 年 {month} 月"
    return f"{month} 月"


def _who(row: AccPeriodRow) -> str:
    when = row.locked_at.astimezone(clock.TAIPEI).strftime("%m/%d") if row.locked_at else ""
    label = row.locked_by_label or ""
    return f"（{label}，{when}）" if label and when else ""


def voucher_locked(row: AccPeriodRow, next_month: str) -> str:
    """傳票記在已鎖定的期間：「11 月已經結帳（記帳士 王小明，12/05）。要補記 11 月的傳票，
    請先請他重新開啟 11 月；或把這張傳票的日期改到 12 月」。`next_month` 是 `yyyymm`。"""
    year = int(row.period[:4])
    month = month_label(row.period)
    target = month_label(next_month, base_year=year)
    return (
        f"{month}已經結帳{_who(row)}。要補記 {month}的傳票，請先請他重新開啟 {month}；"
        f"或把這張傳票的日期改到 {target}"
    )


def reopen_contact(row: AccPeriodRow) -> str:
    """誰能重新開啟這個月份：記帳士結的找記帳士，其他找老闆（會計沒有重新開啟的權限）。"""
    return "記帳士" if row.locked_by_role == BOOKKEEPER else "老闆"


def doc_locked(row: AccPeriodRow) -> str:
    """子專案 2 的單據記在已鎖定的期間：「11 月已經結帳（記帳士 王小明，12/05）。要補 11 月的
    單據，請聯絡記帳士重新開啟 11 月」（鎖定者不是記帳士時為「聯絡老闆」）。"""
    month = month_label(row.period)
    contact = reopen_contact(row)
    return f"{month}已經結帳{_who(row)}。要補 {month}的單據，請聯絡{contact}重新開啟 {month}"


def opening_locked(row: AccPeriodRow, opening: date) -> str:
    """開帳月已鎖定時，開帳傳票不能過帳或沖回（開帳傳票一定記在開帳日）：「11 月已經結帳（記帳士
    王小明，12/05）。開帳傳票要記在開帳日 2026/11/1，請先請他重新開啟 11 月」。"""
    month = month_label(row.period)
    return (
        f"{month}已經結帳{_who(row)}。開帳傳票要記在開帳日 {slash_date(opening)}，"
        f"請先請他重新開啟 {month}；之後的月份要更正期初餘額，請用一般傳票調整"
    )


def slash_date(d: date) -> str:
    """白話日期：`2026/11/5`。"""
    return f"{d.year}/{d.month}/{d.day}"
