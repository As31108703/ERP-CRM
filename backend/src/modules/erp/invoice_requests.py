"""發票請求（子專案 2 §5.12，藍圖 #31–#33、#41）。

`evt_invoice_request` 只能新增，只有 `status`、`invoice_no`、`invoice_date` 可以更新（trigger）。
與觸發它的單據同一個交易寫入；`(company_id, source_kind, source_id, kind, seq)` 唯一，`seq` 是
同一張來源單據、同一種請求的第幾張（例如一張訂單的第二筆訂金），在公司列鎖內取號。

- `create`：寫入後若有處理器（`invoice_hooks`），在同一個交易立即呼叫 `accept`，成功時
  `status = accepted`；沒有處理器停在 `pending`（畫面提示「電子發票功能尚未開通」）。
  也是給子專案 3 的 `erp.invoice_requests.create`（`kind="platform_periodic"`、
  `source_kind="channel_settlement"`）。
- 處理器宣告 `enabled(ctx)` 且回 False（例如公司沒有啟用電子發票）時，視同沒有處理器。
- `withdraw`：寫一筆 `kind=withdraw` 的請求；沒有處理器一律 `withdrawn`。處理器回 `too_late`
  時撤回請求不留下（SAVEPOINT 回滾）、原請求不變，呼叫端回 409 `invoice_in_progress`。
- `pending`／`pending_page`／`list_page`：依建立順序列出（`*_page` 以上一頁最後一筆的 id 為
  游標，裁定 R-32）；`accept_pending`：子專案 4 啟用後把 `pending` 請求再交給處理器。

`content` 的鍵固定（細部設計 §5.12 `InvoiceRequest`，`schema: 1`）：沒有給的鍵補 null
（`lines`、`deposit_applied`、`invoice_split` 補空陣列），處理器拿到的形狀一致；
不認得的鍵視為程式錯誤。

`out(ctx, row)`（`GET /erp/invoice-requests`）遮罩買方資料，同訂單的輸出：不給載具密文
`carrier_id_enc`，改給 `carrier_id_masked`；`buyer_email` 只留第一個字與網域（`mask_email`）。
處理器（子專案 4）讀資料列本身，不經過這個輸出。
"""

import uuid
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import BigInteger, Column, Date, DateTime, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, select

from src.core import clock
from src.core.problem import Problem
from src.modules.erp import invoice_hooks
from src.modules.privacy import mask
from src.platform import secretbox
from src.platform.context import CommandContext

KINDS = ("sale", "deposit", "adjustment", "withdraw", "platform_periodic")
SOURCE_KINDS = ("shipment", "sales_order", "sales_return", "channel_settlement")
STATUSES = ("pending", "accepted", "done", "withdrawn")
SCHEMA = 1
# 金鑰輪換（`rotate-secret`）：發票請求內容的載具號碼密文；只能新增的表在
# `erpcrm.rotate_secret` 下只放行這一個鍵改變（migration 000511）
secretbox.register_column(
    secretbox.EncryptedColumn(
        table="evt_invoice_request",
        column="content",
        purpose=secretbox.CARRIER_ID,
        json_key="carrier_id_enc",
    )
)
# §5.12 InvoiceRequest 的內容鍵；`lines`、`deposit_applied` 是陣列，其他沒有給時為 null
CONTENT_KEYS = (
    "channel_account_id",
    "channel_order_no",
    "occurred_at",
    "buyer_tax_id",
    "buyer_name",
    "buyer_email",
    "buyer_address",
    "carrier_type",
    "carrier_id_enc",
    "npoban",
    "want_paper",
    "lines",
    "price_includes_tax",
    "net",
    "tax",
    "total",
    "deposit_applied",
    "original_invoice_no",
    # 通路結算單據（`platform_periodic`，子專案 3 Task 16）：撥款資料的發票拆分與對帳號碼
    "invoice_split",
    "statement_key",
)
_LIST_KEYS = frozenset({"lines", "deposit_applied", "invoice_split"})
# 內容中的個資鍵（買方姓名、Email、地址與載具；統一編號是營業人的識別，不是個人資料）：
# 個資保護（子專案 6 Task 20）的限制顯示與保存期滿清除以這份宣告為準
PERSONAL_CONTENT_KEYS = frozenset({"buyer_name", "buyer_email", "buyer_address", "carrier_id_enc"})
if not PERSONAL_CONTENT_KEYS <= set(CONTENT_KEYS):
    raise RuntimeError("PERSONAL_CONTENT_KEYS 必須是 CONTENT_KEYS 中的鍵")


class InvoiceRequestRow(SQLModel, table=True):
    __tablename__ = "evt_invoice_request"

    id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    kind: str
    source_kind: str
    source_id: uuid.UUID
    source_doc_no: str
    seq: int
    original_request_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    content: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    status: str
    invoice_no: str | None = None
    invoice_date: date | None = Field(default=None, sa_column=Column(Date))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


def _content(content: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(content) - set(CONTENT_KEYS) - {"schema"})
    if unknown:
        raise ValueError(f"發票請求內容有不認得的鍵：{', '.join(unknown)}")
    out: dict[str, Any] = {"schema": content.get("schema", SCHEMA)}
    for key in CONTENT_KEYS:
        out[key] = content.get(key, [] if key in _LIST_KEYS else None)
    return out


def _require_company(ctx: CommandContext) -> uuid.UUID:
    workspace = ctx.workspace
    if ctx.mode != "production" or workspace is None or workspace.tax_id is None:
        raise RuntimeError("發票請求只能在正式模式的命令交易內寫入")
    return workspace.id


def _insert(
    ctx: CommandContext,
    *,
    kind: str,
    source_kind: str,
    source_id: uuid.UUID,
    source_doc_no: str,
    content: dict[str, Any],
    original_request_id: int | None,
    status: str,
) -> InvoiceRequestRow:
    if kind not in KINDS:
        raise ValueError(f"不認得的發票請求種類：{kind}")
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"不認得的發票請求來源：{source_kind}")
    company_id = _require_company(ctx)
    db = ctx.db
    # 公司列鎖內取 seq（命令管線已持有；直接呼叫元件時也成立）
    db.execute(text("SELECT 1 FROM workspace WHERE id = :c FOR UPDATE"), {"c": company_id})
    last = db.execute(
        select(func.max(InvoiceRequestRow.seq)).where(
            InvoiceRequestRow.company_id == company_id,
            InvoiceRequestRow.source_kind == source_kind,
            InvoiceRequestRow.source_id == source_id,
            InvoiceRequestRow.kind == kind,
        )
    ).scalar()
    row = InvoiceRequestRow(
        company_id=company_id,
        kind=kind,
        source_kind=source_kind,
        source_id=source_id,
        source_doc_no=source_doc_no,
        seq=(last or 0) + 1,
        original_request_id=original_request_id,
        content=_content(content),
        status=status,
        created_at=ctx.now,
    )
    db.add(row)
    db.flush()
    return row


_handler = invoice_hooks.for_company


def create(
    ctx: CommandContext,
    *,
    kind: str,
    source_kind: str,
    source_id: uuid.UUID,
    source_doc_no: str,
    content: dict[str, Any],
    original_request_id: int | None = None,
) -> InvoiceRequestRow:
    row = _insert(
        ctx,
        kind=kind,
        source_kind=source_kind,
        source_id=source_id,
        source_doc_no=source_doc_no,
        content=content,
        original_request_id=original_request_id,
        status="pending",
    )
    handler = _handler(ctx)
    if handler is not None and handler.accept(ctx, row).accepted:
        row.status = "accepted"
        ctx.db.flush()
    return row


def withdraw(ctx: CommandContext, original: InvoiceRequestRow) -> Literal["withdrawn", "too_late"]:
    """撤回尚未開出發票的請求（出貨單或訂單作廢時）。已撤回的請求再撤回一次直接回 withdrawn。"""
    if original.company_id != _require_company(ctx):
        raise Problem(404, "invoice_request_missing", "找不到這筆發票請求")
    if original.status == "withdrawn":
        return "withdrawn"
    db = ctx.db
    savepoint = db.begin_nested()
    try:
        request = _insert(
            ctx,
            kind="withdraw",
            source_kind=original.source_kind,
            source_id=original.source_id,
            source_doc_no=original.source_doc_no,
            content={"original_invoice_no": original.invoice_no},
            original_request_id=original.id,
            status="pending",
        )
        handler = _handler(ctx)
        outcome = handler.withdraw(ctx, request) if handler is not None else "withdrawn"
        if outcome == "too_late":
            savepoint.rollback()
            return "too_late"
        request.status = "done"
        original.status = "withdrawn"
        db.add(original)
        db.flush()
        savepoint.commit()
    except BaseException:
        if savepoint.is_active:
            savepoint.rollback()
        raise
    return "withdrawn"


def pending(db: Session, company_id: uuid.UUID) -> list[InvoiceRequestRow]:
    """等待處理器的請求（子專案 4 啟用時補交），依建立順序。"""
    return list_requests(db, company_id, status="pending")


def list_requests(
    db: Session, company_id: uuid.UUID, *, status: str | None = None
) -> list[InvoiceRequestRow]:
    stmt = select(InvoiceRequestRow).where(InvoiceRequestRow.company_id == company_id)
    if status is not None:
        stmt = stmt.where(InvoiceRequestRow.status == status)
    return list(db.exec(stmt.order_by(InvoiceRequestRow.id)).all())  # type: ignore[arg-type]


def list_page(
    db: Session,
    company_id: uuid.UUID,
    *,
    status: str | None = None,
    after_id: int | None = None,
    limit: int,
) -> tuple[list[InvoiceRequestRow], int | None]:
    """依建立順序（id）的一頁：`after_id` 是上一頁最後一筆的 id；回傳（這一頁, 下一頁的
    `after_id`，沒有下一頁時 None）。"""
    stmt = select(InvoiceRequestRow).where(InvoiceRequestRow.company_id == company_id)
    if status is not None:
        stmt = stmt.where(InvoiceRequestRow.status == status)
    if after_id is not None:
        stmt = stmt.where(InvoiceRequestRow.id > after_id)  # type: ignore[operator]
    rows = list(
        db.exec(stmt.order_by(InvoiceRequestRow.id).limit(limit + 1)).all()  # type: ignore[arg-type]
    )
    page = rows[:limit]
    return page, (page[-1].id if len(rows) > limit else None)


def pending_page(
    db: Session, company_id: uuid.UUID, *, after_id: int | None = None, limit: int
) -> tuple[list[InvoiceRequestRow], int | None]:
    """`pending` 的分頁版（子專案 4 的累積待送清單；裁定 R-32）。"""
    return list_page(db, company_id, status="pending", after_id=after_id, limit=limit)


def lock(ctx: CommandContext, request_id: int) -> InvoiceRequestRow | None:
    """鎖住這家公司的一筆請求（FOR UPDATE，讀最新的值）；別家公司或不存在時回 None。"""
    company_id = _require_company(ctx)
    return ctx.db.execute(
        select(InvoiceRequestRow)
        .where(InvoiceRequestRow.company_id == company_id, InvoiceRequestRow.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def accept_pending(ctx: CommandContext, row: InvoiceRequestRow) -> bool:
    """把一筆 `pending` 請求再交給處理器（子專案 4 啟用後補交）：已登記且適用的處理器接手時
    改成 `accepted` 回 True；沒有處理器、處理器不接手、或請求已不是 `pending` 時回 False。
    呼叫端須先以 `lock` 鎖住這筆請求。"""
    if row.status != "pending" or row.company_id != _require_company(ctx):
        return False
    handler = _handler(ctx)
    if handler is None or not handler.accept(ctx, row).accepted:
        return False
    row.status = "accepted"
    ctx.db.add(row)
    ctx.db.flush()
    return True


def get(db: Session, company_id: uuid.UUID, request_id: int) -> InvoiceRequestRow:
    row = db.get(InvoiceRequestRow, request_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "invoice_request_missing", "找不到這筆發票請求")
    return row


def mask_carrier(ctx: CommandContext, enc: str | None) -> str | None:
    """載具號碼的遮罩：末 4 碼以外以 `*` 表示（4 碼以下全部遮住）；解不開時 `****`。"""
    if enc is None:
        return None
    try:
        plain = secretbox.decrypt_text(ctx.settings, secretbox.CARRIER_ID, enc)
    except secretbox.DecryptError:
        return "****"
    if len(plain) <= 4:
        return "*" * len(plain)
    return "*" * (len(plain) - 4) + plain[-4:]


def mask_email(value: str | None) -> str | None:
    """電子郵件的遮罩：帳號只留第一個字（`a***@example.com`）；沒有 `@` 時全部遮住。"""
    if not value:
        return value
    local, at, domain = value.rpartition("@")
    if not at or not local:
        return "***"
    return f"{local[0]}***@{domain}"


def masked_content(ctx: CommandContext, content: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in content.items() if k != "carrier_id_enc"}
    out["carrier_id_masked"] = mask_carrier(ctx, content.get("carrier_id_enc"))
    out["buyer_email"] = mask_email(content.get("buyer_email"))
    return out


def prefetched(ctx: CommandContext, rows: list[InvoiceRequestRow]) -> list[InvoiceRequestRow]:
    """清單的一頁：一次查好限制顯示，`out` 不再逐列查詢。"""
    mask.prefetch_restricted(ctx, InvoiceRequestRow.__tablename__, [r.id for r in rows])
    return list(rows)


def out(ctx: CommandContext, row: InvoiceRequestRow) -> dict[str, Any]:
    data = {
        "id": row.id,
        "kind": row.kind,
        "source_kind": row.source_kind,
        "source_id": str(row.source_id),
        "source_doc_no": row.source_doc_no,
        "seq": row.seq,
        "original_request_id": row.original_request_id,
        "content": masked_content(ctx, row.content),
        "status": row.status,
        "invoice_no": row.invoice_no,
        "invoice_date": row.invoice_date.isoformat() if row.invoice_date else None,
        "created_at": clock.iso(row.created_at),
    }
    # 停止利用而依法保留的發票請求（子專案 6 Task 20）：沒有老闆、會計、記帳士角色時買方個資為 null
    if mask.is_restricted(ctx, InvoiceRequestRow.__tablename__, row.id):
        content = data["content"]
        for key in PERSONAL_CONTENT_KEYS:
            if key in content:
                content[key] = None
        content["carrier_id_masked"] = None
        data[mask.RESTRICTED_KEY] = True
    return data
