"""公司端的支援授權（命令、清單、通知信與到期工作）。

- `support_grant.create {hours: 1|24|72, operator_id?}`（`support:grant`，只有 owner）：建立授權，
  從現在起 `hours` 小時有效；`operator_id` 指定只讓那一位營運人員進入（必須是有支援能力、未停用
  的營運人員，否則 422 `operator_invalid`）。結果是授權 id。排入 `support.grant_expired`
  （`run_after = expires_at`），寄信給所有 owner。
- `support_grant.revoke`：撤銷有效的授權（已到期或已撤銷 409 `support_grant_closed`），同時刪除
  依這個授權的支援工作階段（下一個請求就 404），寄信給所有 owner。
- 兩個命令在公司唯讀時都可以執行（`limits.READ_ONLY_REQUIRED` 的 `support_grant.*`）。
- `grants_view(ctx)`：`GET /api/v1/company/support-grants` 的內容（preflight R-29：說明句與時長選項
  也由後端給）。
- 到期工作 `support.grant_expired`：刪除依這個授權的支援工作階段（含沒有兌換的入口），授權沒有
  被撤銷時寄「已到期」給所有 owner（撤銷時已寄過）。

信件只寄給公司自己的 owner，內容不含營運人員的 email。
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, text
from sqlmodel import Session, col, select

from src.core import clock
from src.core.problem import Problem
from src.modules.auth import service as auth_service
from src.modules.platform_admin.entity import SUPPORT_VIEW, OperatorRow, roles_for
from src.modules.support.entity import (
    ACTIVE,
    HOURS_OPTIONS,
    SupportGrantRow,
    SupportSessionRow,
    parse_grant_id,
)
from src.platform import audit, jobs, permissions
from src.platform.context import CommandContext

MODULE = "support"
CREATE = "support_grant.create"
REVOKE = "support_grant.revoke"
PERMISSION = "support:grant"
TARGET = "support_grant"
EXPIRED_KIND = "support.grant_expired"
LIST_MAX = 50
SUBJECT_PREFIX = "【星軌 ERP】"
# 畫面說明句（給前端；`{hours}` 換成時長）
EXPLAIN = (
    "平台支援人員可以查看您公司的資料畫面，包括成本、毛利與會計帳務，不能新增、修改或刪除任何"
    "資料，也不能下載或匯出檔案；每一次查看都會記在操作紀錄；{hours} 小時後自動失效，"
    "您也可以隨時撤銷。"
)
STATUS_LABELS = {"active": "有效", "expired": "已到期", "revoked": "已撤銷"}

audit.register_target(TARGET, "支援授權")


def grant_missing() -> Problem:
    return Problem(404, "support_grant_missing", "找不到有效的支援授權")


def invalid(message: str, code: str = "payload_invalid") -> Problem:
    return Problem(422, code, message)


def _hours(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in HOURS_OPTIONS:
        raise invalid("時長只能選 1、24 或 72 小時", "hours_invalid")
    return value


def _operator(db: Session, value: object) -> OperatorRow | None:
    """指定的營運人員：有支援能力（`support.view`）、未停用；空值表示不指定。"""
    if value is None or value == "":
        return None
    try:
        key = uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        key = None
    row = db.get(OperatorRow, key) if key is not None else None
    if row is None or row.disabled_at is not None or row.role not in roles_for(SUPPORT_VIEW):
        raise invalid("找不到這位平台支援人員，請確認後再試", "operator_invalid")
    return row


def _taipei(value: datetime) -> str:
    return value.astimezone(clock.TAIPEI).strftime("%Y/%m/%d %H:%M")


def _mail(ctx_db: Session, company_id: uuid.UUID, subject: str, body: str) -> list[tuple]:
    return [
        (email, f"{SUBJECT_PREFIX}{subject}", body)
        for email in permissions.owner_emails(ctx_db, company_id)
    ]


def _created_mail(company: str, row: SupportGrantRow, operator: OperatorRow | None) -> str:
    who = f"（只限 {operator.display_name}）" if operator is not None else ""
    return (
        f"{auth_service.MAIL_GREETING}\n\n"
        f"「{company}」已允許平台支援人員查看公司資料{who}，支援授權 #{row.id}。\n\n"
        f"{EXPLAIN.format(hours=row.hours)}\n"
        f"授權到 {_taipei(row.expires_at)} 自動失效。\n\n"
        "如果這不是您公司的人建立的，請登入後到『支援授權』撤銷。\n"
    )


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    """命令 `support_grant.create` 的 handler：回傳授權 id。"""
    if set(body) - {"hours", "operator_id"}:
        raise invalid("參數不符")
    hours = _hours(body.get("hours"))
    company = ctx.require_workspace()
    operator = _operator(ctx.db, body.get("operator_id"))
    if ctx.account is None:
        raise Problem(403, "permission_denied", "您的角色沒有這項操作的權限")
    row = SupportGrantRow(
        company_id=company.id,
        created_by=ctx.account.id,
        operator_id=operator.id if operator is not None else None,
        starts_at=ctx.now,
        expires_at=ctx.now + timedelta(hours=hours),
    )
    ctx.db.add(row)
    ctx.db.flush()
    assert row.id is not None
    jobs.enqueue(
        ctx,
        EXPIRED_KIND,
        {"grant_id": row.id},
        run_after=row.expires_at,
        dedup_key=f"support_grant:{row.id}",
    )
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(row.id),
        changes={"hours": hours, "operator_id": str(row.operator_id) if row.operator_id else None},
    )
    ctx.mails.extend(
        _mail(
            ctx.db,
            company.id,
            "已允許平台支援人員查看公司資料",
            _created_mail(company.company_name, row, operator),
        )
    )
    return str(row.id)


def revoke(ctx: CommandContext, grant_id: str) -> str:
    """命令 `support_grant.revoke` 的 handler：撤銷這家公司的有效授權。"""
    company = ctx.require_workspace()
    key = parse_grant_id(grant_id)
    row = None
    if key is not None:
        row = ctx.db.exec(
            select(SupportGrantRow)
            .where(SupportGrantRow.id == key, SupportGrantRow.company_id == company.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
    if row is None:
        raise grant_missing()
    if row.status(ctx.now) != ACTIVE:
        raise Problem(409, "support_grant_closed", "這個支援授權已經到期或撤銷")
    if ctx.account is None:
        raise Problem(403, "permission_denied", "您的角色沒有這項操作的權限")
    row.revoked_at = ctx.now
    row.revoked_by = ctx.account.id
    ctx.db.add(row)
    # 依這個授權的支援工作階段一併刪除（每個請求本來就會重新檢查授權，這裡讓它立刻消失）
    ctx.db.execute(delete(SupportSessionRow).where(col(SupportSessionRow.grant_id) == row.id))
    audit.note(ctx, target_kind=TARGET, target_id=str(row.id), changes=None)
    ctx.mails.extend(
        _mail(
            ctx.db,
            company.id,
            "支援授權已撤銷",
            f"{auth_service.MAIL_GREETING}\n\n「{company.company_name}」的支援授權 #{row.id} "
            f"已在 {_taipei(ctx.now)} 撤銷，平台支援人員不能再查看公司資料。\n",
        )
    )
    return str(row.id)


_LIST = text(
    "SELECT g.id, g.starts_at, g.expires_at, g.revoked_at, g.operator_id, o.display_name "
    "FROM support_grant g LEFT JOIN platform_operator o ON o.id = g.operator_id "
    "WHERE g.company_id = :c ORDER BY g.starts_at DESC, g.id DESC LIMIT :n"
)


def _status(row: Any, now: datetime) -> str:
    if row.revoked_at is not None:
        return "revoked"
    return "expired" if now >= row.expires_at else "active"


def grants_view(ctx: CommandContext) -> dict[str, Any]:
    """`{explain, hours_options: [{value, label, explain}], grants: [{id, hours, operator_name,
    starts_at, expires_at, status, status_label}]}`，新的在前（最多 50 筆）。"""
    company = ctx.require_workspace()
    rows = ctx.db.execute(_LIST, {"c": company.id, "n": LIST_MAX})
    grants = []
    for r in rows:
        status = _status(r, ctx.now)
        grants.append(
            {
                "id": r.id,
                "hours": round((r.expires_at - r.starts_at).total_seconds() / 3600),
                "operator_name": r.display_name,
                "starts_at": clock.iso(r.starts_at),
                "expires_at": clock.iso(r.expires_at),
                "status": status,
                "status_label": STATUS_LABELS[status],
            }
        )
    return {
        "explain": EXPLAIN,
        "hours_options": [
            {"value": h, "label": f"{h} 小時", "explain": EXPLAIN.format(hours=h)}
            for h in HOURS_OPTIONS
        ],
        "grants": grants,
    }


# --- 到期工作 ----------------------------------------------------------------------------

_COMPANY_NAME = text("SELECT company_name FROM workspace WHERE id = :c")


def close_expired(db: Session, grant_id: int) -> list[tuple]:
    """授權到期的收尾：刪除依這個授權的支援工作階段（含沒有兌換的入口），回傳要寄的到期通知
    （授權存在、沒有被撤銷時寄給所有 owner；撤銷時已寄過）。呼叫端提交後再寄。"""
    db.execute(delete(SupportSessionRow).where(col(SupportSessionRow.grant_id) == grant_id))
    row = db.get(SupportGrantRow, grant_id)
    if row is None or row.revoked_at is not None:
        return []
    name = db.execute(_COMPANY_NAME, {"c": row.company_id}).scalar() or ""
    return _mail(
        db,
        row.company_id,
        "支援授權已到期",
        f"{auth_service.MAIL_GREETING}\n\n「{name}」的支援授權 #{row.id} 已在 "
        f"{_taipei(row.expires_at)} 到期，平台支援人員不能再查看公司資料。\n",
    )


def run_expired(job: jobs.JobContext) -> None:
    """背景工作 `support.grant_expired`：在授權到期時刪除依它的支援工作階段，提交後寄信給 owner
    （不寫業務資料）。"""
    grant_id = job.job.payload.get("grant_id")
    if not isinstance(grant_id, int) or isinstance(grant_id, bool):
        return
    with Session(job.engine) as db:
        try:
            mails = close_expired(db, grant_id)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    for to, subject, body in mails:
        auth_service.deliver(job.settings, to, subject, body)


jobs.register_kind(EXPIRED_KIND, run_expired)
