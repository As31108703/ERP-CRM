"""記帳事務所、成員、雙向委任、指派同仁與客戶清單（細部設計 §5.4，只在雲端正式模式）。

- 事務所：建立者為 `firm_owner`；同仁以 email 邀請加入（`firm_staff`）。邀請權杖與公司邀請
  相同的機制：只存 sha256、7 天、以條件鎖定只能用一次、接受時登入帳號的 email 必須相同。
- 委任：公司（owner、accountant：`company:manage_engagements`）或事務所（firm_owner）以對方
  的 email 發出邀請，由另一方接受後生效。同一對公司與事務所同時最多一筆 pending 或 active
  （部分唯一索引＋`INSERT … ON CONFLICT DO NOTHING`）。邀請一律回 202 且內容相同，不透露
  對方有沒有帳號、公司或事務所。
- 對方接受之前，發起方只看得到自己的寄出紀錄（`engagement_invite`：email、時間、狀態），
  不論 email 屬於誰，紀錄都一樣建立；對方的名稱、統一編號與 id 在接受之後才出現在發起方的
  清單。收到邀請的一方看得到發起方（發起方自己選擇揭露）。
- 邀請的節流：每個發起帳號每小時 20 次（委任邀請與同仁邀請合計），超過時回應相同但不建立
  任何紀錄、不寄信；邀請信另有每個收件 email 的額度，與驗證、重設密碼信分開。
- 存取權：active 委任的 firm_owner 與被指派、仍在職的同仁在公司內有虛擬角色 bookkeeper
  （`permissions.effective_roles`，每次請求重新計算）。

鎖的順序（與公司範圍的命令一致）：公司列 → 事務所列 → 委任 → 邀請 → 帳號。

事務所端的操作不在公司範圍內，走 `CommandPipeline.auth_write`；公司端的委任操作走
`CommandPipeline.mutate`（公司列鎖、權限、冪等與稽核掛點）。
"""

import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import delete, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.ids import token_hex
from src.core.problem import Problem, ensure
from src.middleware.session import hash_token
from src.modules.auth import invite_mail, throttle, tokens
from src.modules.auth import service as auth_service
from src.modules.auth.entity import AccountRow
from src.modules.company import hooks as company_hooks
from src.modules.company import tax_id as tax_ids
from src.modules.firm import client_hooks
from src.modules.firm.client_hooks import NAME_SORT
from src.modules.firm.entity import (
    ACTIVE,
    BY_COMPANY,
    BY_FIRM,
    DECLINED,
    ENDED,
    FIRM_OWNER,
    FIRM_ROLE_LABELS,
    FIRM_STAFF,
    OPEN_STATUSES,
    PENDING,
    REMOVED,
    EngagementAssignmentRow,
    EngagementInviteRow,
    EngagementRow,
    FirmInvitationRow,
    FirmMemberRow,
    FirmRow,
)
from src.platform import audit
from src.platform.context import CommandContext, WorkspaceRow

NAME_MAX = 100
INVITE_TTL = tokens.TTL["invite"]
# 前端「接受事務所邀請」頁；權杖放在 URL 片段（與其他信件連結相同，見 auth.tokens）
INVITE_PATH = "/accept-firm-invite"
ASSIGNEES_MAX = 200
# 客戶清單帶 `page` 時每頁的 active 公司數
CLIENTS_PER_PAGE = 20
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
# 邀請的回應：不論對方是否存在、是不是公司老闆或事務所負責人，內容都相同
SENT: dict[str, str] = {"status": "sent"}
# 收件人的邀請信額度用完：邀請照樣建立，信件下一個整點起補寄（計畫裁定 19）
DEFERRED: dict[str, Any] = {**SENT, "mail_deferred": True}
# 每個帳號最多建立幾家事務所（計畫裁定 18；事務所沒有封存，preflight R-41 以 created_by 計算）
FIRM_LIMIT = 3
FIRM_LIMIT_MESSAGE = "每個帳號最多建立 3 家記帳事務所"
# 建立事務所時鎖住同一個帳號（並行建立也不會超過上限）
_FIRM_CREATE_LOCK = 7316
# 延後寄出的邀請信（`invite_mail`）與受邀人收件匣的邀請種類
MEMBER_INVITATION_KIND = "firm"
ENGAGEMENT_INVITATION_KIND = "engagement"


def _audit_firm_event(
    ctx: auth_service.AuthContext,
    *,
    action: str,
    firm_id: uuid.UUID,
    company_id: uuid.UUID | None = None,
    actor_account_id: uuid.UUID,
    target: str | None = None,
) -> None:
    """事務所層級（不經過公司命令管線）操作的稽核紀錄，與操作本身在同一個交易寫入。

    一律帶事務所 id；涉及客戶公司（委任）時帶公司 id，公司的稽核頁就看得到。"""
    if "engagement" in action:
        kind = "engagement"
    elif "member" in action:
        kind = "firm_member"
    else:
        kind = "firm"
    acting = SimpleNamespace(db=ctx.db, now=ctx.now, request=ctx.request, firm_id=firm_id)
    audit.record(
        acting,
        action,
        kind,
        target or str(firm_id),
        None,
        company_id=company_id,
        account_id=actor_account_id,
    )


def _firm_missing() -> Problem:
    """不是事務所的有效成員：與事務所不存在相同，不透露事務所是否存在。"""
    return Problem(404, "firm_missing", "找不到這家事務所，或你不是成員")


def _engagement_missing() -> Problem:
    return Problem(404, "engagement_missing", "找不到這筆委任")


def _engagement_state() -> Problem:
    return Problem(409, "engagement_state", "委任的狀態已經改變，請重新整理後再試")


def _denied() -> Problem:
    return Problem(403, "permission_denied", "你的角色沒有這項操作的權限")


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
    invite_id: uuid.UUID,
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
            invite_id=invite_id,
            invited_by=invited_by,
            created_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["company_id", "firm_id"],
            index_where=text("status IN ('pending', 'active')"),
        )
        .returning(EngagementRow.__table__.c.id)
    ).scalar()


def _record_invite(
    db: Session,
    *,
    initiated_by: str,
    scope_id: uuid.UUID,
    email: str,
    key: str,
    invited_by: uuid.UUID,
    now: datetime,
) -> uuid.UUID:
    """寫入（或重送時更新）發起方對這個 email 的寄出紀錄，回傳其 id。不論 email 屬於誰都寫，
    發起方的清單因此不隨對方身分而不同。"""
    scope_col = "company_id" if initiated_by == BY_COMPANY else "firm_id"
    stmt = pg_insert(EngagementInviteRow.__table__).values(
        id=uuid.uuid4(),
        initiated_by=initiated_by,
        invitee_email=email,
        invitee_key=key,
        invited_by=invited_by,
        sent_at=now,
        **{scope_col: scope_id},
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[scope_col, "invitee_key"],
        index_where=text(f"initiated_by = '{initiated_by}'"),
        set_={
            "invitee_email": stmt.excluded.invitee_email,
            "invited_by": stmt.excluded.invited_by,
            "sent_at": stmt.excluded.sent_at,
            "revoked_at": None,
        },
    ).returning(EngagementInviteRow.__table__.c.id)
    invite_id = db.execute(stmt).scalar_one()
    return invite_id


_OUTGOING = """
    SELECT i.id, i.invitee_email, i.sent_at,
           CASE
             WHEN EXISTS (
               SELECT 1 FROM engagement e
               WHERE e.invite_id = i.id AND e.activated_at >= i.sent_at
             ) THEN 'accepted'
             WHEN i.revoked_at IS NOT NULL THEN 'revoked'
             ELSE 'pending'
           END AS status
    FROM engagement_invite i
    WHERE i.initiated_by = :side AND i.{scope} = :scope_id
    ORDER BY i.sent_at DESC, i.id
"""


def _outgoing(db: Session, side: str, scope_id: uuid.UUID) -> list[dict[str, Any]]:
    """發起方的寄出紀錄：`{invite_id, invitee_email, sent_at, status}`。status 為 pending
    （對方尚未接受；被拒絕也維持 pending，不透露對方的回應）、accepted（這次寄出之後對方接受了
    至少一筆）或 revoked（發起方撤回）。"""
    scope = "company_id" if side == BY_COMPANY else "firm_id"
    rows = db.execute(text(_OUTGOING.format(scope=scope)), {"side": side, "scope_id": scope_id})
    return [
        {
            "invite_id": str(r.id),
            "invitee_email": r.invitee_email,
            "sent_at": clock.iso(r.sent_at),
            "status": r.status,
        }
        for r in rows
    ]


def _lock_companies(db: Session, company_ids: list[uuid.UUID]) -> None:
    """依 id 排序鎖住多家公司的列（鎖的順序：公司列 → 事務所列）。"""
    if company_ids:
        db.execute(
            select(WorkspaceRow.id)  # type: ignore[call-overload]
            .where(col(WorkspaceRow.id).in_(sorted(company_ids)))
            .order_by(col(WorkspaceRow.id))
            .with_for_update()
        ).all()


def _queue(
    mails: list[tuple[str, str, str]],
    db: Session,
    scope_id: uuid.UUID,
    email: str,
    key: str,
    now: datetime,
    mail: tuple[str, str],
    *,
    bypass_global: bool = False,
) -> bool:
    """排入提交後寄出的邀請信，信尾加上代寄聲明。邀請信有自己的收件人額度，以發起的公司或
    事務所（`scope_id`）與收件人計算（與驗證、重設密碼信分開）；超過時不寄、回傳 False，由
    呼叫端排入延後寄送（`invite_mail.defer`）。"""
    if not throttle.allow_invite_mail(db, scope_id, key, now, bypass_global=bypass_global):
        return False
    subject, content = mail
    mails.append((email, subject, content + auth_service.INVITE_FOOTER))
    return True


def _engagement_job_id(invite_id: uuid.UUID, sent_at: datetime) -> str:
    """委任邀請延後寄送的 id：寄出紀錄重送時沿用同一列，加上這次寄出的時間才不會被舊的工作擋下。"""
    return f"{invite_id}.{int(sent_at.timestamp() * 1000)}"


def _sent_at(db: Session, invite_id: uuid.UUID) -> datetime:
    return db.exec(
        select(EngagementInviteRow.sent_at)
        .where(EngagementInviteRow.id == invite_id)
        .execution_options(populate_existing=True)
    ).one()


def _site(settings: Settings) -> str:
    origin = auth_service.public_origin(settings)
    return f"\n{origin}/\n" if origin else "\n"


# --- 事務所 --------------------------------------------------------------------------


def create(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    """`POST /api/v1/firm {name, tax_id?}`：已驗證 email 的帳號建立事務所，成為 firm_owner。
    統一編號選填，只用於顯示（不要求唯一）。這個帳號建立過的事務所已有 `FIRM_LIMIT` 家時
    409 firm_limit。"""
    account, _session = ctx.require()
    _only_keys(body, {"name", "tax_id"})
    if account.email_verified_at is None:
        raise Problem(403, "email_unverified", "請先完成 email 驗證")
    raw_name = body.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    ensure(0 < len(name) <= NAME_MAX, 422, "name_invalid", f"名稱需為 1 到 {NAME_MAX} 個字元")
    raw_tax_id = body.get("tax_id")
    tax_id = None if raw_tax_id in (None, "") else tax_ids.validate(raw_tax_id)
    ctx.db.execute(
        text("SELECT pg_advisory_xact_lock(:k, hashtext(:a))"),
        {"k": _FIRM_CREATE_LOCK, "a": str(account.id)},
    )
    created = ctx.db.execute(
        text("SELECT count(*) FROM firm WHERE created_by = :a"), {"a": account.id}
    ).scalar_one()
    if created >= FIRM_LIMIT:
        raise Problem(409, "firm_limit", FIRM_LIMIT_MESSAGE)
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
    _audit_firm_event(ctx, action="firm.create", firm_id=firm.id, actor_account_id=account.id)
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
                "role_label": FIRM_ROLE_LABELS.get(member.role, member.role),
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
        (
          :owner
          AND (e.status = 'active' OR (e.status = 'pending' AND e.initiated_by = 'company'))
        )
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


def _sorted_active(db: Session, active: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """依排序方式排好 active 的客戶。排序值由登記的模組一次算出（不算完整的摘要）；排序值相同時
    （與「依名稱」）沿用查詢的順序（公司名稱、委任建立時間；Python 的排序是穩定的）；沒有排序值的
    排在最後。"""
    keys_of = client_hooks.sort_key(sort)
    if keys_of is None or not active:
        return active
    keys = keys_of(db, [uuid.UUID(item["company_id"]) for item in active])
    values = [(keys.get(uuid.UUID(item["company_id"])), item) for item in active]
    known = sorted((v for v in values if v[0] is not None), key=lambda v: v[0])
    return [item for _value, item in known] + [item for value, item in values if value is None]


def clients(
    db: Session,
    account: AccountRow,
    raw_firm_id: str,
    *,
    sort: str | None = None,
    page: int | None = None,
) -> dict[str, Any]:
    """`GET /api/v1/firm/{firm_id}/clients?sort=&page=`：客戶公司清單（記帳士登入後的首頁）。

    firm_owner 看到全部 active 的委任、公司發起的 pending 委任（收件匣），並看到指派的同仁，
    另有 `outgoing`（事務所寄出的邀請紀錄；對方接受之前不透露對方是誰）；firm_staff 只看到
    被指派且 active 的公司。

    排序（`client_hooks.sorts()`；沒給或不認得的值用「依名稱」）：登記的排序方式一次算出全部
    active 公司的排序值（輕量查詢）；回應的 `sort` 是實際使用的排序、`sorts` 是可選的排序方式。

    帶 `page` 時 active 的公司每頁 `CLIENTS_PER_PAGE` 家（超過最後一頁時給最後一頁），回應加
    `page`、`pages`，而且只有這一頁的公司加上其他模組登記的摘要（`client_hooks.extras`，例如會計的
    `accounting`，即時計算、不快取）。收件匣（pending）與 `outgoing` 每一頁都完整列出（接在 active
    之後）。沒帶 `page` 時列出全部、不含摘要（指派同仁的頁面用，不顯示摘要）。"""
    firm_id, me = _require_member(db, raw_firm_id, account.id)
    owner = me.role == FIRM_OWNER
    rows = db.execute(_CLIENTS, {"firm": firm_id, "owner": owner, "account": account.id})
    used_sort = sort if sort is not None and client_hooks.sort_key(sort) is not None else NAME_SORT
    active: list[dict[str, Any]] = []
    inbox: list[dict[str, Any]] = []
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
        (active if r.status == ACTIVE else inbox).append(item)
    active = _sorted_active(db, active, used_sort)
    result: dict[str, Any] = {"sort": used_sort, "sorts": client_hooks.sorts()}
    if page is not None:
        pages = max(1, -(-len(active) // CLIENTS_PER_PAGE))
        current = min(max(page, 1), pages)
        start = (current - 1) * CLIENTS_PER_PAGE
        active = active[start : start + CLIENTS_PER_PAGE]
        for item in active:
            item.update(client_hooks.extras(db, uuid.UUID(item["company_id"])))
        result.update(page=current, pages=pages)
    result["clients"] = active + inbox
    if owner:
        result["outgoing"] = _outgoing(db, BY_FIRM, firm_id)
    return result


# --- 同仁 ----------------------------------------------------------------------------


def _member_invite_mail(settings: Settings, firm: FirmRow, token: str) -> tuple[str, str]:
    link = f"{auth_service.public_origin(settings)}{INVITE_PATH}#token={token}"
    days = INVITE_TTL // timedelta(days=1)
    return (
        "邀請你加入記帳事務所",
        f"{auth_service.MAIL_GREETING}\n\n你受邀加入「{firm.name}」成為事務所同仁。"
        f"請以收到這封信的 email 登入（還沒有帳號請先註冊），並在 {days} 天內開啟以下連結"
        f"接受邀請：\n{link}\n\n如果你不認識這家事務所，請忽略這封信。\n",
    )


def invite_member(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str
) -> dict[str, Any]:
    """`POST /{firm_id}/members/invite {email}`（firm_owner）：寄出加入事務所的邀請（提交之後
    才寄），回 202 `{status:"sent"}`。同一個 email 尚未接受的舊邀請一併作廢；已是有效成員時
    409 member_exists。超過發起帳號的每小時上限時回應相同，但不建立邀請、不寄信。"""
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
    if not throttle.allow_invite(ctx.db, account.id, ctx.now):
        # 超過每小時上限：回應相同，不建立邀請、不寄信
        return SENT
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
    sent = _queue(
        ctx.mails,
        ctx.db,
        firm_id,
        email,
        key,
        ctx.now,
        _member_invite_mail(ctx.settings, firm, token),
    )
    if not sent:
        # 收件人額度用完：邀請照樣建立，下一個整點起補寄（受邀人登入後也能在收件匣接受）
        invite_mail.defer(ctx.db, MEMBER_INVITATION_KIND, str(row.id), ctx.now)
    _audit_firm_event(
        ctx,
        action="firm.member_invite",
        firm_id=firm_id,
        actor_account_id=account.id,
        target=str(row.id),
    )
    return SENT if sent else DEFERRED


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
    return _accept(ctx, account, FirmInvitationRow.token_hash == hash_token(token), _token_invalid)


def _invitation_missing() -> Problem:
    return Problem(404, "invitation_missing", "找不到這份邀請，可能已過期或已被撤回")


def accept_by_id(ctx: auth_service.AuthContext, raw_id: str) -> dict[str, Any]:
    """`POST /api/v1/auth/invitations/firm/{id}/accept`：登入的帳號（已驗證的 email）接受寄給
    自己的同仁邀請；不存在、email 不符、已接受、已撤回或已過期一律 404 invitation_missing。"""
    account, _session = ctx.require()
    invitation_id = _parse_uuid(raw_id)
    if invitation_id is None or account.email_verified_at is None:
        raise _invitation_missing()
    match = (FirmInvitationRow.id == invitation_id) & (  # type: ignore[arg-type]
        FirmInvitationRow.email_key == account.email_key
    )
    return _accept(ctx, account, match, _invitation_missing)


def _accept(
    ctx: auth_service.AuthContext,
    account: AccountRow,
    match: Any,
    fail: Callable[[], Problem],
) -> dict[str, Any]:
    firm_id = ctx.db.exec(select(FirmInvitationRow.firm_id).where(match)).first()
    firm = _lock_firm(ctx.db, firm_id) if firm_id is not None else None
    if firm is None:
        raise fail()
    invitation = ctx.db.exec(
        select(FirmInvitationRow)
        .where(
            match,
            FirmInvitationRow.expires_at > ctx.now,  # type: ignore[operator]
            col(FirmInvitationRow.accepted_at).is_(None),
            col(FirmInvitationRow.revoked_at).is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if invitation is None or not _inviter_valid(ctx.db, invitation):
        raise fail()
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
        ctx,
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


def _assigned_companies(db: Session, firm_id: uuid.UUID, account_id: uuid.UUID) -> set[uuid.UUID]:
    """這位同仁在本事務所被指派的委任所屬的客戶公司（不論委任狀態）。"""
    return set(
        db.exec(
            select(EngagementRow.company_id)
            .join(
                EngagementAssignmentRow,
                EngagementAssignmentRow.engagement_id == EngagementRow.id,  # type: ignore[arg-type]
            )
            .where(
                EngagementRow.firm_id == firm_id,
                EngagementAssignmentRow.account_id == account_id,
            )
        ).all()
    )


def remove_member(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_account_id: str
) -> dict[str, Any]:
    """`DELETE /{firm_id}/members/{account_id}`（firm_owner）：狀態改為 removed（紀錄保留），
    並清除這位同仁在本事務所所有委任的指派；下一個請求就失去所有客戶公司的存取權。
    firm_owner 不能被移除（409 last_owner）。

    記帳士可以寫入客戶公司的資料（子專案 3），所以改狀態之前先依 id 排序鎖住這位同仁在本
    事務所被指派的所有客戶公司列，再鎖事務所列（鎖的順序：公司列 → 事務所列，與結束委任相同）：
    已在公司列鎖內、以記帳士身分算過角色的命令先完成，之後的命令就看不到這位同仁的委任。"""
    account, _session = ctx.require()
    _only_keys(body, set())
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    target_id = _parse_uuid(raw_account_id)
    locked = _assigned_companies(ctx.db, firm_id, target_id) if target_id else set()
    _lock_companies(ctx.db, list(locked))
    _relock_member(ctx.db, firm_id, account.id, owner=True)
    if target_id is not None:
        # 指派要先鎖事務所列，取得事務所列鎖之後清單不再變動；讀清單與加鎖之間剛提交的指派
        # 在這裡補鎖（極少見，與同時進行的指派互等時由資料庫偵測死結）
        _lock_companies(ctx.db, list(_assigned_companies(ctx.db, firm_id, target_id) - locked))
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
        ctx,
        action="firm.member_remove",
        firm_id=firm_id,
        actor_account_id=account.id,
        target=str(target.account_id),
    )
    return {"account_id": str(target.account_id), "status": REMOVED}


# --- 委任：邀請 ----------------------------------------------------------------------


def _join_platform_mail(settings: Settings, inviter: str, wanted: str) -> tuple[str, str]:
    return (
        "邀請你使用線上記帳服務",
        f"{auth_service.MAIL_GREETING}\n\n「{inviter}」邀請你以{wanted}的身分和他們合作。"
        f"請註冊帳號並建立{wanted}後，通知對方重新寄送委任邀請：{_site(settings)}\n"
        "如果你不認識對方，請忽略這封信。\n",
    )


def _engagement_mail(settings: Settings, inviter: str, targets: list[str]) -> tuple[str, str]:
    names = "、".join(f"「{t}」" for t in targets)
    return (
        "你有新的委任邀請",
        f"{auth_service.MAIL_GREETING}\n\n「{inviter}」向{names}發出記帳委任邀請。"
        f"請登入後在委任頁面接受或拒絕：{_site(settings)}\n"
        "如果你不認識對方，請忽略這封信。\n",
    )


_OWNED_COMPANIES = text(
    """
    SELECT w.id, w.company_name
    FROM membership m
    JOIN membership_role r ON r.company_id = m.company_id AND r.account_id = m.account_id
    JOIN workspace w ON w.id = m.company_id
    WHERE m.account_id = :account AND m.status = 'active' AND r.role = 'owner'
      AND w.archived_at IS NULL AND w.tax_id IS NOT NULL
    ORDER BY w.id
    """
)


def invite_company(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str
) -> dict[str, Any]:
    """`POST /{firm_id}/engagements/invite {email}`（firm_owner）：寄給公司老闆。

    一律寫入（或更新）這個 email 的寄出紀錄。對方帳號是公司的有效 owner 時，對他每一家公司
    （尚無 pending 或 active 委任者）建立一筆 pending 委任並寄通知；否則只寄「邀請你加入」的信。
    回應一律 202 且內容相同。鎖的順序：目標公司列（依 id）→ 事務所列。"""
    account, _session = ctx.require()
    _only_keys(body, {"email"}, frozenset({"email"}))
    email, key = auth_service.parse_email(body["email"])
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    target = _owner_account(ctx.db, key)
    owned = (
        ctx.db.execute(_OWNED_COMPANIES, {"account": target.id}).all() if target is not None else []
    )
    _lock_companies(ctx.db, [c.id for c in owned])
    firm = _relock_member(ctx.db, firm_id, account.id, owner=True)
    if not throttle.allow_invite(ctx.db, account.id, ctx.now):
        # 超過每小時上限：回應相同，不建立任何紀錄、不寄信
        return SENT
    # 鎖住公司列之後重新確認對方仍是這些公司的 owner
    companies = (
        sorted(
            ctx.db.execute(_OWNED_COMPANIES, {"account": target.id}).all(),
            key=lambda c: (c.company_name, c.id),
        )
        if target is not None
        else []
    )
    invite_id = _record_invite(
        ctx.db,
        initiated_by=BY_FIRM,
        scope_id=firm_id,
        email=email,
        key=key,
        invited_by=account.id,
        now=ctx.now,
    )
    created: list[str] = []
    for company in companies:
        eid = _insert_engagement(
            ctx.db,
            company_id=company.id,
            firm_id=firm_id,
            initiated_by=BY_FIRM,
            invite_id=invite_id,
            invited_by=account.id,
            now=ctx.now,
        )
        if eid is not None:
            created.append(company.company_name)
            _audit_firm_event(
                ctx,
                action="firm.engagement_invite",
                firm_id=firm_id,
                company_id=company.id,
                actor_account_id=account.id,
                target=str(eid),
            )
    mail = (
        _join_platform_mail(ctx.settings, firm.name, "公司")
        if not companies
        else _engagement_mail(ctx.settings, firm.name, created)
        if created
        else None
    )
    deferred = _send_or_defer(ctx.db, ctx.mails, firm_id, email, key, ctx.now, mail, invite_id)
    return DEFERRED if deferred else SENT


def _send_or_defer(
    db: Session,
    mails: list[tuple[str, str, str]],
    scope_id: uuid.UUID,
    email: str,
    key: str,
    now: datetime,
    mail: tuple[str, str] | None,
    invite_id: uuid.UUID,
    *,
    bypass_global: bool = False,
) -> bool:
    """委任邀請的信：額度用完時排入延後寄送；回傳回應的 `mail_deferred`。不需要寄信時（對方已有
    pending 或 active 的委任）照樣計入收件人的額度（只是不寄），額度的消耗與回應的順序因此不因
    對方是否存在、是不是老闆或事務所負責人而不同（修正回合 1 I-1）。"""
    if mail is None:
        return not throttle.allow_invite_mail(db, scope_id, key, now, bypass_global=bypass_global)
    if _queue(mails, db, scope_id, email, key, now, mail, bypass_global=bypass_global):
        return False
    job_id = _engagement_job_id(invite_id, _sent_at(db, invite_id))
    invite_mail.defer(db, ENGAGEMENT_INVITATION_KIND, job_id, now)
    return True


def invite_firm(ctx: CommandContext, body: dict[str, Any]) -> None:
    """`POST /api/v1/company/engagements/invite {email}`（company:manage_engagements）：寄給事務所
    負責人。一律寫入（或更新）這個 email 的寄出紀錄；對方帳號是 firm_owner 時，對他每一家
    事務所（尚無 pending 或 active 委任者）建立一筆 pending 委任並寄通知；否則只寄「邀請你
    加入」的信。超過發起帳號的每小時上限時不建立任何紀錄、不寄信。

    回傳 None：收據與回應都不帶任何 id，對方是否存在無從得知（路由一律回 202）。"""
    _only_keys(body, {"email"}, frozenset({"email"}))
    email, key = auth_service.parse_email(body["email"])
    company = ctx.require_workspace()
    actor = ctx.account
    assert actor is not None
    if not throttle.allow_invite(ctx.db, actor.id, ctx.now):
        return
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
    invite_id = _record_invite(
        ctx.db,
        initiated_by=BY_COMPANY,
        scope_id=company.id,
        email=email,
        key=key,
        invited_by=actor.id,
        now=ctx.now,
    )
    created: list[str] = []
    for firm in firms:
        eid = _insert_engagement(
            ctx.db,
            company_id=company.id,
            firm_id=firm.id,
            initiated_by=BY_COMPANY,
            invite_id=invite_id,
            invited_by=actor.id,
            now=ctx.now,
        )
        if eid is not None:
            created.append(firm.name)
    mail = (
        _join_platform_mail(ctx.settings, company.company_name, "記帳事務所")
        if not firms
        else _engagement_mail(ctx.settings, company.company_name, created)
        if created
        else None
    )
    # 付費中的公司寄邀請信不受收件人的全域額度限制（計畫裁定 19）
    ctx.mail_deferred = _send_or_defer(
        ctx.db,
        ctx.mails,
        company.id,
        email,
        key,
        ctx.now,
        mail,
        invite_id,
        bypass_global=company_hooks.paying(ctx.db, company.id),
    )


def _invite_missing() -> Problem:
    return Problem(404, "invite_missing", "找不到這筆寄出的邀請")


def _end_pending_of_invite(db: Session, invite_id: uuid.UUID, now: datetime) -> list[uuid.UUID]:
    """撤回：寄出紀錄所建立、仍是 pending 的委任改為 ended。以單一條件式 UPDATE 執行，
    並行的接受若先提交，這一筆就不再是 pending、不會被改動。"""
    rows = db.execute(
        update(EngagementRow)
        .where(
            EngagementRow.invite_id == invite_id,  # type: ignore[arg-type]
            EngagementRow.status == PENDING,  # type: ignore[arg-type]
        )
        .values(status=ENDED, ended_at=now)
        .returning(EngagementRow.company_id)  # type: ignore[arg-type]
        .execution_options(synchronize_session=False)
    )
    return list(rows.scalars())


def company_revoke_invite(ctx: CommandContext, raw_id: str) -> str:
    """`POST /api/v1/company/engagements/invites/{invite_id}/revoke`：撤回公司寄出的邀請
    （公司列已由命令管線鎖住）。不存在或不屬於這家公司時 404 invite_missing。"""
    company = ctx.require_workspace()
    invite_id = _parse_uuid(raw_id)
    row = (
        ctx.db.exec(
            select(EngagementInviteRow)
            .where(
                EngagementInviteRow.id == invite_id,
                EngagementInviteRow.initiated_by == BY_COMPANY,
                EngagementInviteRow.company_id == company.id,
            )
            .with_for_update()
        ).first()
        if invite_id is not None
        else None
    )
    if row is None:
        raise _invite_missing()
    row.revoked_at = row.revoked_at or ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    _end_pending_of_invite(ctx.db, row.id, ctx.now)
    return str(row.id)


def firm_revoke_invite(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_invite_id: str
) -> dict[str, str]:
    """`POST /{firm_id}/engagements/invites/{invite_id}/revoke`（firm_owner）：撤回事務所寄出的
    邀請。鎖的順序：相關公司列（依 id）→ 事務所列 → 寄出紀錄 → 委任。"""
    account, _session = ctx.require()
    _only_keys(body, set())
    firm_id, _me = _require_member(ctx.db, raw_firm_id, account.id, owner=True)
    invite_id = _parse_uuid(raw_invite_id)
    scope = (
        EngagementInviteRow.id == invite_id,
        EngagementInviteRow.initiated_by == BY_FIRM,
        EngagementInviteRow.firm_id == firm_id,
    )
    if (
        invite_id is None
        or ctx.db.exec(select(EngagementInviteRow.id).where(*scope)).first() is None
    ):
        raise _invite_missing()
    pending = ctx.db.exec(
        select(EngagementRow.company_id).where(
            EngagementRow.invite_id == invite_id, EngagementRow.status == PENDING
        )
    ).all()
    _lock_companies(ctx.db, list(pending))
    _relock_member(ctx.db, firm_id, account.id, owner=True)
    row = ctx.db.exec(
        select(EngagementInviteRow)
        .where(*scope)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    row.revoked_at = row.revoked_at or ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    for company_id in _end_pending_of_invite(ctx.db, row.id, ctx.now):
        _audit_firm_event(
            ctx,
            action="firm.engagement_invite_revoke",
            firm_id=firm_id,
            company_id=company_id,
            actor_account_id=account.id,
            target=str(row.id),
        )
    return {"status": "revoked"}


# --- 委任：公司端 --------------------------------------------------------------------


def engagements(ctx: CommandContext) -> dict[str, Any]:
    """`GET /api/v1/company/engagements`：`{engagements, outgoing}`。

    engagements：這家公司看得到的委任（新的在前）：事務所發起的（含 pending，收件匣），以及
    公司自己發起、對方已經接受過的。公司自己發起、尚未被接受的委任不列出（含被拒絕或撤回的），
    只出現在 outgoing（寄出紀錄），不透露對方是誰。"""
    company = ctx.require_workspace()
    rows = ctx.db.exec(
        select(EngagementRow, FirmRow)
        .join(FirmRow, FirmRow.id == EngagementRow.firm_id)  # type: ignore[arg-type]
        .where(
            EngagementRow.company_id == company.id,
            (EngagementRow.initiated_by != BY_COMPANY)
            | col(EngagementRow.activated_at).is_not(None),
        )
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
        ],
        "outgoing": _outgoing(ctx.db, BY_COMPANY, company.id),
    }


def _lock_engagement(
    db: Session, engagement_id: uuid.UUID | None, *, viewer: str, **scope: uuid.UUID
) -> EngagementRow:
    """以 `FOR UPDATE` 鎖住委任；不存在、不屬於 `scope`（company_id／firm_id），或是 `viewer`
    （company／firm）自己發起、對方還沒接受過的委任（發起方看不到）時 404 engagement_missing。"""
    if engagement_id is None:
        raise _engagement_missing()
    stmt = select(EngagementRow).where(EngagementRow.id == engagement_id)
    for field, value in scope.items():
        stmt = stmt.where(getattr(EngagementRow, field) == value)
    row = db.exec(stmt.with_for_update().execution_options(populate_existing=True)).first()
    if row is None or (row.initiated_by == viewer and row.activated_at is None):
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
    """結束 active 的委任（尚未接受的邀請以撤回寄出紀錄處理，收到的一方以拒絕處理）。"""
    if row.status != ACTIVE:
        raise _engagement_state()
    row.status, row.ended_at = ENDED, now


def company_transition(ctx: CommandContext, raw_id: str, op: str) -> str:
    """公司端 `POST /api/v1/company/engagements/{id}/accept|decline|end`。
    accept／decline 只能處理事務所發起的 pending 委任；end 結束 active 的委任。
    公司列已由命令管線鎖住。"""
    company = ctx.require_workspace()
    row = _lock_engagement(ctx.db, _parse_uuid(raw_id), viewer=BY_COMPANY, company_id=company.id)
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
    row = _lock_engagement(ctx.db, engagement_id, viewer=BY_FIRM, firm_id=firm_id)
    return account.id, firm_id, row


def firm_transition(
    ctx: auth_service.AuthContext, body: dict[str, Any], raw_firm_id: str, raw_id: str, op: str
) -> dict[str, Any]:
    """事務所端 `POST /{firm_id}/engagements/{id}/accept|decline|end`（firm_owner）。
    accept／decline 只能處理公司發起的 pending 委任；end 結束 active 的委任。"""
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
        ctx,
        action=f"firm.engagement_{op}",
        firm_id=firm_id,
        company_id=_visible_company(row),
        actor_account_id=actor,
        target=str(row.id),
    )
    return {"id": str(row.id), "status": row.status}


def _visible_company(row: EngagementRow) -> uuid.UUID | None:
    """事務所端操作的稽核紀錄要不要讓客戶公司看到：委任生效（對方接受）之後才帶公司 id。
    尚未生效時（例如公司發起、事務所拒絕或預先指派），公司看到就等於得知對方是誰與其回應。"""
    return row.company_id if row.activated_at is not None else None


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
        ctx,
        action="firm.engagement_assign",
        firm_id=firm_id,
        company_id=_visible_company(row),
        actor_account_id=actor,
        target=str(row.id),
    )
    return {"id": str(row.id), "account_ids": [str(i) for i in ids]}


def _assignees_invalid() -> Problem:
    return Problem(422, "assignees_invalid", "請選擇本事務所的同仁")


# --- 受邀人收件匣與延後寄出的邀請信（子專案 6 計畫裁定 19） ------------------------------------

_INBOX = text(
    """
    SELECT i.id, i.expires_at, f.name AS firm_name, a.display_name AS inviter_name
    FROM firm_invitation i
    JOIN firm f ON f.id = i.firm_id
    LEFT JOIN account a ON a.id = i.invited_by
    WHERE i.email_key = :key AND i.accepted_at IS NULL AND i.revoked_at IS NULL
      AND i.expires_at > :now
    ORDER BY i.created_at, i.id
    """
)


def inbox(db: Session, account: AccountRow, now: datetime) -> list[dict[str, Any]]:
    """寄給這個帳號（已驗證的 email）、尚未接受的事務所同仁邀請。"""
    if account.email_verified_at is None:
        return []
    return [
        {
            "kind": MEMBER_INVITATION_KIND,
            "id": str(r.id),
            "inviter_name": r.inviter_name,
            "company_or_firm_name": r.firm_name,
            "roles": [FIRM_STAFF],
            "role_labels": [FIRM_ROLE_LABELS[FIRM_STAFF]],
            "expires_at": clock.iso(r.expires_at),
        }
        for r in db.execute(_INBOX, {"key": account.email_key, "now": now})
    ]


def _deferred_member(
    db: Session, settings: Settings, payload: dict[str, Any], now: datetime
) -> invite_mail.Pending | None:
    """補寄事務所同仁邀請：邀請仍有效、邀請人仍是負責人時才寄，寄的時候換一組新權杖。"""
    invitation_id = _parse_uuid(payload.get("id"))
    row = db.get(FirmInvitationRow, invitation_id) if invitation_id is not None else None
    if row is None or row.accepted_at is not None or row.revoked_at is not None:
        return None
    if row.expires_at <= now or not _inviter_valid(db, row):
        return None
    firm = db.get(FirmRow, row.firm_id)
    if firm is None:
        return None
    invitation = row

    def compose(session: Session) -> tuple[str, str]:
        token = token_hex(32)
        invitation.token_hash = hash_token(token)
        session.add(invitation)
        session.flush()
        subject, content = _member_invite_mail(settings, firm, token)
        return subject, content + auth_service.INVITE_FOOTER

    return invite_mail.Pending(
        scope_id=firm.id,
        email=row.email,
        email_key=row.email_key,
        bypass_global=False,
        compose=compose,
    )


_INVITE_ENGAGEMENTS = text(
    """
    SELECT e.status, w.company_name, f.name AS firm_name
    FROM engagement e
    JOIN workspace w ON w.id = e.company_id
    JOIN firm f ON f.id = e.firm_id
    WHERE e.invite_id = :invite
    ORDER BY w.company_name, f.name, e.id
    """
)


def _deferred_engagement(
    db: Session, settings: Settings, payload: dict[str, Any], now: datetime
) -> invite_mail.Pending | None:
    """補寄委任邀請的信：寄出紀錄未撤回、也沒有更新的一次寄出時才寄。這次寄出建立的委任還在
    pending 時寄委任通知；沒有任何委任（對方當時沒有公司或事務所）時寄「邀請你加入」；委任已被
    處理時不寄。"""
    raw = str(payload.get("id", ""))
    invite_part, _sep, _stamp = raw.partition(".")
    invite_id = _parse_uuid(invite_part)
    invite = db.get(EngagementInviteRow, invite_id) if invite_id is not None else None
    if invite is None or invite.revoked_at is not None:
        return None
    if _engagement_job_id(invite.id, invite.sent_at) != raw:
        return None
    rows = db.execute(_INVITE_ENGAGEMENTS, {"invite": invite.id}).all()
    by_firm = invite.initiated_by == BY_FIRM
    if by_firm:
        assert invite.firm_id is not None
        firm = db.get(FirmRow, invite.firm_id)
        if firm is None:
            return None
        inviter, wanted, scope = firm.name, "公司", firm.id
        bypass = False
    else:
        assert invite.company_id is not None
        company = db.get(WorkspaceRow, invite.company_id)
        if company is None or company.archived_at is not None:
            return None
        inviter, wanted, scope = company.company_name, "記帳事務所", company.id
        bypass = company_hooks.paying(db, company.id)
    if not rows:
        mail = _join_platform_mail(settings, inviter, wanted)
    else:
        targets = [r.company_name if by_firm else r.firm_name for r in rows if r.status == PENDING]
        if not targets:
            return None
        mail = _engagement_mail(settings, inviter, targets)

    def compose(_session: Session) -> tuple[str, str]:
        return mail[0], mail[1] + auth_service.INVITE_FOOTER

    return invite_mail.Pending(
        scope_id=scope,
        email=invite.invitee_email,
        email_key=invite.invitee_key,
        bypass_global=bypass,
        compose=compose,
    )


invite_mail.register(MEMBER_INVITATION_KIND, _deferred_member)
invite_mail.register(ENGAGEMENT_INVITATION_KIND, _deferred_engagement)
