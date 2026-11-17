"""記帳士詢問客戶與公司的回覆（`acc_question`，只能新增）。

- `ask(ctx, body)`（命令 `voucher.question`，`accounting:review`）：`{voucher_id, text}`，或
  `{owner_kind: "voucher"|"expense"|"bank_line", owner_id, text}`。寫一則詢問（`parent_id` 為
  NULL，記下寫的人與事務所）；問的是傳票時傳票必須已過帳，`review_status` 改為 `question`。
  不屬於這家公司（或不存在）的傳票、費用、銀行明細 404 `record_missing`。
- `reply(ctx, question_id, body)`（命令 `question.reply`，`expense:write`）：`{text}`，寫一列回覆
  （`parent_id` 指向詢問）。問的是傳票、傳票還在 `question`、而且這張傳票已經沒有還沒回覆的詢問時，
  傳票回到 `pending`（等記帳士再確認）。
- `open_count(db, company_id)`：還沒有回覆的詢問則數。
- `list_out(ctx, status)`：`GET /questions?status=open`，見 router。

文字 1–`TEXT_MAX` 字（去掉前後空白），否則 422 `payload_invalid`。加鎖的順序與其他傳票命令相同：
先鎖傳票列（FOR UPDATE）再寫入。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.common import docs, routes
from src.modules.erp.common.master import tz
from src.platform import audit, permissions
from src.platform.context import CommandContext

TABLE = "acc_question"
TARGET = "question"
ASK = "voucher.question"
REPLY = "question.reply"
REPLY_LABEL = "回覆記帳士"
TEXT_MAX = 500
LIST_MAX = 200
VOUCHER = "voucher"
EXPENSE = "expense"
BANK_LINE = "bank_line"
OWNER_KINDS = (VOUCHER, EXPENSE, BANK_LINE)
OPEN = "open"
VOUCHER_PATH = "/erp/accounting/vouchers"
EXPENSE_PATH = "/erp/money/expenses"
BANK_PATH = "/erp/accounting/bank"

audit.register_target(TARGET, "記帳士的詢問")


class QuestionRow(SQLModel, table=True):
    __tablename__ = TABLE

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    owner_kind: str
    owner_id: uuid.UUID
    parent_id: uuid.UUID | None = None
    text: str
    by_account_id: uuid.UUID | None = None
    firm_id: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


def _invalid(message: str = "欄位不正確") -> Problem:
    return Problem(422, "payload_invalid", message)


def _missing(what: str) -> Problem:
    return Problem(404, "record_missing", f"找不到這{what}，可能已被刪除或不屬於這家公司")


def _uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _text(value: object, message: str) -> str:
    out = value.strip() if isinstance(value, str) else ""
    if not out or len(out) > TEXT_MAX:
        raise _invalid(f"{message}（{TEXT_MAX} 字以內）")
    return out


def _lock_voucher(ctx: CommandContext, voucher_id: uuid.UUID) -> VoucherRow:
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == ctx.require_workspace().id,  # type: ignore[arg-type]
            VoucherRow.id == voucher_id,  # type: ignore[arg-type]
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = ctx.db.execute(stmt).scalars().first()
    if row is None:
        raise _missing("張傳票")
    return row


_OWNER_EXISTS = {
    EXPENSE: ("SELECT 1 FROM acc_expense WHERE company_id = :c AND id = :i", "筆費用"),
    BANK_LINE: ("SELECT 1 FROM acc_bank_line WHERE company_id = :c AND id = :i", "筆銀行明細"),
}


def _owner(body: dict[str, Any]) -> tuple[str, uuid.UUID]:
    if "voucher_id" in body:
        if "owner_kind" in body or "owner_id" in body:
            raise _invalid("請只指定一張傳票，或一個要詢問的項目")
        voucher_id = _uuid(body["voucher_id"])
        if voucher_id is None:
            raise _missing("張傳票")
        return VOUCHER, voucher_id
    kind, owner_id = body.get("owner_kind"), _uuid(body.get("owner_id"))
    if kind not in OWNER_KINDS:
        raise _invalid("請指定要詢問的傳票、費用或銀行明細")
    if owner_id is None:
        raise _missing("張傳票" if kind == VOUCHER else _OWNER_EXISTS[kind][1])
    return kind, owner_id


def _new_row(
    ctx: CommandContext, kind: str, owner_id: uuid.UUID, text_: str, parent: uuid.UUID | None
) -> QuestionRow:
    row = QuestionRow(
        company_id=ctx.require_workspace().id,
        id=uuid.uuid4(),
        owner_kind=kind,
        owner_id=owner_id,
        parent_id=parent,
        text=text_,
        by_account_id=docs.account_id(ctx),
        firm_id=ctx.firm_id,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    return row


def ask(ctx: CommandContext, body: dict[str, Any]) -> str:
    if not set(body) <= {"voucher_id", "owner_kind", "owner_id", "text"}:
        raise _invalid()
    kind, owner_id = _owner(body)
    question = _text(body.get("text"), "請寫下要問客戶什麼")
    company_id = ctx.require_workspace().id
    changes: dict[str, Any] = {"owner_kind": {"from": None, "to": kind}}
    if kind == VOUCHER:
        voucher = _lock_voucher(ctx, owner_id)
        if voucher.status != messages.POSTED:
            raise Problem(409, "voucher_not_posted", "只有已過帳的傳票可以詢問客戶")
        if voucher.review_status != messages.QUESTION:
            changes["review_status"] = {"from": voucher.review_status, "to": messages.QUESTION}
            voucher.review_status = messages.QUESTION
            docs.touch(ctx, voucher)
        changes["doc_no"] = {"from": None, "to": voucher.doc_no}
    else:
        sql, what = _OWNER_EXISTS[kind]
        if ctx.db.execute(text(sql), {"c": company_id, "i": owner_id}).first() is None:
            raise _missing(what)
    row = _new_row(ctx, kind, owner_id, question, None)
    ctx.db.flush()
    audit.note(ctx, target_kind=TARGET, target_id=str(row.id), changes=changes)
    return str(row.id)


def _open_on(db: Session, company_id: uuid.UUID, kind: str, owner_id: uuid.UUID) -> int:
    return int(
        db.execute(
            text(
                "SELECT count(*) FROM acc_question q WHERE q.company_id = :c"
                " AND q.owner_kind = :k AND q.owner_id = :o AND q.parent_id IS NULL"
                " AND NOT EXISTS (SELECT 1 FROM acc_question r"
                " WHERE r.company_id = q.company_id AND r.parent_id = q.id)"
            ),
            {"c": company_id, "k": kind, "o": owner_id},
        ).scalar_one()
    )


def reply(ctx: CommandContext, raw_id: str, body: dict[str, Any]) -> str:
    if set(body) != {"text"}:
        raise _invalid("請寫下回覆內容")
    answer = _text(body.get("text"), "請寫下回覆內容")
    company_id = ctx.require_workspace().id
    question_id = _uuid(raw_id)
    question = (
        ctx.db.get(QuestionRow, {"company_id": company_id, "id": question_id})
        if question_id is not None
        else None
    )
    if question is None or question.parent_id is not None:
        raise _missing("則詢問")
    voucher = _lock_voucher(ctx, question.owner_id) if question.owner_kind == VOUCHER else None
    row = _new_row(ctx, question.owner_kind, question.owner_id, answer, question.id)
    ctx.db.flush()
    changes: dict[str, Any] = {"question_id": {"from": None, "to": str(question.id)}}
    if (
        voucher is not None
        and voucher.review_status == messages.QUESTION
        and _open_on(ctx.db, company_id, VOUCHER, voucher.id) == 0
    ):
        changes["review_status"] = {"from": messages.QUESTION, "to": messages.PENDING}
        voucher.review_status = messages.PENDING
        docs.touch(ctx, voucher)
    audit.note(ctx, target_kind=TARGET, target_id=str(row.id), changes=changes)
    return str(row.id)


# --- 讀取 -------------------------------------------------------------------------------------

_OPEN_COUNT = text(
    "SELECT count(*) FROM acc_question q WHERE q.company_id = :c AND q.parent_id IS NULL"
    " AND NOT EXISTS (SELECT 1 FROM acc_question r"
    " WHERE r.company_id = q.company_id AND r.parent_id = q.id)"
)


def open_count(db: Session, company_id: uuid.UUID) -> int:
    return int(db.execute(_OPEN_COUNT, {"c": company_id}).scalar_one())


def may_see(ctx: CommandContext) -> bool:
    """看得到記帳士的詢問：可以回覆的人（`expense:write`）與可以詢問的人（`accounting:review`）。"""
    return permissions.has(ctx.roles, "expense:write") or permissions.has(
        ctx.roles, "accounting:review"
    )


def _who(names: dict[uuid.UUID, str], account_id: uuid.UUID | None, firm_id: object) -> str | None:
    name = names.get(account_id) if account_id is not None else None
    if firm_id is not None:
        role = permissions.ROLE_LABELS.get("bookkeeper", "")
        return " ".join(p for p in (role, name) if p) or None
    return name


def _links(ctx: CommandContext, roots: list[QuestionRow]) -> dict[uuid.UUID, dict[str, str]]:
    """詢問的項目在站內的連結（看得到那一頁的人才有）。"""
    company_id = ctx.require_workspace().id
    out: dict[uuid.UUID, dict[str, str]] = {}
    by_kind: dict[str, list[uuid.UUID]] = {}
    for q in roots:
        by_kind.setdefault(q.owner_kind, []).append(q.owner_id)
    if by_kind.get(VOUCHER) and permissions.has(ctx.roles, "accounting:read"):
        for vid, doc_no in ctx.db.execute(
            text("SELECT id, doc_no FROM acc_voucher WHERE company_id = :c AND id = ANY(:ids)"),
            {"c": company_id, "ids": by_kind[VOUCHER]},
        ).all():
            out[vid] = {
                "label": f"傳票 {doc_no}" if doc_no else "傳票",
                "to": f"{VOUCHER_PATH}/{vid}",
            }
    if by_kind.get(EXPENSE) and permissions.has(ctx.roles, "expense:write"):
        # 沒有 accounting:read 時只連到自己建立的費用單（Ruling FINAL-I2-expense）
        mine = not permissions.has(ctx.roles, "accounting:read")
        for eid, doc_no in ctx.db.execute(
            text(
                "SELECT id, doc_no FROM acc_expense WHERE company_id = :c AND id = ANY(:ids)"
                " AND (NOT :mine OR created_by = :me)"
            ),
            {"c": company_id, "ids": by_kind[EXPENSE], "mine": mine, "me": docs.account_id(ctx)},
        ).all():
            out[eid] = {
                "label": f"費用 {doc_no}" if doc_no else "費用",
                "to": f"{EXPENSE_PATH}/{eid}",
            }
    if by_kind.get(BANK_LINE) and permissions.has(ctx.roles, "recon:write"):
        for lid, statement_id in ctx.db.execute(
            text(
                "SELECT id, statement_id FROM acc_bank_line"
                " WHERE company_id = :c AND id = ANY(:ids)"
            ),
            {"c": company_id, "ids": by_kind[BANK_LINE]},
        ).all():
            out[lid] = {"label": "銀行明細", "to": f"{BANK_PATH}/{statement_id}"}
    return out


def list_out(ctx: CommandContext, status: str | None) -> dict[str, Any]:
    """`status=open`：還沒有回覆的詢問；沒給時是最近的 `LIST_MAX` 則。舊的在前。"""
    company_id = ctx.require_workspace().id
    stmt = select(QuestionRow).where(
        QuestionRow.company_id == company_id,  # type: ignore[arg-type]
        QuestionRow.parent_id.is_(None),  # type: ignore[union-attr]
    )
    if status == OPEN:
        replied = select(QuestionRow.parent_id).where(
            QuestionRow.company_id == company_id,  # type: ignore[arg-type]
            QuestionRow.parent_id.is_not(None),  # type: ignore[union-attr]
        )
        stmt = stmt.where(QuestionRow.id.not_in(replied))  # type: ignore[attr-defined]
    stmt = stmt.order_by(QuestionRow.created_at.desc(), QuestionRow.id).limit(LIST_MAX)  # type: ignore[attr-defined]
    roots = list(reversed(list(ctx.db.execute(stmt).scalars())))
    replies: dict[uuid.UUID, list[QuestionRow]] = {}
    if roots:
        children = ctx.db.execute(
            select(QuestionRow)
            .where(
                QuestionRow.company_id == company_id,  # type: ignore[arg-type]
                QuestionRow.parent_id.in_([q.id for q in roots]),  # type: ignore[union-attr]
            )
            .order_by(QuestionRow.created_at, QuestionRow.id)  # type: ignore[arg-type]
        ).scalars()
        for child in children:
            assert child.parent_id is not None
            replies.setdefault(child.parent_id, []).append(child)
    account_ids = {
        q.by_account_id
        for q in [*roots, *(r for rs in replies.values() for r in rs)]
        if q.by_account_id is not None
    }
    names: dict[uuid.UUID, str] = (
        dict(
            ctx.db.execute(
                text("SELECT id, display_name FROM account WHERE id = ANY(:ids)"),
                {"ids": list(account_ids)},
            ).all()
        )
        if account_ids
        else {}
    )
    links = _links(ctx, roots)
    may_reply = routes.may_run(ctx, REPLY)
    items = []
    for q in roots:
        items.append(
            {
                "id": str(q.id),
                "owner_kind": q.owner_kind,
                "owner_id": str(q.owner_id),
                "text": q.text,
                "asked_by_label": _who(names, q.by_account_id, q.firm_id),
                "created_at": clock.iso(q.created_at),
                "link": links.get(q.owner_id),
                "replies": [
                    {
                        "text": r.text,
                        "by_label": _who(names, r.by_account_id, r.firm_id),
                        "created_at": clock.iso(r.created_at),
                    }
                    for r in replies.get(q.id, [])
                ],
                "actions": [{"verb": "reply", "label": REPLY_LABEL}] if may_reply else [],
            }
        )
    return {"items": items}
