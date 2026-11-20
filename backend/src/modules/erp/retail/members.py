"""零售會員（`rtl_member`，子專案 2 §5.12）。

- `member_no`：沒填時 `next_code(ctx, "M")`（`M000001`）；以商品編號的規則正規化
  （`normalize_code`：NFKC、去頭尾空白、casefold）後公司內唯一，否則 409 `code_taken`；
- `phone`：照輸入保存，比對用 `phone_key`（`core.text.digits_only`，只留數字）；非空時公司內唯一，
  否則 409 `phone_taken`（`0912-345-678` 與 `0912345678` 是同一支）；
- 個資欄位 `name`、`phone`、`email`、`birthday` 的稽核只記 `{"changed": true}`；
- 服務函式 `create_member(ctx, body) -> str`、`update_member(ctx, body, rid, version) -> str`
  給 HTTP 與子專案 6 的搬遷共用（同一套規則）；
- `history`：門市銷售中帶這位會員（會員編號或手機）的明細，以及買方手機只留數字後等於
  `phone_key` 的訂單（通路訂單）。
"""

import re
import uuid
from typing import Any

from sqlalchemy import or_, select, text

from src.core import clock
from src.core.problem import Problem, ensure
from src.core.text import digits_only
from src.modules.erp.common import master, routes
from src.modules.erp.common.sequence import next_code
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.retail.entity import MemberRow, StoreSaleLineRow, StoreSaleRow
from src.modules.privacy import mask
from src.platform import audit, limits_counted
from src.platform.context import CommandContext

TARGET = "member"
CODE_PREFIX = "M"
MEMBER_NO_MAX = 40
NAME_MAX = 200
PHONE_MAX = 50
EMAIL_MAX = 200
NOTES_MAX = 2000
HISTORY_MAX = 200
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
PERSONAL_FIELDS = frozenset({"name", "phone", "email", "birthday"})
ALLOWED = frozenset({"member_no", "name", "phone", "email", "birthday", "joined_on", "notes"})
_LIMIT_RE = re.compile(r"[0-9]{1,3}", re.ASCII)

audit.register_table(
    MemberRow.__tablename__,
    ("member_no", "name", "phone", "email", "birthday", "joined_on", "notes", "archived_at"),
    personal=PERSONAL_FIELDS,
)
audit.register_target(TARGET, "會員")
limits_counted.register_table(MemberRow, "會員")


def member_missing() -> Problem:
    return Problem(404, "member_missing", "找不到這位會員")


def get_member(
    ctx: CommandContext, member_id: object, *, expect_version: int | None = None
) -> MemberRow:
    return master.load_row(
        ctx,
        MemberRow,
        {"workspace_id": ctx.require_workspace().id},
        member_id,
        member_missing(),
        expect_version=expect_version,
    )


# --- 欄位 -------------------------------------------------------------------------------


def _taken(ctx: CommandContext, column: Any, value: str, exclude: uuid.UUID | None) -> bool:
    stmt = select(MemberRow.id).where(
        MemberRow.workspace_id == ctx.require_workspace().id, column == value
    )
    return any(i != exclude for i in ctx.db.execute(stmt).scalars())


def _member_no(ctx: CommandContext, value: object, exclude: uuid.UUID | None) -> tuple[str, str]:
    no = master.text_value(value, field="member_no", max_len=MEMBER_NO_MAX, required=True)
    assert no is not None
    key = normalize_code(no)
    ensure(key != "", 422, "fields_invalid", "會員編號不正確")
    if _taken(ctx, MemberRow.member_no_key, key, exclude):
        raise Problem(409, "code_taken", "這個會員編號已經有人使用")
    return no, key


def _auto_no(ctx: CommandContext) -> tuple[str, str]:
    """流水號會員編號；跳過已被手動輸入佔用的號碼。"""
    for _ in range(1000):
        no = next_code(ctx, CODE_PREFIX)
        key = normalize_code(no)
        if not _taken(ctx, MemberRow.member_no_key, key, None):
            return no, key
    raise RuntimeError("會員編號流水號用盡")


def _phone(
    ctx: CommandContext, value: object, exclude: uuid.UUID | None
) -> tuple[str | None, str | None]:
    phone = master.text_value(value, field="phone", max_len=PHONE_MAX)
    if phone is None:
        return None, None
    key = digits_only(phone)
    if key == "":
        raise Problem(422, "fields_invalid", "手機號碼要有數字", detail={"field": "phone"})
    if _taken(ctx, MemberRow.phone_key, key, exclude):
        raise Problem(409, "phone_taken", "這支手機號碼已經登記給另一位會員")
    return phone, key


def _email(value: object) -> str | None:
    email = master.text_value(value, field="email", max_len=EMAIL_MAX)
    # 只檢查格式不帶值（避免把個資寫進錯誤訊息或日誌）
    if email is not None and "@" not in email:
        raise Problem(422, "fields_invalid", "Email 格式不正確", detail={"field": "email"})
    return email


def _date(value: object, field: str) -> Any:
    if value is None or value == "":
        return None
    return routes.parse_date(value, "fields_invalid", "日期格式不正確")


def _apply(ctx: CommandContext, row: MemberRow, body: dict[str, Any]) -> None:
    exclude = row.id
    if "name" in body:
        name = master.text_value(body["name"], field="name", max_len=NAME_MAX, required=True)
        row.name = name  # type: ignore[assignment]
    if "member_no" in body:
        row.member_no, row.member_no_key = _member_no(ctx, body["member_no"], exclude)
    if "phone" in body:
        row.phone, row.phone_key = _phone(ctx, body["phone"], exclude)
    if "email" in body:
        row.email = _email(body["email"])
    if "birthday" in body:
        row.birthday = _date(body["birthday"], "birthday")
    if "joined_on" in body:
        row.joined_on = _date(body["joined_on"], "joined_on") or row.joined_on
    if "notes" in body:
        row.notes = master.text_value(body["notes"], field="notes", max_len=NOTES_MAX)


# --- 服務函式（HTTP 與搬遷共用） ----------------------------------------------------------


def create_member(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    """新增會員，回傳會員 id。"""
    master.only_keys(body, ALLOWED)
    if "name" not in body:
        raise Problem(422, "fields_invalid", "這個欄位必填", detail={"field": "name"})
    company = ctx.require_workspace()
    if body.get("member_no") not in (None, ""):
        no, key = _member_no(ctx, body["member_no"], None)
    else:
        no, key = _auto_no(ctx)
    row = MemberRow(
        workspace_id=company.id,
        member_no=no,
        member_no_key=key,
        name="",
        joined_on=dl.today(ctx),
        **master.now_fields(ctx),
    )
    _apply(ctx, row, {k: v for k, v in body.items() if k != "member_no"})
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update_member(
    ctx: CommandContext, body: dict[str, Any], rid: object, version: int | None
) -> str:
    """修改會員：`rid` 是會員 id，`version` 是紀錄版本（`If-Match-Record`），回傳會員 id。"""
    master.only_keys(body, ALLOWED)
    row = get_member(ctx, rid, expect_version=version)
    ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
    # 業務、倉管看到的是遮罩值（子專案 6 Task 20）：原樣存回時不改
    body = mask.keep_unmasked(body, MemberRow.__tablename__, row)
    _apply(ctx, row, body)
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def _set_archived(ctx: CommandContext, rid: object, version: int | None, archived: bool) -> str:
    row = get_member(ctx, rid, expect_version=version)
    if archived:
        ensure(row.archived_at is None, 409, "record_archived", "這筆資料已封存")
        row.archived_at = ctx.now
    else:
        ensure(row.archived_at is not None, 409, "record_not_archived", "這筆資料沒有封存")
        row.archived_at = None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(row.id)


def archive_member(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    return _set_archived(ctx, rid, version, True)


def restore_member(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    return _set_archived(ctx, rid, version, False)


# --- 比對（門市銷售匯入） -------------------------------------------------------------------


def match_members(ctx: CommandContext, values: set[str]) -> dict[str, uuid.UUID | None]:
    """檔案的「會員」欄（會員編號或手機）→ 會員 id：先以會員編號（正規化後完全相符），
    找不到再以手機（只留數字後完全相符）；封存的會員視為找不到。"""
    company = ctx.require_workspace()
    codes = {v: normalize_code(v) for v in values}
    phones = {v: digits_only(v) for v in values}
    base = select(MemberRow).where(
        MemberRow.workspace_id == company.id, MemberRow.archived_at.is_(None)
    )
    by_code: dict[str, uuid.UUID] = {}
    by_phone: dict[str, uuid.UUID] = {}
    wanted_codes = {k for k in codes.values() if k}
    wanted_phones = {k for k in phones.values() if k}
    if wanted_codes:
        stmt = base.where(MemberRow.member_no_key.in_(wanted_codes))
        by_code = {r.member_no_key: r.id for r in ctx.db.execute(stmt).scalars()}
    if wanted_phones:
        stmt = base.where(MemberRow.phone_key.in_(wanted_phones))
        by_phone = {r.phone_key or "": r.id for r in ctx.db.execute(stmt).scalars()}
    return {v: by_code.get(codes[v]) or by_phone.get(phones[v]) for v in values}


# --- 輸出 -------------------------------------------------------------------------------


def member_out(row: MemberRow, ctx: CommandContext | None = None) -> dict[str, Any]:
    """會員的輸出；給 `ctx` 時依身分遮罩電話（業務、倉管，子專案 6 Task 20）。"""
    out = {
        "id": str(row.id),
        "member_no": row.member_no,
        "name": row.name,
        "phone": row.phone,
        "email": row.email,
        "birthday": row.birthday.isoformat() if row.birthday else None,
        "joined_on": row.joined_on.isoformat(),
        "notes": row.notes,
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
    }
    return mask.mask_personal(ctx, MemberRow.__tablename__, out) if ctx is not None else out


EXPORT_HEADER = ["會員編號", "姓名", "手機", "Email", "生日", "加入日期"]


def export_rows(ctx: CommandContext, limit: int) -> tuple[list[str], list[list[Any]]]:
    """會員清單匯出的列（依建立順序，未封存），與畫面清單相同的遮罩。"""
    company = ctx.require_workspace()
    stmt = (
        select(MemberRow)
        .where(MemberRow.workspace_id == company.id, MemberRow.archived_at.is_(None))
        .order_by(MemberRow.seq)
        .limit(limit)
    )
    rows = []
    for row in ctx.db.execute(stmt).scalars():
        out = member_out(row, ctx)
        rows.append(
            [
                out["member_no"],
                out["name"],
                out["phone"],
                out["email"],
                out["birthday"],
                out["joined_on"],
            ]
        )
    return EXPORT_HEADER, rows


def _limit(value: str | None) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    if _LIMIT_RE.fullmatch(value) is None or not 1 <= int(value) <= MAX_LIMIT:
        raise Problem(422, "query_invalid", "查詢條件不正確")
    return int(value)


def list_members(
    ctx: CommandContext,
    *,
    q: str | None,
    include_archived: bool,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    """`{items, next_cursor}`，依建立順序；`q` 比對姓名、會員編號（部分相符）與手機數字。"""
    company = ctx.require_workspace()
    n = _limit(limit)
    stmt = select(MemberRow).where(MemberRow.workspace_id == company.id)
    if not include_archived:
        stmt = stmt.where(MemberRow.archived_at.is_(None))
    term = master.query_text(q)
    if term is not None:
        pattern = f"%{master.escape_like(term)}%"
        conds = [
            MemberRow.name.ilike(pattern, escape="\\"),
            MemberRow.member_no.ilike(pattern, escape="\\"),
        ]
        digits = digits_only(term)
        if digits:
            conds.append(MemberRow.phone_key.like(f"%{digits}%"))
        stmt = stmt.where(or_(*conds))
    after = master.cursor_value(cursor)
    if after is not None:
        stmt = stmt.where(MemberRow.seq > after)
    rows = list(ctx.db.execute(stmt.order_by(MemberRow.seq).limit(n + 1)).scalars())
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [member_out(r, ctx) for r in rows],
        "next_cursor": str(rows[-1].seq) if more else None,
    }


_ORDERS_BY_PHONE = text(
    "SELECT id, doc_no, doc_date, channel_account_id, buyer ->> 'phone' AS phone FROM sal_order "
    "WHERE workspace_id = :c AND status <> 'voided' AND buyer ->> 'phone' IS NOT NULL "
    "AND regexp_replace(normalize(buyer ->> 'phone', NFKC), '[^0-9]', '', 'g') = :key "
    "ORDER BY doc_date DESC, seq DESC LIMIT :n"
)


def history(ctx: CommandContext, member: MemberRow) -> dict[str, Any]:
    """`{items: [{kind, kind_label, doc_id, doc_no, doc_date, item_name?, qty?}]}`，新的在前。"""
    company = ctx.require_workspace()
    items: list[dict[str, Any]] = []
    stmt = (
        select(StoreSaleLineRow, StoreSaleRow.doc_no, StoreSaleRow.doc_date)
        .join(
            StoreSaleRow,
            (StoreSaleRow.workspace_id == StoreSaleLineRow.workspace_id)
            & (StoreSaleRow.id == StoreSaleLineRow.doc_id),
        )
        .where(StoreSaleLineRow.workspace_id == company.id)
        .where(StoreSaleLineRow.member_id == member.id)
        .where(StoreSaleRow.status == "posted")
        .order_by(StoreSaleRow.doc_date.desc(), StoreSaleRow.seq.desc(), StoreSaleLineRow.line_no)
        .limit(HISTORY_MAX)
    )
    found = ctx.db.execute(stmt).all()
    names = dl.Names(ctx).load({line.item_id for line, _, _ in found})
    for line, doc_no, doc_date in found:
        items.append(
            {
                "kind": StoreSaleRow.__tablename__,
                "kind_label": "門市銷售",
                "doc_id": str(line.doc_id),
                "doc_no": doc_no,
                "doc_date": doc_date.isoformat(),
                "item_name": names.item(line.item_id)["item_name"],
                "qty": dl.fmt(line.qty),
            }
        )
    if member.phone_key:
        params = {"c": company.id, "key": member.phone_key, "n": HISTORY_MAX}
        for row in ctx.db.execute(_ORDERS_BY_PHONE, params).all():
            # SQL 先篩，再以同一個 digits_only 確認「對得上」的定義完全相同
            if digits_only(row.phone) != member.phone_key:
                continue
            items.append(
                {
                    "kind": "sal_order",
                    "kind_label": "通路訂單" if row.channel_account_id else "訂單",
                    "doc_id": str(row.id),
                    "doc_no": row.doc_no,
                    "doc_date": row.doc_date.isoformat(),
                }
            )
    items.sort(key=lambda h: (h["doc_date"], h["doc_no"]), reverse=True)
    return {"items": items[:HISTORY_MAX]}
