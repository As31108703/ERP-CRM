"""支援授權的 HTTP（只在雲端正式模式掛上）。

公司端（owner，`support:grant`）：
- `GET /api/v1/company/support-grants` → `{explain, hours_options, grants}`
  （見 `service.grants_view`）；
- `POST /api/v1/company/support-grants {hours, operator_id?}`：命令 `support_grant.create`；
- `POST /api/v1/company/support-grants/{id}/revoke`：命令 `support_grant.revoke`。
兩個命令唯讀時也可以執行，平台支援人員本身不能執行（`pipeline.reject_support_write`）。

平台支援人員（見 `identity`）：
- `POST /api/v1/support/session/start {token}`、`GET /api/v1/support/session`、
  `POST /api/v1/support/session/end`。
"""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response

from src.modules.support import identity, service
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

commands.register_production(
    service.MODULE,
    Command(
        service.CREATE,
        service.PERMISSION,
        "create",
        cloud_only=True,
        label="允許平台支援人員查看",
        allowed_when_read_only=True,
    ),
    Command(
        service.REVOKE,
        service.PERMISSION,
        "transition",
        cloud_only=True,
        label="撤銷支援授權",
        allowed_when_read_only=True,
    ),
)

router = APIRouter(prefix="/api/v1")
Raw = Depends(raw_body)
Pipeline = Depends(get_pipeline)
GRANTS = "/company/support-grants"


@router.get(GRANTS)
def list_grants(ctx: CommandContext = Depends(company_read(service.PERMISSION))) -> dict[str, Any]:
    return service.grants_view(ctx)


@router.post(GRANTS)
def create_grant(
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Raw,
    pipeline: CommandPipeline = Pipeline,
) -> MutationResponse:
    return pipeline.mutate(
        request, raw, action=service.CREATE, handler=service.create, background=background
    )


@router.post(GRANTS + "/{grant_id}/revoke")
def revoke_grant(
    grant_id: str,
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Raw,
    pipeline: CommandPipeline = Pipeline,
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        if body:
            raise service.invalid("參數不符")
        return service.revoke(ctx, grant_id)

    return pipeline.mutate(
        request, raw, action=service.REVOKE, handler=handler, background=background
    )


@router.post("/support/session/start")
def start_session(request: Request, response: Response, raw: bytes = Raw) -> dict[str, Any]:
    return identity.start(request, raw, response)


@router.get("/support/session")
def current_session(request: Request) -> dict[str, Any]:
    return identity.current(request)


@router.post("/support/session/end")
def end_session(request: Request, response: Response) -> dict[str, str]:
    return identity.end(request, response)
