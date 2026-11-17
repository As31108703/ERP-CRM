"""傳票的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /api/v1/accounting/vouchers?period=&status=&review_status=&source_kind=&account_id=
  &source_doc_kind=&source_doc_id=&q=&cursor=&limit=` → `{items, next_cursor, create_actions}`
  （依傳票日期、建立順序由新到舊；`limit` 1–200，預設 50；`q` 比對單號、摘要與來源單號），
  第一頁另有 `periods: [{value, label}]`（期別篩選選項，含決算調整期 `yyyy13`）；
- `GET …/voucher-periods` → `{items: [{value, label}]}`：新增或修改傳票時可選的期別（第一個 `""`
  是「跟傳票日期同一個月」，之後是還沒鎖定的決算調整期）；
- `GET …/vouchers/{id}` → 明細（`voucher_out`），動作依目前身分過濾（`routes.gate_actions`）；
  可以設成定期傳票的傳票（`recurring.can_source`：已過帳、還沒沖回的手動或定期傳票）另有
  `{verb: "recurring", label: "建立定期傳票", to}`（能執行 `recurring.create` 時），連到定期傳票頁的
  新增表單。

寫入（`accounting:write`）：
- `POST …/vouchers {voucher_date, summary, lines, period?}`（`voucher.create`）→
  `{result: 傳票 id}`；
- `PATCH …/vouchers/{id}`（`voucher.update`，同上欄位，整份取代草稿）；
- `POST …/vouchers/{id}/post {}`（`voucher.post`；`If-Match-Record` 可省略：「存檔並過帳」在建立後
  直接過帳）；
- `POST …/vouchers/{id}/void {reason}`、`…/reverse {reason, voucher_date?}`、
  `…/adjust {reason, lines}`（需要 `If-Match-Record`）。
"""

import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import exists, func, or_, select, text, tuple_

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting import settings as acc_settings
from src.modules.erp.accounting.archive import attachments
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.closing import recurring
from src.modules.erp.accounting.coa.entity import AccountRow
from src.modules.erp.accounting.voucher import (
    corrections,
    display,
    messages,
    periods,
    service,
)
from src.modules.erp.accounting.voucher.entity import VoucherLineRow, VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import master, routes
from src.modules.erp.common.settings import opening_date
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "accounting"
WRITE = "accounting:write"
PREFIX = "voucher"
BASE = "/vouchers"
NEW_PATH = "/erp/accounting/vouchers/new"
# 定期傳票（Task 21 `closing.recurring`）的命令與頁面；傳票頁的「建立定期傳票」連到那裡
RECURRING_CREATE = "recurring.create"
RECURRING_LABEL = "建立定期傳票"
RECURRING_PATH = "/erp/accounting/recurring"

commands.register_production(
    MODULE,
    Command("voucher.create", WRITE, "create", label="新增傳票"),
    Command("voucher.update", WRITE, "update", label="修改傳票草稿"),
    Command("voucher.post", WRITE, "transition", label="過帳傳票"),
    Command("voucher.void", WRITE, "transition", label="作廢傳票草稿"),
    Command("voucher.reverse", WRITE, "transition", label="沖回傳票"),
    Command("voucher.adjust", WRITE, "transition", label="調整傳票"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))

_CURSOR_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.([0-9]{1,18})", re.ASCII)
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)
LINE_KEYS = frozenset(
    {
        "account_id",
        "debit",
        "credit",
        "party_kind",
        "party_id",
        "memo",
        "invoice_no",
        "due_date",
        "channel_order_no",
    }
)
VOUCHER_KEYS = frozenset({"voucher_date", "summary", "lines", "period"})


# --- 輸入 -------------------------------------------------------------------------------------


def _date(value: object, field: str) -> date:
    return routes.parse_date(
        value, "payload_invalid", f"日期格式不正確（{field}），例如 2026-11-05"
    )


def _text(value: object, field: str, max_len: int) -> str | None:
    return master.text_value(value, field=field, max_len=max_len, code="payload_invalid")


def parse_lines(raw: object) -> list[LineIn]:
    if not isinstance(raw, list) or not raw:
        raise service.invalid("請至少填一列明細")
    if len(raw) > service.LINES_MAX:
        raise service.invalid(f"一張傳票最多 {service.LINES_MAX} 列")
    out: list[LineIn] = []
    for n, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not set(item) <= LINE_KEYS:
            raise service.invalid(f"第 {n} 列的欄位不正確")
        account_id = master.id_value(item.get("account_id"), "account_id", code="payload_invalid")
        if account_id is None:
            raise service.invalid(f"第 {n} 列還沒選科目")
        party_kind = _text(item.get("party_kind"), "party_kind", 20)
        party_id = master.id_value(item.get("party_id"), "party_id", code="payload_invalid")
        due = item.get("due_date")
        out.append(
            LineIn(
                account_id=account_id,
                debit=item.get("debit", 0),
                credit=item.get("credit", 0),
                party_kind=party_kind,
                party_id=party_id,
                memo=_text(item.get("memo"), "memo", service.MEMO_MAX),
                invoice_no=_text(item.get("invoice_no"), "invoice_no", service.TEXT_MAX),
                due_date=_date(due, "due_date") if due not in (None, "") else None,
                channel_order_no=_text(
                    item.get("channel_order_no"), "channel_order_no", service.TEXT_MAX
                ),
            )
        )
    return out


def parse_voucher(body: dict[str, Any]) -> VoucherIn:
    if not set(body) <= VOUCHER_KEYS or not {"voucher_date", "summary", "lines"} <= set(body):
        raise service.invalid("傳票要填日期、摘要與明細")
    summary = body["summary"]
    if not isinstance(summary, str):
        raise service.invalid("摘要格式不正確")
    period = body.get("period")
    if period is not None and (
        not isinstance(period, str) or periods.PERIOD_RE.fullmatch(period) is None
    ):
        raise service.invalid("期間格式不正確，例如 202611")
    return VoucherIn(
        voucher_date=_date(body["voucher_date"], "voucher_date"),
        summary=summary,
        lines=parse_lines(body["lines"]),
        period=period,
    )


def _only(body: dict[str, Any], keys: set[str]) -> None:
    if not set(body) <= keys:
        raise service.invalid("欄位不正確")


# --- 命令 -------------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any], _rid: str | None, _v: int | None) -> str:
    return str(service.create_draft(ctx, parse_voucher(body)))


def update(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    assert version is not None
    service.update_draft(ctx, rid, parse_voucher(body), version)
    return str(rid)


def post(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    _only(body, set())
    service.post(ctx, rid, expect_version=version)
    return str(rid)


def void(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    assert version is not None
    _only(body, {"reason"})
    service.void_draft(ctx, rid, body.get("reason"), version)  # type: ignore[arg-type]
    return str(rid)


def reverse(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    _only(body, {"reason", "voucher_date"})
    when = body.get("voucher_date")
    reversal_id = corrections.reverse(
        ctx,
        rid,
        reason=body.get("reason"),  # type: ignore[arg-type]
        voucher_date=_date(when, "voucher_date") if when not in (None, "") else None,
        expect_version=version,
    )
    return str(reversal_id)


def adjust(ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None) -> str:
    _only(body, {"reason", "lines"})
    reason = corrections.reason_value(body.get("reason"))
    _reversal, correction = corrections.adjust(
        ctx, rid, reason=reason, lines=parse_lines(body.get("lines")), expect_version=version
    )
    return str(correction)


CommandFn = Callable[[CommandContext, dict[str, Any], str | None, int | None], str]


def _add(path: str, method: str, action: str, fn: CommandFn, version: str) -> None:
    """`version`：`required`（缺少 428）、`optional`（有就比對）或 `none`。"""

    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)
        rid = request.path_params.get("rid")

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            if version == "required" or (version == "optional" and header is not None):
                return fn(ctx, body, rid, parse_record_version(header))
            return fn(ctx, body, rid, None)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add(BASE, "POST", "voucher.create", create, "none")
_add(f"{BASE}/{{rid}}", "PATCH", "voucher.update", update, "required")
_add(f"{BASE}/{{rid}}/post", "POST", "voucher.post", post, "optional")
_add(f"{BASE}/{{rid}}/void", "POST", "voucher.void", void, "required")
_add(f"{BASE}/{{rid}}/reverse", "POST", "voucher.reverse", reverse, "required")
_add(f"{BASE}/{{rid}}/adjust", "POST", "voucher.adjust", adjust, "required")


# --- 讀取 -------------------------------------------------------------------------------------


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return routes.DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= routes.MAX_LIMIT:
        raise _query_invalid()
    return int(value)


def _choice(value: str | None, allowed: dict[str, str]) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise _query_invalid()
    return value


def _uuid(value: str | None) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        raise _query_invalid() from None


@router.get(BASE, dependencies=[Gate])
def list_vouchers(
    ctx: CommandContext = Depends(company_read("accounting:read")),
    period: str | None = None,
    status: str | None = None,
    review_status: str | None = None,
    source_kind: str | None = None,
    account_id: str | None = None,
    source_doc_kind: str | None = None,
    source_doc_id: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    n = _limit(limit)
    stmt = select(VoucherRow).where(VoucherRow.company_id == company_id)
    if period:
        if periods.PERIOD_RE.fullmatch(period) is None:
            raise _query_invalid()
        stmt = stmt.where(VoucherRow.period == period)
    if (s := _choice(status, messages.STATUS_LABELS)) is not None:
        stmt = stmt.where(VoucherRow.status == s)
    if (r := _choice(review_status, messages.REVIEW_STATUS_LABELS)) is not None:
        stmt = stmt.where(VoucherRow.review_status == r, VoucherRow.status == messages.POSTED)
    if source_kind:
        stmt = stmt.where(VoucherRow.source_kind == source_kind[:50])
    if (aid := _uuid(account_id)) is not None:
        stmt = stmt.where(
            exists().where(
                VoucherLineRow.company_id == VoucherRow.company_id,
                VoucherLineRow.voucher_id == VoucherRow.id,
                VoucherLineRow.account_id == aid,
            )
        )
    if source_doc_kind:
        stmt = stmt.where(VoucherRow.source_doc_kind == source_doc_kind[:50])
    if (doc_id := _uuid(source_doc_id)) is not None:
        stmt = stmt.where(VoucherRow.source_doc_id == doc_id)
    if (needle := master.query_text(q)) is not None:
        pattern = f"%{master.escape_like(needle)}%"
        stmt = stmt.where(
            or_(
                VoucherRow.doc_no.ilike(pattern, escape="\\"),  # type: ignore[union-attr]
                VoucherRow.summary.ilike(pattern, escape="\\"),  # type: ignore[attr-defined]
                VoucherRow.source_doc_no.ilike(pattern, escape="\\"),  # type: ignore[union-attr]
            )
        )
    if cursor:
        m = _CURSOR_RE.fullmatch(cursor)
        if m is None:
            raise _query_invalid()
        try:
            cursor_date = date.fromisoformat(m.group(1))
        except ValueError:
            raise _query_invalid() from None
        stmt = stmt.where(
            tuple_(VoucherRow.voucher_date, VoucherRow.seq) < tuple_(cursor_date, int(m.group(2)))
        )
    stmt = stmt.order_by(VoucherRow.voucher_date.desc(), VoucherRow.seq.desc()).limit(n + 1)  # type: ignore[attr-defined,union-attr]
    rows = list(ctx.db.execute(stmt).scalars())
    more = len(rows) > n
    rows = rows[:n]
    totals = _totals(ctx, [row.id for row in rows])
    create_actions = (
        [{"verb": "create", "label": "新增傳票", "to": NEW_PATH}]
        if routes.may_run(ctx, f"{PREFIX}.create")
        else []
    )
    return {
        "items": [summary_out(row, totals.get(row.id, 0)) for row in rows],
        "next_cursor": f"{rows[-1].voucher_date.isoformat()}.{rows[-1].seq}" if more else None,
        "create_actions": create_actions,
        "periods": period_filter_options(ctx) if not cursor else [],
    }


def period_filter_options(ctx: CommandContext) -> list[dict[str, str]]:
    """清單的期別篩選選項 `[{value, label}]`：開帳月到本月的每個月與已有期間列的決算調整期
    （與月結清單同一份，新的在前）；網址指定的期別不在裡面時由前端照原值帶入查詢。"""
    company_id = ctx.require_workspace().id
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    listed = closing_month.list_periods(ctx.db, company_id, periods.period_of(today))
    return [{"value": p["period"], "label": p["period_label"]} for p in listed]


SAME_MONTH_LABEL = "跟傳票日期同一個月"


def posting_period_options(ctx: CommandContext) -> list[dict[str, str]]:
    """新增或修改傳票時可以選的期別 `[{value, label}]`：第一個是 `""`（跟傳票日期同一個月），
    之後是還沒鎖定的決算調整期 `yyyy13`（開帳年度到今天所屬的會計年度，新的在前）。
    決算調整期另帶 `voucher_date`：傳票日期固定是那個會計年度的最後一天（與服務層存檔時的
    日期相同），前端選了就不讓使用者選日期，直接送這一天。"""
    company_id = ctx.require_workspace().id
    today = clock.utcnow().astimezone(clock.TAIPEI).date()
    first = acc_settings.fiscal_year_of(ctx.db, company_id, opening_date(ctx.db, company_id))
    last = acc_settings.fiscal_year_of(ctx.db, company_id, today)
    out = [{"value": "", "label": SAME_MONTH_LABEL}]
    for fiscal_year in range(last, first - 1, -1):
        adj = periods.adjustment_period(fiscal_year)
        if not periods.is_locked(ctx.db, company_id, adj):
            _, year_end = acc_settings.year_range(ctx.db, company_id, fiscal_year)
            out.append(
                {
                    "value": adj,
                    "label": messages.month_label(adj),
                    "voucher_date": year_end.isoformat(),
                }
            )
    return out


@router.get("/voucher-periods", dependencies=[Gate])
def read_posting_periods(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> dict[str, Any]:
    """`GET /voucher-periods` → `{items: [{value, label}]}`（`posting_period_options`）。"""
    master.require_module(ctx, MODULE)
    return {"items": posting_period_options(ctx)}


def _totals(ctx: CommandContext, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    company_id = ctx.require_workspace().id
    stmt = (
        select(VoucherLineRow.voucher_id, func.sum(VoucherLineRow.debit))
        .where(
            VoucherLineRow.company_id == company_id,
            VoucherLineRow.voucher_id.in_(ids),  # type: ignore[attr-defined]
        )
        .group_by(VoucherLineRow.voucher_id)
    )
    return {vid: int(total) for vid, total in ctx.db.execute(stmt).all()}


def _iso(value: Any) -> str | None:
    return clock.iso(value) if value is not None else None


def summary_out(row: VoucherRow, total: int) -> dict[str, Any]:
    posted = row.status == messages.POSTED
    return {
        "id": str(row.id),
        "doc_no": row.doc_no,
        "voucher_date": row.voucher_date.isoformat(),
        "period": row.period,
        "kind": row.kind,
        "kind_label": messages.KIND_LABELS[row.kind],
        "display_type": row.display_type,
        "status": row.status,
        "status_label": messages.STATUS_LABELS[row.status],
        "review_status": row.review_status,
        # 確認狀態只對已過帳的傳票有意義
        "review_status_label": (
            messages.REVIEW_STATUS_LABELS[row.review_status] if posted else None
        ),
        "summary": row.summary,
        "total": total,
        "source_doc_no": row.source_doc_no,
        "warnings": messages.warnings_out(list(row.warnings or [])),
    }


@router.get(f"{BASE}/{{rid}}", dependencies=[Gate])
def read_voucher(
    rid: str, ctx: CommandContext = Depends(company_read("accounting:read"))
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    row = service.load(ctx, rid)
    data = routes.gate_actions(ctx, PREFIX, voucher_out(ctx, row))
    if recurring.can_source(row) and routes.may_run(ctx, RECURRING_CREATE):
        # 定期傳票只能從使用者自己記、已過帳的傳票建立：連到定期傳票頁的新增表單（Task 21）
        data["secondary_actions"].append(
            {
                "verb": "recurring",
                "label": RECURRING_LABEL,
                "to": f"{RECURRING_PATH}?from_voucher_id={row.id}",
            }
        )
    return data


def _names(ctx: CommandContext, ids: set[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    wanted = [i for i in ids if i is not None]
    if not wanted:
        return {}
    rows = ctx.db.execute(
        text("SELECT id, display_name FROM account WHERE id = ANY(:ids)"), {"ids": wanted}
    ).all()
    return {r.id: r.display_name for r in rows}


def _prepared_by(row: VoucherRow, names: dict[uuid.UUID, str]) -> dict[str, Any]:
    def name(i: uuid.UUID | None) -> str | None:
        return names.get(i) if i is not None else None

    if row.prepared_by_kind == "account":
        return {
            "kind": "account",
            "name": name(row.prepared_by_account_id) or "",
            "on_behalf_of_name": None,
            "original_actor_name": None,
        }
    behalf = name(row.on_behalf_of_account_id)
    original = name(row.original_actor_account_id)
    if behalf is not None:
        shown = f"系統（代表 {behalf}）"
    elif original is not None:
        shown = f"系統（原操作人 {original}，已不在公司）"
    else:
        shown = "系統"
    return {
        "kind": "system",
        "name": shown,
        "on_behalf_of_name": behalf,
        "original_actor_name": original,
    }


def _ref(ctx: CommandContext, voucher_id: uuid.UUID | None) -> dict[str, Any] | None:
    if voucher_id is None:
        return None
    other = ctx.db.get(VoucherRow, {"company_id": ctx.require_workspace().id, "id": voucher_id})
    if other is None:
        return None
    return {"id": str(other.id), "doc_no": other.doc_no}


def _correction_of(ctx: CommandContext, row: VoucherRow) -> VoucherRow | None:
    stmt = select(VoucherRow).where(
        VoucherRow.company_id == row.company_id, VoucherRow.correction_of_voucher_id == row.id
    )
    return ctx.db.execute(stmt.limit(1)).scalars().first()


def _actions(ctx: CommandContext, row: VoucherRow) -> tuple[dict | None, list[dict[str, Any]]]:
    if row.status == messages.DRAFT:
        return {"verb": "post", "label": "過帳", "hint": None}, [
            {"verb": "update", "label": "修改草稿", "hint": None},
            {
                "verb": "void",
                "label": "作廢草稿",
                "hint": "作廢後這張草稿會留著紀錄（含原因），不會記任何帳。",
            },
        ]
    if (
        row.status != messages.POSTED
        or row.kind == messages.REVERSAL
        or row.reversed_by_voucher_id is not None
    ):
        return None, []
    if row.kind in (messages.VAT_SETTLEMENT, messages.CLOSING):
        # 營業稅結轉傳票只能由重新開啟營業稅期沖回、結帳傳票只能由重新開啟年度沖回（warnings 說明）
        return None, []
    if row.kind == messages.OPENING:
        # 開帳傳票只能在開帳日整張沖回，不能調整；沖回後到「期初餘額」修改再重新過帳
        slash = messages.slash_date(row.voucher_date)
        return None, [
            {
                "verb": "reverse",
                "label": "沖回",
                "hint": (
                    f"開帳傳票只能在開帳日（{slash}）整張沖回；沖回後期初餘額恢復成可以修改，"
                    "改好再到『期初餘額』重新過帳。開帳月已經結帳時不能沖回。"
                ),
                # 沖回日期固定是開帳日：前端不讓使用者選日期（Task 5 M7）
                "fixed_date": row.voucher_date.isoformat(),
            }
        ]
    when = corrections.default_date(ctx.db, row)
    slash = messages.slash_date(when)
    if when == row.voucher_date:
        reverse_hint = (
            f"沖回傳票的日期預設和原傳票相同（{slash}），借貸對調後把這張傳票的金額全部抵銷；"
            "也可以另選一個還沒結帳的日期。"
        )
        adjust_date = f"新傳票的日期和原傳票相同（{slash}）。"
    else:
        month = messages.month_label(row.period)
        reverse_hint = (
            f"{month}已經結帳，沖回傳票會記在第一個還沒結帳的月份（{slash}）；"
            "也可以另選一個還沒結帳的日期。"
        )
        adjust_date = f"{month}已經結帳，新傳票記在 {slash}。"
    adjust_hint = (
        "送出後系統會一次產生兩張傳票：沖回這張傳票，以及照修改後內容開的更正傳票，"
        f"三張互相連結，原因會留在原傳票上。{adjust_date}"
    )
    out: list[dict[str, Any]] = []
    if row.kind == messages.AUTO:
        links = corrections.source_links(row)
        where = links[0]["label"] if links else "原始單據"
        adjust_hint += (
            f"這張是自動傳票，只能改科目與往來對象；金額要改請到{where} 作廢或開反向單據。"
        )
    else:
        out.append({"verb": "reverse", "label": "沖回", "hint": reverse_hint})
    # 已有沖帳的傳票不能調整（corrections.adjust 會 409 adjust_has_matches）：不提供這個動作，
    # 改在 warnings 說明（voucher_out）
    if not corrections.matched_items(ctx.db, row):
        out.append({"verb": "adjust", "label": "調整", "hint": adjust_hint})
    return None, out


def _adjust_warning(ctx: CommandContext, row: VoucherRow) -> list[dict[str, str]]:
    """已過帳、還沒沖回、不是沖回或開帳傳票，卻因為有沖帳而不能調整時的提醒；營業稅結轉傳票
    說明要到營業稅期重新開啟。"""
    if (
        row.status == messages.POSTED
        and row.kind == messages.VAT_SETTLEMENT
        and row.reversed_by_voucher_id is None
    ):
        return [
            {"code": corrections.VAT_SETTLEMENT_LOCKED, "label": corrections.VAT_SETTLEMENT_TEXT}
        ]
    if (
        row.status == messages.POSTED
        and row.kind == messages.CLOSING
        and row.reversed_by_voucher_id is None
    ):
        return [{"code": corrections.CLOSING_LOCKED, "label": corrections.CLOSING_TEXT}]
    if (
        row.status != messages.POSTED
        or row.kind in (messages.REVERSAL, messages.OPENING)
        or row.reversed_by_voucher_id is not None
        or not corrections.matched_items(ctx.db, row)
    ):
        return []
    return [{"code": corrections.ADJUST_HAS_MATCHES, "label": corrections.adjust_blocked_text(row)}]


def voucher_out(ctx: CommandContext, row: VoucherRow) -> dict[str, Any]:
    company_id = row.company_id
    lines = service.lines_of(ctx.db, company_id, row.id)
    accounts = {
        a.id: a
        for a in ctx.db.execute(
            select(AccountRow).where(
                AccountRow.company_id == company_id,
                AccountRow.id.in_({line.account_id for line in lines}),  # type: ignore[attr-defined]
            )
        ).scalars()
    }
    parties = display.party_names(
        ctx.db,
        company_id,
        {(line.party_kind, line.party_id) for line in lines if line.party_kind and line.party_id},
    )
    reversal = (
        ctx.db.get(VoucherRow, {"company_id": company_id, "id": row.reversed_by_voucher_id})
        if row.reversed_by_voucher_id is not None
        else None
    )
    corrected = _correction_of(ctx, row) if reversal is not None else None
    names = _names(
        ctx,
        {
            row.prepared_by_account_id,
            row.on_behalf_of_account_id,
            row.original_actor_account_id,
            row.posted_by,
            row.reviewed_by,
            reversal.prepared_by_account_id if reversal is not None else None,
            reversal.on_behalf_of_account_id if reversal is not None else None,
        },
    )
    adjusted = None
    if reversal is not None and corrected is not None:
        adjusted = {
            "at": _iso(reversal.created_at),
            "by_name": _prepared_by(reversal, names)["name"],
            "reason": reversal.reason or "",
        }
    next_action, secondary = _actions(ctx, row)
    data = summary_out(row, sum(line.debit for line in lines))
    data["warnings"] = data["warnings"] + _adjust_warning(ctx, row)
    data.update(
        {
            "lines": [
                {
                    "seq": line.seq,
                    "account": {
                        "id": str(line.account_id),
                        "code": accounts[line.account_id].code,
                        "name": accounts[line.account_id].name,
                        "explanation": accounts[line.account_id].explanation,
                    },
                    "debit": line.debit,
                    "credit": line.credit,
                    "party": (
                        {
                            "kind": line.party_kind,
                            "id": str(line.party_id),
                            "name": parties.get((line.party_kind, line.party_id), ""),
                        }
                        if line.party_kind and line.party_id
                        else None
                    ),
                    "memo": line.memo,
                    "invoice_no": line.invoice_no,
                    "due_date": line.due_date.isoformat() if line.due_date else None,
                }
                for line in lines
            ],
            "money_flow": display.money_flow(ctx.db, company_id, row),
            "attachments": attachments.of_owner(ctx.db, company_id, "voucher", row.id),
            "prepared_by": _prepared_by(row, names),
            "prepared_at": _iso(row.created_at),
            "posted_by_name": names.get(row.posted_by) if row.posted_by else None,
            "posted_at": _iso(row.posted_at),
            "reviewed_by_name": names.get(row.reviewed_by) if row.reviewed_by else None,
            "reviewed_at": _iso(row.reviewed_at),
            "reverses": _ref(ctx, row.reverses_voucher_id),
            "reversed_by": _ref(ctx, row.reversed_by_voucher_id),
            "correction_of": _ref(ctx, row.correction_of_voucher_id),
            "adjusted": adjusted,
            "reason": row.reason,
            "source_kind": row.source_kind,
            "source_link": (
                {
                    "kind": row.source_doc_kind,
                    "id": str(row.source_doc_id),
                    "doc_no": row.source_doc_no,
                }
                if row.source_doc_kind is not None and row.source_doc_id is not None
                else None
            ),
            "reviewer_firm_id": str(row.reviewer_firm_id) if row.reviewer_firm_id else None,
            "row_version": row.row_version,
            "next_action": next_action,
            "secondary_actions": secondary,
        }
    )
    return data
