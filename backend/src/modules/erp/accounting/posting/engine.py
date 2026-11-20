"""自動入帳引擎（細部設計 §5.4）：一個業務事件 → 一張自動傳票，恰好一次。

- `post_event(ctx, event_id, *, post_to="original", original_actor_account_id=None)`：
  先 `INSERT … ON CONFLICT DO NOTHING` 再 `SELECT … FOR UPDATE` 這個事件的 `acc_posting_log`
  （同一個事件同時被背景讀取方與「重新入帳」處理時在這裡排隊）；已是 `posted|skipped|handled`
  直接回傳。
  - **反向事件**（`reverses_event_id` 不為空，例如單據作廢、`sales.deposit_invoice_voided`）不呼叫
    規則：原事件 `posted` → 以 `corrections.reverse` 產生鏡像沖回（原傳票已被調整時沖回最新的
    更正傳票；沖回日期是反向事件的日期）；原事件 `skipped|handled` → `skipped`；原事件 `failed`
    → 原事件與本事件都改為 `skipped`（「原事件已被作廢，不需要入帳」）。
  - `rules.REVERSAL_OF` 的型別（電子發票的作廢、註銷重開、折讓作廢）沒有 `reverses_event_id`：
    原事件是同一張單據（`doc_kind`、`doc_id`）最近一筆指定型別的事件，之後與反向事件相同；
    找不到原事件時記 `skipped`。
  - **開帳日之前**的事件（任何型別，含反向事件）一律記 `skipped`（代碼 `before_opening`）
    「開帳日之前的交易由期初餘額涵蓋」；開帳日之後沖回開帳日之前原單據的反向事件也記 `skipped`
    （`original_before_opening`）並說明以調整傳票處理（月結第 1 步列為提醒）。開帳日變更的掛鉤
    （`erp.settings`）：改晚時開帳日之前已失敗的紀錄由 `skip_before_opening` 改為 `skipped`
    （手動完成的草稿作廢）；改早時 `reopen_after_opening` 把因開帳日而不需要入帳、現在在開帳日之後
    的紀錄改為 `failed`（`opening_moved`）並排入補傳票的工作依序重新處理；原單據還是
    `opening_moved` 時，反向事件 409 `original_not_posted`（先等原單據入帳）。
  - 一般事件：`HANDLED` 的型別執行 `register_after` 的處理、記 `handled`；沒有規則的型別記
    `skipped`；規則拋 `rules.NotPosted`（例如不是手動開立的發票）記 `skipped`；其他：
    查名稱 → 規則 → 在 SAVEPOINT 內 `create_and_post`（`kind="auto"`、
    `source_kind="business_event"`、`source_id=str(event_id)`）→ 補未沖項目的備註／單據 →
    `auto_match` → `register_after` 的處理。
  - `post_to="first_open"` 且原月份已鎖定時，日期改為第一個未鎖定月份的 1 號，摘要加
    「（原日期 {M/D}，因 {m} 月已結帳改記在 {n} 月）」。
  - 任何 `Problem` 回滾 SAVEPOINT，log 記 `failed`（`code`、白話 `message`、`detail`、
    `attempts + 1`），不拋出（`PostingOutcome.problem` 帶著原錯誤，給「重新入帳」回應）。
  - 代表的帳號已不在公司、改以純系統身分入帳（`ctx.on_behalf_of_account_id is None` 且有
    `original_actor_account_id`）：傳票的 `original_actor_account_id` 是原操作人，log 的
    `detail` 加 `{original_actor_account_id, actor_unavailable: true}`，稽核記
    `changes.on_behalf_dropped`。
- `retry(ctx, event_id, post_to)`：log 不是 `failed` 時 409 `posting_not_failed`。
- `complete_manually(ctx, event_id) -> uuid`：以規則能確定的列（缺少角色的列不帶入、摘要列出）
  建立草稿（`kind="auto"`、同一個來源）；草稿過帳時（`voucher.service` 的過帳掛鉤）log 改為
  `posted` 並記 `voucher_id`。事件已入帳或不需要入帳時，草稿不能過帳（409 `posting_not_failed`）。
- `record_failure(bind, event, kind)`：命令管線外的失敗（非 Problem 的例外、管線的 429／403）
  命令交易整筆回滾後，另開交易把事件記為 `failed`（`posting_error`），出現在入帳待處理。
- 手動完成的草稿：連按兩次回傳同一張；缺少角色的列寫進摘要（角色、借貸、金額）；過帳時照規則
  的 `auto_match` 沖帳（`item_overrides` 依規則列序，草稿可能已改過，不套用）。
- `register_after(event_type, fn)`：`fn(ctx, event, voucher_id | None)`，在同一個交易內、入帳之後
  執行（例如補填供應商發票時更新進項發票的連結）。反向事件（`reverses_event_id` 不為空，同一個
  事件型別）也會執行（`voucher_id` 是沖回傳票，不需要沖回時 None），處理函式自己以
  `event.reverses_event_id` 分辨（例如來源單據作廢時把進項憑證改為作廢）。
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from sqlalchemy import Engine, select, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.coa import roles as role_defs
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.posting import names, rules
from src.modules.erp.accounting.posting.entity import (
    DONE,
    FAILED,
    HANDLED,
    POSTED,
    SKIPPED,
    PostingLogRow,
)
from src.modules.erp.accounting.posting.summaries import md, month
from src.modules.erp.accounting.voucher import corrections, messages, open_items, periods, service
from src.modules.erp.accounting.voucher.entity import OpenItemRow, VoucherRow
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.accounting.voucher.service import VoucherIn
from src.modules.erp.common.settings import opening_date
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

SOURCE_KIND = "business_event"
PostTo = Literal["original", "first_open"]
POST_TO = ("original", "first_open")
# 引擎自己過帳時設在 db.info：過帳掛鉤（手動完成的草稿）不處理引擎產生的傳票
_ENGINE_FLAG = "accounting.posting.engine"
# 手動完成時缺少角色的列：佔位 id 的命名空間
_MISSING = uuid.UUID(int=0)

for _code, _label in rules.WARNING_LABELS.items():
    messages.register_warning(_code, _label)

AfterFn = Callable[[CommandContext, BusinessEventRow, uuid.UUID | None], None]
_AFTER: dict[str, list[AfterFn]] = {}


def register_after(event_type: str, fn: AfterFn) -> None:
    """登記事件入帳之後（同一個交易）要做的處理；同一個函式重複登記只算一次。"""
    handlers = _AFTER.setdefault(event_type, [])
    if fn not in handlers:
        handlers.append(fn)


@dataclass
class PostingOutcome:
    status: str
    voucher_id: uuid.UUID | None
    code: str | None
    # 入帳失敗時的原錯誤（「重新入帳」以它回應；背景讀取方不拋出）
    problem: Problem | None = field(default=None, repr=False)


@dataclass
class _Result:
    status: str
    voucher_id: uuid.UUID | None = None
    code: str | None = None
    message: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


# --- 讀取 -------------------------------------------------------------------------------------


def _event(ctx: CommandContext, event_id: object) -> BusinessEventRow:
    company_id = ctx.require_workspace().id
    if isinstance(event_id, bool) or not isinstance(event_id, int):
        raise Problem(422, "payload_invalid", "請指定要入帳的事件")
    row = ctx.db.get(BusinessEventRow, event_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "record_missing", "找不到這筆事件，可能不屬於這家公司")
    return row


_ENSURE_LOG = text(
    "INSERT INTO acc_posting_log (company_id, event_id, seq, event_type, status, created_at,"
    " updated_at) VALUES (:c, :e, :s, :t, 'failed', :now, :now)"
    " ON CONFLICT (event_id) DO NOTHING"
)


def _lock_log(ctx: CommandContext, event: BusinessEventRow) -> PostingLogRow:
    """這個事件的入帳紀錄（沒有時建立）並加列鎖。新建立的列 `attempts == 0`、還沒有代碼。"""
    ctx.db.execute(
        _ENSURE_LOG,
        {
            "c": event.company_id,
            "e": event.id,
            "s": event.seq,
            "t": event.event_type,
            "now": ctx.now,
        },
    )
    stmt = (
        select(PostingLogRow)
        .where(PostingLogRow.company_id == event.company_id, PostingLogRow.event_id == event.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return ctx.db.execute(stmt).scalars().one()


def _outcome(log: PostingLogRow, problem: Problem | None = None) -> PostingOutcome:
    return PostingOutcome(log.status, log.voucher_id, log.code, problem)


def _touch(ctx: CommandContext, log: PostingLogRow) -> None:
    log.row_version += 1
    log.updated_at = ctx.now
    ctx.db.add(log)


# --- 規則 -------------------------------------------------------------------------------------


def _rule_input(
    ctx: CommandContext, event: BusinessEventRow, roles: RoleAccounts, *, partial: bool
) -> rules.RuleInput:
    company_id = ctx.require_workspace().id
    extra = names.extra(ctx.db, company_id, event)
    if partial:
        extra["partial"] = True
    return rules.RuleInput(
        event_type=event.event_type,
        payload=dict(event.payload) if isinstance(event.payload, dict) else {},
        occurred_on=event.occurred_on,
        doc_kind=event.doc_kind,
        doc_id=event.doc_id,
        doc_no=event.doc_no,
        roles=roles,
        names=names.resolve(ctx.db, company_id, event),
        extra=extra,
    )


def _run_rule(rule: rules.Rule, inp: rules.RuleInput) -> rules.RuleOutput:
    try:
        return rule(inp)
    except (KeyError, TypeError, ValueError, AttributeError):
        # payload 的形狀不對（例如金額是字串、明細不是物件）：與缺少金額相同
        raise rules.incomplete(inp, "金額或明細的格式不正確") from None


def _summary(text_: str) -> str:
    if len(text_) <= service.SUMMARY_MAX:
        return text_
    return text_[: service.SUMMARY_MAX - 1] + "…"


def _target(
    ctx: CommandContext, d: date, post_to: str, summary: str
) -> tuple[date, str, list[str]]:
    """`first_open` 且原月份已鎖定時改到第一個未鎖定月份的 1 號，摘要註明原日期。"""
    if post_to != "first_open":
        return d, summary, []
    company_id = ctx.require_workspace().id
    period = periods.period_of(d)
    if not periods.is_locked(ctx.db, company_id, period):
        return d, summary, []
    target = periods.first_open_period(ctx.db, company_id, after=period)
    note = f"（原日期 {md(d)}，因 {month(period)} 月已結帳改記在 {month(target)} 月）"
    return periods.first_day(target), summary + note, [rules.WARN_MOVED_PERIOD]


def _voucher_in(
    ctx: CommandContext,
    event: BusinessEventRow,
    out: rules.RuleOutput,
    post_to: str,
    original_actor: uuid.UUID | None,
) -> VoucherIn:
    when, summary, moved = _target(ctx, out.voucher_date, post_to, out.summary)
    return VoucherIn(
        voucher_date=when,
        summary=_summary(summary),
        lines=out.lines,
        kind=messages.AUTO,
        source_kind=SOURCE_KIND,
        source_id=str(event.id),
        source_seq=corrections._next_seq(
            ctx.db, ctx.require_workspace().id, SOURCE_KIND, str(event.id)
        ),
        source_doc_kind=event.doc_kind,
        source_doc_id=event.doc_id,
        source_doc_no=event.doc_no,
        source_event_type=event.event_type,
        original_actor_account_id=original_actor,
        warnings=list(dict.fromkeys(out.warnings + moved)),
    )


def _apply_overrides(
    ctx: CommandContext, voucher_id: uuid.UUID, overrides: dict[int, rules.ItemOverride]
) -> None:
    if not overrides:
        return
    company_id = ctx.require_workspace().id
    lines = service.lines_of(ctx.db, company_id, voucher_id)
    for index, override in overrides.items():
        if index >= len(lines) or lines[index].open_item_id is None:
            continue
        item = ctx.db.get(OpenItemRow, {"company_id": company_id, "id": lines[index].open_item_id})
        assert item is not None
        if override.note is not None:
            item.note = override.note
        if override.doc_kind is not None and override.doc_id is not None:
            item.doc_kind, item.doc_id = override.doc_kind, override.doc_id
            item.doc_no = override.doc_no
        ctx.db.add(item)
    ctx.db.flush()


def _auto_match(
    ctx: CommandContext,
    event: BusinessEventRow,
    voucher: VoucherRow,
    roles: RoleAccounts,
    matches: list[rules.AutoMatch],
) -> None:
    """這張傳票記到 `role` 科目、往來對象相同的項目，與指定單據的反方向未沖項目沖掉
    （依單據日期由舊到新，金額取兩者較小）。"""
    company_id = voucher.company_id
    lines = service.lines_of(ctx.db, company_id, voucher.id)
    for m in matches:
        account_id = roles.get(m.role)
        for line in lines:
            if (
                line.open_item_id is None
                or line.account_id != account_id
                or (line.party_kind, line.party_id) != (m.party_kind, m.party_id)
            ):
                continue
            item = ctx.db.get(OpenItemRow, {"company_id": company_id, "id": line.open_item_id})
            assert item is not None
            candidates = ctx.db.execute(
                select(OpenItemRow)
                .where(
                    OpenItemRow.company_id == company_id,
                    OpenItemRow.account_id == account_id,
                    OpenItemRow.party_kind == m.party_kind,
                    OpenItemRow.party_id == m.party_id,
                    OpenItemRow.doc_kind == m.doc_kind,
                    OpenItemRow.doc_id == m.doc_id,
                    OpenItemRow.status == open_items.OPEN,
                    OpenItemRow.dc != item.dc,
                )
                .order_by(OpenItemRow.doc_date, OpenItemRow.created_at, OpenItemRow.id)
            ).scalars()
            for other in list(candidates):
                remaining = item.open_amount
                if remaining <= 0:
                    break
                amount = min(remaining, other.open_amount)
                if amount <= 0:
                    continue
                debit, credit = (item, other) if item.dc == "debit" else (other, item)
                open_items.match(
                    ctx,
                    debit.id,
                    credit.id,
                    amount,
                    source_kind=SOURCE_KIND,
                    source_id=str(event.id),
                    matched_on=voucher.voucher_date,
                    period=voucher.period,
                )


def _run_after(ctx: CommandContext, event: BusinessEventRow, voucher_id: uuid.UUID | None) -> None:
    for fn in _AFTER.get(event.event_type, []):
        fn(ctx, event, voucher_id)


# --- 反向事件 ---------------------------------------------------------------------------------


def _live_voucher(ctx: CommandContext, voucher_id: uuid.UUID) -> VoucherRow | None:
    """原傳票；已被調整時是最新的更正傳票；已被沖回（沒有更正）時 None。"""
    company_id = ctx.require_workspace().id
    current = service.load(ctx, voucher_id)
    while current.reversed_by_voucher_id is not None:
        found = ctx.db.execute(
            select(VoucherRow).where(
                VoucherRow.company_id == company_id,
                VoucherRow.correction_of_voucher_id == current.id,
                VoucherRow.status == messages.POSTED,
            )
        ).scalar_one_or_none()
        if found is None:
            return None
        current = found
    return current


def _void_reason(event: BusinessEventRow) -> str:
    payload = event.payload if isinstance(event.payload, dict) else {}
    if event.event_type == rules.DEPOSIT_VOIDED:
        return f"訂金發票 {payload.get('invoice_no') or ''} 作廢"[: messages.REASON_MAX]
    if event.event_type == rules.COST_REOPENED:
        yyyymm = payload.get("yyyymm")
        which = f" {month(yyyymm)} 月" if isinstance(yyyymm, str) and len(yyyymm) == 6 else ""
        return f"重新開啟{which}成本結算"
    if event.event_type in rules.REVERSAL_OF:
        # 電子發票的作廢、註銷重開、折讓作廢：事件名稱本身就是原因（例如「發票作廢 AB12345678」）
        return f"{rules.EVENT_LABELS[event.event_type]} {event.doc_no or ''}"[: messages.REASON_MAX]
    label = rules.EVENT_LABELS.get(event.event_type, "單據")
    return f"{label}單 {event.doc_no or ''} 作廢"[: messages.REASON_MAX]


ORIGINAL_VOIDED = "原事件已被作廢，不需要入帳"


def _original_id(ctx: CommandContext, event: BusinessEventRow) -> int | None:
    """反向事件要沖回的原事件：`reverses_event_id`；`rules.REVERSAL_OF` 的型別是同一張單據
    最近一筆原事件型別的事件（找不到時 None）。"""
    if event.reverses_event_id is not None:
        return event.reverses_event_id
    original_type = rules.REVERSAL_OF.get(event.event_type)
    if original_type is None or event.doc_id is None:
        return None
    return ctx.db.execute(
        select(BusinessEventRow.id)
        .where(
            BusinessEventRow.company_id == event.company_id,
            BusinessEventRow.event_type == original_type,
            BusinessEventRow.doc_kind == event.doc_kind,
            BusinessEventRow.doc_id == event.doc_id,
            BusinessEventRow.id < event.id,  # type: ignore[operator]
        )
        .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()


def _mirror(
    ctx: CommandContext, event: BusinessEventRow, original_id: int, post_to: str
) -> _Result:
    original = _event(ctx, original_id)
    log = _lock_log(ctx, original)
    if log.status != POSTED and _before_opening(ctx, original):
        # 原單據在開帳日之前（由期初餘額涵蓋）：沒有傳票可以沖回
        if log.status not in DONE:
            log.status, log.code, log.message = SKIPPED, CODE_BEFORE_OPENING, BEFORE_OPENING
            _touch(ctx, log)
        return _Result(SKIPPED, code=CODE_ORIGINAL_BEFORE_OPENING, message=ORIGINAL_BEFORE_OPENING)
    if log.status == FAILED and log.code == CODE_OPENING_MOVED:
        # 開帳日改早、原單據要重新入帳：先等原單據有傳票再沖回（不要把兩筆都當成不需要入帳）
        raise Problem(409, CODE_ORIGINAL_PENDING, ORIGINAL_PENDING)
    if log.status == POSTED:
        assert log.voucher_id is not None
        target = _live_voucher(ctx, log.voucher_id)
        if target is None:
            return _Result(SKIPPED, message="原傳票已經沖回，不需要再入帳")
        when = max(event.occurred_on, target.voucher_date)
        when, note, moved = _target(ctx, when, post_to, "")
        reversal_id = corrections.reverse(
            ctx,
            target.id,
            reason=(_void_reason(event) + note)[: messages.REASON_MAX],
            voucher_date=when,
            source_kind=SOURCE_KIND,
            source_id=str(event.id),
        )
        if moved:
            # 改記到第一個未結帳月份：與一般事件相同的提醒（摘要已含原因裡的原日期說明）
            reversal = service.load(ctx, reversal_id)
            reversal.warnings = list(moved)
            ctx.db.add(reversal)
            ctx.db.flush()
        return _Result(POSTED, reversal_id)
    if log.status in (SKIPPED, HANDLED):
        return _Result(SKIPPED, message="原事件不需要入帳，作廢也不需要")
    # 原事件入帳失敗（或還沒處理）：兩筆都不需要入帳
    log.status, log.code, log.message = SKIPPED, None, ORIGINAL_VOIDED
    _touch(ctx, log)
    return _Result(SKIPPED, message=ORIGINAL_VOIDED)


# --- 入帳 -------------------------------------------------------------------------------------


# 因開帳日而不需要入帳的紀錄帶代碼，開帳日改早時才找得回來（`reopen_after_opening`）
CODE_BEFORE_OPENING = "before_opening"
CODE_ORIGINAL_BEFORE_OPENING = "original_before_opening"
CODE_OPENING_MOVED = "opening_moved"
CODE_ORIGINAL_PENDING = "original_not_posted"
# 規則拋 `NotPosted` 的原因也可能跟著開帳日改變（例如原發票在開帳日之前的折讓）
OPENING_RELATED = frozenset({CODE_BEFORE_OPENING, CODE_ORIGINAL_BEFORE_OPENING, "invoice_skipped"})
BEFORE_OPENING = "開帳日之前的交易由期初餘額涵蓋，不需要入帳"
OPENING_MOVED = (
    "開帳日改早了，這筆交易現在在開帳日之後，要入帳。系統會在背景依序補上；也可以按「重新入帳」"
)
ORIGINAL_PENDING = "原單據還沒入帳（開帳日改早後要重新入帳），請先處理原單據，再按「重新入帳」"
ORIGINAL_BEFORE_OPENING = (
    "原單據在開帳日之前，金額已包含在期初餘額，系統不自動沖回；"
    "作廢或折讓影響的期初金額請以調整傳票處理"
)


def _before_opening(ctx: CommandContext, event: BusinessEventRow) -> bool:
    return event.occurred_on < opening_date(ctx.db, ctx.require_workspace().id)


def _process(
    ctx: CommandContext, event: BusinessEventRow, post_to: str, original_actor: uuid.UUID | None
) -> _Result:
    # 會計從開帳日開始記帳（SP3 裁定 T6-M5、SP6 使用者決定 (c)）：任何型別的事件都一樣，
    # 開帳日之前的交易由期初餘額涵蓋，記為不需要入帳（不會變成永遠失敗、卡住月結）
    if _before_opening(ctx, event):
        return _Result(SKIPPED, code=CODE_BEFORE_OPENING, message=BEFORE_OPENING)
    if event.reverses_event_id is not None or event.event_type in rules.REVERSAL_OF:
        original_id = _original_id(ctx, event)
        result = (
            _mirror(ctx, event, original_id, post_to)
            if original_id is not None
            else _Result(SKIPPED, message="找不到原本的事件，不需要入帳")
        )
        # 反向事件（來源單據作廢）也執行登記的處理，例如把進項憑證改為作廢
        _run_after(ctx, event, result.voucher_id)
        return result
    if event.event_type in rules.HANDLED:
        _run_after(ctx, event, None)
        return _Result(HANDLED, message="這筆事件沒有傳票，已處理")
    rule = rules.RULES.get(event.event_type)
    if rule is None:
        return _Result(SKIPPED, message="這種事件不需要入帳")
    roles = RoleAccounts(ctx.db, ctx.require_workspace().id)
    try:
        out = _run_rule(rule, _rule_input(ctx, event, roles, partial=False))
    except rules.NotPosted as exc:
        return _Result(SKIPPED, code=exc.code, message=exc.message)
    if not out.lines:
        return _Result(SKIPPED, message="金額是 0，不需要入帳")
    voucher_id = service.create_and_post(ctx, _voucher_in(ctx, event, out, post_to, original_actor))
    _apply_overrides(ctx, voucher_id, out.item_overrides)
    _auto_match(ctx, event, service.load(ctx, voucher_id), roles, out.auto_match)
    _run_after(ctx, event, voucher_id)
    return _Result(POSTED, voucher_id)


def _failure_message(ctx: CommandContext, event: BusinessEventRow, exc: Problem) -> str:
    if exc.code != "period_locked" or not isinstance(exc.detail, dict):
        return exc.message
    period = exc.detail.get("period")
    first = exc.detail.get("first_open_period")
    if not isinstance(period, str) or not isinstance(first, str):
        return exc.message
    label = rules.EVENT_LABELS.get(event.event_type, "單據")
    no = f" {event.doc_no}" if event.doc_no else ""
    year = int(period[:4])
    locked = messages.month_label(period)
    target = messages.month_label(first, base_year=year)
    return (
        f"{locked}已經結帳，這筆{label}{no}記不進去。可以重新開啟 {locked}後再入帳，"
        f"或改記在 {target}（第一個未結帳的月份），摘要會註明原日期"
    )


def post_event(
    ctx: CommandContext,
    event_id: int,
    *,
    post_to: str = "original",
    original_actor_account_id: uuid.UUID | None = None,
) -> PostingOutcome:
    if post_to not in POST_TO:
        raise Problem(422, "payload_invalid", "入帳日期的選項不正確")
    event = _event(ctx, event_id)
    log = _lock_log(ctx, event)
    if log.status in DONE:
        return _outcome(log)
    actor = original_actor_account_id or event.actor_account_id
    dropped = (
        ctx.actor_kind == "system"
        and ctx.on_behalf_of_account_id is None
        and original_actor_account_id is not None
    )
    extra: dict[str, Any] = (
        {"original_actor_account_id": str(original_actor_account_id), "actor_unavailable": True}
        if dropped
        else {}
    )
    problem: Problem | None = None
    savepoint = ctx.db.begin_nested()
    ctx.db.info[_ENGINE_FLAG] = True
    try:
        result = _process(ctx, event, post_to, actor)
        ctx.db.flush()
        savepoint.commit()
    except Problem as exc:
        savepoint.rollback()
        detail = dict(exc.detail) if isinstance(exc.detail, dict) else {}
        message = _failure_message(ctx, event, exc)
        # 「重新入帳」回應與待處理清單同一句話
        problem = Problem(exc.status, exc.code, message, detail=exc.detail)
        result = _Result(FAILED, None, exc.code, message, detail)
    finally:
        ctx.db.info.pop(_ENGINE_FLAG, None)
    ctx.db.refresh(log)
    log.status = result.status
    log.voucher_id = result.voucher_id
    log.code = result.code
    log.message = result.message
    log.detail = {**result.detail, **extra}
    if result.status == FAILED:
        log.attempts += 1
    _touch(ctx, log)
    ctx.db.flush()
    if dropped and result.voucher_id is not None:
        audit.note(
            ctx,
            target_kind="voucher",
            target_id=str(result.voucher_id),
            changes={
                "original_actor_account_id": str(original_actor_account_id),
                "on_behalf_dropped": True,
            },
        )
    return _outcome(log, problem)


_FAILED_BEFORE = text(
    "SELECT l.event_id FROM acc_posting_log l JOIN evt_business_event e ON e.id = l.event_id"
    " WHERE l.company_id = :c AND l.status = 'failed' AND e.occurred_on < :d"
)
_OPENING_SKIPPED = text(
    "SELECT l.event_id FROM acc_posting_log l"
    " WHERE l.company_id = :c AND l.status = 'skipped' AND l.code = ANY(:codes)"
)


def _locked_logs(ctx: CommandContext, event_ids: list[int]) -> list[PostingLogRow]:
    if not event_ids:
        return []
    stmt = (
        select(PostingLogRow)
        .where(
            PostingLogRow.company_id == ctx.require_workspace().id,
            PostingLogRow.event_id.in_(event_ids),  # type: ignore[attr-defined]
        )
        .order_by(PostingLogRow.seq)  # type: ignore[arg-type]
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(ctx.db.execute(stmt).scalars())


DRAFT_VOID_REASON = "開帳日改了，這筆交易在開帳日之前、由期初餘額涵蓋，手動完成的草稿作廢"


def skip_before_opening(ctx: CommandContext, day: date) -> int:
    """開帳日改到 `day`：開帳日之前、入帳失敗的事件改為不需要入帳（`before_opening`，由期初
    餘額涵蓋），不留在入帳待處理、不擋月結；已經手動完成、還沒過帳的草稿一併作廢（否則它還會以
    「傳票草稿還沒過帳」擋月結，而且已經不能過帳）。回傳改了幾筆。"""
    company_id = ctx.require_workspace().id
    ids = list(ctx.db.execute(_FAILED_BEFORE, {"c": company_id, "d": day}).scalars())
    logs = _locked_logs(ctx, ids)
    for log in logs:
        draft = _open_draft(ctx, log)
        if draft is not None:
            row = service.load(ctx, draft)
            service.void_draft(ctx, draft, DRAFT_VOID_REASON, row.row_version)
        log.status, log.code, log.message = SKIPPED, CODE_BEFORE_OPENING, BEFORE_OPENING
        _touch(ctx, log)
    ctx.db.flush()
    return len(logs)


def _original_date(ctx: CommandContext, event: BusinessEventRow) -> date:
    original_id = _original_id(ctx, event)
    if original_id is None:
        return event.occurred_on
    original = ctx.db.get(BusinessEventRow, original_id)
    return original.occurred_on if original is not None else event.occurred_on


def reopen_after_opening(ctx: CommandContext, day: date) -> int:
    """開帳日改早到 `day`：因開帳日而記為不需要入帳（`OPENING_RELATED` 代碼）的事件，現在
    在開帳日當天或之後的（反向事件與折讓看原單據的日期），改為入帳失敗 `opening_moved`
    （`attempts` 至少 1，列在入帳待處理，可以「重新入帳」），回傳改了幾筆。呼叫端另外排入
    補傳票的工作，讓讀取方依事件順序重新處理（原單據一定先於作廢與折讓）。"""
    company_id = ctx.require_workspace().id
    ids = list(
        ctx.db.execute(
            _OPENING_SKIPPED, {"c": company_id, "codes": sorted(OPENING_RELATED)}
        ).scalars()
    )
    changed = 0
    for log in _locked_logs(ctx, ids):
        event = ctx.db.get(BusinessEventRow, log.event_id)
        if event is None:
            continue
        own = event.occurred_on >= day
        related = log.code == CODE_BEFORE_OPENING or _original_date(ctx, event) >= day
        if not (own and related):
            continue
        log.status, log.code, log.message = FAILED, CODE_OPENING_MOVED, OPENING_MOVED
        log.attempts = max(log.attempts, 1)
        _touch(ctx, log)
        changed += 1
    ctx.db.flush()
    return changed


UNEXPECTED_CODE = "posting_error"
UNEXPECTED_MESSAGE = (
    "系統入帳時發生非預期的錯誤，這筆還沒有傳票。請稍後按「重新入帳」；一直失敗請聯絡系統管理員"
)
_RECORD_FAILURE = text(
    "INSERT INTO acc_posting_log (company_id, event_id, seq, event_type, status, code, message,"
    " detail, attempts, created_at, updated_at)"
    " VALUES (:c, :e, :s, :t, 'failed', :code, :message, CAST(:detail AS jsonb), 1, now(), now())"
    " ON CONFLICT (event_id) DO UPDATE SET code = EXCLUDED.code, message = EXCLUDED.message,"
    " detail = EXCLUDED.detail, attempts = acc_posting_log.attempts + 1,"
    " row_version = acc_posting_log.row_version + 1, updated_at = now()"
    " WHERE acc_posting_log.status = 'failed'"
)


def record_failure(bind: Engine, event: BusinessEventRow, kind: str) -> None:
    """命令管線外的失敗（非 Problem 的例外、管線本身的 429／403）：命令交易已整筆回滾，
    在另一個交易把事件記為 `failed`（`posting_error`、白話訊息、`attempts + 1`），讓它出現在
    入帳待處理，可以重新入帳或手動完成。`detail` 只放錯誤種類（例外類別或錯誤碼），不放例外內容。
    已入帳或不需要入帳的事件不改。"""
    with Session(bind) as db:
        db.execute(
            _RECORD_FAILURE,
            {
                "c": event.company_id,
                "e": event.id,
                "s": event.seq,
                "t": event.event_type,
                "code": UNEXPECTED_CODE,
                "message": UNEXPECTED_MESSAGE,
                "detail": json.dumps({"error_kind": kind}),
            },
        )
        db.commit()


def not_failed() -> Problem:
    return Problem(
        409,
        "posting_not_failed",
        "這筆事件已經入帳（或不需要入帳），不用再處理；請重新整理入帳待處理清單",
    )


def retry(ctx: CommandContext, event_id: int, post_to: str = "original") -> PostingOutcome:
    event = _event(ctx, event_id)
    log = _lock_log(ctx, event)
    if log.status != FAILED or log.attempts == 0:
        raise not_failed()
    return post_event(ctx, event.id, post_to=post_to)


# --- 手動完成 ---------------------------------------------------------------------------------


class _LenientRoles(RoleAccounts):
    """手動完成用：角色沒有科目時不拋錯，回傳這個角色的佔位 id（那一列不帶入草稿，
    改在摘要寫出角色、借貸與金額）。"""

    def __init__(self, ctx: CommandContext) -> None:
        super().__init__(ctx.db, ctx.require_workspace().id)
        self.placeholders: dict[uuid.UUID, str] = {}

    def get(self, role: str) -> uuid.UUID:
        try:
            return super().get(role)
        except Problem as exc:
            if exc.code != "account_role_missing":
                raise
            placeholder = uuid.uuid5(_MISSING, role)
            self.placeholders[placeholder] = role
            return placeholder


def _open_draft(ctx: CommandContext, log: PostingLogRow) -> uuid.UUID | None:
    """這個事件手動完成、還沒過帳也沒作廢的草稿。"""
    raw = (log.detail or {}).get("draft_voucher_id")
    if not isinstance(raw, str):
        return None
    row = ctx.db.get(VoucherRow, {"company_id": log.company_id, "id": uuid.UUID(raw)})
    return row.id if row is not None and row.status == messages.DRAFT else None


def complete_manually(ctx: CommandContext, event_id: int) -> uuid.UUID:
    event = _event(ctx, event_id)
    log = _lock_log(ctx, event)
    if log.status != FAILED or log.attempts == 0:
        raise not_failed()
    rule = rules.RULES.get(event.event_type)
    no_voucher = Problem(
        422,
        "payload_invalid",
        "這筆事件沒有可以手動完成的傳票；請依說明處理後按「重新入帳」",
    )
    if event.reverses_event_id is not None or rule is None:
        raise no_voucher
    existing = _open_draft(ctx, log)
    if existing is not None:
        # 已經手動完成過（例如連點兩下）：回傳同一張草稿
        return existing
    roles = _LenientRoles(ctx)
    try:
        out = _run_rule(rule, _rule_input(ctx, event, roles, partial=True))
    except rules.NotPosted:
        raise no_voucher from None
    lines = [line for line in out.lines if line.account_id not in roles.placeholders]
    missing = [line for line in out.lines if line.account_id in roles.placeholders]
    if not lines:
        raise Problem(
            422,
            "event_incomplete",
            "這筆事件沒有可以帶入的金額，請直接新增一張傳票",
        )
    summary = out.summary
    if missing:
        what = "、".join(
            f"『{role_defs.label(roles.placeholders[line.account_id])}』"
            f"{'借' if line.debit else '貸'} {yuan(line.debit or line.credit)} 元"
            for line in missing
        )
        summary += f"（系統找不到科目、請補上的列：{what}）"
    out.summary = summary
    out.lines = lines
    v = _voucher_in(ctx, event, out, "original", event.actor_account_id)
    voucher_id = service.create_draft(ctx, v)
    log.detail = {**(log.detail or {}), "draft_voucher_id": str(voucher_id)}
    _touch(ctx, log)
    ctx.db.flush()
    return voucher_id


def _on_voucher_posted(ctx: CommandContext, voucher: VoucherRow) -> None:
    """手動完成的草稿過帳時，事件改為已入帳。引擎自己產生的傳票、沖回與更正傳票不處理。"""
    if (
        ctx.db.info.get(_ENGINE_FLAG)
        or voucher.source_kind != SOURCE_KIND
        or voucher.kind != messages.AUTO
        or voucher.reverses_voucher_id is not None
        or voucher.correction_of_voucher_id is not None
    ):
        return
    try:
        event_id = int(voucher.source_id)
    except ValueError:
        return
    log = ctx.db.execute(
        select(PostingLogRow)
        .where(PostingLogRow.company_id == voucher.company_id, PostingLogRow.event_id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if log is None:
        return
    if log.status == POSTED and log.voucher_id == voucher.id:
        return
    if log.status != FAILED:
        raise Problem(
            409,
            "posting_not_failed",
            "這筆事件已經入帳（或不需要入帳），這張草稿不能再過帳，請把草稿作廢",
        )
    log.status, log.voucher_id, log.code = POSTED, voucher.id, None
    log.message = "已手動完成"
    _touch(ctx, log)
    ctx.db.flush()
    event = ctx.db.get(BusinessEventRow, event_id)
    if event is None:
        return
    _manual_auto_match(ctx, event, voucher)
    _run_after(ctx, event, voucher.id)


def _manual_auto_match(ctx: CommandContext, event: BusinessEventRow, voucher: VoucherRow) -> None:
    """手動完成的草稿過帳後，照規則的 `auto_match` 沖帳（依角色與往來對象找列，與草稿怎麼改無關）。
    `item_overrides` 依規則的列序，草稿可能已被改過，所以不套用。"""
    rule = rules.RULES.get(event.event_type)
    if rule is None:
        return
    roles = _LenientRoles(ctx)
    try:
        out = _run_rule(rule, _rule_input(ctx, event, roles, partial=True))
    except (Problem, rules.NotPosted):
        return
    _auto_match(ctx, event, voucher, roles, out.auto_match)


service.register_after_post(_on_voucher_posted)


def age_days(ctx: CommandContext, log: PostingLogRow) -> int:
    today = ctx.now.astimezone(clock.TAIPEI).date()
    return max(0, (today - log.created_at.astimezone(clock.TAIPEI).date()).days)
