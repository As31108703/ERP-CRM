"""「系統授權」的 HTTP（細部設計 §5.4.1），只在自架版正式模式掛上（雲端版 404）。

- `GET /api/v1/license`（任何成員，`company:read`）→ `{state, state_label, licensee_name,
  licensee_tax_id, plan, expires_at, updates_until, days_left, clock_skew, message, footer,
  remind}`；沒有可用的授權時授權欄位與 `footer` 是 null。`footer` 是每個畫面頁尾的
  「授權給：…」。`remind`：目前的人是老闆或會計（到期前 30 天起看得到剩餘天數提示）。
- `POST /api/v1/license/upload {text}`（命令 `license.upload`，`license:manage`，唯讀時也可以
  執行）：
  驗證失敗 422 `license_invalid`（`detail.code` 是 `format`｜`key_unknown`｜`signature`）；統一編號
  不是本系統的公司 422 `license_tax_id_mismatch`。稽核只記授權編號與到期日，不記授權內容。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import ensure
from src.modules.license import state
from src.platform import commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    READ_PERMISSION,
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

commands.register_production(
    state.MODULE,
    Command(
        state.UPLOAD,
        state.MANAGE,
        "update",
        label="上傳授權",
        allowed_when_read_only=True,
    ),
)

router = APIRouter(prefix="/api/v1/license")


# 到期前的剩餘天數提示（`warning`）給老闆與會計看（細部設計 §5.4.1）；過期（`grace`）每個人都看到
REMIND_ROLES = frozenset({permissions.OWNER, permissions.ACCOUNTANT})


@router.get("")
def read_license(ctx: CommandContext = Depends(company_read(READ_PERMISSION))) -> dict[str, Any]:
    out = state.status_out(state.evaluate(ctx.db, ctx.settings, ctx.now))
    out["remind"] = bool(ctx.roles & REMIND_ROLES)
    return out


@router.post("/upload")
def upload_license(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(set(body) == {"text"}, 422, "payload_invalid", "參數不符")
        return state.upload(ctx, body["text"])

    return pipeline.mutate(request, raw, action=state.UPLOAD, handler=handler, module=None)
