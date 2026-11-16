"""年度封存的 HTTP 路由（`/api/v1/accounting/archives`），只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /archives` → `{items: [年度列（同 `GET /years`）], actions: [{verb: "export_all", label:
  "匯出全部年度封存包"}（能執行 `archive.export_all` 時）, {verb: "manual", label:
  "下載會計作業說明"}]}`；
- `GET /archives/manual.pdf` → 「會計作業說明」（`manual_pdf`）；
- `GET /archives/exports/{id}` → 匯出的 zip；只給建立它的帳號，24 小時後過期
  （404 `record_missing`）。

寫入：`POST /archives/export-all {}`（`archive.export_all`，`accounting:read`，create）→
`{result: export id}`：同步把已年結年度的封存包合成一個 zip（不重新產生），完成後才回應。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse

from src.core.problem import Problem
from src.modules.erp.accounting.archive import manual_pdf, package
from src.modules.erp.accounting.closing import year
from src.modules.erp.common import master, routes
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

MODULE = "accounting"
EXPORT_ALL = "archive.export_all"
EXPORT_LABEL = "匯出全部年度封存包"
MANUAL_LABEL = "下載會計作業說明"

commands.register_production(
    MODULE,
    Command(EXPORT_ALL, "accounting:read", "create", label=EXPORT_LABEL),
)

router = APIRouter(prefix="/api/v1/accounting/archives")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("accounting:read"))


def _export_all(ctx: CommandContext, body: dict[str, Any]) -> str:
    master.require_module(ctx, MODULE)
    if body:
        raise Problem(422, "payload_invalid", "欄位不正確")
    return package.export_all(ctx)


@router.post("/export-all", name=EXPORT_ALL)
def export_all(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return pipeline.mutate(request, raw, action=EXPORT_ALL, handler=_export_all, module=MODULE)


@router.get("", dependencies=[Gate])
def list_archives(ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    actions: list[dict[str, Any]] = []
    if routes.may_run(ctx, EXPORT_ALL):
        actions.append({"verb": "export_all", "label": EXPORT_LABEL})
    actions.append({"verb": "manual", "label": MANUAL_LABEL})
    return {
        "items": [
            year.year_out(ctx.db, company_id, fy) for fy in year.list_years(ctx.db, company_id)
        ],
        "actions": actions,
    }


@router.get("/manual.pdf", dependencies=[Gate])
def manual(ctx: CommandContext = Read) -> Response:
    master.require_module(ctx, MODULE)
    content = manual_pdf.render(ctx)
    disposition = (
        'attachment; filename="accounting-manual.pdf"; '
        "filename*=UTF-8''%E6%9C%83%E8%A8%88%E4%BD%9C%E6%A5%AD%E8%AA%AA%E6%98%8E.pdf"
    )
    return Response(
        content, media_type="application/pdf", headers={"Content-Disposition": disposition}
    )


@router.get("/exports/{export_id}", dependencies=[Gate])
def export_file(export_id: str, ctx: CommandContext = Read) -> FileResponse:
    master.require_module(ctx, MODULE)
    return package.export_file(ctx, export_id)
