"""更正已過帳的傳票：沖回與調整（細部設計 §5.3；《商業使用電子方式處理會計資料辦法》第 6 條）。

已過帳的傳票沒有任何改金額、科目、日期的命令；更正一律留下互相連結的傳票：
- `reverse(ctx, voucher_id, *, reason, voucher_date=None, source_kind=None, source_id=None)`：
  借貸對調的沖回傳票（`kind = "reversal"`、`reverses_voucher_id`），原傳票記
  `reversed_by_voucher_id`。
  日期預設與原傳票相同；原期間已鎖定時預設第一個未鎖定月份的 1 號。摘要「沖回 {原單號}（{原日期}）
  ：{原因}」。自動傳票（`kind == "auto"`）只有入帳引擎（呼叫端給 `source_kind`）可以沖回，其他人
  409 `auto_voucher_reverse_blocked`，訊息附上業務單據的連結：帳要和業務單據對得起來，取消要從
  單據作廢或開反向單據。
  開帳傳票（`kind == "opening"`）只能在原日期（開帳日）沖回，開帳月已鎖定時 409 `period_locked`
  （訊息 `messages.opening_locked`）；沖回後期初餘額恢復成可以修改（`opening` 的狀態由傳票推得）。
- `adjust(ctx, voucher_id, *, reason, lines)`：一次產生沖回與更正（`correction_of_voucher_id`）
  兩張，三張互相連結；原因必填（422 `reason_required`）。自動傳票只允許改科目與往來對象，
  任一列金額或列數不同時 409 `auto_voucher_amount_locked`。開帳傳票不能調整（409
  `opening_adjust_blocked`）：要沖回後在期初餘額修改再重新過帳。傳票建立的未沖項目已有未取消的
  沖帳配對時不能調整（409 `adjust_has_matches`，不分單據種類）：調整產生的新項目不會帶著原本的
  沖帳，會留下沒人沖的項目；`detail.alternative` 指向來源單據的作廢。
- 年結的結帳傳票（`kind == "closing"`）只能由重新開啟年度（帶 `source_kind`）沖回，其他沖回與調整
  409 `closing_voucher_locked`（Task 21）。

沖回與更正傳票沿用原傳票的來源（`source_kind`、`source_id`），`source_seq` 取下一號：同一個來源
的唯一約束擋住重複的更正。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import func, select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting.voucher import messages, open_items, periods, service
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs
from src.platform.context import CommandContext

REASON_MAX = messages.REASON_MAX


def reason_value(reason: object) -> str:
    text = reason.strip() if isinstance(reason, str) else ""
    if not text or len(text) > REASON_MAX:
        raise Problem(
            422,
            "reason_required",
            f"請填寫原因（{REASON_MAX} 字以內），更正後會留在傳票上供日後查閱",
        )
    return text


def _doc_label(kind: str | None) -> str:
    if kind is None:
        return "原始單據"
    try:
        return docs.doc_table(kind).label
    except KeyError:
        return "原始單據"


def source_links(voucher: VoucherRow) -> list[dict[str, Any]]:
    """業務單據的連結 `[{label, kind, id, to}]`。`to` 是 None：單據頁的網址由前端依 `kind`、`id`
    組出（`DOC_PATHS`，與傳票頁的 `source_link` 同一個規則），後端不另存一份網址表。"""
    if voucher.source_doc_kind is None or voucher.source_doc_id is None:
        return []
    label = _doc_label(voucher.source_doc_kind)
    return [
        {
            "label": f"{label} {voucher.source_doc_no or ''}".strip(),
            "kind": voucher.source_doc_kind,
            "id": str(voucher.source_doc_id),
            "to": None,
        }
    ]


def _auto_locked(voucher: VoucherRow, code: str) -> Problem:
    label = _doc_label(voucher.source_doc_kind)
    no = voucher.source_doc_no or ""
    return Problem(
        409,
        code,
        f"這張傳票是 {no} 自動產生的。要取消，請到{label} {no} 作廢或開反向單據",
        detail={"links": source_links(voucher)},
    )


VAT_SETTLEMENT_LOCKED = "vat_settlement_locked"
VAT_SETTLEMENT_TEXT = (
    "這張是營業稅結轉傳票，不能直接沖回或調整；要更正請到營業稅期按「重新開啟營業稅期」，"
    "系統會一併沖回這張傳票"
)


def _vat_settlement_locked() -> Problem:
    return Problem(409, VAT_SETTLEMENT_LOCKED, VAT_SETTLEMENT_TEXT)


CLOSING_LOCKED = "closing_voucher_locked"
CLOSING_TEXT = (
    "這張是年結的結帳傳票，不能直接沖回或調整；要更正請到年結按「重新開啟年度」，"
    "系統會一併沖回這張傳票"
)


def _closing_locked() -> Problem:
    return Problem(409, CLOSING_LOCKED, CLOSING_TEXT)


def _correctable(voucher: VoucherRow, verb: str) -> None:
    service.require_status(voucher, messages.POSTED, verb=verb)
    if voucher.kind == messages.REVERSAL:
        raise Problem(
            409,
            "doc_status",
            f"這張是沖回傳票，不能再{verb}；要恢復原本的帳請重新開一張傳票",
        )
    if voucher.reversed_by_voucher_id is not None:
        raise Problem(409, "doc_status", f"這張傳票已經沖回過了，不能再{verb}")


def matched_items(db: Session, voucher: VoucherRow) -> bool:
    """傳票過帳時建立的未沖項目，有沒有未取消的沖帳配對（已收款、已付款或已互抵）。"""
    ids = [
        line.open_item_id
        for line in service.lines_of(db, voucher.company_id, voucher.id)
        if line.open_item_id is not None
    ]
    return open_items.has_active_matches(db, voucher.company_id, ids)


ADJUST_HAS_MATCHES = "adjust_has_matches"
_MATCHED = "這張傳票的應收應付已經有沖帳紀錄（例如已收款、已付款或已互抵），不能直接調整。"
_ACCOUNT_FIX = "只是收入、費用或稅額的科目記錯：另開一張傳票，把金額從記錯的科目轉到正確的科目。"


def adjust_blocked_text(voucher: VoucherRow) -> str:
    """有沖帳的傳票為什麼不能調整、要怎麼改（409 訊息與傳票頁的提醒共用）。"""
    links = source_links(voucher)
    if links:
        party_fix = f"要改客戶（供應商）或金額：請到{links[0]['label']} 作廢後重開。"
    else:
        party_fix = "要改往來對象或金額：請先取消相關的沖帳，或沖回這張傳票後重開一張。"
    return f"{_MATCHED}{_ACCOUNT_FIX}{party_fix}"


def _no_matches(ctx: CommandContext, voucher: VoucherRow) -> None:
    """調整會沖回再重開一張傳票，原項目的沖帳不會跟到新傳票上，所以有沖帳的傳票不能調整。
    科目記錯用另一張轉帳傳票；改往來對象或金額時作廢來源單據（沒有單據時取消沖帳或沖回）。"""
    if not matched_items(ctx.db, voucher):
        return
    links = source_links(voucher)
    alternative = (
        {
            "label": f"改客戶（供應商）或金額：作廢{links[0]['label']}後重開",
            "kind": voucher.source_doc_kind,
            "verb": "void",
        }
        if links
        else None
    )
    raise Problem(
        409,
        ADJUST_HAS_MATCHES,
        adjust_blocked_text(voucher),
        detail={"links": links, "alternative": alternative},
    )


def _opening_reversal_date(
    ctx: CommandContext, original: VoucherRow, voucher_date: date | None
) -> date:
    """開帳傳票只能在開帳日（原傳票的日期）沖回：沖回後期初餘額恢復成草稿，重新過帳的開帳傳票
    也記在開帳日。開帳月已鎖定時 409 `period_locked`（不改記到之後的月份）。"""
    if voucher_date is not None and voucher_date != original.voucher_date:
        raise Problem(
            422,
            "payload_invalid",
            f"開帳傳票只能在開帳日（{messages.slash_date(original.voucher_date)}）沖回",
        )
    row = periods.locked_row(ctx.db, original.company_id, original.period)
    if row is not None:
        raise Problem(
            409,
            "period_locked",
            messages.opening_locked(row, original.voucher_date),
            detail={"period": original.period},
        )
    return original.voucher_date


def default_date(db: Session, voucher: VoucherRow) -> date:
    """沖回傳票的預設日期：與原傳票相同；原期間已鎖定時為第一個未鎖定月份的 1 號。"""
    if not periods.is_locked(db, voucher.company_id, voucher.period):
        return voucher.voucher_date
    return periods.first_day(periods.first_open_period(db, voucher.company_id))


def _next_seq(db: Session, company_id: uuid.UUID, source_kind: str, source_id: str) -> int:
    """同一個來源的下一個 `source_seq`。先以交易鎖（advisory）鎖住這個來源，同時更正同一個來源的
    兩張傳票時第二個會等第一個完成，再取到下一號，不會撞唯一約束。"""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"acc_voucher_source:{company_id}:{source_kind}:{source_id}"},
    )
    stmt = select(func.max(VoucherRow.source_seq)).where(
        VoucherRow.company_id == company_id,
        VoucherRow.source_kind == source_kind,
        VoucherRow.source_id == source_id,
    )
    return int(db.execute(stmt).scalar() or 0) + 1


# 其他產生同一來源傳票的命令（例如重新過帳開帳傳票）用同一個取號
next_seq = _next_seq


def _reverse(
    ctx: CommandContext,
    original: VoucherRow,
    reason: str,
    *,
    voucher_date: date | None,
    source_kind: str | None,
    source_id: str | None,
) -> tuple[uuid.UUID, date, str | None]:
    """產生並過帳沖回傳票，回傳（沖回傳票 id, 日期, 指定的期間）。"""
    company_id = original.company_id
    when = voucher_date or default_date(ctx.db, original)
    # 同一天沖回時沿用原期間（例如決算調整期）
    period = original.period if when == original.voucher_date else None
    if (source_kind is None) != (source_id is None):
        raise ValueError("source_kind 與 source_id 要一起給（入帳引擎）或都不給")
    kind = source_kind or original.source_kind
    sid = source_id or original.source_id
    lines = service.lines_of(ctx.db, company_id, original.id)
    reversed_items = {
        line.seq: line.open_item_id for line in lines if line.open_item_id is not None
    }
    v = VoucherIn(
        voucher_date=when,
        summary=(
            f"沖回 {original.doc_no}（{messages.slash_date(original.voucher_date)}）：{reason}"
        ),
        lines=[
            LineIn(
                account_id=line.account_id,
                debit=line.credit,
                credit=line.debit,
                party_kind=line.party_kind,
                party_id=line.party_id,
                memo=line.memo,
                invoice_no=line.invoice_no,
                due_date=line.due_date,
                channel_order_no=line.channel_order_no,
            )
            for line in lines
        ],
        kind=messages.REVERSAL,
        source_kind=kind,
        source_id=sid,
        source_seq=_next_seq(ctx.db, company_id, kind, sid),
        source_doc_kind=original.source_doc_kind,
        source_doc_id=original.source_doc_id,
        source_doc_no=original.source_doc_no,
        source_event_type=original.source_event_type,
        period=period,
    )
    reversal_id = service.create_draft(ctx, v)
    reversal = service.load(ctx, reversal_id)
    reversal.reverses_voucher_id = original.id
    reversal.reason = reason
    ctx.db.add(reversal)
    service.post_loaded(ctx, reversal, reversed_items=reversed_items)
    original.reversed_by_voucher_id = reversal_id
    docs.touch(ctx, original)
    ctx.db.flush()
    return reversal_id, when, period


def reverse(
    ctx: CommandContext,
    voucher_id: object,
    *,
    reason: str,
    voucher_date: date | None = None,
    source_kind: str | None = None,
    source_id: str | None = None,
    expect_version: int | None = None,
) -> uuid.UUID:
    why = reason_value(reason)
    original = service.load_locked(ctx, voucher_id, expect_version)
    _correctable(original, "沖回")
    if original.kind == messages.AUTO and source_kind is None:
        raise _auto_locked(original, "auto_voucher_reverse_blocked")
    if original.kind == messages.VAT_SETTLEMENT and source_kind is None:
        # 只有重新開啟營業稅期（帶來源）可以沖回
        raise _vat_settlement_locked()
    if original.kind == messages.CLOSING and source_kind is None:
        # 只有重新開啟年度（帶來源）可以沖回
        raise _closing_locked()
    if original.kind == messages.OPENING:
        voucher_date = _opening_reversal_date(ctx, original, voucher_date)
    reversal_id, _when, _period = _reverse(
        ctx,
        original,
        why,
        voucher_date=voucher_date,
        source_kind=source_kind,
        source_id=source_id,
    )
    return reversal_id


def adjust(
    ctx: CommandContext,
    voucher_id: object,
    *,
    reason: str,
    lines: list[LineIn],
    expect_version: int | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    why = reason_value(reason)
    original = service.load_locked(ctx, voucher_id, expect_version)
    _correctable(original, "調整")
    if original.kind == messages.VAT_SETTLEMENT:
        raise _vat_settlement_locked()
    if original.kind == messages.CLOSING:
        raise _closing_locked()
    if original.kind == messages.OPENING:
        raise Problem(
            409,
            "opening_adjust_blocked",
            "開帳傳票不能直接調整：請先沖回開帳傳票，到『期初餘額』修改後再重新過帳",
        )
    _no_matches(ctx, original)
    if original.kind == messages.AUTO:
        before = [
            (line.debit, line.credit)
            for line in service.lines_of(ctx.db, original.company_id, original.id)
        ]
        after = [(line.debit, line.credit) for line in lines]
        if before != after:
            raise _auto_locked(original, "auto_voucher_amount_locked")
    reversal_id, when, period = _reverse(
        ctx, original, why, voucher_date=None, source_kind=None, source_id=None
    )
    correction_id = service.create_and_post(
        ctx,
        VoucherIn(
            voucher_date=when,
            summary=original.summary,
            lines=lines,
            kind=original.kind,
            source_kind=original.source_kind,
            source_id=original.source_id,
            source_seq=_next_seq(
                ctx.db, original.company_id, original.source_kind, original.source_id
            ),
            source_doc_kind=original.source_doc_kind,
            source_doc_id=original.source_doc_id,
            source_doc_no=original.source_doc_no,
            source_event_type=original.source_event_type,
            period=period,
            correction_of=original.id,
            original_actor_account_id=original.original_actor_account_id,
        ),
    )
    return reversal_id, correction_id
