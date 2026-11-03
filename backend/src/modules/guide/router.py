"""新手引導的 HTTP 路由。讀取用 touch_session；四個寫入都是偏好寫入，不增加工作區版本。"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.modules.guide import service
from src.platform.context import CommandContext
from src.platform.pipeline import CommandPipeline, get_pipeline, raw_body, touch_session

router = APIRouter(prefix="/api/v1/guide")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Touch = Depends(touch_session)


@router.get("")
def view(ctx: CommandContext = Touch) -> dict[str, Any]:
    return service.view(ctx)


@router.post("/skip")
def skip(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(request, raw, handler=service.skip)


@router.post("/restart")
def restart(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(request, raw, handler=service.restart)


@router.post("/flow")
def flow(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(request, raw, handler=service.choose_flow)


@router.post("/finish")
def finish(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> dict[str, Any]:
    return pipeline.preference(request, raw, handler=service.finish)
