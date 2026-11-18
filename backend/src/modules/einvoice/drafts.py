"""通路彙總發票草稿與平台加值中心提醒（細部設計 §5.8、§5.9 第 1 點；Task 7）。

子專案 3 的通路結算單據寫入 `platform_periodic` 發票請求（`source_kind = "channel_settlement"`，
內容見 `accounting.recon.channel_settlement.content`）：

- `accept`（處理器在子專案 3 命令的同一個交易內呼叫；以請求 id 冪等：已有草稿或提醒時不再建立）：
  - `invoice_split` 中 `issue_via == "platform_value_center"`、金額大於 0 的項目各建一筆
    `einvoice_platform_reminder`（`open`），請使用者到平台的加值中心開立，開完以外部發票登錄
    （Task 10）收進來。
  - `content.lines`（只有 `issue_via == "system"` 的項目）建立 B2B 發票**草稿**（`status =
    "draft"`），不排入送出：買方統編取 `content.buyer_tax_id`（蝦皮有，其他平台待查證為 null）；
    明細依裁定 R-6 讀子專案 3 的形狀 `{description, qty, tax_type, amount, net, tax}`：B2B 明細
    金額是未稅，所以每列金額取 `net`（數量 1、單價＝金額），負數列依裁定 R-12 併入同稅別的列；
    發票的未稅與稅額取請求的 `net`、`tax`；備註預設「對帳號碼 {statement_key}」。全部都是平台
    加值中心的項目（`lines` 是空的）或金額不是正數時不建草稿。
- `issue(ctx, inv, body)`（`einvoice.draft.issue`「確認開立彙總發票」）：只限 `draft`（否則 409
  `invoice_status`）；沒有統編 → 422 `draft_buyer_required`；統編檢查碼不對 → 422
  `buyer_tax_id_invalid`；設定不是 `live` → 409 `einvoice_not_live`；有統編的發票要有買方名稱與
  地址或 Email（`b2b_delivery_missing`，與組發票時同一個規則）；草稿建立時就有的問題（例如負數
  明細）→ 422 那個代碼；撥款資料已更新、草稿可以更新時 → 409 `settlement_outdated`（先更新）。
  通過後 `queued` 並排入（使用者明確確認，`auto_issue` 暫停不影響）。
- `refresh(ctx, inv)`（`einvoice.draft.refresh`「依最新撥款資料更新彙總發票草稿」，裁定 R-34）：
  只限 `draft`；以子專案 3 的 `channel_settlement.newer_statement` 找到這個月最新確認入帳、而且
  結算單據需要更正的月結對帳單（沒有 → 409 `draft_up_to_date`），經子專案 3 的
  `channel_settlement.refresh` 更新結算單據並取得新的內容，重建草稿的明細與金額（備註仍是預設值
  時改成新的對帳號碼）。發票請求只能新增、不改；依哪一版撥款資料重建記在結算單據的
  `payout_statement_id`（子專案 3 的資料列本身的欄位）與這個命令的稽核紀錄
  （`refreshed_from_statement_id`），沒有另外加欄位。提醒以（項目名稱, 同名序號）決定 id：
  同一個項目改成新的金額、新的項目新增；新版沒有的項目金額改成 0（「沒有要開的」，清單不列出），
  已登錄的提醒不動。
  草稿已經開出後要更正，改用折讓或作廢。
- `rebuild(ctx, request_id)`（`einvoice.draft.rebuild`「重建彙總發票草稿」，Task 13 c1）：這個月的
  彙總發票已作廢、草稿已撤回，或整筆都是平台加值中心開立（沒有草稿）時，`refresh` 無從套用。
  這個命令以目前的結算單據重建：有更新的月結對帳單時先經 `channel_settlement.refresh` 更新結算
  單據（同 `refresh`），沒有時用結算單據現在的內容；再建一張新的草稿（`build_from_content`，同
  `accept`）並更新平台加值中心的提醒（同 `refresh`）。這個月還有有效的發票或草稿 → 409
  `invoice_status`（改用 `refresh` 或折讓）；沒有作廢的發票、撥款資料也沒有更新 → 409
  `draft_up_to_date`；新內容沒有要由系統開的金額時只更新提醒，並把請求標為 `done`（沒有號碼；
  RR-M2，需要處理清單不再列「已作廢」）。請求的內容不改（只能新增，只有狀態可以更新）；狀態是
  `done` 而沒有號碼的請求，撥款資料再更新時仍可重建。
- `reminders(db, company_id, status)`：`GET /platform-reminders` 的資料，`text` 為「請到{平台}加值
  中心開立『{label}』{amount:,} 元的發票給{平台}，開完後在這裡登錄號碼」（平台名稱見
  `platforms`）。

彙總發票開出後，回呼子專案 2 的 `sales.invoice_issued` 記下請求的號碼與日期（子專案 3 的營業稅
差異說明以它判斷「已開給平台」）。
"""

import uuid
from typing import Any

from sqlmodel import Session, select

from src.core.problem import Problem
from src.modules.company import tax_id as tax_ids
from src.modules.einvoice import issuing
from src.modules.einvoice.entity import (
    LIVE,
    EinvoiceLineRow,
    EinvoicePlatformReminderRow,
    EinvoiceRow,
    EinvoiceSettingRow,
)
from src.modules.einvoice.periods import store_deadline
from src.modules.einvoice.platforms import platform_name
from src.modules.einvoice.request_mapping import (
    MSG_TAX_ID,
    b2b_delivery_problem,
    build_from_content,
    source_of,
)
from src.modules.erp.invoice_hooks import AcceptResult
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import audit
from src.platform.context import CommandContext

KIND = "platform_periodic"
REBUILD_ACTION = "einvoice.draft.rebuild"
SYSTEM = "system"
VALUE_CENTER = "platform_value_center"
DRAFT_REMARK = "對帳號碼 {statement_key}"
REMINDER_TEXT = (
    "請到{platform}加值中心開立『{label}』{amount:,} 元的發票給{platform}，開完後在這裡登錄號碼"
)
NOT_LIVE = "einvoice_not_live"
MSG_NOT_LIVE = "電子發票還沒啟用，請先完成『電子發票設定』"
MSG_BUYER_REQUIRED = "請填入要開給的平台統一編號"
MSG_NOT_DRAFT = "這張發票不是待確認的彙總發票草稿"
MSG_UP_TO_DATE = "這張彙總發票草稿已經是依最新確認的撥款資料產生的，不需要更新"
MSG_NO_SETTLEMENT = "找不到這張草稿的通路結算單據"
ISSUE_KEYS = frozenset({"buyer_tax_id", "buyer_name", "buyer_email", "buyer_address", "remark"})
TEXT_MAX = {"buyer_name": 100, "buyer_email": 100, "buyer_address": 200, "remark": 200}
TEXT_LABELS = {
    "buyer_name": "買方名稱",
    "buyer_email": "買方 Email",
    "buyer_address": "買方地址",
    "remark": "備註",
}
NOTE_NOTHING = "nothing_to_issue"
# 提醒 id 的命名空間（uuid5；固定值，改了會找不到舊提醒）
REMINDER_NAMESPACE = uuid.UUID("6f1d3c52-8a0e-4c47-9a53-2f4e6b1d7c90")
MSG_OUTDATED = "撥款資料已經更新，請先按「依最新撥款資料更新」再確認開立"
MSG_NO_REQUEST = "找不到這個月的通路彙總發票請求"
MSG_REBUILD_LIVE = "這個月已經有有效的彙總發票或草稿，請改用「依最新撥款資料更新」或折讓"
MSG_REBUILD_NOTHING = "這個月的彙總發票沒有作廢，撥款資料也沒有更新，不需要重建"
_GONE = ("voided", "withdrawn", "cancelled")


def not_live() -> Problem:
    return Problem(409, NOT_LIVE, MSG_NOT_LIVE)


def invoice_status(message: str) -> Problem:
    return Problem(409, "invoice_status", message)


def text_field(body: dict[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > TEXT_MAX[key]:
        raise Problem(422, "payload_invalid", f"{TEXT_LABELS[key]}的格式不正確")
    return value.strip() or None


# --- 接手請求 -----------------------------------------------------------------------------


def _draft_content(content: dict[str, Any]) -> dict[str, Any]:
    """子專案 3 的內容 → 組發票用的內容：B2B 明細金額是未稅，所以每列金額取 `net`（裁定 R-6）。"""
    lines = [
        {
            "description": line.get("description"),
            "qty": "1",
            "tax_type": line.get("tax_type") or "taxable",
            "amount": int(line["net"]),
        }
        for line in content.get("lines") or []
    ]
    return {**content, "lines": lines, "deposit_applied": []}


def _value_center_items(content: dict[str, Any]) -> list[tuple[str, int, int]]:
    """平台加值中心的項目：（項目名稱, 金額, 同名項目中的第幾個）。同名的項目各自一筆提醒
    （修正回合 1 M-3），以名稱加序號當穩定的鍵。"""
    out: list[tuple[str, int, int]] = []
    seen: dict[str, int] = {}
    for split in content.get("invoice_split") or []:
        if split.get("issue_via") == VALUE_CENTER:
            label = str(split["label"])
            ordinal = seen.get(label, 0)
            seen[label] = ordinal + 1
            out.append((label, int(split["amount"]), ordinal))
    return out


def reminder_id(request_id: int, label: str, ordinal: int) -> uuid.UUID:
    """提醒的 id 由（請求, 項目名稱, 同名序號）決定：更新草稿時找得到同一個項目的提醒。"""
    return uuid.uuid5(REMINDER_NAMESPACE, f"{request_id}:{ordinal}:{label}")


def _reminder(request_id: int, company_id: uuid.UUID, item: tuple[str, int, int], now: Any) -> Any:
    label, amount, ordinal = item
    return EinvoicePlatformReminderRow(
        id=reminder_id(request_id, label, ordinal),
        company_id=company_id,
        request_id=request_id,
        label=label,
        amount=amount,
        status="open",
        created_at=now,
    )


def _accepted(ctx: CommandContext, request_id: int) -> bool:
    company_id = ctx.require_workspace().id
    invoice = ctx.db.execute(
        select(EinvoiceRow.id)
        .where(EinvoiceRow.company_id == company_id, EinvoiceRow.request_id == request_id)
        .limit(1)
    ).first()
    if invoice is not None:
        return True
    reminder = ctx.db.execute(
        select(EinvoicePlatformReminderRow.id)
        .where(
            EinvoicePlatformReminderRow.company_id == company_id,
            EinvoicePlatformReminderRow.request_id == request_id,
        )
        .limit(1)
    ).first()
    return reminder is not None


def _write_lines(ctx: CommandContext, inv: EinvoiceRow, lines: list[EinvoiceLineRow]) -> None:
    # 發票列已寫入並由本交易持有（明細的 trigger 以 FOR SHARE 讀它），再寫明細
    for line in lines:
        line.invoice_id = inv.id
        ctx.db.add(line)
    ctx.db.flush()


def accept(
    ctx: CommandContext, request: InvoiceRequestRow, setting: EinvoiceSettingRow
) -> AcceptResult:
    if _accepted(ctx, request.id):
        return AcceptResult(True)
    content = request.content
    for item in _value_center_items(content):
        if item[1] > 0:
            ctx.db.add(_reminder(request.id, request.company_id, item, ctx.now))
    ctx.db.flush()
    if not content.get("lines"):
        return AcceptResult(True, NOTE_NOTHING)
    built = build_from_content(
        ctx, _draft_content(content), setting, source_of(request), draft=True
    )
    if built is None:
        return AcceptResult(True, NOTE_NOTHING)
    invoice, lines = built
    if content.get("statement_key"):
        invoice.remark = DRAFT_REMARK.format(statement_key=content["statement_key"])
    ctx.db.add(invoice)
    ctx.db.flush()
    _write_lines(ctx, invoice, lines)
    return AcceptResult(True)


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


# --- 確認開立 -----------------------------------------------------------------------------


def _require_draft(inv: EinvoiceRow) -> None:
    if inv.status != "draft":
        raise invoice_status(MSG_NOT_DRAFT)


def issue(ctx: CommandContext, inv: EinvoiceRow, body: dict[str, Any]) -> None:
    """呼叫端已鎖住發票（見模組說明）。"""
    if not set(body) <= ISSUE_KEYS:
        raise Problem(422, "payload_invalid", "欄位不正確")
    _require_draft(inv)
    if refreshable(ctx, inv):
        # 撥款資料已經更新：先更新草稿，避免開出舊金額（修正回合 1 M-1）
        raise Problem(409, "settlement_outdated", MSG_OUTDATED)
    raw_tax_id = body.get("buyer_tax_id")
    if raw_tax_id is not None and not isinstance(raw_tax_id, str):
        raise Problem(422, "payload_invalid", "買方統編的格式不正確")
    tax_id = (raw_tax_id or "").strip() or inv.buyer_tax_id
    if not tax_id:
        raise Problem(422, "draft_buyer_required", MSG_BUYER_REQUIRED)
    try:
        tax_ids.validate(tax_id)
    except Problem:
        raise Problem(422, "buyer_tax_id_invalid", MSG_TAX_ID.format(tax_id=tax_id)) from None
    setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
    if setting is None or setting.status != LIVE:
        raise not_live()
    fields = {key: text_field(body, key) for key in TEXT_MAX if key in body}
    name = fields.get("buyer_name", inv.buyer_name)
    address = fields.get("buyer_address", inv.buyer_address)
    email = fields.get("buyer_email", inv.buyer_email)
    problem = b2b_delivery_problem(name=name, address=address, email=email, paper=False)
    if problem is not None:
        raise Problem(422, problem.code, problem.message)
    if inv.last_error_code is not None:
        # 草稿建立時就有的問題（例如負數明細）：要回到通路結算單據更正
        raise Problem(422, inv.last_error_code, inv.last_error_message or MSG_NOT_DRAFT)
    before = inv.status
    inv.buyer_tax_id = tax_id
    inv.buyer_name, inv.buyer_address, inv.buyer_email = name, address, email
    if "remark" in fields:
        inv.remark = fields["remark"]
    inv.status = "queued"
    inv.held_reason = None
    inv.store_deadline_at = store_deadline(ctx.now, "b2b")
    issuing.touch(ctx, inv)
    ctx.db.flush()
    issuing.enqueue_issue(ctx, inv)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={"status": {"from": before, "to": inv.status}, "buyer_tax_id": tax_id},
    )


# --- 依最新撥款資料更新草稿（裁定 R-34）-----------------------------------------------------


def _settlement(ctx: CommandContext, inv: EinvoiceRow) -> Any:
    from src.modules.erp.accounting.recon import channel_settlement

    if inv.request_kind != KIND or inv.source_id is None:
        return None
    return channel_settlement.get(ctx.db, inv.company_id, inv.source_id)


def refreshable(ctx: CommandContext, inv: EinvoiceRow) -> bool:
    """草稿的通路結算單據有更新的月結對帳單可以套用（明細的動作與提醒用）。"""
    from src.modules.erp.accounting.recon import channel_settlement

    if inv.status != "draft":
        return False
    row = _settlement(ctx, inv)
    return row is not None and channel_settlement.newer_statement(ctx.db, row) is not None


def refresh(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """呼叫端已鎖住發票（先鎖發票、再由子專案 3 鎖結算單據）。見模組說明。"""
    from src.modules.erp.accounting.recon import channel_settlement

    _require_draft(inv)
    row = _settlement(ctx, inv)
    if row is None:
        raise Problem(404, "doc_missing", MSG_NO_SETTLEMENT)
    statement = channel_settlement.newer_statement(ctx.db, row)
    if statement is None:
        raise Problem(409, "draft_up_to_date", MSG_UP_TO_DATE)
    old_key = row.statement_key
    old_total = inv.total_amount
    content = channel_settlement.refresh(ctx, row, statement)
    setting = ctx.db.get(EinvoiceSettingRow, inv.company_id)
    assert setting is not None
    request = ctx.db.get(InvoiceRequestRow, inv.request_id)
    assert request is not None
    built = build_from_content(
        ctx, _draft_content(content), setting, source_of(request), draft=True
    )
    old_lines = list(
        ctx.db.execute(
            select(EinvoiceLineRow).where(EinvoiceLineRow.invoice_id == inv.id)
        ).scalars()
    )
    for line in old_lines:
        ctx.db.delete(line)
    ctx.db.flush()
    if built is None:
        # 新版沒有要由系統開的金額：草稿撤回（不占號碼）
        inv.status = "withdrawn"
        new_lines: list[EinvoiceLineRow] = []
    else:
        new, new_lines = built
        for field in (
            "tax_type",
            "sales_amount",
            "zero_tax_sales_amount",
            "free_tax_sales_amount",
            "tax_amount",
            "total_amount",
            "taxable_net",
            "taxable_tax",
            "last_error_code",
            "last_error_message",
        ):
            setattr(inv, field, getattr(new, field))
    if inv.remark == DRAFT_REMARK.format(statement_key=old_key):
        inv.remark = DRAFT_REMARK.format(statement_key=statement.statement_key)
    issuing.touch(ctx, inv)
    ctx.db.flush()
    _write_lines(ctx, inv, new_lines)
    _refresh_reminders(ctx, inv, content)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=str(inv.id),
        changes={
            "total_amount": {"from": old_total, "to": inv.total_amount},
            "refreshed_from_statement_id": str(statement.id),
        },
    )


def _refresh_reminders(ctx: CommandContext, inv: EinvoiceRow, content: dict[str, Any]) -> None:
    assert inv.request_id is not None
    _update_reminders(ctx, inv.company_id, inv.request_id, content)


def _update_reminders(
    ctx: CommandContext, company_id: uuid.UUID, request_id: int, content: dict[str, Any]
) -> None:
    items = {
        reminder_id(request_id, label, ordinal): (label, amount, ordinal)
        for label, amount, ordinal in _value_center_items(content)
    }
    rows = list(
        ctx.db.execute(
            select(EinvoicePlatformReminderRow)
            .where(
                EinvoicePlatformReminderRow.company_id == company_id,
                EinvoicePlatformReminderRow.request_id == request_id,
            )
            .order_by(EinvoicePlatformReminderRow.id)  # type: ignore[arg-type]
            .with_for_update()
        ).scalars()
    )
    existing = {row.id for row in rows}
    for row in rows:
        if row.status != "open":
            continue
        item = items.get(row.id)
        row.amount = max(item[1], 0) if item is not None else 0
        ctx.db.add(row)
    for rid, item in items.items():
        if rid not in existing and item[1] > 0:
            ctx.db.add(_reminder(request_id, company_id, item, ctx.now))
    ctx.db.flush()


# --- 作廢或撤回後重建（Task 13 c1）--------------------------------------------------------


def rebuild(ctx: CommandContext, request_id: int) -> str:
    """見模組說明。回傳新草稿的 id；新內容沒有草稿時回傳請求 id。"""
    from src.modules.erp.accounting.recon import channel_settlement, payouts

    company_id = ctx.require_workspace().id
    request = ctx.db.execute(
        select(InvoiceRequestRow)
        .where(
            InvoiceRequestRow.company_id == company_id,
            InvoiceRequestRow.id == request_id,
            InvoiceRequestRow.kind == KIND,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if request is None or not (
        request.status == "accepted" or (request.status == "done" and request.invoice_no is None)
    ):
        raise Problem(404, "doc_missing", MSG_NO_REQUEST)
    invs = list(
        ctx.db.execute(
            select(EinvoiceRow)
            .where(EinvoiceRow.company_id == company_id, EinvoiceRow.request_id == request.id)
            .order_by(EinvoiceRow.created_at, EinvoiceRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    if any(inv.status not in _GONE for inv in invs):
        raise invoice_status(MSG_REBUILD_LIVE)
    settlement_id = _uuid(request.source_id)
    row = channel_settlement.get(ctx.db, company_id, settlement_id) if settlement_id else None
    if row is None:
        raise Problem(404, "doc_missing", MSG_NO_SETTLEMENT)
    statement = channel_settlement.newer_statement(ctx.db, row)
    voided = any(inv.status == "voided" for inv in invs)
    if statement is None and (not voided or request.status == "done"):
        raise Problem(409, "draft_up_to_date", MSG_REBUILD_NOTHING)
    setting = ctx.db.get(EinvoiceSettingRow, company_id)
    if setting is None:
        raise not_live()
    if statement is not None:
        content = channel_settlement.refresh(ctx, row, statement)
    else:
        channel = payouts.channel_of(ctx.db, company_id, row.channel_account_id)
        content = channel_settlement.content(ctx, channel, row.invoice_split, row.statement_key)
    _update_reminders(ctx, company_id, request.id, content)
    built = None
    if content.get("lines"):
        built = build_from_content(
            ctx, _draft_content(content), setting, source_of(request), draft=True
        )
    result = str(request.id)
    before = request.status
    if built is None:
        # 新內容全部由平台加值中心開立：這個請求不再需要系統開立（RR-M2），標為完成（沒有號碼）。
        # 之後撥款資料又更新時，需要處理清單仍會列出、可以再重建。
        request.status = "done"
        request.invoice_no = None
        request.invoice_date = None
        ctx.db.add(request)
        ctx.db.flush()
    else:
        invoice, lines = built
        if content.get("statement_key"):
            invoice.remark = DRAFT_REMARK.format(statement_key=content["statement_key"])
        ctx.db.add(invoice)
        ctx.db.flush()
        _write_lines(ctx, invoice, lines)
        result = str(invoice.id)
    audit.note(
        ctx,
        target_kind="einvoice",
        target_id=result,
        changes={
            "rebuilt_request_id": request.id,
            "total_amount": built[0].total_amount if built is not None else 0,
            "refreshed_from_statement_id": str(statement.id) if statement is not None else None,
            **(
                {"request_status": {"from": before, "to": request.status}}
                if before != request.status
                else {}
            ),
        },
    )
    return result


# --- 提醒清單 -----------------------------------------------------------------------------


def reminders(db: Session, company_id: uuid.UUID, status: str) -> list[dict[str, Any]]:
    rows = db.execute(
        select(EinvoicePlatformReminderRow, InvoiceRequestRow)
        .join(
            InvoiceRequestRow,
            InvoiceRequestRow.id == EinvoicePlatformReminderRow.request_id,  # type: ignore[arg-type]
        )
        .where(
            EinvoicePlatformReminderRow.company_id == company_id,
            EinvoicePlatformReminderRow.status == status,
            EinvoicePlatformReminderRow.amount > 0,
        )
        .order_by(EinvoicePlatformReminderRow.created_at, EinvoicePlatformReminderRow.id)  # type: ignore[arg-type]
    ).all()
    channel_ids = {
        cid
        for _r, request in rows
        if (cid := _uuid(request.content.get("channel_account_id"))) is not None
    }
    channels: dict[uuid.UUID, ChannelAccountRow] = {}
    if channel_ids:
        for channel in db.execute(
            select(ChannelAccountRow).where(
                ChannelAccountRow.company_id == company_id,
                ChannelAccountRow.id.in_(sorted(channel_ids, key=str)),  # type: ignore[attr-defined]
            )
        ).scalars():
            channels[channel.id] = channel
    out: list[dict[str, Any]] = []
    for row, request in rows:
        channel = channels.get(_uuid(request.content.get("channel_account_id")))  # type: ignore[arg-type]
        name = platform_name(
            channel.kind if channel else None, channel.display_name if channel else None
        )
        out.append(
            {
                "id": str(row.id),
                "label": row.label,
                "amount": row.amount,
                "status": row.status,
                "request_id": row.request_id,
                "source_doc_no": request.source_doc_no,
                "text": REMINDER_TEXT.format(platform=name, label=row.label, amount=row.amount),
            }
        )
    return out
