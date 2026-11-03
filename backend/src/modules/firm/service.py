"""記帳事務所、成員、雙向委任、指派同仁與客戶清單（細部設計 §5.4，只在雲端正式模式）。

- 事務所：建立者為 `firm_owner`；同仁以 email 邀請加入（`firm_staff`）。邀請權杖與公司邀請
  相同的機制：只存 sha256、7 天、以條件鎖定只能用一次、接受時登入帳號的 email 必須相同。
- 委任：公司（owner、accountant：`company:manage_engagements`）或事務所（firm_owner）以對方
  的 email 發出邀請，由另一方接受後生效。同一對公司與事務所同時最多一筆 pending 或 active
  （部分唯一索引＋`INSERT … ON CONFLICT DO NOTHING`）。邀請一律回 202 且內容相同，不透露
  對方有沒有帳號、公司或事務所。
- 存取權：active 委任的 firm_owner 與被指派、仍在職的同仁在公司內有虛擬角色 bookkeeper
  （`permissions.effective_roles`，每次請求重新計算）。

鎖的順序（與公司範圍的命令一致）：公司列 → 事務所列 → 委任 → 邀請 → 帳號。

事務所端的操作不在公司範圍內，走 `CommandPipeline.auth_write`；公司端的委任操作走
`CommandPipeline.mutate`（公司列鎖、權限、冪等與稽核掛點）。
"""

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem, ensure
from src.middleware.session import hash_token
from src.modules.auth import service as auth_service
from src.modules.auth import throttle, tokens
from src.modules.auth.entity import AccountRow
from src.modules.company import tax_id as tax_ids
from src.modules.firm.entity import (
    ACTIVE,
    BY_COMPANY,
    BY_FIRM,
    DECLINED,
    ENDED,
    FIRM_OWNER,
    FIRM_STAFF,
    OPEN_STATUSES,
    PENDING,
    REMOVED,
    EngagementAssignmentRow,
    EngagementRow,
    FirmInvitationRow,
    FirmMemberRow,
    FirmRow,
)
from src.platform.context import CommandContext, WorkspaceRow

NAME_MAX = 100
INVITE_TTL = tokens.TTL["invite"]
# 前端「接受事務所邀請」頁；權杖放在 URL 片段（與其他信件連結相同，見 auth.tokens）
INVITE_PATH = "/accept-firm-invite"
ASSIGNEES_MAX = 200
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
# 邀請的回應：不論對方是否存在、是不是公司老闆或事務所負責人，內容都相同
SENT: dict[str, str] = {"status": "sent"}


def _audit_firm_event(
    db: Session,
    *,
    action: str,
    firm_id: uuid.UUID,
    company_id: uuid.UUID | None = None,
    actor_account_id: uuid.UUID,
    target: str | None = None,
) -> None:
    """事務所層級（不經過公司命令管線）操作的稽核紀錄。

    TODO(T6 merge): 接上 `audit.record`（firm_id 一律寫入；涉及客戶公司時帶 company_id）。"""
    del db, action, firm_id, company_id, actor_account_id, target


# --- 共用 ----------------------------------------------------------------------------


def _firm_missing() -> Problem:
    """不是事務所的有效成員：與事務所不存在相同，不透露事務所是否存在。"""
    return Problem(404, "firm_missing", "找不到這家事務所，或您不是成員")


def _engagement_missing() -> Problem:
    return Problem(404, "engagement_missing", "找不到這筆委任")


def _engagement_state() -> Problem:
    return Problem(409, "engagement_state", "委任的狀態已經改變，請重新整理後再試")


def _denied() -> Problem:
    return Problem(403, "permission_denied", "您的角色沒有這項操作的權限")


def _only_keys(body: dict[str, Any], allowed: set[str], required: frozenset[str] = frozenset()):
    ensure(set(body) <= allowed and required <= set(body), 422, "payload_invalid", "參數不符")


def _parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def firm_out(firm: FirmRow) -> dict[str, Any]:
    return {
        "id": str(firm.id),
        "name": firm.name,
        "tax_id": firm.tax_id,
        "created_at": clock.iso(firm.created_at),
    }


def firms_of(db: Session, account_id: uuid.UUID) -> list[dict[str, Any]]:
    """帳號為有效成員的事務所（`/auth/me` 的 firms），依名稱排序。"""
    rows = db.exec(
        select(FirmRow, FirmMemberRow.role)
        .join(FirmMemberRow, FirmMemberRow.firm_id == FirmRow.id)  # type: ignore[arg-type]
        .where(FirmMemberRow.account_id == account_id, FirmMemberRow.status == ACTIVE)
        .order_by(col(FirmRow.name), col(FirmRow.id))
    ).all()
    return [
        {"id": str(firm.id), "name": firm.name, "tax_id": firm.tax_id, "role": role}
        for firm, role in rows
    ]


def _active_member(
    db: Session, firm_id: uuid.UUID, account_id: uuid.UUID, *, fresh: bool = False
) -> FirmMemberRow | None:
    stmt = select(FirmMemberRow).where(
        FirmMemberRow.firm_id == firm_id,
        FirmMemberRow.account_id == account_id,
        FirmMemberRow.status == ACTIVE,
    )
    if fresh:
        stmt = stmt.execution_options(populate_existing=True)
    return db.exec(stmt).first()


def _lock_firm(db: Session, firm_id: uuid.UUID) -> FirmRow | None:
    return db.exec(
        select(FirmRow)
        .where(FirmRow.id == firm_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def _lock_company(db: Session, company_id: uuid.UUID) -> None:
    """鎖住公司列（與公司範圍的命令相同的鎖）：委任生效或結束與該公司的命令依序執行，
    命令在鎖內重新計算的角色因此反映最新的委任。"""
    db.execute(
        select(WorkspaceRow.id).where(WorkspaceRow.id == company_id).with_for_update()  # type: ignore[arg-type]
    )


def _require_member(
    db: Session, raw_firm_id: object, account_id: uuid.UUID, *, owner: bool = False
) -> tuple[uuid.UUID, FirmMemberRow]:
    """不加鎖確認是事務所的有效成員（否則 404 firm_missing）；`owner` 時必須是 firm_owner
    （否則 403 permission_denied）。先確認成員資格才加鎖，非成員無法藉由請求鎖住別人的事務所。"""
    firm_id = _parse_uuid(raw_firm_id)
    member = _active_member(db, firm_id, account_id) if firm_id is not None else None
    if firm_id is None or member is None:
        raise _firm_missing()
    if owner and member.role != FIRM_OWNER:
        raise _denied()
    return firm_id, member


def _relock_member(
    db: Session, firm_id: uuid.UUID, account_id: uuid.UUID, *, owner: bool
) -> FirmRow:
    """鎖住事務所列之後重新確認成員資格與角色（並行的移除已經提交）。"""
    firm = _lock_firm(db, firm_id)
    member = _active_member(db, firm_id, account_id, fresh=True) if firm is not None else None
    if firm is None or member is None:
        raise _firm_missing()
    if owner and member.role != FIRM_OWNER:
        raise _denied()
    return firm


def _owner_account(db: Session, key: str) -> AccountRow | None:
    """email 比對鍵對應的帳號（未停用）。"""
    account = auth_service.account_by_key(db, key)
    return account if account is not None and account.disabled_at is None else None


def _insert_engagement(
    db: Session,
    *,
    company_id: uuid.UUID,
    firm_id: uuid.UUID,
    initiated_by: str,
    invited_by: uuid.UUID,
    now: datetime,
) -> uuid.UUID | None:
    """新增 pending 委任；同一對已有 pending 或 active 時不新增（並行送出也只會有一筆），
    回傳 None。"""
    return db.execute(
        pg_insert(EngagementRow.__table__)
        .values(
            id=uuid.uuid4(),
            company_id=company_id,
            firm_id=firm_id,
            status=PENDING,
            initiated_by=initiated_by,
            invited_by=invited_by,
            created_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["company_id", "firm_id"],
            index_where=text("status IN ('pending', 'active')"),
        )
        .returning(EngagementRow.__table__.c.id)
    ).scalar()


def _queue(
    mails: list[tuple[str, str, str]],
    db: Session,
    email: str,
    key: str,
    now: datetime,
    mail: tuple[str, str],
) -> None:
    """排入提交後寄出的信；同一個 email 每小時的寄信上限與驗證信共用，超過時不寄，回應不變。"""
    if throttle.allow_mail(db, key, now):
        mails.append((email, *mail))


def _site(settings: Settings) -> str:
    origin = auth_service.public_origin(settings)
    return f"\n{origin}/\n" if origin else "\n"


# --- 事務所 --------------------------------------------------------------------------


def create(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /api/v1/firm {name, tax_id?}`：已驗證 email 的帳號建立事務所，成為 firm_owner。
    統一編號選填，只用於顯示（不要求唯一）。"""
    account, _session = ctx.require()
    _only_keys(body, {"name", "tax_id"})
    if account.email_verified_at is None:
        raise Problem(403, "email_unverified", "請先完成 email 驗證")
    raw_name = body.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    ensure(0 < len(name) <= NAME_MAX, 422, "name_invalid", f"名稱需為 1 到 {NAME_MAX} 個字元")
    raw_tax_id = body.get("tax_id")
    tax_id = None if raw_tax_id in (None, "") else tax_ids.validate(raw_tax_id)
    firm = FirmRow(name=name, tax_id=tax_id, created_by=account.id, created_at=ctx.now)
    ctx.db.add(firm)
    ctx.db.flush()
    ctx.db.add(
        FirmMemberRow(
            firm_id=firm.id,
            account_id=account.id,
            role=FIRM_OWNER,
            status=ACTIVE,
            joined_at=ctx.now,
        )
    )
    ctx.db.flush()
    _audit_firm_event(ctx.db, action="firm.create", firm_id=firm.id, actor_account_id=account.id)
    return {"firm": firm_out(firm), "role": FIRM_OWNER}


def read(db: Session, account: AccountRow, raw_firm_id: str, now: datetime) -> dict[str, Any]:
    """`GET /api/v1/firm/{firm_id}`：事務所資料、自己的角色與有效成員；firm_owner 另外看到
    尚未接受的邀請（含受邀人的 email）。"""
    firm_id, me = _require_member(db, raw_firm_id, account.id)
    firm = db.get(FirmRow, firm_id)
    assert firm is not None
    rows = db.exec(
        select(FirmMemberRow, AccountRow)
        .join(AccountRow, AccountRow.id == FirmMemberRow.account_id)  # type: ignore[arg-type]
        .where(FirmMemberRow.firm_id == firm_id, FirmMemberRow.status == ACTIVE)
        .order_by(col(FirmMemberRow.joined_at), col(AccountRow.email_key))
    ).all()
    out: dict[str, Any] = {
        "firm": firm_out(firm),
        "role": me.role,
        "members": [
            {
                "account_id": str(acc.id),
                "email": acc.email,
                "display_name": acc.display_name,
                "role": member.role,
                "joined_at": clock.iso(member.joined_at),
            }
            for member, acc in rows
        ],
    }
    if me.role == FIRM_OWNER:
        invitations = db.exec(
            select(FirmInvitationRow)
            .where(
                FirmInvitationRow.firm_id == firm_id,
                col(FirmInvitationRow.accepted_at).is_(None),
                col(FirmInvitationRow.revoked_at).is_(None),
                FirmInvitationRow.expires_at > now,  # type: ignore[operator]
            )
            .order_by(col(FirmInvitationRow.created_at))
        ).all()
        out["invitations"] = [
            {
                "id": str(inv.id),
                "email": inv.email,
                "created_at": clock.iso(inv.created_at),
                "expires_at": clock.iso(inv.expires_at),
            }
            for inv in invitations
        ]
    return out


_CLIENTS = text(
    """
    SELECT e.id, e.company_id, w.company_name, w.tax_id, e.status, e.initiated_by,
           e.created_at, e.activated_at,
           ARRAY(
             SELECT a.account_id::text FROM engagement_assignment a
             WHERE a.engagement_id = e.id ORDER BY a.assigned_at, a.account_id
           ) AS assignees
    FROM engagement e
    JOIN workspace w ON w.id = e.company_id
    WHERE e.firm_id = :firm AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
      AND (
        (:owner AND e.status IN ('pending', 'active'))
        OR (
          e.status = 'active'
          AND EXISTS (
            SELECT 1 FROM engagement_assignment a
            WHERE a.engagement_id = e.id AND a.account_id = :account
          )
        )
      )
    ORDER BY w.company_name, e.created_at, e.id
    """
)


def clients(db: Session, account: AccountRow, raw_firm_id: str) -> dict[str, Any]:
    """`GET /api/v1/firm/{firm_id}/clients`：客戶公司清單（記帳士登入後的首頁）。

    firm_owner 看到全部 pending 與 active 的委任（pending 也是待處理的邀請收件匣），並看到
    指派的同仁；firm_staff 只看到被指派且 active 的公司。"""
    firm_id, me = _require_member(db, raw_firm_id, account.id)
    owner = me.role == FIRM_OWNER
    rows = db.execute(_CLIENTS, {"firm": firm_id, "owner": owner, "account": account.id})
    out = []
    for r in rows:
        item: dict[str, Any] = {
            "engagement_id": str(r.id),
            "company_id": str(r.company_id),
            "name": r.company_name,
            "tax_id": r.tax_id,
            "engagement_status": r.status,
            "initiated_by": r.initiated_by,
            "created_at": clock.iso(r.created_at),
            "activated_at": clock.iso(r.activated_at) if r.activated_at is not None else None,
        }
        if owner:
            item["assignees"] = list(r.assignees)
        out.append(item)
    return {"clients": out}


# --- 同仁 ----------------------------------------------------------------------------


def _member_invite_mail(settings: Settings, firm: FirmRow, token: str) -> tuple[str, str]:
    link = f"{auth_service.public_origin(settings)}{INVITE_PATH}#token={token}"
    days = INVITE_TTL // timedelta(days=1)
    return (
        "邀請您加入記帳事務所",
        f"{auth_service.MAIL_GREETING}\n\n您受邀加入「{firm.name}」成為事務所同仁。"
        f"請以收到這封信的 email 登入（還沒有帳號請先註冊），並在 {days} 天內開啟以下連結"
        f"接受邀請：\n{link}\n\n如果您不認識這家事務所，請忽略這封信。\n",
    )


def invite_member(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str
) -> dict[str, Any]:
    """`POST /{firm_id}/members/invite {email}`（firm_owner）：寄出加入事務所的邀請（提交之後
    才寄）。同一個 email 尚未接受的舊邀請一併作廢；已是有效成員時 409 member_exists。"""
    account, _session = ctx.require()
    _only_keys(body, {"email"}, frozenset({"email"}))
    email, key = auth_service.parse_email(body["email"])
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    firm = _relock_member(ctx.db, firm_id, account.id, owner=True)
    existing = ctx.db.exec(
        select(FirmMemberRow.account_id)
        .join(AccountRow, AccountRow.id == FirmMemberRow.account_id)  # type: ignore[arg-type]
        .where(
            FirmMemberRow.firm_id == firm_id,
            FirmMemberRow.status == ACTIVE,
            AccountRow.email_key == key,
        )
    ).first()
    if existing is not None:
        raise Problem(409, "member_exists", "這個 email 已經是事務所同仁")
    ctx.db.execute(
        update(FirmInvitationRow)
        .where(
            FirmInvitationRow.firm_id == firm_id,  # type: ignore[arg-type]
            FirmInvitationRow.email_key == key,  # type: ignore[arg-type]
            col(FirmInvitationRow.accepted_at).is_(None),
            col(FirmInvitationRow.revoked_at).is_(None),
        )
        .values(revoked_at=ctx.now)
        .execution_options(synchronize_session=False)
    )
    token = token_hex(32)
    row = FirmInvitationRow(
        firm_id=firm_id,
        email=email,
        email_key=key,
        token_hash=hash_token(token),
        invited_by=account.id,
        created_at=ctx.now,
        expires_at=ctx.now + INVITE_TTL,
    )
    ctx.db.add(row)
    ctx.db.flush()
    _queue(ctx.mails, ctx.db, email, key, ctx.now, _member_invite_mail(ctx.settings, firm, token))
    _audit_firm_event(
        ctx.db,
        action="firm.member_invite",
        firm_id=firm_id,
        actor_account_id=account.id,
        target=str(row.id),
    )
    return {"status": "sent", "invitation_id": str(row.id)}


def _token_invalid() -> Problem:
    return Problem(410, "token_invalid", "邀請連結已失效，請對方重新寄送邀請")


def accept_invitation(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /api/v1/firm/invitations/accept {token}`：只需登入。

    鎖的順序：事務所列 → 邀請 → 帳號。邀請必須未接受、未作廢、未過期，邀請人仍是有效的
    firm_owner（帳號未停用），否則 410 token_invalid；登入帳號的 email 必須與邀請相同，否則
    403 invitation_email_mismatch（邀請不會被用掉）。接受後成為 firm_staff（先前被移出的
    同仁恢復）；權杖證明擁有信箱，帳號尚未驗證時一併標記為已驗證。"""
    account, _session = ctx.require()
    _only_keys(body, {"token"}, frozenset({"token"}))
    token = body["token"]
    if not isinstance(token, str) or _HEX64_RE.fullmatch(token) is None:
        raise _token_invalid()
    token_hash = hash_token(token)
    firm_id = ctx.db.exec(
        select(FirmInvitationRow.firm_id).where(FirmInvitationRow.token_hash == token_hash)
    ).first()
    firm = _lock_firm(ctx.db, firm_id) if firm_id is not None else None
    if firm is None:
        raise _token_invalid()
    invitation = ctx.db.exec(
        select(FirmInvitationRow)
        .where(
            FirmInvitationRow.token_hash == token_hash,
            FirmInvitationRow.expires_at > ctx.now,  # type: ignore[operator]
            col(FirmInvitationRow.accepted_at).is_(None),
            col(FirmInvitationRow.revoked_at).is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if invitation is None or not _inviter_valid(ctx.db, invitation):
        raise _token_invalid()
    if invitation.email_key != account.email_key:
        raise Problem(
            403, "invitation_email_mismatch", "這份邀請寄給另一個 email，請以受邀的 email 登入"
        )
    member = ctx.db.get(FirmMemberRow, (firm.id, account.id))
    if member is None:
        member = FirmMemberRow(
            firm_id=firm.id,
            account_id=account.id,
            role=FIRM_STAFF,
            status=ACTIVE,
            joined_at=ctx.now,
        )
    elif member.status != ACTIVE:
        member.role, member.status = FIRM_STAFF, ACTIVE
        member.joined_at, member.removed_at = ctx.now, None
    ctx.db.add(member)
    invitation.accepted_at = ctx.now
    invitation.accepted_by = account.id
    ctx.db.add(invitation)
    if account.email_verified_at is None:
        account.email_verified_at = ctx.now
        ctx.db.add(account)
    ctx.db.flush()
    _audit_firm_event(
        ctx.db,
        action="firm.accept",
        firm_id=firm.id,
        actor_account_id=account.id,
        target=str(invitation.id),
    )
    return {"firm": firm_out(firm), "role": member.role}


def _inviter_valid(db: Session, invitation: FirmInvitationRow) -> bool:
    """邀請人仍是這家事務所有效的 firm_owner，且帳號未停用。"""
    if invitation.invited_by is None:
        return False
    inviter = db.get(AccountRow, invitation.invited_by)
    if inviter is None or inviter.disabled_at is not None:
        return False
    member = _active_member(db, invitation.firm_id, inviter.id, fresh=True)
    return member is not None and member.role == FIRM_OWNER


def remove_member(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_account_id: str
) -> dict[str, Any]:
    """`DELETE /{firm_id}/members/{account_id}`（firm_owner）：狀態改為 removed（紀錄保留），
    並清除這位同仁在本事務所所有委任的指派；下一個請求就失去所有客戶公司的存取權。
    firm_owner 不能被移除（409 last_owner）。"""
    account, _session = ctx.require()
    _only_keys(body, set())
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    _relock_member(ctx.db, firm_id, account.id, owner=True)
    target_id = _parse_uuid(raw_account_id)
    target = _active_member(ctx.db, firm_id, target_id, fresh=True) if target_id else None
    if target is None:
        raise Problem(404, "member_missing", "找不到這位成員")
    if target.role == FIRM_OWNER:
        raise Problem(409, "last_owner", "事務所至少要有一位負責人")
    target.status, target.removed_at = REMOVED, ctx.now
    ctx.db.add(target)
    ctx.db.execute(
        delete(EngagementAssignmentRow).where(
            EngagementAssignmentRow.account_id == target.account_id,  # type: ignore[arg-type]
            col(EngagementAssignmentRow.engagement_id).in_(
                select(EngagementRow.id).where(EngagementRow.firm_id == firm_id)
            ),
        )
    )
    ctx.db.flush()
    _audit_firm_event(
        ctx.db,
        action="firm.member_remove",
        firm_id=firm_id,
        actor_account_id=account.id,
        target=str(target.account_id),
    )
    return {"account_id": str(target.account_id), "status": REMOVED}


# --- 委任：邀請 ----------------------------------------------------------------------


def _join_platform_mail(settings: Settings, inviter: str, wanted: str) -> tuple[str, str]:
    return (
        "邀請您使用線上記帳服務",
        f"{auth_service.MAIL_GREETING}\n\n「{inviter}」邀請您以{wanted}的身分和他們合作。"
        f"請註冊帳號並建立{wanted}後，通知對方重新寄送委任邀請：{_site(settings)}\n"
        "如果您不認識對方，請忽略這封信。\n",
    )


def _engagement_mail(settings: Settings, inviter: str, targets: list[str]) -> tuple[str, str]:
    names = "、".join(f"「{t}」" for t in targets)
    return (
        "您有新的委任邀請",
        f"{auth_service.MAIL_GREETING}\n\n「{inviter}」向{names}發出記帳委任邀請。"
        f"請登入後在委任頁面接受或拒絕：{_site(settings)}\n"
        "如果您不認識對方，請忽略這封信。\n",
    )


def invite_company(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str
) -> dict[str, str]:
    """`POST /{firm_id}/engagements/invite {email}`（firm_owner）：寄給公司老闆。

    對方帳號是公司的有效 owner 時，對他每一家公司（尚無 pending 或 active 委任者）建立一筆
    pending 委任並寄通知；否則不建立委任，只寄「邀請你加入」的信。回應一律 202 且內容相同。"""
    account, _session = ctx.require()
    _only_keys(body, {"email"}, frozenset({"email"}))
    email, key = auth_service.parse_email(body["email"])
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    firm = _relock_member(ctx.db, firm_id, account.id, owner=True)
    target = _owner_account(ctx.db, key)
    companies = (
        ctx.db.execute(
            text(
                """
                SELECT w.id, w.company_name
                FROM membership m
                JOIN membership_role r
                  ON r.company_id = m.company_id AND r.account_id = m.account_id
                JOIN workspace w ON w.id = m.company_id
                WHERE m.account_id = :account AND m.status = 'active' AND r.role = 'owner'
                  AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
                ORDER BY w.company_name, w.id
                """
            ),
            {"account": target.id},
        ).all()
        if target is not None
        else []
    )
    created: list[str] = []
    for company in companies:
        eid = _insert_engagement(
            ctx.db,
            company_id=company.id,
            firm_id=firm_id,
            initiated_by=BY_FIRM,
            invited_by=account.id,
            now=ctx.now,
        )
        if eid is not None:
            created.append(company.company_name)
            _audit_firm_event(
                ctx.db,
                action="firm.engagement_invite",
                firm_id=firm_id,
                company_id=company.id,
                actor_account_id=account.id,
                target=str(eid),
            )
    if not companies:
        mail = _join_platform_mail(ctx.settings, firm.name, "公司")
        _queue(ctx.mails, ctx.db, email, key, ctx.now, mail)
    elif created:
        _queue(
            ctx.mails,
            ctx.db,
            email,
            key,
            ctx.now,
            _engagement_mail(ctx.settings, firm.name, created),
        )
    return SENT


def invite_firm(ctx: CommandContext, body: dict[str, Any]) -> None:
    """`POST /api/v1/company/engagements/invite {email}`（company:manage_engagements）：寄給事務所
    負責人。對方帳號是 firm_owner 時，對他每一家事務所（尚無 pending 或 active 委任者）建立
    一筆 pending 委任並寄通知；否則不建立委任，只寄「邀請你加入」的信。

    回傳 None：收據與回應都不帶委任 id，對方是否存在無從得知（路由一律回 202）。"""
    _only_keys(body, {"email"}, frozenset({"email"}))
    email, key = auth_service.parse_email(body["email"])
    company = ctx.require_workspace()
    actor = ctx.account
    assert actor is not None
    target = _owner_account(ctx.db, key)
    firms = (
        ctx.db.exec(
            select(FirmRow)
            .join(FirmMemberRow, FirmMemberRow.firm_id == FirmRow.id)  # type: ignore[arg-type]
            .where(
                FirmMemberRow.account_id == target.id,
                FirmMemberRow.status == ACTIVE,
                FirmMemberRow.role == FIRM_OWNER,
            )
            .order_by(col(FirmRow.name), col(FirmRow.id))
        ).all()
        if target is not None
        else []
    )
    created: list[str] = []
    for firm in firms:
        eid = _insert_engagement(
            ctx.db,
            company_id=company.id,
            firm_id=firm.id,
            initiated_by=BY_COMPANY,
            invited_by=actor.id,
            now=ctx.now,
        )
        if eid is not None:
            created.append(firm.name)
    if not firms:
        mail = _join_platform_mail(ctx.settings, company.company_name, "記帳事務所")
        _queue(ctx.mails, ctx.db, email, key, ctx.now, mail)
    elif created:
        mail = _engagement_mail(ctx.settings, company.company_name, created)
        _queue(ctx.mails, ctx.db, email, key, ctx.now, mail)


# --- 委任：公司端 --------------------------------------------------------------------


def engagements(ctx: CommandContext) -> dict[str, Any]:
    """`GET /api/v1/company/engagements`：這家公司的所有委任（新的在前）。"""
    company = ctx.require_workspace()
    rows = ctx.db.exec(
        select(EngagementRow, FirmRow)
        .join(FirmRow, FirmRow.id == EngagementRow.firm_id)  # type: ignore[arg-type]
        .where(EngagementRow.company_id == company.id)
        .order_by(col(EngagementRow.created_at).desc(), col(EngagementRow.id))
    ).all()
    return {
        "engagements": [
            {
                "id": str(e.id),
                "firm": {"id": str(f.id), "name": f.name, "tax_id": f.tax_id},
                "status": e.status,
                "initiated_by": e.initiated_by,
                "created_at": clock.iso(e.created_at),
                "activated_at": clock.iso(e.activated_at) if e.activated_at else None,
                "ended_at": clock.iso(e.ended_at) if e.ended_at else None,
            }
            for e, f in rows
        ]
    }


def _lock_engagement(
    db: Session, engagement_id: uuid.UUID | None, **scope: uuid.UUID
) -> EngagementRow:
    """以 `FOR UPDATE` 鎖住委任；不存在或不屬於 `scope`（company_id／firm_id）時 404。"""
    if engagement_id is None:
        raise _engagement_missing()
    stmt = select(EngagementRow).where(EngagementRow.id == engagement_id)
    for field, value in scope.items():
        stmt = stmt.where(getattr(EngagementRow, field) == value)
    row = db.exec(stmt.with_for_update().execution_options(populate_existing=True)).first()
    if row is None:
        raise _engagement_missing()
    return row


def _respond(row: EngagementRow, *, accept: bool, now: datetime) -> None:
    """接受或拒絕 pending 委任（呼叫端已確認是受邀的一方）。"""
    if row.status != PENDING:
        raise _engagement_state()
    if accept:
        row.status, row.activated_at = ACTIVE, now
    else:
        row.status, row.ended_at = DECLINED, now


def _end(row: EngagementRow, now: datetime) -> None:
    """結束 pending（撤回）或 active 的委任。"""
    if row.status not in OPEN_STATUSES:
        raise _engagement_state()
    row.status, row.ended_at = ENDED, now


def company_transition(ctx: CommandContext, raw_id: str, op: str) -> str:
    """公司端 `POST /api/v1/company/engagements/{id}/accept|decline|end`。
    accept／decline 只能處理事務所發起的 pending 委任；end 可結束 pending 或 active。
    公司列已由命令管線鎖住。"""
    company = ctx.require_workspace()
    row = _lock_engagement(ctx.db, _parse_uuid(raw_id), company_id=company.id)
    if op == "end":
        _end(row, ctx.now)
    else:
        if row.initiated_by != BY_FIRM:
            raise _engagement_state()
        _respond(row, accept=op == "accept", now=ctx.now)
    ctx.db.add(row)
    return str(row.id)


# --- 委任：事務所端 ------------------------------------------------------------------


def _firm_engagement(
    ctx: auth_service.AuthContext, raw_firm_id: str, raw_id: str
) -> tuple[uuid.UUID, uuid.UUID, EngagementRow]:
    """firm_owner 處理自己事務所的委任：依「公司列 → 事務所列 → 委任」的順序上鎖並重新確認。"""
    account, _session = ctx.require()
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    engagement_id = _parse_uuid(raw_id)
    found = (
        ctx.db.exec(
            select(EngagementRow.company_id).where(
                EngagementRow.id == engagement_id, EngagementRow.firm_id == firm_id
            )
        ).first()
        if engagement_id is not None
        else None
    )
    if found is None:
        raise _engagement_missing()
    _lock_company(ctx.db, found)
    _relock_member(ctx.db, firm_id, account.id, owner=True)
    row = _lock_engagement(ctx.db, engagement_id, firm_id=firm_id)
    return account.id, firm_id, row


def firm_transition(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_id: str, op: str
) -> dict[str, Any]:
    """事務所端 `POST /{firm_id}/engagements/{id}/accept|decline|end`（firm_owner）。
    accept／decline 只能處理公司發起的 pending 委任；end 可結束 pending 或 active。"""
    _only_keys(body, set())
    actor, firm_id, row = _firm_engagement(ctx, raw_firm_id, raw_id)
    if op == "end":
        _end(row, ctx.now)
    else:
        if row.initiated_by != BY_COMPANY:
            raise _engagement_state()
        _respond(row, accept=op == "accept", now=ctx.now)
    ctx.db.add(row)
    ctx.db.flush()
    _audit_firm_event(
        ctx.db,
        action=f"firm.engagement_{op}",
        firm_id=firm_id,
        company_id=row.company_id,
        actor_account_id=actor,
        target=str(row.id),
    )
    return {"id": str(row.id), "status": row.status}


def assign(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_id: str
) -> dict[str, Any]:
    """`POST /{firm_id}/engagements/{id}/assign {account_ids[]}`（firm_owner）：以整份清單取代
    負責的同仁（空清單表示取消全部指派）。每一位都必須是本事務所的有效成員，否則 422
    assignees_invalid；委任必須是 pending 或 active。"""
    _only_keys(body, {"account_ids"}, frozenset({"account_ids"}))
    actor, firm_id, row = _firm_engagement(ctx, raw_firm_id, raw_id)
    raw_ids = body["account_ids"]
    if not isinstance(raw_ids, list) or len(raw_ids) > ASSIGNEES_MAX:
        raise _assignees_invalid()
    parsed = [_parse_uuid(v) for v in raw_ids]
    if any(v is None for v in parsed) or len(set(parsed)) != len(parsed):
        raise _assignees_invalid()
    ids = sorted({v for v in parsed if v is not None})
    if row.status not in OPEN_STATUSES:
        raise _engagement_state()
    if ids:
        members = set(
            ctx.db.exec(
                select(FirmMemberRow.account_id).where(
                    FirmMemberRow.firm_id == firm_id,
                    FirmMemberRow.status == ACTIVE,
                    col(FirmMemberRow.account_id).in_(ids),
                )
            )
        )
        if members != set(ids):
            raise _assignees_invalid()
    ctx.db.execute(
        delete(EngagementAssignmentRow).where(
            EngagementAssignmentRow.engagement_id == row.id  # type: ignore[arg-type]
        )
    )
    for account_id in ids:
        ctx.db.add(
            EngagementAssignmentRow(
                engagement_id=row.id, account_id=account_id, assigned_at=ctx.now
            )
        )
    ctx.db.flush()
    _audit_firm_event(
        ctx.db,
        action="firm.engagement_assign",
        firm_id=firm_id,
        company_id=row.company_id,
        actor_account_id=actor,
        target=str(row.id),
    )
    return {"id": str(row.id), "account_ids": [str(i) for i in ids]}


def _assignees_invalid() -> Problem:
    return Problem(422, "assignees_invalid", "請選擇本事務所的同仁")
