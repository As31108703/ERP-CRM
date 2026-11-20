"""正式模式的公司、成員與邀請。

- 公司就是升級後的工作區（`workspace` 列，`session_id` 為 NULL、有統一編號）。建立時選擇
  正式模式的產業範本，啟用的模組只限 production_ready，不建立任何示範資料，並進入新手引導。
- 成員：`membership`（active／removed，移除時保留紀錄）與 `membership_role`（可兼任）。
  每家公司至少一位有效的 owner。
- 邀請：owner 輸入 email 與角色後寄出，權杖只存 sha256，7 天內有效、只能用一次。接受時
  登入帳號的 email 必須與邀請相同；自架版不開放註冊，被邀請的人以邀請連結設定密碼建立帳號
  （權杖能證明擁有信箱，帳號直接視為已驗證）。

建立公司、接受邀請與切換公司是帳號層級的操作，走 `CommandPipeline.auth_write`；
其餘在公司範圍內執行，走 `CommandPipeline.mutate` 與 `company_read`（檢查 §5.5 的權限）。
"""

import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import new_id, token_hex
from src.core.problem import Problem, ensure
from src.middleware.session import hash_token
from src.modules.auth import invite_mail, passwords, throttle, tokens
from src.modules.auth import service as auth_service
from src.modules.auth.entity import AccountRow, AuthSessionRow
from src.modules.catalog.templates import get_template, resolve_modules
from src.modules.company import hooks
from src.modules.company import tax_id as tax_ids
from src.modules.company.entity import (
    ACTIVE,
    REMOVED,
    InvitationRow,
    MembershipRoleRow,
    MembershipRow,
)
from src.modules.guide.entity import GUIDED, GuideStateRow
from src.modules.legal import service as legal_service
from src.platform import audit, limits, permissions
from src.platform.context import CommandContext, WorkspaceRow

NAME_MAX = 100
INVITE_TTL = tokens.TTL["invite"]
# 自架版建立公司時的交易鎖（只能有一家公司，並行建立也只會成功一次）
_SINGLE_COMPANY_LOCK = 7311
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
# 受邀人收件匣（`GET /api/v1/auth/invitations`）的邀請種類
INVITATION_KIND = "company"


# --- 共用 ----------------------------------------------------------------------------


def company_out(workspace: WorkspaceRow) -> dict[str, Any]:
    return {
        "id": str(workspace.id),
        "name": workspace.company_name,
        "tax_id": workspace.tax_id,
        "industry": workspace.industry,
    }


def normalize_name(value: object) -> str:
    name = value.strip() if isinstance(value, str) else ""
    ensure(0 < len(name) <= NAME_MAX, 422, "name_invalid", f"公司名稱需為 1 到 {NAME_MAX} 個字元")
    return name


def parse_roles(value: object, settings: Settings) -> list[str]:
    """角色清單：至少一個、不重複，且是這個部署可以直接指派的角色，否則 422 roles_invalid。"""
    allowed = permissions.assignable_roles(settings.app.deployment)
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(r, str) and r in allowed for r in value)
        or len(set(value)) != len(value)
    ):
        raise Problem(422, "roles_invalid", "請選擇有效的角色")
    return sorted(value)


def _parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _only_keys(
    body: dict[str, Any], allowed: set[str], *, required: set[str] = frozenset()
) -> None:
    ensure(
        set(body) <= allowed and required <= set(body),
        422,
        "payload_invalid",
        "參數不符",
    )


def companies_of(
    db: Session, account_id: uuid.UUID, deployment: str = "cloud"
) -> list[dict[str, Any]]:
    """帳號有效成員資格的公司（未封存），含角色；依公司名稱排序。

    角色依部署過濾（`permissions.direct_roles`）：雲端版直接寫在成員角色裡的 bookkeeper
    不算，只剩這個角色的公司不列出。"""
    rows = db.execute(
        text(
            """
            SELECT w.id, w.company_name, w.tax_id,
                   array_agg(r.role ORDER BY r.role) AS roles
            FROM membership m
            JOIN workspace w ON w.id = m.company_id
            JOIN membership_role r ON r.company_id = m.company_id AND r.account_id = m.account_id
            WHERE m.account_id = :account AND m.status = 'active'
              AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
              AND r.role = ANY(:roles)
            GROUP BY w.id, w.company_name, w.tax_id
            ORDER BY w.company_name, w.id
            """
        ),
        {"account": account_id, "roles": list(permissions.assignable_roles(deployment))},
    )
    return [
        {
            "id": str(r.id),
            "name": r.company_name,
            "tax_id": r.tax_id,
            "roles": list(r.roles),
            "role_labels": permissions.role_labels(list(r.roles)),
        }
        for r in rows
    ]


def _set_active_company(db: Session, session: AuthSessionRow, company_id: uuid.UUID) -> str:
    """記住目前的公司並輪換 csrf（§5.6：登入與切換公司時輪換），回傳新的 csrf。

    在公司列鎖之後執行（鎖的順序：公司列 → 工作階段列）；工作階段已被並行的請求作廢時
    401 auth_required。"""
    csrf = token_hex(32)
    updated = db.execute(
        update(AuthSessionRow)
        .where(AuthSessionRow.id == session.id)  # type: ignore[arg-type]
        .values(active_company_id=company_id, csrf=csrf)
        .returning(AuthSessionRow.id)  # type: ignore[arg-type]
        .execution_options(synchronize_session=False)
    ).first()
    if updated is None:
        raise Problem(401, "auth_required", "請先登入")
    set_committed_value(session, "active_company_id", company_id)
    set_committed_value(session, "csrf", csrf)
    return csrf


def _lock_company(db: Session, company_id: uuid.UUID) -> WorkspaceRow | None:
    """鎖住公司列（與公司範圍的命令相同的鎖），成員異動因此與命令依序執行。"""
    return db.exec(
        select(WorkspaceRow)
        .where(
            WorkspaceRow.id == company_id,
            col(WorkspaceRow.tax_id).is_not(None),
            col(WorkspaceRow.archived_at).is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


# --- 建立公司 ------------------------------------------------------------------------


def create_company(
    db: Session,
    settings: Settings,
    account_id: uuid.UUID,
    *,
    tax_id: object,
    name: object,
    industry: object,
    now: datetime,
) -> WorkspaceRow:
    """建立公司，建立者成為 owner，並進入新手引導。檢查順序：統一編號、名稱、範本；
    自架版已有公司時 409 single_company；統一編號已被使用時 409 tax_id_taken。呼叫端提交。

    建立公司不是公司範圍內的命令，不增加 seq、不寫 history（新手引導的第一步固定為已完成）。"""
    valid_tax_id = tax_ids.validate(tax_id)
    company_name = normalize_name(name)
    template = get_template(industry, production=True)
    # 正式模式只啟用 production_ready 的模組（不含模擬專用模組），不建立示範資料
    modules = resolve_modules(template.id, None, production=True)
    if settings.app.deployment == "self_hosted":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SINGLE_COMPANY_LOCK})
        exists = db.execute(
            text("SELECT 1 FROM workspace WHERE tax_id IS NOT NULL LIMIT 1")
        ).first()
        if exists is not None:
            raise Problem(409, "single_company", "自架版只能有一家公司")
    # 其他模組登記的建立前檢查（例如雲端版每個帳號同時試用中的公司上限），在寫入公司列之前
    hooks.run_prechecks(db, settings, account_id)
    company_id = uuid.uuid4()
    inserted = db.execute(
        pg_insert(WorkspaceRow.__table__)
        .values(
            id=company_id,
            session_id=None,
            generation_id=new_id(),
            industry=template.id,
            company_name=company_name,
            modules=modules,
            template_version=template.version,
            schema_version=1,
            created_at=now,
            tax_id=valid_tax_id,
            seq=0,
        )
        # 與唯一索引 `workspace_tax_id_idx` 的條件相同：已釋出的統一編號（停用期滿刪除、平台釋出）
        # 不再占用，可以再建立公司（子專案 6 Task 10）
        .on_conflict_do_nothing(
            index_elements=["tax_id"],
            index_where=text("tax_id IS NOT NULL AND tax_id_released_at IS NULL"),
        )
        .returning(WorkspaceRow.__table__.c.id)
    ).first()
    if inserted is None:
        raise Problem(409, "tax_id_taken", "這個統一編號已經建立過公司")
    db.add(
        MembershipRow(company_id=company_id, account_id=account_id, status=ACTIVE, joined_at=now)
    )
    db.flush()
    db.add(MembershipRoleRow(company_id=company_id, account_id=account_id, role=permissions.OWNER))
    db.add(
        GuideStateRow(
            workspace_id=company_id,
            mode=GUIDED,
            flow=None,
            started_version=0,
            created_at=now,
            updated_at=now,
        )
    )
    db.flush()
    company = db.get(WorkspaceRow, company_id)
    assert company is not None
    # 其他模組登記的建立公司掛鉤（例如正式版進銷存的開帳日），在同一個交易內
    hooks.run(db, company, now, settings=settings)
    db.flush()
    return company


def create(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /api/v1/company {tax_id, name, industry, accept_dpa?}`：只需登入（帳號一定已驗證
    email）。雲端版有生效的個資委託處理條款時必須帶 `accept_dpa: 目前版本`，老闆代表公司同意
    （否則 409 legal_acceptance_required，公司不會建立）；其他欄位的檢查在前。"""
    account, session = ctx.require()
    _only_keys(body, {"tax_id", "name", "industry", "accept_dpa"})
    company = create_company(
        ctx.db,
        ctx.settings,
        account.id,
        tax_id=body.get("tax_id"),
        name=body.get("name"),
        industry=body.get("industry"),
        now=ctx.now,
    )
    if legal_service.enabled(ctx.settings):
        documents = legal_service.check_company(ctx.db, body.get("accept_dpa"), ctx.now)
        legal_service.record(
            ctx.db, documents, ctx.now, ctx.ip, account_id=account.id, company_id=company.id
        )
    csrf = _set_active_company(ctx.db, session, company.id)
    fields = {
        "company_name": company.company_name,
        "tax_id": company.tax_id,
        "industry": company.industry,
    }
    audit.record(
        ctx,
        "company.create",
        "company",
        str(company.id),
        audit.diff({}, fields, frozenset()),
        company_id=company.id,
    )
    return {"company": company_out(company), "roles": [permissions.OWNER], "csrf": csrf}


# --- 切換公司 ------------------------------------------------------------------------


def switch(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /api/v1/company/switch {company_id}`：記住目前的公司，並輪換 csrf（§5.6）。
    沒有存取權時 404 company_missing。"""
    account, session = ctx.require()
    _only_keys(body, {"company_id"}, required={"company_id"})
    company_id = _parse_uuid(body["company_id"])
    if company_id is None:
        raise permissions.company_missing()
    roles, firm_id = permissions.effective_roles(
        ctx.db, account.id, company_id, deployment=ctx.settings.app.deployment
    )
    csrf = _set_active_company(ctx.db, session, company_id)
    # 記帳士以委任身分切進客戶公司時，紀錄帶代表的事務所
    audit.record(
        ctx,
        "company.switch",
        "company",
        str(company_id),
        None,
        company_id=company_id,
        firm_id=firm_id,
    )
    return {"active_company_id": str(company_id), "csrf": csrf, "roles": sorted(roles)}


# --- 公司資料 ------------------------------------------------------------------------


def read(ctx: CommandContext) -> dict[str, Any]:
    company = ctx.require_workspace()
    return {
        "company": company_out(company)
        | {"modules": list(company.modules), "created_at": clock.iso(company.created_at)}
    }


def update_company(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`PATCH /api/v1/company {name?, industry?}`。統一編號不能修改（一個統一編號就是一家公司）。"""
    ensure(body and set(body) <= {"name", "industry"}, 422, "payload_invalid", "參數不符")
    company = ctx.require_workspace()
    if "name" in body:
        company.company_name = normalize_name(body["name"])
    if "industry" in body:
        # 只改產業標示；啟用的模組不變
        company.industry = get_template(body["industry"], production=True).id
    ctx.db.add(company)
    # 名稱與產業的差異由稽核紀錄的通用方式推得（見 entity 的登記）
    return str(company.id)


# --- 成員 ----------------------------------------------------------------------------


def _member_roles(db: Session, company_id: uuid.UUID, account_id: uuid.UUID) -> list[str]:
    stmt = (
        select(MembershipRoleRow.role)
        .where(
            MembershipRoleRow.company_id == company_id,
            MembershipRoleRow.account_id == account_id,
        )
        .order_by(col(MembershipRoleRow.role))
    )
    return list(db.exec(stmt))


def members(ctx: CommandContext) -> dict[str, Any]:
    """有效成員與尚未接受的邀請（不含權杖）。"""
    company = ctx.require_workspace()
    rows = ctx.db.exec(
        select(MembershipRow, AccountRow)
        .join(AccountRow, AccountRow.id == MembershipRow.account_id)  # type: ignore[arg-type]
        .where(MembershipRow.company_id == company.id, MembershipRow.status == ACTIVE)
        .order_by(col(MembershipRow.joined_at), col(AccountRow.email_key))
    ).all()
    member_list = []
    for membership, account in rows:
        roles = _member_roles(ctx.db, company.id, account.id)
        member_list.append(
            {
                "account_id": str(account.id),
                "email": account.email,
                "display_name": account.display_name,
                "roles": roles,
                "role_labels": permissions.role_labels(roles),
                "joined_at": clock.iso(membership.joined_at),
            }
        )
    return {
        "members": member_list,
        # 可以指派的角色（邀請、調整角色的勾選項目；名稱與說明由後端定義）
        "role_options": permissions.role_options(ctx.settings.app.deployment),
    }


def pending_invitations(ctx: CommandContext) -> dict[str, Any]:
    """`GET /invitations`：尚未接受、未作廢、未過期的邀請（不含權杖）。需要
    company:manage_members（含受邀人的 email）。"""
    company = ctx.require_workspace()
    invitations = ctx.db.exec(
        select(InvitationRow)
        .where(
            InvitationRow.company_id == company.id,
            col(InvitationRow.accepted_at).is_(None),
            col(InvitationRow.revoked_at).is_(None),
            InvitationRow.expires_at > ctx.now,  # type: ignore[operator]
        )
        .order_by(col(InvitationRow.created_at))
    ).all()
    return {
        "invitations": [
            {
                "id": str(inv.id),
                "email": inv.email,
                "roles": list(inv.roles),
                "role_labels": permissions.role_labels(list(inv.roles)),
                "created_at": clock.iso(inv.created_at),
                "expires_at": clock.iso(inv.expires_at),
            }
            for inv in invitations
        ]
    }


def revoke_invitation(ctx: CommandContext, body: dict[str, Any], invitation_id: str) -> str:
    """`DELETE /invitations/{id}`：作廢尚未接受的邀請（記下 revoked_at，紀錄保留）。
    不存在、屬於其他公司、已接受或已作廢時 404 invitation_missing。"""
    _only_keys(body, set())
    company = ctx.require_workspace()
    target = _parse_uuid(invitation_id)
    row = (
        ctx.db.exec(
            select(InvitationRow)
            .where(
                InvitationRow.id == target,
                InvitationRow.company_id == company.id,
                col(InvitationRow.accepted_at).is_(None),
                col(InvitationRow.revoked_at).is_(None),
            )
            .with_for_update()
        ).first()
        if target is not None
        else None
    )
    if row is None:
        raise Problem(404, "invitation_missing", "找不到這份邀請")
    row.revoked_at = ctx.now
    ctx.db.add(row)
    audit.note(ctx, target_kind="invitation", target_id=str(row.id), changes=None)
    return str(row.id)


def _active_membership(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID | None
) -> MembershipRow | None:
    if account_id is None:
        return None
    row = db.get(MembershipRow, (company_id, account_id))
    return row if row is not None and row.status == ACTIVE else None


def _member_missing() -> Problem:
    return Problem(404, "member_missing", "找不到這位成員")


def _ensure_other_owner(db: Session, company_id: uuid.UUID) -> None:
    """要降級或移除一位 owner 時，公司必須還有另一位有效（成員資格 active、帳號未停用）的
    owner，否則 409 last_owner。"""
    owners = db.execute(
        select(func.count())
        .select_from(MembershipRoleRow)
        .join(
            MembershipRow,
            (MembershipRow.company_id == MembershipRoleRow.company_id)  # type: ignore[arg-type]
            & (MembershipRow.account_id == MembershipRoleRow.account_id),
        )
        .join(AccountRow, AccountRow.id == MembershipRoleRow.account_id)  # type: ignore[arg-type]
        .where(
            MembershipRoleRow.company_id == company_id,
            MembershipRoleRow.role == permissions.OWNER,
            MembershipRow.status == ACTIVE,
            # 停用的帳號不能登入，不算有效的 owner
            col(AccountRow.disabled_at).is_(None),
        )
    ).scalar_one()
    ensure(owners > 1, 409, "last_owner", "公司至少要有一位老闆")


def _replace_roles(
    db: Session, company_id: uuid.UUID, account_id: uuid.UUID, roles: list[str]
) -> None:
    db.execute(
        delete(MembershipRoleRow).where(
            MembershipRoleRow.company_id == company_id,  # type: ignore[arg-type]
            MembershipRoleRow.account_id == account_id,  # type: ignore[arg-type]
        )
    )
    for role in roles:
        db.add(MembershipRoleRow(company_id=company_id, account_id=account_id, role=role))
    db.flush()


def update_member(ctx: CommandContext, body: dict[str, Any], account_id: str) -> str:
    """`PATCH /members/{account_id} {roles[]}`：取代角色；最後一位 owner 不能降級。"""
    _only_keys(body, {"roles"}, required={"roles"})
    roles = parse_roles(body["roles"], ctx.settings)
    company = ctx.require_workspace()
    target = _parse_uuid(account_id)
    if _active_membership(ctx.db, company.id, target) is None:
        raise _member_missing()
    assert target is not None
    current = _member_roles(ctx.db, company.id, target)
    if permissions.OWNER in current and permissions.OWNER not in roles:
        _ensure_other_owner(ctx.db, company.id)
    # 只有記帳士角色的成員改為佔名額的角色時，計入方案的成員數上限（子專案 6）
    limits.check_seats(
        ctx.db,
        ctx.settings,
        company.id,
        ctx.now,
        adding=int(limits.takes_seat(roles) and not limits.takes_seat(current)),
    )
    _replace_roles(ctx.db, company.id, target, roles)
    audit.note(
        ctx,
        target_kind="member",
        target_id=str(target),
        changes=audit.diff({"roles": current}, {"roles": roles}, frozenset()),
    )
    return str(target)


def remove_member(ctx: CommandContext, body: dict[str, Any], account_id: str) -> str:
    """`DELETE /members/{account_id}`：狀態改為 removed（紀錄與角色保留），下一個請求就失去
    存取權。最後一位 owner 不能移除。"""
    _only_keys(body, set())
    company = ctx.require_workspace()
    target = _parse_uuid(account_id)
    membership = _active_membership(ctx.db, company.id, target)
    if membership is None:
        raise _member_missing()
    assert target is not None
    if permissions.OWNER in _member_roles(ctx.db, company.id, target):
        _ensure_other_owner(ctx.db, company.id)
    membership.status = REMOVED
    membership.removed_at = ctx.now
    ctx.db.add(membership)
    audit.note(
        ctx,
        target_kind="member",
        target_id=str(target),
        changes={"status": {"from": ACTIVE, "to": REMOVED}},
    )
    return str(target)


# --- 邀請 ----------------------------------------------------------------------------


def _invite_mail(settings: Settings, company: WorkspaceRow, token: str) -> tuple[str, str]:
    link = tokens.link(auth_service.public_origin(settings), "invite", token)
    days = INVITE_TTL // timedelta(days=1)
    return (
        "邀請你加入公司",
        f"{auth_service.MAIL_GREETING}\n\n"
        f"你受邀加入「{company.company_name}」（統一編號 {company.tax_id}）。"
        f"請在 {days} 天內開啟以下連結接受邀請：\n{link}\n\n"
        "如果你不認識這家公司，請忽略這封信。\n" + auth_service.INVITE_FOOTER,
    )


def issue_invitation(
    db: Session,
    company: WorkspaceRow,
    *,
    email: str,
    key: str,
    roles: list[str],
    invited_by: uuid.UUID | None,
    now: datetime,
) -> tuple[InvitationRow, str]:
    """建立邀請並回傳 (邀請, 權杖明文)。同一家公司對同一個 email 尚未接受的舊邀請一併作廢，
    只有最新的連結有效。權杖明文只用來組連結，不得寫進日誌或回應。"""
    db.execute(
        update(InvitationRow)
        .where(
            InvitationRow.company_id == company.id,  # type: ignore[arg-type]
            InvitationRow.email_key == key,  # type: ignore[arg-type]
            col(InvitationRow.accepted_at).is_(None),
            col(InvitationRow.revoked_at).is_(None),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    token = token_hex(32)
    row = InvitationRow(
        company_id=company.id,
        email=email,
        email_key=key,
        roles=roles,
        token_hash=hash_token(token),
        invited_by=invited_by,
        created_at=now,
        expires_at=now + INVITE_TTL,
    )
    db.add(row)
    db.flush()
    return row, token


def _member_by_email(db: Session, company_id: uuid.UUID, key: str) -> bool:
    found = db.exec(
        select(MembershipRow.account_id)
        .join(AccountRow, AccountRow.id == MembershipRow.account_id)  # type: ignore[arg-type]
        .where(
            MembershipRow.company_id == company_id,
            MembershipRow.status == ACTIVE,
            AccountRow.email_key == key,
        )
    ).first()
    return found is not None


def invite(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`POST /members/invite {email, roles[]}`：寄出邀請信（提交之後才寄），回傳邀請 id。
    對方已是有效成員時 409 member_exists（改用調整角色）。"""
    _only_keys(body, {"email", "roles"}, required={"email", "roles"})
    roles = parse_roles(body["roles"], ctx.settings)
    email, key = auth_service.parse_email(body["email"])
    company = ctx.require_workspace()
    account = ctx.account
    assert account is not None
    # 命令管線已鎖住公司列；邀請計入發起帳號每小時的上限（與委任、同仁邀請合計）。
    # 邀請人是公司的 owner，超過時直接告知（被擋下的請求隨交易回滾，不計數）
    if not throttle.allow_invite(ctx.db, account.id, ctx.now):
        raise Problem(429, "rate_limit", "這一小時寄出的邀請較多，請稍候再試")
    if _member_by_email(ctx.db, company.id, key):
        raise Problem(409, "member_exists", "這個 email 已經是公司成員")
    # 方案的成員數上限（子專案 6）：記帳士不佔名額
    limits.check_seats(
        ctx.db, ctx.settings, company.id, ctx.now, adding=int(limits.takes_seat(roles))
    )
    row, token = issue_invitation(
        ctx.db,
        company,
        email=email,
        key=key,
        roles=roles,
        invited_by=account.id,
        now=ctx.now,
    )
    # 邀請信有自己的收件人額度，以（這家公司, 收件人）計算（與驗證、重設密碼信分開，大量邀請
    # 不會擋掉收件人自己的驗證與重設密碼信）；付費中的公司不受全域額度限制。超過時照樣建立邀請，
    # 回應加 `mail_deferred`，下一個整點起補寄（受邀人登入後也能在收件匣接受）
    paying = hooks.paying(ctx.db, company.id)
    if throttle.allow_invite_mail(ctx.db, company.id, key, ctx.now, bypass_global=paying):
        ctx.mails.append((email, *_invite_mail(ctx.settings, company, token)))
    else:
        invite_mail.defer(ctx.db, INVITATION_KIND, str(row.id), ctx.now)
        ctx.mail_deferred = True
    # 受邀人的 email 是個資，只記已變更；權杖不寫入
    audit.note(
        ctx,
        target_kind="invitation",
        target_id=str(row.id),
        changes=audit.diff({}, {"email": email, "roles": roles}, _INVITE_PERSONAL),
    )
    return str(row.id)


_INVITE_PERSONAL = frozenset({"email"})


def _token_invalid() -> Problem:
    return Problem(410, "token_invalid", "邀請連結已失效，請對方重新寄送邀請")


_VALID_INVITATION = (
    col(InvitationRow.accepted_at).is_(None),
    col(InvitationRow.revoked_at).is_(None),
)


def _lock_invitation(
    db: Session, token: object, now: datetime, settings: Settings
) -> tuple[WorkspaceRow, InvitationRow]:
    """以權杖取得有效的邀請（見 `_lock_valid`）；任何一項不成立時 410 token_invalid。"""
    if not isinstance(token, str) or _HEX64_RE.fullmatch(token) is None:
        raise _token_invalid()
    return _lock_valid(
        db, InvitationRow.token_hash == hash_token(token), now, settings, _token_invalid
    )


def _lock_valid(
    db: Session,
    match: Any,
    now: datetime,
    settings: Settings,
    fail: Callable[[], Problem],
) -> tuple[WorkspaceRow, InvitationRow]:
    """依「公司列 → 邀請 → 帳號」的鎖順序取得 `match` 指定的有效邀請（帳號由呼叫端之後再鎖）：

    1. 不加鎖查出邀請所屬的公司；2. 鎖住公司列（與成員異動、公司命令相同的鎖）；
    3. 以 `FOR UPDATE` 鎖住邀請並重新確認未接受、未作廢、未過期；
    4. 邀請人（命令列建立的邀請沒有邀請人，不檢查）必須仍能管理這家公司的成員，且帳號未停用。
    任何一項不成立時拋出 `fail()`。"""
    company_id = db.exec(select(InvitationRow.company_id).where(match)).first()
    company = _lock_company(db, company_id) if company_id is not None else None
    if company is None:
        raise fail()
    row = db.exec(
        select(InvitationRow)
        .where(
            match,
            InvitationRow.expires_at > now,  # type: ignore[operator]
            *_VALID_INVITATION,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if row is None:
        raise fail()
    if row.invited_by is not None and not _can_manage_members(
        db, row.invited_by, company.id, settings
    ):
        raise fail()
    return company, row


def _can_manage_members(
    db: Session, account_id: uuid.UUID, company_id: uuid.UUID, settings: Settings
) -> bool:
    inviter = db.get(AccountRow, account_id)
    if inviter is None or inviter.disabled_at is not None:
        return False
    roles = permissions.member_roles(db, account_id, company_id, deployment=settings.app.deployment)
    return permissions.has(roles, "company:manage_members")


def _join(
    db: Session,
    settings: Settings,
    company: WorkspaceRow,
    invitation: InvitationRow,
    account_id: uuid.UUID,
    now: datetime,
) -> tuple[list[str] | None, list[str]]:
    """依邀請加入公司（公司列與邀請已由 `_lock_invitation` 鎖住），回傳
    (加入前的角色（原本不是有效成員時為 None）, 加入後的角色)。

    已是有效成員時角色取聯集，不會因此移除任何角色（最後一位 owner 的規則不受影響）；
    先前被移除的成員恢復為 active。加入後才佔名額時檢查方案的成員數上限（403 plan_seats，
    邀請不會被用掉）。"""
    membership = db.get(MembershipRow, (company.id, account_id))
    prior: list[str] | None = None
    if membership is not None and membership.status == ACTIVE:
        prior = _member_roles(db, company.id, account_id)
        roles = sorted(set(prior) | set(invitation.roles))
    else:
        roles = sorted(set(invitation.roles))
    limits.check_seats(
        db,
        settings,
        company.id,
        now,
        adding=int(limits.takes_seat(roles) and not limits.takes_seat(prior or [])),
    )
    if prior is None:
        if membership is None:
            db.add(
                MembershipRow(
                    company_id=company.id, account_id=account_id, status=ACTIVE, joined_at=now
                )
            )
        else:
            membership.status, membership.joined_at, membership.removed_at = ACTIVE, now, None
            db.add(membership)
        db.flush()
    _replace_roles(db, company.id, account_id, roles)
    invitation.accepted_at = now
    invitation.accepted_by = account_id
    db.add(invitation)
    db.flush()
    return prior, roles


def _record_join(
    ctx: auth_service.AuthContext,
    event: str,
    company: WorkspaceRow,
    invitation: InvitationRow,
    account_id: uuid.UUID,
    prior: list[str] | None,
    roles: list[str],
) -> None:
    """接受邀請不經過命令管線，在同一個交易另外寫入稽核紀錄（目標是加入的成員）。"""
    audit.record(
        ctx,
        event,
        "member",
        str(account_id),
        {
            "roles": {"from": prior, "to": roles},
            "invitation_id": {"from": None, "to": str(invitation.id)},
        },
        company_id=company.id,
        account_id=account_id,
    )


def accept(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /invitations/accept {token}`：只需登入。登入帳號的 email 必須與邀請相同，
    否則 403 invitation_email_mismatch（邀請不會被用掉）。"""
    account, session = ctx.require()
    _only_keys(body, {"token"}, required={"token"})
    company, invitation = _lock_invitation(ctx.db, body["token"], ctx.now, ctx.settings)
    if invitation.email_key != account.email_key:
        raise Problem(
            403, "invitation_email_mismatch", "這份邀請寄給另一個 email，請以受邀的 email 登入"
        )
    prior, roles = _join(ctx.db, ctx.settings, company, invitation, account.id, ctx.now)
    _record_join(ctx, "company.accept", company, invitation, account.id, prior, roles)
    # 接受邀請的權杖證明擁有信箱（鎖的順序：公司列 → 邀請 → 帳號）
    if account.email_verified_at is None:
        account.email_verified_at = ctx.now
        ctx.db.add(account)
    csrf = _set_active_company(ctx.db, session, company.id)
    return {"company": company_out(company), "roles": roles, "csrf": csrf}


def invitation_missing() -> Problem:
    return Problem(404, "invitation_missing", "找不到這份邀請，可能已過期或已被撤回")


_INBOX = text(
    """
    SELECT i.id, i.roles, i.expires_at, w.company_name, a.display_name AS inviter_name
    FROM invitation i
    JOIN workspace w ON w.id = i.company_id
    LEFT JOIN account a ON a.id = i.invited_by
    WHERE i.email_key = :key AND i.accepted_at IS NULL AND i.revoked_at IS NULL
      AND i.expires_at > :now AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
    ORDER BY i.created_at, i.id
    """
)


def inbox(db: Session, account: AccountRow, now: datetime) -> list[dict[str, Any]]:
    """寄給這個帳號（已驗證的 email）、尚未接受的公司成員邀請（`GET /api/v1/auth/invitations`；
    邀請信因額度延後或沒收到時，受邀人登入後照樣看得到）。"""
    if account.email_verified_at is None:
        return []
    return [
        {
            "kind": INVITATION_KIND,
            "id": str(r.id),
            "inviter_name": r.inviter_name,
            "company_or_firm_name": r.company_name,
            "roles": list(r.roles),
            "role_labels": permissions.role_labels(list(r.roles)),
            "expires_at": clock.iso(r.expires_at),
        }
        for r in db.execute(_INBOX, {"key": account.email_key, "now": now})
    ]


def accept_by_id(ctx: auth_service.AuthContext, raw_id: str) -> dict[str, Any]:
    """`POST /api/v1/auth/invitations/company/{id}/accept`：登入的帳號（已驗證的 email）接受寄給
    自己的邀請；不存在、email 不符、已接受、已撤回或已過期一律 404 invitation_missing（不透露
    邀請是否存在）。效果與以連結接受相同。"""
    account, session = ctx.require()
    invitation_id = _parse_uuid(raw_id)
    if invitation_id is None or account.email_verified_at is None:
        raise invitation_missing()
    company, invitation = _lock_valid(
        ctx.db,
        (InvitationRow.id == invitation_id) & (InvitationRow.email_key == account.email_key),  # type: ignore[arg-type]
        ctx.now,
        ctx.settings,
        invitation_missing,
    )
    prior, roles = _join(ctx.db, ctx.settings, company, invitation, account.id, ctx.now)
    _record_join(ctx, "company.accept", company, invitation, account.id, prior, roles)
    csrf = _set_active_company(ctx.db, session, company.id)
    return {"company": company_out(company), "roles": roles, "csrf": csrf}


def signup(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /invitations/signup {token, password, display_name}`：還沒有帳號的人以邀請連結
    設定密碼並加入公司，然後登入這個瀏覽器（自架版不開放註冊，成員只能這樣加入）。

    邀請權杖證明擁有這個信箱，帳號直接標記為已驗證：
    - email 沒有帳號：建立帳號；
    - 有帳號但尚未驗證：套用這次設定的密碼與名稱（與驗證信相同，先用別人的 email 註冊的人
      設定的密碼不會生效），並作廢其他驗證連結；
    - 已驗證（或停用）的帳號：409 account_exists，請登入後在「接受邀請」處理，不能藉邀請改密碼。"""
    _only_keys(body, {"token", "password", "display_name"}, required={"token"})
    password = passwords.check_policy(body.get("password"))
    name = auth_service.parse_display_name(body.get("display_name"))
    password_hash = passwords.hash_password(password)
    company, invitation = _lock_invitation(ctx.db, body["token"], ctx.now, ctx.settings)
    # 鎖的順序：公司列 → 邀請 → 帳號
    account = auth_service.account_by_key(ctx.db, invitation.email_key, lock=True)
    if account is None:
        account_id = auth_service.insert_account(
            ctx.db,
            ctx.now,
            email=invitation.email,
            key=invitation.email_key,
            display_name=name,
            password_hash=password_hash,
            verified=True,
        )
        account = ctx.db.get(AccountRow, account_id)
        assert account is not None
    elif account.email_verified_at is not None or account.disabled_at is not None:
        raise Problem(409, "account_exists", "這個 email 已經有帳號，請先登入再接受邀請")
    else:
        account.password_hash = password_hash
        account.display_name = name
        account.email_verified_at = ctx.now
        tokens.revoke(ctx.db, "verify_email", account.id, ctx.now)
        ctx.db.add(account)
        ctx.db.flush()
    prior, roles = _join(ctx.db, ctx.settings, company, invitation, account.id, ctx.now)
    _record_join(ctx, "company.signup", company, invitation, account.id, prior, roles)
    session = auth_service.start_session(ctx, account)
    _set_active_company(ctx.db, session, company.id)
    return auth_service.session_payload(ctx.db, account, session, ctx.settings)


# --- 延後寄出的邀請信（子專案 6 計畫裁定 19） ----------------------------------------------------


def _deferred(
    db: Session, settings: Settings, payload: dict[str, Any], now: datetime
) -> invite_mail.Pending | None:
    """補寄公司成員邀請：邀請仍有效（未接受、未撤回、未過期、公司未封存）時才寄。可以寄時換一組
    新權杖（權杖明文從來不存，原本那組沒有寄出過）。"""
    invitation_id = _parse_uuid(payload.get("id"))
    row = db.get(InvitationRow, invitation_id) if invitation_id is not None else None
    if row is None or row.accepted_at is not None or row.revoked_at is not None:
        return None
    if row.expires_at <= now:
        return None
    company = db.get(WorkspaceRow, row.company_id)
    if company is None or company.archived_at is not None or company.tax_id is None:
        return None
    invitation = row

    def compose(session: Session) -> tuple[str, str]:
        token = token_hex(32)
        invitation.token_hash = hash_token(token)
        session.add(invitation)
        session.flush()
        return _invite_mail(settings, company, token)

    return invite_mail.Pending(
        scope_id=company.id,
        email=row.email,
        email_key=row.email_key,
        bypass_global=hooks.paying(db, company.id),
        compose=compose,
    )


invite_mail.register(INVITATION_KIND, _deferred)
