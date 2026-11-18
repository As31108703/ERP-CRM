"""撥款資料的寫入、版本與狀態（子專案 3 §5.10）。

- `content_hash(stmt)`：`PayoutStatementIn` 正規化 JSON 的 SHA-256；`statement_key`、`source`、
  `source_ref` 不在雜湊內，其餘欄位（含 `lines`、`invoice_split`）都在。
- `payout_status(db, company_id, stmt)`（唯讀）與 `ingest_payout_statement(ctx, stmt)` 共用雜湊與
  `latest(db, company_id, channel_account_id, statement_key)`：沒有 → `new`／`created`；雜湊相同 →
  `unchanged`（不寫入）；不同 → `new_version`（`version + 1`，`supersedes_id` 指向前一版）。
- `parse(body)`：HTTP（`payout.ingest`）的 JSON → `PayoutStatementIn`；`validate(stmt)`：欄位檢查
  （422 `payload_invalid`）。
- 狀態（`states`，依資料即時判斷，撥款資料本身只能新增）：`unconfirmed` 還沒入帳、`confirmed`
  已入帳、`needs_redo` 已入帳但有新版本（「撥款待處理」）、`superseded` 已有新版本。
"""

import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import date
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting.recon import api as recon_api
from src.modules.erp.accounting.recon.api import (
    FEE_KINDS,
    ISSUE_VIA,
    LINE_KINDS,
    SOURCES,
    STATEMENT_KINDS,
    FeeIn,
    InvoiceSplitIn,
    PayoutIngestResult,
    PayoutLineIn,
    PayoutStatementIn,
)
from src.modules.erp.accounting.recon.entity import (
    PayoutLineRow,
    PayoutMatchRow,
    PayoutStatementRow,
)
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.context import CommandContext

UNCONFIRMED = "unconfirmed"
CONFIRMED = "confirmed"
NEEDS_REDO = "needs_redo"
SUPERSEDED = "superseded"
STATUS_LABELS: dict[str, str] = {
    UNCONFIRMED: "還沒入帳",
    CONFIRMED: "已入帳",
    NEEDS_REDO: "有新版本，要重做入帳",
    SUPERSEDED: "已有新版本",
}
KIND_LABELS: dict[str, str] = recon_api.KIND_LABELS
LINE_KIND_LABELS: dict[str, str] = {"order": "訂單", "refund": "退款", "adjustment": "平台調整"}
# 平台檔案沒有撥款編號時，子專案 5 產生的 statement_key 前綴（`file:<sha256>:<撥款日>`）
NO_KEY_PREFIX = "file:"
KEY_MAX = 200
TEXT_MAX = 200
LINES_MAX = recon_api.LINES_MAX
AMOUNT_MAX = 10**12


def invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def channel_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個通路帳號，可能不屬於這家公司")


def channel_of(db: Session, company_id: uuid.UUID, channel_id: object) -> ChannelAccountRow:
    """本公司的通路帳號；不屬於這家公司時 404（訊息不帶名稱）。"""
    try:
        key = channel_id if isinstance(channel_id, uuid.UUID) else uuid.UUID(str(channel_id))
    except ValueError:
        raise channel_missing() from None
    row = db.get(ChannelAccountRow, {"company_id": company_id, "id": key})
    if row is None:
        raise channel_missing()
    return row


# --- 雜湊與檢查 -------------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


def content_hash(stmt: PayoutStatementIn) -> str:
    data = _jsonable(asdict(stmt))
    for key in ("statement_key", "source", "source_ref"):
        data.pop(key, None)
    text_ = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text_.encode("utf-8")).hexdigest()


def _int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > AMOUNT_MAX:
        raise invalid(f"{what}要是整數元")
    return value


def validate(stmt: PayoutStatementIn) -> None:
    if stmt.schema != 1:
        raise invalid("撥款資料的版本（schema）只支援 1")
    if stmt.kind not in STATEMENT_KINDS:
        raise invalid("撥款資料的種類要是 payout 或 monthly_settlement")
    key = stmt.statement_key.strip() if isinstance(stmt.statement_key, str) else ""
    if not key or len(key) > KEY_MAX or key != stmt.statement_key:
        raise invalid(f"請提供撥款編號（statement_key，{KEY_MAX} 字以內，前後不能有空白）")
    if not isinstance(stmt.period_from, date) or not isinstance(stmt.period_to, date):
        raise invalid("請提供撥款資料的期間")
    if stmt.period_to < stmt.period_from:
        raise invalid("撥款資料的期間結束日不能早於開始日")
    if stmt.payout_date is not None and not isinstance(stmt.payout_date, date):
        raise invalid("撥款日格式不正確")
    _int(stmt.net_amount, "撥款淨額")
    if stmt.source not in SOURCES:
        raise invalid("撥款資料的來源要是 file 或 api")
    if stmt.source_ref is not None and (
        not isinstance(stmt.source_ref, str) or len(stmt.source_ref) > TEXT_MAX
    ):
        raise invalid(f"來源參照最多 {TEXT_MAX} 字")
    if len(stmt.lines) > recon_api.LINES_MAX:
        raise invalid(f"一份撥款資料最多 {recon_api.LINES_MAX} 列")
    seqs: set[int] = set()
    for line in stmt.lines:
        seq = _int(line.line_seq, "列號")
        if seq < 1 or seq in seqs:
            raise invalid("每一列的列號（line_seq）要是不重複的正整數")
        seqs.add(seq)
        if line.line_kind not in LINE_KINDS:
            raise invalid(f"第 {seq} 列的種類要是 order、refund 或 adjustment")
        _int(line.gross, f"第 {seq} 列的訂單金額")
        _int(line.net, f"第 {seq} 列的撥款淨額")
        no = line.channel_order_no
        if no is not None and (not isinstance(no, str) or not no.strip() or len(no) > TEXT_MAX):
            raise invalid(f"第 {seq} 列的平台訂單編號格式不正確")
        if not isinstance(line.detail, dict):
            raise invalid(f"第 {seq} 列的 detail 要是物件")
        for fee in line.fees:
            if fee.fee_kind not in FEE_KINDS:
                raise invalid(f"第 {seq} 列有不認得的費用種類")
            _int(fee.amount, f"第 {seq} 列的費用")
            if not isinstance(fee.tax_included, bool):
                raise invalid(f"第 {seq} 列的 tax_included 要是 true 或 false")
    for split in stmt.invoice_split:
        if not isinstance(split.label, str) or not split.label.strip() or len(split.label) > 60:
            raise invalid("發票拆分的項目名稱要填（60 字以內）")
        _int(split.amount, "發票拆分的金額")
        if split.issue_via not in ISSUE_VIA:
            raise invalid("發票拆分的開立方式要是 system 或 platform_value_center")


def mismatched(stmt: PayoutStatementIn) -> list[int]:
    """`gross − Σ fees` 不等於 `net` 的列號。"""
    return [
        line.line_seq
        for line in stmt.lines
        if line.gross - sum(f.amount for f in line.fees) != line.net
    ]


# --- 解析 HTTP 的 JSON --------------------------------------------------------------------------

_STATEMENT_KEYS = frozenset(
    {
        "channel_account_id",
        "kind",
        "statement_key",
        "period_from",
        "period_to",
        "net_amount",
        "lines",
        "payout_date",
        "invoice_split",
        "source",
        "source_ref",
        "schema",
    }
)
_LINE_KEYS = frozenset(
    {"line_seq", "line_kind", "gross", "fees", "net", "channel_order_no", "detail"}
)


def _date(value: object, what: str) -> date:
    if not isinstance(value, str):
        raise invalid(f"{what}要是 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid(f"{what}要是 YYYY-MM-DD") from None


def _list(value: object, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise invalid(f"{what}要是陣列")
    return value


def _obj(value: object, what: str, allowed: frozenset[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value) <= allowed or not required <= set(value):
        raise invalid(f"{what}的欄位不符")
    return value


def parse(body: dict[str, Any]) -> PayoutStatementIn:
    required = {"channel_account_id", "kind", "statement_key", "period_from", "period_to"}
    data = _obj(body, "撥款資料", _STATEMENT_KEYS, required | {"net_amount", "lines"})
    lines: list[PayoutLineIn] = []
    for raw in _list(data["lines"], "lines"):
        line = _obj(raw, "撥款明細", _LINE_KEYS, {"line_seq", "line_kind", "gross", "net"})
        fees = []
        for fee in _list(line.get("fees", []), "fees"):
            item = _obj(
                fee,
                "費用",
                frozenset({"fee_kind", "amount", "tax_included"}),
                {"fee_kind", "amount"},
            )
            fees.append(FeeIn(item["fee_kind"], item["amount"], item.get("tax_included", True)))
        lines.append(
            PayoutLineIn(
                line_seq=line["line_seq"],
                line_kind=line["line_kind"],
                gross=line["gross"],
                fees=fees,
                net=line["net"],
                channel_order_no=line.get("channel_order_no"),
                detail=line.get("detail") or {},
            )
        )
    splits = []
    for raw in _list(data.get("invoice_split", []), "invoice_split"):
        item = _obj(
            raw,
            "發票拆分",
            frozenset({"label", "amount", "issue_via"}),
            {"label", "amount", "issue_via"},
        )
        splits.append(InvoiceSplitIn(item["label"], item["amount"], item["issue_via"]))
    try:
        channel_id = uuid.UUID(str(data["channel_account_id"]))
    except ValueError:
        raise channel_missing() from None
    payout_date = data.get("payout_date")
    return PayoutStatementIn(
        channel_account_id=channel_id,
        kind=data["kind"],
        statement_key=data["statement_key"],
        period_from=_date(data["period_from"], "期間開始日"),
        period_to=_date(data["period_to"], "期間結束日"),
        net_amount=data["net_amount"],
        lines=lines,
        payout_date=_date(payout_date, "撥款日") if payout_date is not None else None,
        invoice_split=splits,
        source=data.get("source", "file"),
        source_ref=data.get("source_ref"),
        schema=data.get("schema", 1),
    )


# --- 版本 -------------------------------------------------------------------------------------


def latest(
    db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, statement_key: str
) -> PayoutStatementRow | None:
    stmt = (
        select(PayoutStatementRow)
        .where(
            PayoutStatementRow.company_id == company_id,
            PayoutStatementRow.channel_account_id == channel_id,
            PayoutStatementRow.statement_key == statement_key,
        )
        .order_by(PayoutStatementRow.version.desc())  # type: ignore[attr-defined]
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def file_keyed_statements(
    db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, payout_date: date
) -> list[recon_api.FileKeyedStatement]:
    stmt = (
        select(PayoutStatementRow.statement_key, func.min(PayoutStatementRow.created_at))
        .where(
            PayoutStatementRow.company_id == company_id,
            PayoutStatementRow.channel_account_id == channel_id,
            PayoutStatementRow.payout_date == payout_date,
            PayoutStatementRow.statement_key.startswith(NO_KEY_PREFIX),  # type: ignore[attr-defined]
        )
        .group_by(PayoutStatementRow.statement_key)
        .order_by(func.min(PayoutStatementRow.created_at))
    )
    return [recon_api.FileKeyedStatement(key, at) for key, at in db.execute(stmt).all()]


def payout_status(
    db: Session, company_id: uuid.UUID, stmt: PayoutStatementIn
) -> Literal["new", "unchanged", "new_version"]:
    validate(stmt)
    channel_of(db, company_id, stmt.channel_account_id)
    prior = latest(db, company_id, stmt.channel_account_id, stmt.statement_key)
    if prior is None:
        return "new"
    return "unchanged" if prior.content_hash == content_hash(stmt) else "new_version"


def ingest_payout_statement(ctx: CommandContext, stmt: PayoutStatementIn) -> PayoutIngestResult:
    company_id = ctx.require_workspace().id
    validate(stmt)
    channel = channel_of(ctx.db, company_id, stmt.channel_account_id)
    # 同一份撥款資料同時寫入兩次時依序進行（第二次看得到第一次寫的版本）
    ctx.db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"acc_payout:{company_id}:{channel.id}:{stmt.statement_key}"},
    )
    digest = content_hash(stmt)
    prior = latest(ctx.db, company_id, channel.id, stmt.statement_key)
    if prior is not None and prior.content_hash == digest:
        return PayoutIngestResult("unchanged", prior.id, list(prior.mismatched_lines))
    bad = mismatched(stmt)
    row = PayoutStatementRow(
        company_id=company_id,
        id=uuid.uuid4(),
        channel_account_id=channel.id,
        kind=stmt.kind,
        statement_key=stmt.statement_key,
        version=prior.version + 1 if prior is not None else 1,
        supersedes_id=prior.id if prior is not None else None,
        period_from=stmt.period_from,
        period_to=stmt.period_to,
        payout_date=stmt.payout_date,
        net_amount=stmt.net_amount,
        invoice_split=[asdict(s) for s in stmt.invoice_split],
        source=stmt.source,
        source_ref=stmt.source_ref,
        schema_=stmt.schema,
        content_hash=digest,
        mismatched_lines=bad,
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    for line in sorted(stmt.lines, key=lambda x: x.line_seq):
        ctx.db.add(
            PayoutLineRow(
                company_id=company_id,
                id=uuid.uuid4(),
                statement_id=row.id,
                line_seq=line.line_seq,
                line_kind=line.line_kind,
                channel_order_no=line.channel_order_no,
                gross=line.gross,
                fees=[asdict(f) for f in line.fees],
                net=line.net,
                detail=_jsonable(line.detail),
            )
        )
    ctx.db.flush()
    return PayoutIngestResult("new_version" if prior is not None else "created", row.id, bad)


# --- 讀取 -------------------------------------------------------------------------------------


def statement_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這份撥款資料，可能不屬於這家公司")


def load(db: Session, company_id: uuid.UUID, statement_id: object) -> PayoutStatementRow:
    try:
        key = statement_id if isinstance(statement_id, uuid.UUID) else uuid.UUID(str(statement_id))
    except ValueError:
        raise statement_missing() from None
    row = db.get(PayoutStatementRow, {"company_id": company_id, "id": key})
    if row is None:
        raise statement_missing()
    return row


def lines_of(db: Session, company_id: uuid.UUID, statement_id: uuid.UUID) -> list[PayoutLineRow]:
    stmt = (
        select(PayoutLineRow)
        .where(PayoutLineRow.company_id == company_id, PayoutLineRow.statement_id == statement_id)
        .order_by(PayoutLineRow.line_seq)  # type: ignore[arg-type]
    )
    return list(db.execute(stmt).scalars())


def chain(
    db: Session, company_id: uuid.UUID, row: PayoutStatementRow, *, lock: bool = False
) -> list[PayoutStatementRow]:
    """同一份撥款資料（通路帳號＋撥款編號）的所有版本，依版本排序。`lock` 時依 id 排序加列鎖
    （不會更新這些列，只讓同一份撥款資料的確認與重做依序進行）。"""
    stmt = select(PayoutStatementRow).where(
        PayoutStatementRow.company_id == company_id,
        PayoutStatementRow.channel_account_id == row.channel_account_id,
        PayoutStatementRow.statement_key == row.statement_key,
    )
    if lock:
        stmt = stmt.order_by(PayoutStatementRow.id).with_for_update()  # type: ignore[arg-type]
    rows = list(db.execute(stmt).scalars())
    return sorted(rows, key=lambda r: r.version)


def active_match(
    db: Session, company_id: uuid.UUID, statement_id: uuid.UUID
) -> PayoutMatchRow | None:
    stmt = select(PayoutMatchRow).where(
        PayoutMatchRow.company_id == company_id,
        PayoutMatchRow.statement_id == statement_id,
        PayoutMatchRow.reversed_at.is_(None),  # type: ignore[union-attr]
    )
    return db.execute(stmt).scalars().first()


def states(
    db: Session, company_id: uuid.UUID, rows: list[PayoutStatementRow]
) -> dict[uuid.UUID, tuple[str, uuid.UUID | None]]:
    """撥款資料 id → （狀態, 取代它的新版本 id）。"""
    ids = [r.id for r in rows]
    if not ids:
        return {}
    successors = {
        prev: sid
        for sid, prev in db.execute(
            select(PayoutStatementRow.id, PayoutStatementRow.supersedes_id).where(
                PayoutStatementRow.company_id == company_id,
                PayoutStatementRow.supersedes_id.in_(ids),  # type: ignore[union-attr]
            )
        ).all()
    }
    confirmed = set(
        db.execute(
            select(PayoutMatchRow.statement_id).where(
                PayoutMatchRow.company_id == company_id,
                PayoutMatchRow.statement_id.in_(ids),  # type: ignore[attr-defined]
                PayoutMatchRow.reversed_at.is_(None),  # type: ignore[union-attr]
            )
        ).scalars()
    )
    out: dict[uuid.UUID, tuple[str, uuid.UUID | None]] = {}
    for row in rows:
        newer = successors.get(row.id)
        if row.id in confirmed:
            status = NEEDS_REDO if newer is not None else CONFIRMED
        else:
            status = SUPERSEDED if newer is not None else UNCONFIRMED
        out[row.id] = (status, newer)
    return out


def no_key(row: PayoutStatementRow) -> bool:
    """平台檔案沒有撥款編號（子專案 5 以 `file:` 產生的鍵）。"""
    return row.statement_key.startswith(NO_KEY_PREFIX)
