"""流程教學的 HTTP 路由。

讀取與偏好寫入（start、restart、view）不增加工作區版本；執行一步走命令管線，
action 與 module 取自該步的命令，因此 history 與收據都記錄實際的業務命令。
"""

import json
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.modules.learning import service
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    BODY_LIMIT,
    CommandPipeline,
    MutationResponse,
    get_pipeline,
    raw_body,
    touch_session,
)

MODULE = "learning"

# 路線或步驟無法辨識時的 action；handler 會在管線的標頭檢查之後回 404／422
UNKNOWN_ACTION = "learning.execute"

# 流程教學只在模擬模式提供。執行一步時管線的 action 是該步的業務命令（例如 customer.create），
# 單看命令本身可能是正式模式開放的，所以整個 router 另以依賴關閉，在管線之前就回 404
commands.register(
    MODULE,
    Command("learning.start", "learning:write", "preference", simulation_only=True),
    Command("learning.restart", "learning:write", "preference", simulation_only=True),
    Command("learning.view", "learning:write", "preference", simulation_only=True),
    Command(UNKNOWN_ACTION, "learning:write", "system", simulation_only=True),
)

router = APIRouter(
    prefix="/api/v1/learning",
    dependencies=[Depends(commands.available(MODULE, simulation_only=True))],
)
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Touch = Depends(touch_session)


@router.get("")
def listing(ctx: CommandContext = Touch) -> dict[str, Any]:
    return service.listing(ctx)


@router.get("/{path}")
def detail(path: str, ctx: CommandContext = Touch) -> dict[str, Any]:
    return service.detail(ctx, path)


@router.post("/{path}/start")
def start(
    path: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(
        request, raw, action="learning.start", handler=lambda ctx, b: service.start(ctx, path, b)
    )


@router.post("/{path}/restart")
def restart(
    path: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(
        request,
        raw,
        action="learning.restart",
        handler=lambda ctx, b: service.restart(ctx, path, b),
    )


@router.patch("/{path}/view")
def view(
    path: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(
        request,
        raw,
        action="learning.view",
        handler=lambda ctx, b: service.update_view(ctx, path, b),
    )


def _peek(raw: bytes) -> Any:
    """先讀出 step_id 以決定 action；超過 body 上限或格式錯誤時不解析，交給管線回正式的錯誤碼。"""
    if len(raw) > BODY_LIMIT:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


@router.post("/{path}/execute")
def execute(
    path: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    step = service.requested_step(path, _peek(raw))
    action = step.action if step is not None else UNKNOWN_ACTION
    module = service.module_of(step.action) if step is not None else None
    return pipeline.mutate(
        request, raw, action=action, handler=service.execute_handler(path), module=module
    )
