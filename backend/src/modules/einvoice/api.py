"""電子發票給其他子專案的唯讀介面（藍圖 #38；細部設計 §5.9 第 5 點）。

- `invoice_ref(db, company_id, invoice_id) -> InvoiceRef | None`（子專案 5 的 webhook 分派用）：
  號碼、開立日（臺灣日期）、含稅總額（元）與通路欄位（發票列上的，來自請求）。發票不存在、
  屬於別家公司（不拋錯、不洩漏）、或還沒有號碼時回 None；已作廢、已註銷的仍回傳。
  試開發票只在 `einvoice_trial`，永遠查不到。
- `status_for(db, company_id, request_id) -> InvoiceStatusView | None`：請求最新的發票（註銷重開
  後是新的那張）的狀態與白話；發票被暫停（`held_reason`）時優先顯示暫停原因。訂金已涵蓋整張
  出貨而不開發票的請求回 `status = "covered_by_deposit"`（裁定 R-20）。
- `by_source(db, company_id, source_kind, source_id)`：一張來源單據的所有發票狀態。
- `b2b_proof(db, settings, company_id, *, source_kind, source_id) -> (號碼, PDF) | None`
  （子專案 6 的訂閱費帳單）：來源單據最新一張已開立（或已存證）的 B2B 發票的證明聯
  （`pdf.render_b2b_proof`，與 `GET /einvoice/invoices/{id}/proof.pdf` 相同）；還沒開立、不是 B2B
  或屬於別家公司時 None。
- `responsibility(ctx, channel_account_id, at) -> Responsibility`（藍圖 #37，Task 9）：通路帳號在
  `at` 當時由誰開發票（規則見 `channel_modes`）；子專案 5 建立通路訂單前呼叫，結果填進子專案 2
  訂單的 `invoice_by`。通路帳號不屬於本公司 404 `record_missing`；公司沒有啟用電子發票模組時一律
  `merchant`（§5.8，裁定 T9-c8）；不帶時區的 `at` 視為臺灣時間。
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlmodel import Session, select

from src.config.settings import Settings
from src.modules.einvoice import channel_modes, pdf
from src.modules.einvoice.channel_modes import Responsibility
from src.modules.einvoice.entity import EinvoiceLineRow, EinvoiceRow, EinvoiceSettingRow
from src.modules.einvoice.periods import taipei_date
from src.modules.einvoice.request_mapping import invoice_amounts
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform.context import CommandContext, WorkspaceRow

STATUS_LABELS: dict[str, str] = {
    "queued": "等待送出",
    "issuing": "處理中",
    "issued": "已開立",
    "stored": "已存證",
    "rejected": "需要處理",
    "withdrawn": "已撤回",
    "void_pending": "作廢處理中",
    "voided": "已作廢",
    "cancel_pending": "註銷處理中",
    "cancelled": "已註銷",
    "draft": "待確認",
    "registered": "已登錄",
}
HELD_LABELS: dict[str, str] = {
    "not_live": "發票功能尚未啟用",
    "paused": "已暫停自動開立",
    "suspended": "電子發票已暫停",
}
COVERED = "covered_by_deposit"
COVERED_LABEL = "已由訂金發票開立"
# 還沒有號碼的狀態：invoice_ref 回 None
_UNNUMBERED = frozenset({"draft", "queued", "issuing", "rejected", "withdrawn"})
ISSUE_KINDS = ("sale", "deposit")


@dataclass(frozen=True)
class InvoiceRef:
    number: str
    issued_on: date
    total_amount: int
    channel_account_id: uuid.UUID | None
    channel_order_no: str | None


@dataclass
class InvoiceStatusView:
    invoice_id: uuid.UUID | None
    number: str | None
    status: str
    status_label: str
    issued_on: date | None


def invoice_ref(db: Session, company_id: uuid.UUID, invoice_id: uuid.UUID) -> InvoiceRef | None:
    inv = db.get(EinvoiceRow, invoice_id)
    if (
        inv is None
        or inv.company_id != company_id
        or inv.number is None
        or inv.issued_at is None
        or inv.status in _UNNUMBERED
    ):
        return None
    return InvoiceRef(
        number=inv.number,
        issued_on=taipei_date(inv.issued_at),
        total_amount=inv.total_amount,
        channel_account_id=inv.channel_account_id,
        channel_order_no=inv.channel_order_no,
    )


def status_label(inv: EinvoiceRow) -> str:
    if inv.status == "queued" and inv.held_reason in HELD_LABELS:
        return HELD_LABELS[inv.held_reason]
    return STATUS_LABELS.get(inv.status, inv.status)


def view_of(inv: EinvoiceRow) -> InvoiceStatusView:
    return InvoiceStatusView(
        invoice_id=inv.id,
        number=inv.number,
        status=inv.status,
        status_label=status_label(inv),
        issued_on=taipei_date(inv.issued_at) if inv.issued_at is not None else None,
    )


def covered(request: InvoiceRequestRow) -> bool:
    """請求已接手卻沒有發票：訂金已涵蓋整張出貨（裁定 R-20）。"""
    if request.kind not in ISSUE_KINDS or request.status not in ("accepted", "done"):
        return False
    content = request.content
    kind = "b2b" if content.get("buyer_tax_id") else "b2c"
    amounts = invoice_amounts(content, list(content.get("deposit_applied") or []), kind)
    return amounts.total_amount <= 0


def status_for(db: Session, company_id: uuid.UUID, request_id: int) -> InvoiceStatusView | None:
    inv = db.execute(
        select(EinvoiceRow)
        .where(EinvoiceRow.company_id == company_id, EinvoiceRow.request_id == request_id)
        .order_by(EinvoiceRow.created_at.desc(), EinvoiceRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    if inv is not None:
        return view_of(inv)
    request = db.get(InvoiceRequestRow, request_id)
    if request is not None and request.company_id == company_id and covered(request):
        return InvoiceStatusView(None, None, COVERED, COVERED_LABEL, None)
    return None


def by_source(
    db: Session, company_id: uuid.UUID, source_kind: str, source_id: uuid.UUID
) -> list[InvoiceStatusView]:
    """來源單據的每一筆開立請求的最新發票狀態，加上沒有請求的發票（依建立順序）。"""
    requests = db.execute(
        select(InvoiceRequestRow.id)
        .where(
            InvoiceRequestRow.company_id == company_id,
            InvoiceRequestRow.source_kind == source_kind,
            InvoiceRequestRow.source_id == source_id,
            InvoiceRequestRow.kind.in_(ISSUE_KINDS),  # type: ignore[attr-defined]
        )
        .order_by(InvoiceRequestRow.id)  # type: ignore[arg-type]
    ).scalars()
    out = [view for rid in requests if (view := status_for(db, company_id, rid)) is not None]
    loose = db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.source_kind == source_kind,
            EinvoiceRow.source_id == source_id,
            EinvoiceRow.request_id.is_(None),  # type: ignore[union-attr]
        )
        .order_by(EinvoiceRow.created_at, EinvoiceRow.id)  # type: ignore[arg-type]
    ).scalars()
    out.extend(view_of(inv) for inv in loose)
    return out


def responsibility(
    ctx: CommandContext, channel_account_id: uuid.UUID, at: datetime
) -> Responsibility:
    """通路帳號在 `at` 當時的發票責任；通路帳號不屬於本公司 404 `record_missing`。
    公司沒有啟用電子發票模組時一律 `merchant`（裁定 T9-c8）；不帶時區的 `at` 視為臺灣時間。"""
    company = ctx.require_workspace()
    return channel_modes.responsibility(
        ctx.db,
        company.id,
        channel_account_id,
        at,
        einvoice_enabled=channel_modes.MODULE in company.modules,
    )


def b2b_proof(
    db: Session,
    settings: Settings,
    company_id: uuid.UUID,
    *,
    source_kind: str,
    source_id: uuid.UUID,
) -> tuple[str, bytes] | None:
    """來源單據最新的已開立 B2B 發票的證明聯 `(發票號碼, PDF)`；沒有時 None。"""
    inv = db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.source_kind == source_kind,
            EinvoiceRow.source_id == source_id,
            EinvoiceRow.kind == "b2b",
            EinvoiceRow.status.in_(("issued", "stored")),  # type: ignore[attr-defined]
            EinvoiceRow.number.is_not(None),  # type: ignore[union-attr]
        )
        .order_by(EinvoiceRow.created_at.desc(), EinvoiceRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    setting = db.get(EinvoiceSettingRow, company_id)
    company = db.get(WorkspaceRow, company_id)
    if inv is None or inv.number is None or setting is None or company is None:
        return None
    lines = list(
        db.execute(
            select(EinvoiceLineRow)
            .where(EinvoiceLineRow.invoice_id == inv.id)
            .order_by(EinvoiceLineRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    content = pdf.render_b2b_proof(inv, lines, setting, settings, seller_tax_id=company.tax_id)
    return inv.number, content
