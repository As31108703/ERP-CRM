"""正式版單據的共同欄位與操作（子專案 2 §5.2）。

- 表頭共同欄位 `DocHeader`、明細共同欄位 `DocLine`：各單據的資料表繼承它們（`table=True`），
  SQLModel 依欄位宣告替每張表各自產生 Column（欄位以 `sa_type` 宣告，不共用 Column 物件）。
- 每張單據表以 `register_doc_table` 登記（單據代碼、名稱、命令前綴、草稿與作廢狀態），
  `has_posted_docs`、`draft_counts` 等跨單據的查詢都由登記推得，不另外維護清單。
- 狀態轉換的共同步驟：`load`（含紀錄版本）、`require_status`、`touch`、`replace_lines`、
  `mark_posted`、`mark_voided`；作廢的阻擋原因以 `VoidBlocker` 表示（R-F9）。
"""

import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, FetchedValue, delete, func, select
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.erp.common.sequence import next_doc_no
from src.platform import audit, limits_counted
from src.platform.context import CommandContext
from src.platform.records import scoped_get

DRAFT = "draft"
POSTED = "posted"
VOIDED = "voided"
VOID_REASON_MAX = 200

# 各單據共通狀態的白話名稱；單據自己的狀態（例如部分出貨）在登記時以 status_labels 補上
COMMON_STATUS_LABELS: dict[str, str] = {DRAFT: "草稿", POSTED: "已過帳", VOIDED: "已作廢"}


def _tz(*, nullable: bool) -> Any:
    return Field(
        default=None,
        sa_type=DateTime(timezone=True),  # type: ignore[call-overload]
        sa_column_kwargs={"nullable": nullable},
    )


class DocHeader(SQLModel):
    """單據表頭共同欄位。`seq` 由資料庫（bigserial）產生，清單依 `doc_date DESC, seq DESC`。"""

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    doc_no: str
    doc_date: date
    status: str
    row_version: int = 1
    notes: str | None = None
    source_kind: str | None = None
    source_id: uuid.UUID | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime = _tz(nullable=False)
    updated_at: datetime = _tz(nullable=False)
    posted_by: uuid.UUID | None = None
    posted_at: datetime | None = _tz(nullable=True)
    voided_by: uuid.UUID | None = None
    voided_at: datetime | None = _tz(nullable=True)
    void_reason: str | None = None
    # 寫入時不帶值（None 會被省略），由資料庫產生；FetchedValue 只是告訴 ORM 這件事的標記
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )


class DocLine(SQLModel):
    """單據明細共同欄位。"""

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    doc_id: uuid.UUID
    line_no: int
    source_line_id: uuid.UUID | None = None


# --- 單據表登記 -------------------------------------------------------------------------


@dataclass(frozen=True)
class DocTable:
    kind: str
    model: type[SQLModel]
    code: str
    label: str
    action_prefix: str
    draft_statuses: tuple[str, ...]
    void_status: str
    status_labels: dict[str, str] = field(default_factory=dict)
    # 會寫入庫存或會計的單據；False（例如報價單）時不鎖開帳日、不計入月底草稿張數
    posting: bool = True


_TABLES: dict[str, DocTable] = {}


def register_doc_table(
    kind: str,
    model: type[SQLModel],
    *,
    code: str,
    label: str,
    action_prefix: str,
    draft_statuses: tuple[str, ...] = (DRAFT,),
    void_status: str = VOIDED,
    status_labels: dict[str, str] | None = None,
    posting: bool = True,
) -> None:
    """登記單據表。`kind` 是資料表名稱（也是轉單時的 `source_kind`）；稽核紀錄的
    `target_kind` 是命令前綴（例如 `po`），一併以 `audit.register_target` 登記單據名稱。
    `posting=False` 的單據（不寫庫存也不寫會計，例如報價單）不計入 `has_posted_docs`（不鎖開帳日）
    與 `draft_counts`。同名重複登記時取代原本的設定。"""
    if getattr(model, "__tablename__", None) != kind:
        raise ValueError(f"單據種類 {kind} 必須是資料表名稱")
    _TABLES[kind] = DocTable(
        kind=kind,
        model=model,
        code=code,
        label=label,
        action_prefix=action_prefix,
        draft_statuses=draft_statuses,
        void_status=void_status,
        status_labels={**COMMON_STATUS_LABELS, **(status_labels or {})},
        posting=posting,
    )
    audit.register_target(action_prefix, label)
    # 方案的筆數上限以單據表為集合（子專案 6，計畫裁定 8）
    limits_counted.register_table(model, label)


def doc_tables() -> list[DocTable]:
    return list(_TABLES.values())


def doc_table(kind: str) -> DocTable:
    """登記的單據表；未登記時拋出 KeyError。"""
    return _TABLES[kind]


def table_of(doc: SQLModel | type[SQLModel]) -> DocTable:
    model = doc if isinstance(doc, type) else type(doc)
    return _TABLES[model.__tablename__]  # type: ignore[attr-defined]


def status_label(doc: Any) -> str:
    return table_of(doc).status_labels.get(doc.status, doc.status)


# --- 讀取與狀態 -------------------------------------------------------------------------


def doc_missing() -> Problem:
    return Problem(404, "doc_missing", "找不到這張單據")


def load[T: SQLModel](
    ctx: CommandContext, model: type[T], doc_id: object, *, expect_version: int | None = None
) -> T:
    """公司範圍內的單據；不存在或屬於其他公司 404 doc_missing。

    `expect_version`（`If-Match-Record`）時加列鎖並比對，不符 409 record_stale。"""
    row = scoped_get(
        ctx.db,
        model,
        ctx.workspace_id,
        doc_id,
        lock=expect_version is not None,
        expect_version=expect_version,
    )
    if row is None:
        raise doc_missing()
    return row


def require_status(doc: Any, *allowed: str, verb: str) -> None:
    """狀態不在 `allowed` 時 409 doc_status，例如「這張單據目前是『已過帳』，不能修改」。"""
    if doc.status not in allowed:
        raise Problem(
            409,
            "doc_status",
            f"這張單據目前是『{status_label(doc)}』，不能{verb}",
            detail={"status": doc.status},
        )


def touch(ctx: CommandContext, doc: Any) -> None:
    """紀錄版本加 1、更新時間。每個改到單據的命令都呼叫一次。"""
    doc.row_version += 1
    doc.updated_at = ctx.now
    ctx.db.add(doc)


def account_id(ctx: CommandContext) -> uuid.UUID | None:
    """建立、過帳、作廢的人：帳號身分是操作的帳號；系統身分（背景工作、搬遷）是代表的帳號。"""
    if ctx.account is not None:
        return ctx.account.id
    return ctx.on_behalf_of_account_id


def new_doc[T: SQLModel](
    ctx: CommandContext, model: type[T], *, doc_date: date, **fields: Any
) -> T:
    """新的草稿單據：取號（單據代碼來自登記）、狀態為第一個草稿狀態、建立者與時間。
    呼叫端自行執行單據日期檢查（`erp.date_guard.check`）並加入 session。"""
    table = table_of(model)
    doc = model(
        workspace_id=uuid.UUID(ctx.workspace_id),
        doc_no=next_doc_no(ctx, table.code, doc_date),
        doc_date=doc_date,
        status=table.draft_statuses[0],
        created_by=account_id(ctx),
        created_at=ctx.now,
        updated_at=ctx.now,
        **fields,
    )
    return doc


def replace_lines(
    ctx: CommandContext, line_model: type[SQLModel], doc: Any, rows: Sequence[Any]
) -> None:
    """整份取代草稿的明細（刪除再新增，`line_no` 依順序從 1 起）。只限草稿：刪除草稿明細
    不算刪除正式資料。"""
    table = table_of(doc)
    require_status(doc, *table.draft_statuses, verb="修改明細")
    ctx.db.execute(
        delete(line_model)
        .where(line_model.workspace_id == doc.workspace_id)  # type: ignore[attr-defined]
        .where(line_model.doc_id == doc.id)  # type: ignore[attr-defined]
        .execution_options(synchronize_session=False)
    )
    for n, row in enumerate(rows, start=1):
        row.workspace_id = doc.workspace_id
        row.doc_id = doc.id
        row.line_no = n
        ctx.db.add(row)
    ctx.db.flush()


def mark_posted(ctx: CommandContext, doc: Any, status: str = POSTED) -> None:
    doc.status = status
    doc.posted_at = ctx.now
    doc.posted_by = account_id(ctx)
    touch(ctx, doc)


def void_reason(value: object) -> str:
    """作廢原因：去除前後空白後 1–200 字，否則 422 void_reason_required。"""
    reason = value.strip() if isinstance(value, str) else ""
    ensure(
        0 < len(reason) <= VOID_REASON_MAX,
        422,
        "void_reason_required",
        f"請填寫作廢原因（{VOID_REASON_MAX} 字以內）",
    )
    return reason


def mark_voided(ctx: CommandContext, doc: Any, reason: str) -> None:
    doc.status = table_of(doc).void_status
    doc.voided_at = ctx.now
    doc.voided_by = account_id(ctx)
    doc.void_reason = void_reason(reason)
    touch(ctx, doc)


# --- 作廢的阻擋原因（R-F9） --------------------------------------------------------------


@dataclass(frozen=True)
class VoidBlocker:
    """不能作廢的原因，以及畫面上「改開…」按鈕要開的反向單據。

    `alternative_kind` 是反向單據的資料表名稱（例如 `pur_return`），`alternative_verb` 是要
    執行的動作（例如來源單據上的 `return`），兩者都可以是 None（只說明原因）。"""

    reason: str
    alternative_kind: str | None = None
    alternative_label: str | None = None
    alternative_verb: str | None = None

    def alternative(self) -> dict[str, str | None] | None:
        if self.alternative_label is None:
            return None
        return {
            "kind": self.alternative_kind,
            "verb": self.alternative_verb,
            "label": self.alternative_label,
        }


def void_out(blockers: list[VoidBlocker], *, allowed_status: bool = True) -> dict[str, Any]:
    """單據輸出的 `void`：`{allowed, reason, alternative: {kind, verb, label} | None}`。
    `allowed_status` 為 False（例如已經作廢）時一律不允許，沒有原因。"""
    if not allowed_status:
        return {"allowed": False, "reason": None, "alternative": None}
    if not blockers:
        return {"allowed": True, "reason": None, "alternative": None}
    first = blockers[0]
    return {"allowed": False, "reason": first.reason, "alternative": first.alternative()}


def ensure_voidable(blockers: list[VoidBlocker]) -> None:
    """有阻擋時 409 doc_has_downstream，`detail = {reason, alternative}`。"""
    if blockers:
        first = blockers[0]
        raise Problem(
            409,
            "doc_has_downstream",
            first.reason,
            detail={"reason": first.reason, "alternative": first.alternative()},
        )


# --- 輸出 -------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return clock.iso(value) if value is not None else None


def header_out(
    doc: Any,
    *,
    lines: list[dict[str, Any]],
    flow: list[dict[str, Any]],
    void: dict[str, Any],
    next_action: dict[str, str] | None,
) -> dict[str, Any]:
    """單據輸出的共同鍵；各單據再加上自己的欄位。"""
    return {
        "id": str(doc.id),
        "kind": table_of(doc).kind,
        "doc_no": doc.doc_no,
        "doc_date": doc.doc_date.isoformat(),
        "status": doc.status,
        "row_version": doc.row_version,
        "notes": doc.notes,
        "source_kind": doc.source_kind,
        "source_id": str(doc.source_id) if doc.source_id is not None else None,
        "posted_at": _iso(doc.posted_at),
        "voided_at": _iso(doc.voided_at),
        "void_reason": doc.void_reason,
        "lines": lines,
        "flow": flow,
        "void": void,
        "next_action": next_action,
    }


# --- 跨單據的查詢 -------------------------------------------------------------------------


# 其他模組登記的「已有過帳資料」檢查（例如會計的已過帳傳票）；它們的資料表不在單據表登記中
PostedCheck = Callable[[Session, uuid.UUID], bool]
_POSTED_CHECKS: list[PostedCheck] = []


def register_posted_check(fn: PostedCheck) -> None:
    """登記一個「公司是否已有過帳資料」的檢查，`has_posted_docs` 會一併查詢（只能新增；同一個
    函式重複登記只算一次）。"""
    if fn not in _POSTED_CHECKS:
        _POSTED_CHECKS.append(fn)


def has_posted_docs(db: Session, company_id: uuid.UUID | str) -> bool:
    """公司是否有過帳單據（草稿與作廢的不算；`posting=False` 的單據不算），或登記的檢查
    （`register_posted_check`，例如已過帳的傳票）成立。"""
    for table in _TABLES.values():
        if not table.posting:
            continue
        model: Any = table.model
        stmt = (
            select(model.id)
            .where(model.workspace_id == company_id)
            .where(model.status.not_in([*table.draft_statuses, table.void_status]))
            .limit(1)
        )
        if db.execute(stmt).first() is not None:
            return True
    key = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    return any(check(db, key) for check in _POSTED_CHECKS)


_YYYYMM_RE = re.compile(r"([0-9]{4})(0[1-9]|1[0-2])", re.ASCII)


def month_range(yyyymm: str) -> tuple[date, date]:
    """`YYYYMM` → [當月 1 號, 下個月 1 號)；格式不符時拋出 ValueError。"""
    m = _YYYYMM_RE.fullmatch(yyyymm)
    if m is None:
        raise ValueError("yyyymm 必須是 YYYYMM")
    year, month = int(m.group(1)), int(m.group(2))
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def draft_counts(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[str, int]:
    """單據日期在這個月份、仍是草稿的單據張數，依單據種類；沒有草稿的種類不列出。"""
    start, end = month_range(yyyymm)
    out: dict[str, int] = {}
    for table in _TABLES.values():
        if not table.posting:
            continue
        model: Any = table.model
        stmt = (
            select(func.count())
            .select_from(model)
            .where(model.workspace_id == company_id)
            .where(model.status.in_(table.draft_statuses))
            .where(model.doc_date >= start, model.doc_date < end)
        )
        n = int(db.execute(stmt).scalar_one())
        if n:
            out[table.kind] = n
    return out
