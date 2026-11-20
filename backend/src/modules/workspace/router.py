"""工作區 API：檢視（含自動建立）、建立、清除與收據查詢。"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import Problem
from src.middleware.session import session_token
from src.modules.workspace import service
from src.platform import commands, invariants, receipts, registry
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    begin_consistent_read,
    get_pipeline,
    load_workspace,
    lock_session,
    raw_body,
    touch_session,
)

# 工作區大小在所有一致性檢查的最後（B§2 validateWorld 的最後一項）
registry.register_final("workspace_limit", service.check_workspace_limit)
# 模擬工作區的建立與清除；正式模式改走建立公司（Task 4），不提供清除
commands.register(
    "workspace",
    Command("workspace.setup", "company:manage", "system", simulation_only=True),
    Command("workspace.clear", "company:manage", "delete", simulation_only=True),
)

router = APIRouter(prefix="/api/v1/workspace")
Pipeline = Depends(get_pipeline)
Raw = Depends(raw_body)
Touch = Depends(touch_session)


def _auto_setup(request: Request, ctx: CommandContext) -> None:
    """在鎖住 session 列的交易內再確認一次，避免並行的第一次檢視重複建立。

    touch_session 交出的是 REPEATABLE READ 的讀取交易；鎖與寫入要看到並行請求已提交的結果，
    所以先結束它，在預設隔離等級的新交易中建立，提交後再開始新的一致讀取交易。"""
    ctx.db.rollback()
    try:
        ctx.session_row = lock_session(ctx.db, session_token(request), ctx.now)
        ctx.workspace = load_workspace(ctx.db, ctx.session_row.id)
        if service.should_auto_setup(ctx):
            service.auto_setup(ctx)
            invariants.check_all(ctx)
        ctx.db.commit()
    except BaseException:
        ctx.db.rollback()
        raise
    begin_consistent_read(ctx.db, ctx.session_row)
    ctx.workspace = load_workspace(ctx.db, ctx.session_row.id)


@router.get("/view")
def view(request: Request, ctx: CommandContext = Touch) -> dict[str, Any]:
    # 正式模式：touch_session 已確認帳號、公司與 company:read；auto_setup 由設定檢查禁止
    if ctx.mode == "production":
        return service.view(ctx)
    if service.should_auto_setup(ctx):
        _auto_setup(request, ctx)
    return service.view(ctx)


@router.get("/receipts/{key}")
def receipt(key: str, ctx: CommandContext = Touch) -> dict[str, Any]:
    if ctx.mode == "production":
        # 範圍 (工作階段, 公司, key)，與命令管線相同；平台支援人員沒有工作階段，也沒有收據
        if ctx.auth_session is None:
            raise Problem(404, "receipt_missing", "找不到收據")
        found = receipts.find_production(
            ctx.db, ctx.auth_session.id, ctx.require_workspace().id, key
        )
        if found is None:
            raise Problem(404, "receipt_missing", "找不到收據")
        return {"receipt": receipts.production_out(found)}
    row = receipts.find(ctx.db, ctx.session_row.id, key)
    if row is None:
        raise Problem(404, "receipt_missing", "找不到收據")
    return {"receipt": receipts.to_out(row)}


@router.post("/setup")
def setup(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return pipeline.mutate(
        request,
        raw,
        action="workspace.setup",
        handler=service.setup,
        needs_workspace=False,
        prunes_receipts=True,
        bypass_receipt_cap=True,
    )


@router.post("/clear")
def clear(
    request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
) -> MutationResponse:
    return pipeline.mutate(
        request,
        raw,
        action="workspace.clear",
        handler=service.clear,
        needs_workspace=False,
        prunes_receipts=True,
        bypass_receipt_cap=True,
    )
