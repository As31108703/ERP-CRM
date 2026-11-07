"""報價單（`QT`／`sal_quote`，子專案 2 §5.8）。

- 表頭 `customer_id`（必填）、`deal_id?`、`valid_until?`、`payment_terms`、`price_includes_tax`
  （沒填依客戶交易資料）、`order_discount`（元）；同一報價系列以 `series_id` 串起，`revision`
  從 1 起；
- 狀態 `draft → sent → accepted|declined`，另有 `superseded`（已另存新版）與 `voided`；
  讀取時過了 `valid_until` 的 `sent` 顯示為 `expired`（不寫入），接受時 409 `quote_expired`；
- `revise`：由 `sent` 的報價產生下一版草稿（單號為第一版單號加 `-R{revision}`），舊版改為
  `superseded`，回傳新版 id；
- `accept`：所屬商機改為 `won`；同一商機的報價全部被拒絕或過期（且商機尚未成交或失敗）時，
  報價與商機的輸出帶 `suggest_deal_lost: true`（只提示，不改商機）；
- `to_order`：只能從 `accepted` 轉，建立訂單草稿（帶入明細與價格），記下 `order_id`，回傳訂單 id；
- 作廢：草稿、已送出、已接受（尚未轉訂單）、已拒絕都可以作廢（只改狀態）。
"""

import uuid
from typing import Any

from sqlalchemy import func, select

from src.core.problem import Problem
from src.modules.crm import router as crm_router
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import QuoteLineRow, QuoteRow, SalesOrderRow
from src.platform import audit
from src.platform.context import CommandContext

KIND = "sal_quote"
PREFIX = "sales_quote"
SENT = "sent"
ACCEPTED = "accepted"
DECLINED = "declined"
SUPERSEDED = "superseded"
EXPIRED = "expired"
WON = "won"
LOST = "lost"
VOIDABLE = (docs.DRAFT, SENT, ACCEPTED, DECLINED)
STATUS_LABELS = {
    SENT: "已送出",
    ACCEPTED: "客戶已接受",
    DECLINED: "客戶已拒絕",
    SUPERSEDED: "已有新版",
    EXPIRED: "已過期",
}
BODY_KEYS = {
    "doc_date",
    "notes",
    "customer_id",
    "deal_id",
    "valid_until",
    "payment_terms",
    "price_includes_tax",
    "order_discount",
    "lines",
}

docs.register_doc_table(
    KIND,
    QuoteRow,
    code="QT",
    label="報價單",
    action_prefix=PREFIX,
    status_labels=STATUS_LABELS,
    # 報價不寫庫存與會計：不鎖開帳日、不計入月底草稿
    posting=False,
)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "customer_id",
        "deal_id",
        "valid_until",
        "payment_terms",
        "price_includes_tax",
        "order_discount",
        "order_id",
        "void_reason",
    ),
)


# --- 狀態 -------------------------------------------------------------------------------


def is_expired(ctx: CommandContext, doc: QuoteRow) -> bool:
    return doc.status == SENT and doc.valid_until is not None and doc.valid_until < dl.today(ctx)


def shown_status(ctx: CommandContext, doc: QuoteRow) -> str:
    return EXPIRED if is_expired(ctx, doc) else doc.status


def _require(ctx: CommandContext, doc: QuoteRow, *allowed: str, verb: str) -> None:
    status = shown_status(ctx, doc)
    if status not in allowed:
        label = STATUS_LABELS.get(status) or docs.status_label(doc)
        raise Problem(
            409,
            "doc_status",
            f"這張報價單目前是『{label}』，不能{verb}",
            detail={"status": status},
        )


def _expired() -> Problem:
    return Problem(
        409,
        "quote_expired",
        "這張報價已經過了有效期限，不能接受。請「另存新版」並延長有效期限，再請客戶確認",
    )


# --- 商機 -------------------------------------------------------------------------------


def deal_suggestions(ctx: CommandContext, deals: list[CrmRecordRow]) -> dict[uuid.UUID, bool]:
    """商機 → 是否提示改為失敗：尚未成交或失敗，且有效的報價（不含作廢與已有新版）全部被拒絕
    或已過期。"""
    open_deals = {d.id for d in deals if d.status not in (WON, LOST)}
    out = {d.id: False for d in deals}
    if not open_deals:
        return out
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        select(QuoteRow)
        .where(QuoteRow.workspace_id == company.id, QuoteRow.deal_id.in_(open_deals))
        .where(QuoteRow.status.not_in([docs.VOIDED, SUPERSEDED]))
    ).scalars()
    seen: dict[uuid.UUID, bool] = {}
    for q in rows:
        dead = shown_status(ctx, q) in (DECLINED, EXPIRED)
        seen[q.deal_id] = seen.get(q.deal_id, True) and dead  # type: ignore[index]
    out.update(seen)
    return out


def _deal_extra(ctx: CommandContext, rows: list[CrmRecordRow]) -> dict[uuid.UUID, dict[str, Any]]:
    flags = deal_suggestions(ctx, rows)
    return {rid: {"suggest_deal_lost": flag} for rid, flag in flags.items()}


crm_router.register_record_extra("deals", _deal_extra)


def _deal_row(ctx: CommandContext, deal_id: uuid.UUID | None) -> CrmRecordRow | None:
    if deal_id is None:
        return None
    return ctx.db.get(CrmRecordRow, {"workspace_id": ctx.require_workspace().id, "id": deal_id})


def _mark_won(ctx: CommandContext, deal_id: uuid.UUID | None) -> None:
    """報價被接受：商機改為成交（版本 +1）。原本是失敗的商機一併清掉失單原因（成交的商機沒有
    失單原因）。另寫一筆以商機為目標的稽核紀錄（事件同本命令），商機的歷程看得到這次變更。"""
    deal = _deal_row(ctx, deal_id)
    if deal is None or deal.status == WON:
        return
    changes: dict[str, Any] = {"status": {"from": deal.status, "to": WON}}
    if deal.lost_reason is not None:
        changes["lost_reason"] = {"from": deal.lost_reason, "to": None}
        deal.lost_reason = None
    deal.status = WON
    deal.row_version += 1
    deal.updated_at = ctx.now
    ctx.db.add(deal)
    ctx.db.flush()
    audit.record(ctx, f"{PREFIX}.accept", "deal", str(deal.id), changes)


# --- 命令 -------------------------------------------------------------------------------


def _save_lines(ctx: CommandContext, doc: QuoteRow, rows: list[QuoteLineRow]) -> None:
    sl.apply_rules(ctx, doc, rows, price_includes_tax=doc.price_includes_tax)  # type: ignore[arg-type]
    sl.totals(doc, rows)  # type: ignore[arg-type]  # 折扣不合法時 422
    docs.replace_lines(ctx, QuoteLineRow, doc, rows)


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    customer = sl.customer(ctx, body.get("customer_id"), required=True)
    assert customer is not None
    profile = sl.profile_of(ctx, customer.id)
    deal = sl.deal(ctx, body.get("deal_id"))
    rows = sl.parse_lines(ctx, body, QuoteLineRow)
    doc = docs.new_doc(
        ctx,
        QuoteRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        customer_id=customer.id,
        deal_id=deal.id if deal is not None else None,
        valid_until=dl.optional_date(body.get("valid_until"), "有效期限"),
        payment_terms=sl.payment_terms(body.get("payment_terms"), profile),
        price_includes_tax=sl.price_includes_tax(body, profile),
        order_discount=sl.order_discount(body.get("order_discount")),
        series_id=uuid.uuid4(),
        revision=1,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    _save_lines(ctx, doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, QuoteRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "customer_id" in body:
        customer = sl.customer(ctx, body.get("customer_id"), required=True)
        assert customer is not None
        doc.customer_id = customer.id
    if "deal_id" in body:
        deal = sl.deal(ctx, body.get("deal_id"))
        doc.deal_id = deal.id if deal is not None else None
    if "valid_until" in body:
        doc.valid_until = dl.optional_date(body.get("valid_until"), "有效期限")
    profile = sl.profile_of(ctx, doc.customer_id)
    if "payment_terms" in body:
        doc.payment_terms = sl.payment_terms(body.get("payment_terms"), profile)
    if body.get("price_includes_tax") is not None:
        doc.price_includes_tax = sl.price_includes_tax(body, profile)
    if "order_discount" in body:
        doc.order_discount = sl.order_discount(body.get("order_discount"))
    if "lines" in body:
        _save_lines(ctx, doc, sl.parse_lines(ctx, body, QuoteLineRow))
    else:
        sl.totals(doc, dl.lines_of(ctx, QuoteLineRow, doc))  # type: ignore[arg-type]
    docs.touch(ctx, doc)
    return str(doc.id)


def _load(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> QuoteRow:
    dl.only_keys(body, set())
    return docs.load(ctx, QuoteRow, doc_id, expect_version=version)


def send(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = _load(ctx, body, doc_id, version)
    _require(ctx, doc, docs.DRAFT, verb="送出")
    date_guard.check(ctx, doc.doc_date, KIND)
    doc.status = SENT
    doc.posted_at = ctx.now
    doc.posted_by = docs._account_id(ctx)
    docs.touch(ctx, doc)
    return str(doc.id)


def accept(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = _load(ctx, body, doc_id, version)
    if is_expired(ctx, doc):
        raise _expired()
    _require(ctx, doc, SENT, verb="接受")
    doc.status = ACCEPTED
    docs.touch(ctx, doc)
    _mark_won(ctx, doc.deal_id)
    return str(doc.id)


def decline(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = _load(ctx, body, doc_id, version)
    _require(ctx, doc, SENT, EXPIRED, verb="改為客戶拒絕")
    doc.status = DECLINED
    docs.touch(ctx, doc)
    return str(doc.id)


def _series_root_no(ctx: CommandContext, doc: QuoteRow) -> str:
    first = ctx.db.execute(
        select(QuoteRow.doc_no).where(
            QuoteRow.workspace_id == doc.workspace_id,
            QuoteRow.series_id == doc.series_id,
            QuoteRow.revision == 1,
        )
    ).scalar_one_or_none()
    return first or doc.doc_no


def revise(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = _load(ctx, body, doc_id, version)
    _require(ctx, doc, SENT, EXPIRED, verb="另存新版")
    revision = (
        ctx.db.execute(
            select(func.max(QuoteRow.revision)).where(
                QuoteRow.workspace_id == doc.workspace_id, QuoteRow.series_id == doc.series_id
            )
        ).scalar_one()
        + 1
    )
    doc_date = dl.doc_date(ctx, None, KIND)
    new = QuoteRow(
        workspace_id=doc.workspace_id,
        doc_no=f"{_series_root_no(ctx, doc)}-R{revision}",
        doc_date=doc_date,
        status=docs.DRAFT,
        notes=doc.notes,
        source_kind=KIND,
        source_id=doc.id,
        created_by=docs._account_id(ctx),
        created_at=ctx.now,
        updated_at=ctx.now,
        customer_id=doc.customer_id,
        deal_id=doc.deal_id,
        valid_until=doc.valid_until,
        payment_terms=doc.payment_terms,
        price_includes_tax=doc.price_includes_tax,
        order_discount=doc.order_discount,
        series_id=doc.series_id,
        revision=revision,
    )
    ctx.db.add(new)
    ctx.db.flush()
    rows = sl.copy_lines(dl.lines_of(ctx, QuoteLineRow, doc), QuoteLineRow)  # type: ignore[arg-type]
    docs.replace_lines(ctx, QuoteLineRow, new, rows)
    doc.status = SUPERSEDED
    docs.touch(ctx, doc)
    return str(new.id)


def _live_order(ctx: CommandContext, doc: QuoteRow) -> SalesOrderRow | None:
    if doc.order_id is None:
        return None
    order = ctx.db.get(SalesOrderRow, {"workspace_id": doc.workspace_id, "id": doc.order_id})
    return order if order is not None and order.status != docs.VOIDED else None


def _blockers(ctx: CommandContext, doc: QuoteRow) -> list[docs.VoidBlocker]:
    if _live_order(ctx, doc) is not None:
        return [docs.VoidBlocker("這張報價已轉成訂單，要取消請作廢訂單")]
    return []


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, QuoteRow, doc_id, expect_version=version)
    docs.require_status(doc, *VOIDABLE, verb="作廢")
    docs.ensure_voidable(_blockers(ctx, doc))
    docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


def source_for_order(ctx: CommandContext, quote_id: object) -> QuoteRow:
    """轉訂單的來源報價：公司範圍內（別家公司的 404 doc_missing）、已接受且尚未轉出。"""
    doc = docs.load(ctx, QuoteRow, quote_id)
    _require(ctx, doc, ACCEPTED, verb="轉訂單")
    if _live_order(ctx, doc) is not None:
        raise Problem(409, "doc_status", "這張報價已經轉成訂單", detail={"status": doc.status})
    return doc


def quote_lines(ctx: CommandContext, doc: QuoteRow) -> list[QuoteLineRow]:
    return dl.lines_of(ctx, QuoteLineRow, doc)


def mark_ordered(ctx: CommandContext, doc: QuoteRow, order_id: uuid.UUID) -> None:
    doc.order_id = order_id
    docs.touch(ctx, doc)


def to_order(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    from src.modules.erp.sales import orders

    dl.only_keys(body, {"doc_date", "warehouse_id", "delivery_date"})
    docs.load(ctx, QuoteRow, doc_id, expect_version=version)
    order_id = orders.create(ctx, {**body, "source_kind": KIND, "source_id": doc_id})
    return order_id


# --- 輸出 -------------------------------------------------------------------------------


def _next_action(ctx: CommandContext, doc: QuoteRow) -> dict[str, str] | None:
    status = shown_status(ctx, doc)
    if status == docs.DRAFT:
        return {"verb": "send", "label": "送出報價單"}
    if status == SENT:
        return {"verb": "accept", "label": "客戶接受"}
    if status == EXPIRED:
        return {"verb": "revise", "label": "另存新版"}
    if status == ACCEPTED and _live_order(ctx, doc) is None:
        return {"verb": "to_order", "label": "轉訂單"}
    return None


def _flow(ctx: CommandContext, doc: QuoteRow) -> list[dict[str, Any]]:
    order = _live_order(ctx, doc)
    return [
        {
            "kind": KIND,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": "報價",
            "state": "pending" if doc.status == docs.DRAFT else "done",
            "progress": None,
        },
        {
            "kind": "sal_order",
            "id": str(order.id) if order is not None else None,
            "doc_no": order.doc_no if order is not None else None,
            "label": "訂單",
            "state": "done" if order is not None else "pending",
            "progress": None,
        },
    ]


def out(ctx: CommandContext, doc: QuoteRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, QuoteLineRow, doc)
    t = sl.totals(doc, rows)  # type: ignore[arg-type]
    status = shown_status(ctx, doc)
    data = docs.header_out(
        doc,
        lines=sl.lines_out(ctx, rows, t),  # type: ignore[arg-type]
        flow=_flow(ctx, doc),
        void=docs.void_out(_blockers(ctx, doc), allowed_status=doc.status in VOIDABLE),
        next_action=_next_action(ctx, doc),
    )
    data["status"] = status
    if status not in (docs.DRAFT, docs.POSTED, docs.VOIDED):
        data["status_label"] = STATUS_LABELS.get(status, status)
    deal = _deal_row(ctx, doc.deal_id)
    names = sl.customer_names(ctx, {doc.customer_id})
    data |= {
        "customer_id": str(doc.customer_id),
        "customer_name": names.get(doc.customer_id),
        "deal_id": str(doc.deal_id) if doc.deal_id else None,
        "deal_row_version": deal.row_version if deal is not None else None,
        "suggest_deal_lost": deal_suggestions(ctx, [deal]).get(deal.id, False) if deal else False,
        "valid_until": doc.valid_until.isoformat() if doc.valid_until else None,
        "payment_terms": doc.payment_terms,
        "price_includes_tax": doc.price_includes_tax,
        "order_discount": doc.order_discount,
        "series_id": str(doc.series_id),
        "revision": doc.revision,
        "order_id": str(doc.order_id) if doc.order_id else None,
        "secondary_actions": (
            [{"verb": "decline", "label": "客戶拒絕"}] if status in (SENT, EXPIRED) else []
        ),
        **sl.money_out(t),
    }
    return data


def summary(ctx: CommandContext, doc: QuoteRow) -> dict[str, Any]:
    t = sl.totals(doc, dl.lines_of(ctx, QuoteLineRow, doc))  # type: ignore[arg-type]
    names = sl.customer_names(ctx, {doc.customer_id})
    return sl.summary(doc, names.get(doc.customer_id), t, shown_status(ctx, doc))
