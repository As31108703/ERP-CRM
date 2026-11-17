"""一家公司的會計待辦摘要（藍圖 #15）：記帳士客戶清單的每一列、公司首頁的提醒。

`summary(db, company_id) -> PendingSummary`（`api.pending_summary`）逐項即時計數，不快取：

- `pending_review`：已過帳、等記帳士確認的傳票（`review_status = pending`，所有期間）；
- `open_questions`：記帳士的詢問還沒有回覆的則數（`questions.open_count`）；
- `posting_failed`：入帳失敗（入帳待處理，`acc_posting_log.status = failed`、處理過至少一次）；
- `bank_unmatched`：還沒對上的銀行明細；
- `last_locked`／`last_locked_label`：最近一個已結帳的期間與它的名稱（「11 月」、
  「2025 年決算調整期」，與月結訊息相同的寫法）；沒有時都是 None；
- `next_period`、`close_step`、`close_steps_total`：第一個未結帳的月份停在第幾步
  （`closing.month.close_progress_light`：停在第一個擋下結帳的步驟，不再計算後面的步驟）；
- `vat`：第一個還沒申報的營業稅期 `{period, period_label（「11–12 月」）, status, status_label,
  due_date（YYYY-MM-DD）, days_left}`；
- `overdue_entries`：超過 `OVERDUE_DAYS` 天還沒處理的入帳失敗與傳票草稿（依建立日，台北時間）；
- `extra`：`[{key, label, count}]`，數量不是 0 才列。先是本模組的入帳失敗、待客戶回覆、超過
  45 天未處理，接著是其他模組以 `register(key, label, fn)` 登記的計數（例如子專案 4 的
  「發票異常」，`fn(db, company_id) -> int`），依登記順序。

記帳士客戶清單：匯入時以 `firm.client_hooks.register("accounting", …)` 登記（事務所模組不 import
會計）；公司沒有啟用 accounting 時是 None。另外登記兩種排序：「截止日最近」（營業稅截止日，
近的在前）、「待處理最多」（待確認＋入帳失敗＋銀行未對，多的在前）；排序值一次算出所有公司
（幾個批次查詢，不算完整摘要），完整摘要只算顯示的那一頁。

首頁提醒（`reminders(db, company_id, today)`）：營業稅截止前 `VAT_REMIND_DAYS` 天內（含已過期）
還沒申報時 `{code: "vat_due", label, to}`。
"""

import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.settings import AccSettingRow
from src.modules.erp.accounting.vat import periods as vat_periods_calc
from src.modules.erp.accounting.vat import vat_periods
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.workspace import questions
from src.modules.erp.common.settings import opening_date
from src.modules.firm import client_hooks
from src.platform.context import WorkspaceRow

MODULE = "accounting"
HOOK_NAME = "accounting"
OVERDUE_DAYS = 45
VAT_REMIND_DAYS = 10
VAT_DUE = "vat_due"

# 本模組自己的計數在 `extra` 的名稱（前端照登）
POSTING_FAILED_LABEL = "入帳失敗"
OPEN_QUESTIONS_LABEL = "待客戶回覆"
OVERDUE_LABEL = f"超過 {OVERDUE_DAYS} 天未處理"
# 客戶清單的排序方式
SORT_DEADLINE = ("deadline", "截止日最近")
SORT_PENDING = ("pending", "待處理最多")


@dataclass
class PendingSummary:
    pending_review: int
    open_questions: int
    posting_failed: int
    bank_unmatched: int
    last_locked: str | None
    next_period: str
    close_step: int
    close_steps_total: int
    vat: dict[str, Any] | None
    overdue_entries: int
    # `[{key, label, count}]`（ruling T22-C2：計數的名稱由登記的模組給）
    extra: list[dict[str, Any]] = field(default_factory=list)
    last_locked_label: str | None = None


ExtraFn = Callable[[Session, uuid.UUID], int]
_EXTRAS: dict[str, tuple[str, ExtraFn]] = {}


def register(key: str, label: str, fn: ExtraFn) -> None:
    """登記 `extra` 的一項計數（`label` 是給人看的名稱）。同一個 key 重複登記時取代原本的設定。"""
    _EXTRAS[key] = (label, fn)


def unregister(key: str) -> None:
    _EXTRAS.pop(key, None)


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def _count(db: Session, sql: str, **params: Any) -> int:
    return int(db.execute(text(sql), params).scalar_one())


def today_taipei() -> date:
    return clock.utcnow().astimezone(clock.TAIPEI).date()


# 找第一個還沒申報的期別最多往後看幾期（與 `vat.periods.open_from` 相同：10 年）
_VAT_LOOKAHEAD = 12 * 10


def _filed(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
    """每家公司已申報的期別（一個查詢）。"""
    out: dict[uuid.UUID, set[str]] = {}
    for cid, period in db.execute(
        text(
            "SELECT company_id, period FROM acc_vat_period"
            " WHERE company_id = ANY(:ids) AND status = 'filed'"
        ),
        {"ids": company_ids},
    ).all():
        out.setdefault(cid, set()).add(period)
    return out


def _first_unfiled(opening: date, cycle: str, filed: set[str]) -> str:
    """開帳日所屬的期別起（`vat.periods.first_period`），第一個不在 `filed` 的期別。"""
    period = vat_periods_calc.period_of(opening, cycle)
    for _ in range(_VAT_LOOKAHEAD):
        if period not in filed:
            return period
        period = vat_periods_calc.next_period(period, cycle)
    return period


def _accounting_companies(
    db: Session, company_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, date]]:
    """啟用會計的公司的營業稅申報週期與開帳日（一個查詢）。"""
    rows = db.execute(
        text(
            "SELECT w.id, s.vat_cycle, e.opening_date FROM workspace w"
            " JOIN acc_company_setting s ON s.company_id = w.id"
            " JOIN erp_company_setting e ON e.company_id = w.id"
            " WHERE w.id = ANY(:ids) AND :m = ANY(w.modules)"
        ),
        {"ids": company_ids, "m": MODULE},
    ).all()
    return {cid: (cycle, opening) for cid, cycle, opening in rows}


def vat_head(db: Session, company_id: uuid.UUID, today: date) -> dict[str, Any] | None:
    """第一個還沒申報的營業稅期（從公司的第一期起；已申報的期別一次查出）。"""
    if db.get(AccSettingRow, company_id) is None:
        return None
    cycle = vat_periods.cycle_of(db, company_id)
    opening = opening_date(db, company_id)
    period = _first_unfiled(opening, cycle, _filed(db, [company_id]).get(company_id, set()))
    head = vat_periods.head(db, company_id, period, today, cycle=cycle)
    head["period_label"] = vat_periods_calc.short_label(period, cycle)
    return head


def _overdue(db: Session, company_id: uuid.UUID, today: date) -> int:
    """建立日（台北時間）在 `OVERDUE_DAYS` 天以前、還沒處理的入帳失敗與傳票草稿。"""
    before = today - timedelta(days=OVERDUE_DAYS)
    params = {"c": company_id, "d": before}
    failed = _count(
        db,
        "SELECT count(*) FROM acc_posting_log WHERE company_id = :c AND status = 'failed'"
        " AND attempts > 0 AND (created_at AT TIME ZONE 'Asia/Taipei')::date < :d",
        **params,
    )
    drafts = _count(
        db,
        "SELECT count(*) FROM acc_voucher WHERE company_id = :c AND status = 'draft'"
        " AND (created_at AT TIME ZONE 'Asia/Taipei')::date < :d",
        **params,
    )
    return failed + drafts


def summary(db: Session, company_id: uuid.UUID | str) -> PendingSummary:
    cid = _key(company_id)
    today = today_taipei()
    pending_review = _count(
        db,
        "SELECT count(*) FROM acc_voucher WHERE company_id = :c"
        " AND status = 'posted' AND review_status = 'pending'",
        c=cid,
    )
    posting_failed = _count(
        db,
        "SELECT count(*) FROM acc_posting_log WHERE company_id = :c"
        " AND status = 'failed' AND attempts > 0",
        c=cid,
    )
    bank_unmatched = _count(
        db,
        "SELECT count(*) FROM acc_bank_line WHERE company_id = :c AND status = 'unmatched'",
        c=cid,
    )
    open_questions = questions.open_count(db, cid)
    overdue = _overdue(db, cid, today)
    progress = closing_month.close_progress_light(db, cid)
    latest = progress["last_locked"]
    extra = [
        {"key": key, "label": label, "count": count}
        for key, label, count in (
            ("posting_failed", POSTING_FAILED_LABEL, posting_failed),
            ("open_questions", OPEN_QUESTIONS_LABEL, open_questions),
            ("overdue_entries", OVERDUE_LABEL, overdue),
        )
        if count
    ]
    for key, (label, fn) in _EXTRAS.items():
        count = int(fn(db, cid))
        if count:
            extra.append({"key": key, "label": label, "count": count})
    return PendingSummary(
        pending_review=pending_review,
        open_questions=open_questions,
        posting_failed=posting_failed,
        bank_unmatched=bank_unmatched,
        last_locked=latest,
        next_period=progress["next"],
        close_step=progress["step"],
        close_steps_total=progress["steps_total"],
        vat=vat_head(db, cid, today),
        overdue_entries=overdue,
        extra=extra,
        last_locked_label=messages.month_label(latest) if latest is not None else None,
    )


# --- 首頁提醒 ---------------------------------------------------------------------------------


def _vat_reminder(head: dict[str, Any]) -> dict[str, Any] | None:
    if head["status"] == vat_periods.FILED or head["days_left"] > VAT_REMIND_DAYS:
        return None
    due = date.fromisoformat(head["due_date"])
    left = head["days_left"]
    if left > 0:
        when = f"還有 {left} 天"
    elif left == 0:
        when = "今天就是截止日"
    else:
        when = f"已經超過 {-left} 天"
    return {
        "code": VAT_DUE,
        "label": (
            f"401（{head['period_label']}）還沒申報，{due.month} 月 {due.day} 日截止，{when}"
        ),
        "to": f"/erp/accounting/vat/{head['period']}",
    }


def reminders(db: Session, company_id: uuid.UUID | str, today: date) -> list[dict[str, Any]]:
    """公司首頁的提醒（呼叫端已確認可以看營業稅）。"""
    head = vat_head(db, _key(company_id), today)
    found = _vat_reminder(head) if head is not None else None
    return [found] if found is not None else []


# --- 記帳士客戶清單（`firm.client_hooks`） -------------------------------------------------------


def _client_summary(db: Session, company_id: uuid.UUID) -> dict[str, Any] | None:
    company = db.get(WorkspaceRow, company_id)
    if company is None or MODULE not in company.modules:
        return None
    if db.get(AccSettingRow, company_id) is None:
        return None
    return asdict(summary(db, company_id))


def _deadline(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, date]:
    """排序「截止日最近」：每家公司第一個還沒申報的營業稅期的截止日（不算完整摘要，兩個查詢）。"""
    settings = _accounting_companies(db, company_ids)
    filed = _filed(db, list(settings))
    out = {}
    for cid, (cycle, opening) in settings.items():
        period = _first_unfiled(opening, cycle, filed.get(cid, set()))
        out[cid] = vat_periods_calc.due_date(period, cycle)
    return out


_PENDING_COUNTS = text(
    """
    SELECT c.id,
      (SELECT count(*) FROM acc_voucher v WHERE v.company_id = c.id
         AND v.status = 'posted' AND v.review_status = 'pending')
      + (SELECT count(*) FROM acc_posting_log l WHERE l.company_id = c.id
         AND l.status = 'failed' AND l.attempts > 0)
      + (SELECT count(*) FROM acc_bank_line b WHERE b.company_id = c.id
         AND b.status = 'unmatched')
    FROM unnest(CAST(:ids AS uuid[])) AS c(id)
    """
)


def _pending(db: Session, company_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """排序「待處理最多」：待確認＋入帳失敗＋銀行未對（一個查詢）；多的在前，排序值取負數。"""
    ids = list(_accounting_companies(db, company_ids))
    if not ids:
        return {}
    return {cid: -int(total) for cid, total in db.execute(_PENDING_COUNTS, {"ids": ids}).all()}


client_hooks.register(HOOK_NAME, _client_summary)
client_hooks.register_sort(*SORT_DEADLINE, _deadline)
client_hooks.register_sort(*SORT_PENDING, _pending)
