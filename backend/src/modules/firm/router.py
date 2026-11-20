"""記帳事務所 API，只在雲端正式模式提供：模擬模式不掛上（404 not_found），自架版一律 404
not_available_in_production（在任何身分檢查與資料庫動作之前）。

- `/api/v1/firm`：事務所端，不帶 `X-Company-Id`，以路徑的 `{firm_id}` 指定事務所並檢查呼叫者
  是不是成員（客戶清單 `GET /{firm_id}/clients?sort=&page=` 見 `service.clients`）。寫入走
  `CommandPipeline.auth_write`（Origin、帳號速率、CSRF，提交後才寄信）；讀取只需登入
  （計入帳號速率）。
- `/api/v1/company/engagements`：公司端，在 `X-Company-Id` 的公司範圍內，需要
  `company:manage_engagements`；寫入走 `CommandPipeline.mutate`。
"""

import re
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlmodel import Session

from src.core import clock
from src.core.db import get_db
from src.core.problem import Problem
from src.modules.auth import service as auth_service
from src.modules.auth.entity import AccountRow
from src.modules.firm import service
from src.modules.firm.entity import COMMANDS, MODULE
from src.platform import commands
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
    retry_on_lock_conflict,
)

# 事務所沒有 ModuleSpec，視為平台功能；命令一律 cloud_only（見 commands.require_available）
commands.register(MODULE, *COMMANDS)


def _cloud_only(request: Request) -> None:
    """自架版沒有事務所：在任何檢查與資料庫動作之前回 404，與其他關閉的功能相同。"""
    if request.app.state.settings.app.deployment != "cloud":
        raise commands.not_available()


router = APIRouter(dependencies=[Depends(_cloud_only)])
FIRM = "/api/v1/firm"
ENGAGEMENTS = "/api/v1/company/engagements"
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Db = Depends(get_db)


# --- 事務所端：寫入 ------------------------------------------------------------------


def _firm_write(
    path: str,
    action: str,
    handler: Callable[..., Any],
    *,
    method: str = "POST",
    status_code: int = 200,
) -> None:
    def endpoint(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        raw: bytes = Raw,
        pipeline: CommandPipeline = Pipeline,
    ) -> Any:
        params = dict(request.path_params)

        def bound(ctx: auth_service.AuthContext, body: dict[str, Any]) -> Any:
            return handler(ctx, body, **params)

        return pipeline.auth_write(
            request,
            raw,
            action=action,
            handler=bound,
            response=response,
            background=background,
            requires_session=True,
        )

    router.add_api_route(
        f"{FIRM}{path}", endpoint, methods=[method], status_code=status_code, name=action
    )


def _transition(op: str) -> Callable[..., Any]:
    def handler(
        ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str, engagement_id: str
    ) -> dict[str, Any]:
        return service.firm_transition(ctx, body, firm_id, engagement_id, op)

    return handler


def _member_invite(ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str) -> Any:
    return service.invite_member(ctx, body, firm_id)


def _member_remove(
    ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str, account_id: str
) -> Any:
    return service.remove_member(ctx, body, firm_id, account_id)


def _company_invite(ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str) -> Any:
    return service.invite_company(ctx, body, firm_id)


def _invite_revoke(
    ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str, invite_id: str
) -> Any:
    return service.firm_revoke_invite(ctx, body, firm_id, invite_id)


def _assign(
    ctx: auth_service.AuthContext, body: dict[str, Any], firm_id: str, engagement_id: str
) -> Any:
    return service.assign(ctx, body, firm_id, engagement_id)


_firm_write("", "firm.create", service.create)
_firm_write("/invitations/accept", "firm.accept", service.accept_invitation)
_firm_write("/{firm_id}/members/invite", "firm.member_invite", _member_invite, status_code=202)
_firm_write(
    "/{firm_id}/members/{account_id}", "firm.member_remove", _member_remove, method="DELETE"
)
# 委任邀請一律 202 且內容相同，不透露對方有沒有帳號、公司
_firm_write(
    "/{firm_id}/engagements/invite", "firm.engagement_invite", _company_invite, status_code=202
)
_firm_write(
    "/{firm_id}/engagements/invites/{invite_id}/revoke",
    "firm.engagement_invite_revoke",
    _invite_revoke,
)
_firm_write("/{firm_id}/engagements/{engagement_id}/assign", "firm.engagement_assign", _assign)
for _op in ("accept", "decline", "end"):
    _firm_write(
        f"/{{firm_id}}/engagements/{{engagement_id}}/{_op}",
        f"firm.engagement_{_op}",
        _transition(_op),
    )


# --- 事務所端：讀取 ------------------------------------------------------------------


def _reader(request: Request, db: Session = Db) -> AccountRow:
    """事務所的讀取：只需登入，計入帳號速率（與 `/auth/me` 相同）。"""
    limit = request.app.state.settings.app.rate_limit_per_minute
    with retry_on_lock_conflict():
        try:
            account, _session = auth_service.require_account(request, db, rate_limit=limit)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return account


Reader = Depends(_reader)


@router.get(f"{FIRM}/{{firm_id}}")
def read_firm(firm_id: str, account: AccountRow = Reader, db: Session = Db) -> dict[str, Any]:
    return service.read(db, account, firm_id, clock.utcnow())


_PAGE_RE = re.compile(r"[1-9][0-9]{0,5}", re.ASCII)


@router.get(f"{FIRM}/{{firm_id}}/clients")
def list_clients(
    firm_id: str,
    account: AccountRow = Reader,
    db: Session = Db,
    sort: str | None = None,
    page: str | None = None,
) -> dict[str, Any]:
    """`?sort=` 不認得的值用「依名稱」；`page` 不是正整數時 422 `query_invalid`。"""
    number = None
    if page is not None:
        if _PAGE_RE.fullmatch(page) is None:
            raise Problem(422, "query_invalid", "查詢條件不正確")
        number = int(page)
    return service.clients(db, account, firm_id, sort=sort, page=number)


# --- 公司端 --------------------------------------------------------------------------


@router.get(ENGAGEMENTS)
def list_engagements(
    ctx: CommandContext = Depends(company_read("company:manage_engagements")),
) -> dict[str, Any]:
    return service.engagements(ctx)


@router.post(f"{ENGAGEMENTS}/invite", status_code=202)
def invite_firm(
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Raw,
    pipeline: CommandPipeline = Pipeline,
) -> dict[str, Any]:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> None:
        service.invite_firm(ctx, body)

    out = pipeline.mutate(
        request, raw, action="engagement.invite", handler=handler, background=background
    )
    # 不回傳收據與版本：回應內容不隨對方是否存在而改變；收件人額度用完時信件延後寄出
    return service.DEFERRED if out.get("mail_deferred") else service.SENT


@router.post(f"{ENGAGEMENTS}/invites/{{invite_id}}/revoke")
def revoke_invite(
    invite_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        if body:
            raise Problem(422, "payload_invalid", "參數不符")
        return service.company_revoke_invite(ctx, invite_id)

    return pipeline.mutate(request, raw, action="engagement.invite_revoke", handler=handler)


def _company_route(op: str) -> None:
    def endpoint(
        engagement_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            if body:
                raise Problem(422, "payload_invalid", "參數不符")
            return service.company_transition(ctx, engagement_id, op)

        return pipeline.mutate(request, raw, action=f"engagement.{op}", handler=handler)

    router.add_api_route(
        f"{ENGAGEMENTS}/{{engagement_id}}/{op}", endpoint, methods=["POST"], name=f"engagement.{op}"
    )


for _op in ("accept", "decline", "end"):
    _company_route(_op)
