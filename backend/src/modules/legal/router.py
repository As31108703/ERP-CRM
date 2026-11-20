"""條款的公開頁與同意（前綴 `/api/v1/legal`，只在雲端正式模式掛上；自架版與模擬模式 404）。

- `GET /api/v1/legal`：每種文件目前生效的版本（不含內容），給註冊與建立公司的畫面；
- `GET /api/v1/legal/{kind}`：目前生效的版本 `{kind, label, version, effective_at, content_md}`，
  沒有時 404 `legal_missing`（公開，不需要登入）；
- `POST /api/v1/legal/accept {kind, version, company_id?}`：命令 `legal.accept`，帳號層級的路由
  （`CommandPipeline.auth_write`：Origin、帳號速率、CSRF），不經公司的命令管線。公司唯讀時照樣
  可以同意（`limits.READ_ONLY_REQUIRED`）。
"""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from sqlmodel import Session

from src.core import clock
from src.core.db import get_db
from src.modules.auth import service as auth_service
from src.modules.legal import service
from src.platform import commands
from src.platform.commands import Command
from src.platform.pipeline import CommandPipeline, get_pipeline, raw_body

commands.register_production(
    service.MODULE,
    Command(
        service.ACCEPT,
        "auth:write",
        "update",
        cloud_only=True,
        label="同意條款",
        allowed_when_read_only=True,
    ),
)

router = APIRouter(prefix="/api/v1/legal")
Db = Depends(get_db)


@router.get("")
def documents(db: Session = Db) -> dict[str, Any]:
    return service.summary(db, clock.utcnow())


@router.get("/{kind}")
def document(kind: str, db: Session = Db) -> dict[str, Any]:
    return service.public(db, kind, clock.utcnow())


def _accept(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    account, _session = ctx.require()
    return service.accept(ctx.db, account.id, body, ctx.now, ctx.ip, ctx.settings.app.deployment)


@router.post("/accept")
def accept(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> Any:
    return pipeline.auth_write(
        request,
        raw,
        action=service.ACCEPT,
        handler=_accept,
        response=response,
        background=background,
        requires_session=True,
    )
