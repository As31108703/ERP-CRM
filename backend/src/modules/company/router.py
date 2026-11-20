"""公司 API（前綴 `/api/v1/company`），只在正式模式掛上；模擬模式沒有這些路由（404）。

- 建立公司、接受邀請、以邀請連結建立帳號與切換公司是帳號層級的操作，不需要 `X-Company-Id`，
  走 `CommandPipeline.auth_write`（Origin、帳號或 IP 速率、CSRF）；
- 啟用模組：`GET /modules`、`POST /modules/enable {module}`（見 `company.modules`）；
- 其餘在 `X-Company-Id` 指定的公司範圍內執行：寫入走 `CommandPipeline.mutate`，讀取用
  `company_read(permission)`，依細部設計 §5.5 檢查權限。
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response

from src.modules.company import modules, service, tax_id_claims
from src.modules.company.entity import COMMANDS, MODULE
from src.platform import commands
from src.platform.context import CommandContext
from src.platform.pipeline import (
    AuthHandler,
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

# 公司沒有 ModuleSpec，視為平台功能（正式模式開放）
commands.register(MODULE, *COMMANDS)

router = APIRouter(prefix="/api/v1/company")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)


def _account_route(
    path: str,
    action: str,
    handler: AuthHandler,
    *,
    requires_session: bool,
    status_code: int = 200,
) -> None:
    def endpoint(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        raw: bytes = Raw,
        pipeline: CommandPipeline = Pipeline,
    ) -> Any:
        return pipeline.auth_write(
            request,
            raw,
            action=action,
            handler=handler,
            response=response,
            background=background,
            requires_session=requires_session,
        )

    router.add_api_route(path, endpoint, methods=["POST"], name=action, status_code=status_code)


_account_route("", "company.create", service.create, requires_session=True)
_account_route("/switch", "company.switch", service.switch, requires_session=True)
_account_route("/invitations/accept", "company.accept", service.accept, requires_session=True)
# 還沒有帳號的人以邀請連結設定密碼（沒有工作階段：Origin 與 IP 節流）
_account_route("/invitations/signup", "company.signup", service.signup, requires_session=False)
# 統一編號申請（只在雲端版；自架版的命令一律 404 not_available_in_production）
_account_route(
    "/tax-id-claims",
    tax_id_claims.CLAIM,
    tax_id_claims.claim,
    requires_session=True,
    status_code=202,
)


@router.get("")
def read(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    return service.read(ctx)


@router.get("/invitations")
def invitations(
    ctx: CommandContext = Depends(company_read("company:manage_members")),
) -> dict[str, Any]:
    return service.pending_invitations(ctx)


@router.delete("/invitations/{invitation_id}")
def revoke_invitation(
    invitation_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return service.revoke_invitation(ctx, body, invitation_id)

    return _mutate(request, raw, pipeline, "company.invitation_revoke", handler)


@router.get("/members")
def members(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    return service.members(ctx)


def _mutate(
    request: Request,
    raw: bytes,
    pipeline: CommandPipeline,
    action: str,
    handler: Callable[[CommandContext, dict[str, Any]], str | None],
    background: BackgroundTasks | None = None,
) -> MutationResponse:
    return pipeline.mutate(
        request, raw, action=action, handler=handler, module=None, background=background
    )


@router.patch("")
def update(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, "company.update", service.update_company)


@router.get("/modules")
def module_catalog(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    return modules.catalog(ctx)


@router.post("/modules/enable")
def enable_module(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return _mutate(request, raw, pipeline, "company.module_enable", modules.enable)


@router.post("/members/invite")
def invite(
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Raw,
    pipeline: CommandPipeline = Pipeline,
) -> MutationResponse:
    return _mutate(request, raw, pipeline, "company.invite", service.invite, background)


@router.patch("/members/{account_id}")
def update_member(
    account_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return service.update_member(ctx, body, account_id)

    return _mutate(request, raw, pipeline, "company.member_update", handler)


@router.delete("/members/{account_id}")
def remove_member(
    account_id: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return service.remove_member(ctx, body, account_id)

    return _mutate(request, raw, pipeline, "company.member_remove", handler)
