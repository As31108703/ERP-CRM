"""月結：步驟、鎖定與重新開啟（細部設計 §5.9，藍圖 #66）。

**步驟**（`steps`）：依登記的順序列出這家公司本月的步驟，每次依資料即時計算（`checks`），
不存快照；結帳命令用同一組檢查。本模組內建第 1、2、6、7、8 步；其他模組以
`register_step(key, order, fn)` 加入（Task 15、16 的第 3、4、5 步），`fn` 回傳 None 表示這家
公司沒有這一步。登記的步驟以 `step_view(...)` 組出 `StepView`、以 `ack_note(...)` 讀
「日後處理」勾選當下的文字（與內建步驟相同的規則）。

- 1 單據與入帳（`documents`，必須）：入帳失敗、等待入帳的事件、傳票草稿、開帳月的期初餘額、
  月結前置條件；業務單據草稿是提醒，要勾選「日後處理」（`ack`）；
- 2 成本結算（`cost`，必須）：公司啟用 `inventory` 時成本已結算（或開帳前不適用）；
  沒啟用時沒有這一步；
- 6 傳票確認（`review`，設定 `require_review_before_close` 時必須）：有委任記帳士時才出現，
  本月待確認的傳票；
- 7 數字檢查（`numbers`）：試算不平衡擋下結帳，其他是提醒（`checks.numbers`）；
- 8 結帳（`close`）：月份已經結束、上個月已結帳（開帳月除外）；摘要本月營收、毛利、淨利與上月比較；
  已結帳的月份每一步都顯示完成（`_as_locked`），結帳那一步附上結帳時仍有的提醒。

步驟狀態：`blocked`（有必須的原因沒通過）、`warn`（只有提醒）、`done`、`todo`（第 8 步還沒結帳）。

**勾選「日後處理」**（`acknowledge`）：記在 `acc_close_ack`，`note` 是勾選當下的提醒文字；
提醒內容改變（例如又多了一張草稿）就要重新勾選。重新開啟月份時刪除該月的勾選。

**結帳**（`lock`）：只有日曆月（`yyyy13` 由年結鎖定），而且月份已經結束（台北時間本月之前）。
上個月未鎖定（開帳月除外）或任何必須的
原因沒通過、業務草稿沒有勾選（`acknowledge_drafts=True` 時視為這次一併勾選）時 409
`close_not_ready`：「11 月還不能結帳：還有 2 筆入帳失敗、成本還沒結算。」（勾選後提醒內容變了時，
`acknowledge_drafts` 不能代替重新勾選），`detail.reasons =
[{text, link}]`。成功時 `status = locked`、`locked_at`、`locked_by`、`locked_by_label`（「記帳士
王小明」）、`locked_by_role`（訊息依它請使用者聯絡記帳士或老闆）、`close_note`（當時仍有的提醒），
稽核記錄。期間列以 `FOR UPDATE` 鎖住再檢查，與過帳（`periods.guard` 的 `FOR SHARE`）互斥。

**重新開啟**（`reopen`）：原因空白 422 `reason_required`；不是最近一個已鎖定的期間（依
`Calendar` 的期間順序，含決算調整期）409 `reopen_not_latest`；`register_reopen_check` 登記的
檢查回傳提示且沒有勾選（`acknowledge`）時 409 `vat_filed_ack_required`（訊息就是提示）。成功時
`reopen_count + 1`、清除鎖定欄位與勾選，稽核記錄原因。

- `close_progress(db, company_id)` → `{last_locked, next, step, steps_total}`（Task 20 待辦摘要）：
  `next` 是第一個未結帳的月份，`step` 是它目前停在第幾步（1 起算）；`close_progress_light`
  是記帳士客戶清單用的輕量版（停在第一個擋下結帳的步驟，`step` 相同）。
- `period_label(period)`：「2026 年 11 月」、「2025 年決算調整期」。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.closing import checks
from src.modules.erp.accounting.closing.checks import Reason
from src.modules.erp.accounting.ledger import common
from src.modules.erp.accounting.voucher import messages, periods
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.common.settings import opening_date
from src.platform import audit, permissions
from src.platform.context import CommandContext, WorkspaceRow

Status = Literal["done", "todo", "blocked", "warn"]
DONE: Status = "done"
TODO: Status = "todo"
BLOCKED: Status = "blocked"
WARN: Status = "warn"
STEP_STATUS_LABELS: dict[str, str] = {
    DONE: "已完成",
    TODO: "還沒結帳",
    BLOCKED: "要先處理",
    WARN: "有提醒",
}
# 期間狀態的白話名稱
PERIOD_STATUS_LABELS: dict[str, str] = {periods.OPEN: "還沒結帳", periods.LOCKED: "已結帳"}

DOCUMENTS = "documents"
COST = "cost"
REVIEW = "review"
NUMBERS = "numbers"
CLOSE = "close"

LOCK_LABEL = "結帳"
REOPEN_LABEL = "重新開啟"
REASON_MAX = 500
TARGET = "acc_period"
audit.register_target(TARGET, "會計月份")


@dataclass
class StepView:
    key: str
    order: int
    title: str
    why: str
    status: Status
    required: bool
    summary: str
    reasons: list[dict[str, Any]] = field(default_factory=list)
    fix: dict[str, str] | None = None
    # 需要勾選「日後處理」的提醒：`{label, acknowledged, allowed}`（`allowed` 由呼叫端依身分決定）
    ack: dict[str, Any] | None = None
    # 不通過時擋下結帳的原因（`[{text, link}]`，與 `reasons` 中必須的部分相同）
    blocking: list[dict[str, Any]] = field(default_factory=list)

    def out(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "order": self.order,
            "title": self.title,
            "why": self.why,
            "status": self.status,
            "status_label": STEP_STATUS_LABELS[self.status],
            "required": self.required,
            "summary": self.summary,
            "reasons": self.reasons,
            "fix": self.fix,
            "ack": self.ack,
        }


StepFn = Callable[[Session, uuid.UUID, str], StepView | None]
# 輕量檢查：這一步會不會擋下結帳（`_stops(fn(...))`），公司沒有這一步時 None
BlocksFn = Callable[[Session, uuid.UUID, str], bool | None]
ReopenCheck = Callable[[Session, uuid.UUID, str], str | None]

_STEPS: dict[str, tuple[int, StepFn, BlocksFn | None]] = {}
_REOPEN_CHECKS: list[ReopenCheck] = []


def register_step(key: str, order: int, fn: StepFn, *, blocks: BlocksFn | None = None) -> None:
    """登記月結步驟；同一個 key 重複登記時取代原本的設定。`blocks` 是給 `close_progress_light`
    的輕量檢查：結果必須與 `fn` 的步驟是否擋下結帳（`_stops`）、是否存在（None）完全相同，
    只是不計算摘要與提醒；沒有時輕量版呼叫 `fn`。"""
    _STEPS[key] = (order, fn, blocks)


def register_reopen_check(fn: ReopenCheck) -> None:
    """登記重新開啟前要勾選確認的檢查（例如「401 已申報」）；同一個函式只算一次。"""
    if fn not in _REOPEN_CHECKS:
        _REOPEN_CHECKS.append(fn)


def unregister_reopen_check(fn: ReopenCheck) -> None:
    if fn in _REOPEN_CHECKS:
        _REOPEN_CHECKS.remove(fn)


# --- 期間 -------------------------------------------------------------------------------------


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def period_label(period: str) -> str:
    year, month = int(period[:4]), int(period[4:])
    if month == 13:
        return messages.month_label(period)
    return f"{year} 年 {month} 月"


def _short(period: str) -> str:
    """訊息裡的月份：「11 月」。"""
    return messages.month_label(period)


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個月份")


def _opening_month(db: Session, company_id: uuid.UUID) -> str:
    return periods.period_of(opening_date(db, company_id))


def known_period(db: Session, company_id: uuid.UUID, period: str) -> bool:
    """格式正確、而且不在開帳月之前（決算調整期看它的會計年度）。"""
    if not common.valid_period(period):
        return False
    opening = opening_date(db, company_id)
    if common.is_adjustment(period):
        return int(period[:4]) >= acc_settings.fiscal_year_of(db, company_id, opening)
    return period >= periods.period_of(opening)


def _row(db: Session, company_id: uuid.UUID, period: str) -> AccPeriodRow | None:
    return db.get(AccPeriodRow, {"company_id": company_id, "period": period})


def _locked_periods(db: Session, company_id: uuid.UUID) -> list[str]:
    stmt = select(AccPeriodRow.period).where(
        AccPeriodRow.company_id == company_id, AccPeriodRow.status == periods.LOCKED
    )
    return list(db.execute(stmt).scalars())


def latest_locked(db: Session, company_id: uuid.UUID) -> str | None:
    """最近一個已鎖定的期間（依期間順序，決算調整期排在年度最後一個月之後）。"""
    locked = _locked_periods(db, company_id)
    if not locked:
        return None
    cal = common.Calendar(db, company_id)
    return max(locked, key=cal.key)


# --- 步驟 -------------------------------------------------------------------------------------


def _reasons(items: list[Reason]) -> list[dict[str, Any]]:
    return [r.out() for r in items]


def _fix(items: list[Reason]) -> dict[str, str] | None:
    for r in items:
        if r.link is not None and r.fix is not None:
            return {"label": r.fix, "to": r.link}
    return None


def _view(
    key: str,
    order: int,
    title: str,
    why: str,
    items: list[Reason],
    *,
    required: bool,
    summaries: dict[str, str],
    status: Status | None = None,
) -> StepView:
    blocking = [r for r in items if r.required]
    if status is None:
        status = BLOCKED if blocking else WARN if items else DONE
    return StepView(
        key=key,
        order=order,
        title=title,
        why=why,
        status=status,
        required=required,
        summary=summaries[status],
        reasons=_reasons(items),
        fix=_fix(blocking) or _fix(items),
        blocking=_reasons(blocking),
    )


def step_view(
    key: str,
    order: int,
    title: str,
    why: str,
    items: list[Reason],
    *,
    required: bool,
    summaries: dict[str, str],
) -> StepView:
    """給登記的步驟用：與內建步驟相同的狀態規則（有必須的原因是 `blocked`，只有提醒是
    `warn`，都沒有是 `done`）。"""
    return _view(key, order, title, why, items, required=required, summaries=summaries)


def ack_note(db: Session, company_id: uuid.UUID, period: str, step: str) -> str | None:
    """這一步勾選「日後處理」當下的提醒文字；沒有勾選時 None。"""
    return _ack_note(db, company_id, period, step)


def _ack_note(db: Session, company_id: uuid.UUID, period: str, step: str) -> str | None:
    return db.execute(
        text("SELECT note FROM acc_close_ack WHERE company_id = :c AND period = :p AND step = :s"),
        {"c": company_id, "p": period, "s": step},
    ).scalar()


def _documents(db: Session, company_id: uuid.UUID, period: str) -> StepView:
    found = checks.documents(db, company_id, period)
    view = _view(
        DOCUMENTS,
        1,
        "單據與入帳",
        "這個月的單據都要變成傳票，帳才會完整；結帳後就不能再補這個月的單據",
        [*found.required, *found.drafts],
        required=True,
        summaries={
            BLOCKED: "還有單據或傳票沒處理完，處理後才能結帳",
            # 只有不擋結帳的提醒（例如開帳日之前的原單據要以調整傳票處理）、沒有業務草稿時改用下一句
            WARN: "還有業務單據草稿，勾選「日後處理」後可以結帳"
            if found.drafts
            else "有需要留意的提醒，不影響結帳",
            DONE: "單據都已入帳，也沒有傳票草稿",
        },
    )
    label = found.ack_label
    if label is not None:
        view.ack = {
            "label": label,
            "acknowledged": _ack_note(db, company_id, period, DOCUMENTS) == label,
            "allowed": False,
        }
    return view


def _cost(db: Session, company_id: uuid.UUID, period: str) -> StepView | None:
    company = db.get(WorkspaceRow, company_id)
    if company is None or "inventory" not in company.modules:
        return None
    status = checks.cost(db, company_id, period)
    items = [] if status in ("closed", "not_applicable") else [checks.cost_reason()]
    view = _view(
        COST,
        2,
        "成本結算",
        "賣出商品的成本要先算好，毛利和存貨的金額才會正確",
        items,
        required=True,
        summaries={BLOCKED: "這個月的成本還沒結算", WARN: "", DONE: "這個月的成本已經結算"},
    )
    if status == "not_applicable":
        view.summary = "開帳之前的月份不用結算成本"
    return view


def _review(db: Session, company_id: uuid.UUID, period: str) -> StepView | None:
    if not checks.has_bookkeeper(db, company_id):
        return None
    required = acc_settings.get(db, company_id).require_review_before_close
    n = checks.pending_review(db, company_id, period)
    items = (
        [Reason(f"還有 {n} 張傳票等記帳士確認", checks.REVIEW_PATH, required, "去確認傳票")]
        if n
        else []
    )
    return _view(
        REVIEW,
        6,
        "傳票確認",
        "記帳士確認過的傳票才算數；設定要求確認時，全部確認後才能結帳",
        items,
        required=required,
        summaries={
            BLOCKED: "設定要求月結前確認全部傳票，還有傳票沒確認",
            WARN: "還有傳票等記帳士確認",
            DONE: "這個月的傳票都已確認",
        },
    )


def _numbers(db: Session, company_id: uuid.UUID, period: str) -> StepView:
    company = db.get(WorkspaceRow, company_id)
    modules = tuple(company.modules) if company is not None else ()
    items = checks.numbers(db, company_id, period, modules=modules)
    reminders = sum(1 for r in items if not r.required)
    return _view(
        NUMBERS,
        7,
        "數字檢查",
        "結帳前看一下有沒有不合理的餘額，結帳後要改就得重新開啟",
        items,
        required=True,
        summaries={
            BLOCKED: "試算不平衡，不能結帳",
            WARN: f"有 {reminders} 項提醒，請看看是否需要處理",
            DONE: "數字看起來都正常",
        },
    )


def _prior_reason(db: Session, company_id: uuid.UUID, period: str) -> Reason | None:
    """上個月還沒結帳（開帳月不用）。"""
    if period == _opening_month(db, company_id):
        return None
    prev = checks.previous_month(period)
    if periods.is_locked(db, company_id, prev):
        return None
    return Reason(
        f"{_short(prev)}還沒結帳，要先結 {_short(prev)}",
        f"/erp/accounting/closing/{prev}",
        fix=f"去 {_short(prev)}月結",
    )


def _not_over_reason(period: str) -> Reason | None:
    """月份還沒結束（本月或之後，台北時間）時不能結帳：之後的單據還會記進來。"""
    today = periods.period_of(clock.utcnow().astimezone(clock.TAIPEI).date())
    if period < today:
        return None
    after = periods.next_period(period)
    return Reason(
        f"{_short(period)}還沒結束，"
        f"{messages.month_label(after, base_year=int(period[:4]))} 1 日起才能結帳"
    )


def _close(db: Session, company_id: uuid.UUID, period: str) -> StepView:
    locked = periods.is_locked(db, company_id, period)
    not_over = None if locked else _not_over_reason(period)
    prior = None if locked else _prior_reason(db, company_id, period)
    items = [r for r in (not_over, prior) if r is not None]
    # 本月還沒結束是正常的等待，不是出錯：只有這個原因時顯示「還沒做」（仍擋下結帳，T13 R1-m1）
    status: Status = DONE if locked else BLOCKED if prior is not None else TODO
    view = _view(
        CLOSE,
        8,
        "結帳",
        "結帳後這個月的帳就固定下來，報表和申報才有依據",
        items,
        required=True,
        summaries={BLOCKED: "", WARN: "", DONE: "", TODO: ""},
        status=status,
    )
    summary = checks.summary(db, company_id, period)
    view.summary = f"已結帳。{summary}" if locked else summary
    return view


def _numbers_blocks(db: Session, company_id: uuid.UUID, period: str) -> bool:
    """第 7 步只有試算不平衡是必須的原因（其他都是提醒），不用算各項提醒。"""
    return checks.numbers_blocking(db, company_id, period)


def _close_blocks(db: Session, company_id: uuid.UUID, period: str) -> bool:
    """第 8 步擋下結帳的原因只有月份還沒結束、上個月還沒結帳（不用算本月摘要）。"""
    if periods.is_locked(db, company_id, period):
        return False
    return _not_over_reason(period) is not None or _prior_reason(db, company_id, period) is not None


register_step(DOCUMENTS, 1, _documents)
register_step(COST, 2, _cost)
register_step(REVIEW, 6, _review)
register_step(NUMBERS, 7, _numbers, blocks=_numbers_blocks)
register_step(CLOSE, 8, _close, blocks=_close_blocks)


def steps(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> list[StepView]:
    cid = _key(company_id)
    out: list[StepView] = []
    for _order, fn, _blocks in sorted(_STEPS.values(), key=lambda e: e[0]):
        view = fn(db, cid, yyyymm)
        if view is not None:
            out.append(view)
    return out


def ready(views: list[StepView]) -> bool:
    """沒有擋下結帳的步驟，而且需要勾選的提醒都已勾選。"""
    return all(not v.blocking for v in views) and all(
        v.ack is None or v.ack["acknowledged"] for v in views
    )


def _not_ready_reasons(views: list[StepView]) -> list[dict[str, Any]]:
    """擋下結帳的原因：上個月未結帳在最前面，其他依步驟順序。"""
    first = [r for v in views if v.key == CLOSE for r in v.blocking]
    rest = [r for v in views if v.key != CLOSE for r in v.blocking]
    return first + rest


def lock_hint(views: list[StepView]) -> str | None:
    """結帳按鈕下的說明（還不能按的原因）；可以結帳時 None。"""
    reasons = _not_ready_reasons(views)
    if reasons:
        return "還不能結帳：" + "、".join(r["text"] for r in reasons)
    if not ready(views):
        return "勾選「日後處理」之後才能結帳"
    return None


# --- 命令 -------------------------------------------------------------------------------------


def _require_month(ctx: CommandContext, period: str) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    if not known_period(ctx.db, company_id, period):
        raise _missing()
    if common.is_adjustment(period):
        raise Problem(
            409,
            "adjustment_period",
            f"{messages.month_label(period)}在年結時鎖定與重新開啟，不在月結處理",
        )
    return company_id


def _lock_row(ctx: CommandContext, company_id: uuid.UUID, period: str) -> AccPeriodRow:
    """期間列（沒有時建立）並加 `FOR UPDATE`：同一個月份的結帳、重開與過帳依序執行。"""
    periods.ensure(ctx.db, company_id, period)
    stmt = (
        select(AccPeriodRow)
        .where(AccPeriodRow.company_id == company_id, AccPeriodRow.period == period)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return ctx.db.execute(stmt).scalars().one()


def _already_locked(period: str) -> Problem:
    m = _short(period)
    return Problem(409, "period_locked", f"{m}已經結帳。要修改請先重新開啟 {m}")


def _write_ack(
    ctx: CommandContext, company_id: uuid.UUID, period: str, step: str, note: str
) -> None:
    ctx.db.execute(
        text(
            "INSERT INTO acc_close_ack (company_id, period, step, note, acked_by, acked_at)"
            " VALUES (:c, :p, :s, :n, :by, :at)"
            " ON CONFLICT (company_id, period, step)"
            " DO UPDATE SET note = :n, acked_by = :by, acked_at = :at"
        ),
        {
            "c": company_id,
            "p": period,
            "s": step,
            "n": note,
            "by": ctx.account.id if ctx.account is not None else None,
            "at": ctx.now,
        },
    )


def acknowledge(ctx: CommandContext, yyyymm: str, *, step: str) -> None:
    """勾選某一步的「日後處理」。"""
    company_id = _require_month(ctx, yyyymm)
    row = _lock_row(ctx, company_id, yyyymm)
    if row.status == periods.LOCKED:
        raise _already_locked(yyyymm)
    view = next((v for v in steps(ctx.db, company_id, yyyymm) if v.key == step), None)
    if view is None or view.ack is None:
        raise Problem(409, "ack_not_needed", "這一步現在沒有需要勾選「日後處理」的項目")
    _write_ack(ctx, company_id, yyyymm, step, view.ack["label"])
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=yyyymm,
        changes={"ack": {"from": None, "to": view.ack["label"]}},
    )


def _actor(ctx: CommandContext) -> tuple[str, str]:
    """結帳者的角色與白話身分（「記帳士 王小明」）。同時有幾個角色時，依記帳士、老闆、會計
    的順序取第一個有月結權限的角色。"""
    role = next(
        (r for r in permissions.CLOSE_ROLE_ORDER if r in ctx.roles),
        sorted(ctx.roles)[0] if ctx.roles else "",
    )
    name = ctx.account.display_name if ctx.account is not None else ""
    label = " ".join(p for p in (permissions.ROLE_LABELS.get(role, ""), name) if p)
    return role, label or "系統"


def actor(ctx: CommandContext) -> tuple[str, str]:
    """結帳者的（角色, 白話身分）；年結（`closing.year`）與月結用同一個規則。"""
    return _actor(ctx)


def lock(ctx: CommandContext, yyyymm: str, *, acknowledge_drafts: bool) -> None:
    company_id = _require_month(ctx, yyyymm)
    row = _lock_row(ctx, company_id, yyyymm)
    if row.status == periods.LOCKED:
        raise _already_locked(yyyymm)
    if yyyymm != _opening_month(ctx.db, company_id):
        # 上個月的期間列加共享鎖：與重新開啟上個月（`FOR UPDATE`）互斥，不會一邊結 12 月、
        # 一邊重開 11 月，最後 12 月鎖定而 11 月開著
        periods.locked_row(ctx.db, company_id, checks.previous_month(yyyymm))
    views = steps(ctx.db, company_id, yyyymm)
    reasons = _not_ready_reasons(views)
    for view in views:
        if view.ack is None or view.ack["acknowledged"]:
            continue
        if _ack_note(ctx.db, company_id, yyyymm, view.key) is not None:
            # 勾選之後提醒變了（例如又多了一張草稿）：畫面可能還停在舊的內容，要重新勾選，
            # `acknowledge_drafts` 不能代替
            reasons.append(
                {"text": f"{view.ack['label']}（內容有變動，請重新勾選「日後處理」）", "link": None}
            )
        elif acknowledge_drafts:
            _write_ack(ctx, company_id, yyyymm, view.key, view.ack["label"])
            view.ack["acknowledged"] = True
        else:
            reasons.append({"text": "業務單據草稿還沒勾選「日後處理」", "link": None})
    if reasons:
        texts = "、".join(r["text"] for r in reasons)
        raise Problem(
            409,
            "close_not_ready",
            f"{_short(yyyymm)}還不能結帳：{texts}。",
            detail={"reasons": reasons},
        )
    role, label = _actor(ctx)
    notes = [r["text"] for v in views for r in v.reasons if r not in v.blocking]
    row.status = periods.LOCKED
    row.locked_at = ctx.now
    row.locked_by = ctx.account.id if ctx.account is not None else None
    row.locked_by_label = label
    row.locked_by_role = role
    row.close_note = "；".join(notes) or None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=yyyymm,
        changes={
            "status": {"from": periods.OPEN, "to": periods.LOCKED},
            "locked_by_label": {"from": None, "to": label},
            "close_note": {"from": None, "to": row.close_note},
        },
    )


def reopen(ctx: CommandContext, yyyymm: str, *, reason: object, acknowledge: bool) -> None:
    if not isinstance(reason, str) or not reason.strip():
        raise Problem(422, "reason_required", "請填寫重新開啟的原因")
    text_ = reason.strip()
    if len(text_) > REASON_MAX:
        raise Problem(422, "reason_required", f"原因最多 {REASON_MAX} 個字")
    company_id = _require_month(ctx, yyyymm)
    row = _lock_row(ctx, company_id, yyyymm)
    if row.status != periods.LOCKED:
        raise Problem(409, "reopen_not_latest", f"{_short(yyyymm)}還沒結帳，不需要重新開啟")
    latest = latest_locked(ctx.db, company_id)
    if latest != yyyymm:
        target = messages.month_label(latest) if latest is not None else ""
        raise Problem(
            409,
            "reopen_not_latest",
            f"只能重新開啟最近一個已結帳的月份（{target}）；要重開 {_short(yyyymm)}，"
            f"請先重新開啟之後的月份",
            detail={"latest": latest},
        )
    prompts = [p for fn in _REOPEN_CHECKS if (p := fn(ctx.db, company_id, yyyymm))]
    if prompts and not acknowledge:
        raise Problem(409, "vat_filed_ack_required", "；".join(prompts))
    before = row.locked_by_label
    row.status = periods.OPEN
    row.locked_at = None
    row.locked_by = None
    row.locked_by_label = None
    row.locked_by_role = None
    row.close_note = None
    row.reopen_count += 1
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.execute(
        text("DELETE FROM acc_close_ack WHERE company_id = :c AND period = :p"),
        {"c": company_id, "p": yyyymm},
    )
    ctx.db.flush()
    changes: dict[str, Any] = {
        "status": {"from": periods.LOCKED, "to": periods.OPEN},
        "locked_by_label": {"from": before, "to": None},
        "reason": {"from": None, "to": text_},
    }
    if prompts:
        changes["acknowledged"] = {"from": None, "to": "；".join(prompts)}
    audit.note(ctx, target_kind=TARGET, target_id=yyyymm, changes=changes)


# --- 讀取 -------------------------------------------------------------------------------------


def _iso(row: AccPeriodRow | None) -> str | None:
    return clock.iso(row.locked_at) if row is not None and row.locked_at is not None else None


def period_out(period: str, row: AccPeriodRow | None) -> dict[str, Any]:
    status = row.status if row is not None else periods.OPEN
    return {
        "period": period,
        "period_label": period_label(period),
        "status": status,
        "status_label": PERIOD_STATUS_LABELS[status],
        "locked_at": _iso(row),
        "locked_by_label": row.locked_by_label if row is not None else None,
    }


def list_periods(db: Session, company_id: uuid.UUID | str, today_period: str) -> list[dict]:
    """開帳月到本月（或更晚、已有期間列的月份）的每個月，加上已有期間列的決算調整期；新的在前。"""
    cid = _key(company_id)
    rows = {
        r.period: r
        for r in db.execute(select(AccPeriodRow).where(AccPeriodRow.company_id == cid)).scalars()
    }
    first = _opening_month(db, cid)
    months = [p for p in rows if not common.is_adjustment(p)]
    last = max([today_period, *months])
    out: list[str] = []
    current = first
    while current <= last:
        out.append(current)
        current = periods.next_period(current)
    out += [p for p in rows if common.is_adjustment(p) and known_period(db, cid, p)]
    cal = common.Calendar(db, cid)
    out.sort(key=cal.key, reverse=True)
    return [period_out(p, rows.get(p)) for p in out]


def month_out(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[str, Any]:
    """一個月份的月結；`steps` 是 `StepView`（呼叫端決定 `ack.allowed` 與 `actions`）。"""
    cid = _key(company_id)
    if not known_period(db, cid, yyyymm):
        raise _missing()
    row = _row(db, cid, yyyymm)
    data = period_out(yyyymm, row)
    views = [] if common.is_adjustment(yyyymm) else steps(db, cid, yyyymm)
    if row is not None and row.status == periods.LOCKED:
        views = _as_locked(views, row.close_note)
    data["views"] = views
    data["ready"] = bool(views) and data["status"] == periods.OPEN and ready(views)
    return data


LOCKED_STEP_SUMMARY = "結帳時已檢查；之後的變動記在第一個未結帳的月份"


def _as_locked(views: list[StepView], close_note: str | None) -> list[StepView]:
    """已結帳的月份：步驟顯示結帳時的結果（都已完成），不再即時列出原因與勾選，結帳那一步
    附上結帳時仍有的提醒（`close_note`）。之後才出現的事件（例如入帳失敗）在入帳待處理與
    第一個未結帳的月份處理。"""
    for view in views:
        view.status = DONE
        view.reasons, view.blocking, view.fix, view.ack = [], [], None, None
        if view.key == CLOSE:
            if close_note:
                view.summary += f" 結帳時仍有的提醒：{close_note}"
        else:
            view.summary = LOCKED_STEP_SUMMARY
    return views


def _stops(view: StepView) -> bool:
    """這一步擋下結帳：有必須的原因沒通過，或有還沒勾選的「日後處理」。"""
    return bool(view.blocking) or (view.ack is not None and not view.ack["acknowledged"])


def close_progress(db: Session, company_id: uuid.UUID | str) -> dict[str, Any]:
    cid = _key(company_id)
    latest = latest_locked(db, cid)
    nxt = periods.first_open_period(db, cid)
    views = steps(db, cid, nxt)
    step = next((i for i, v in enumerate(views, start=1) if _stops(v)), len(views))
    return {"last_locked": latest, "next": nxt, "step": step, "steps_total": len(views)}


def close_progress_light(db: Session, company_id: uuid.UUID | str) -> dict[str, Any]:
    """`close_progress` 的輕量版（記帳士客戶清單逐家計算，Task 13 m10）：依序計算步驟，停在第一個
    擋下結帳的步驟，之後的步驟不計算；登記了輕量檢查（`blocks`）的步驟只算會不會擋下結帳
    （數字檢查只看試算是否平衡、結帳只看月份是否結束與上個月是否結帳，不算提醒與損益摘要）。

    `step` 與 `close_progress` 相同（之前的步驟都已計算，公司沒有的步驟一樣不算）。
    `steps_total` 是已計算而且公司有的步驟數，加上還沒計算的登記步驟數：沒有停下來時（全部都算過）
    與 `close_progress` 相同；停下來時是上限（之後的步驟有些公司可能沒有）。"""
    cid = _key(company_id)
    latest = latest_locked(db, cid)
    nxt = periods.first_open_period(db, cid)
    ordered = sorted(_STEPS.values(), key=lambda e: e[0])
    shown = 0
    for index, (_order, fn, blocks) in enumerate(ordered):
        if blocks is not None:
            stops = blocks(db, cid, nxt)
        else:
            view = fn(db, cid, nxt)
            stops = None if view is None else _stops(view)
        if stops is None:
            continue
        shown += 1
        if stops:
            rest = len(ordered) - index - 1
            return {"last_locked": latest, "next": nxt, "step": shown, "steps_total": shown + rest}
    return {"last_locked": latest, "next": nxt, "step": shown, "steps_total": shown}
