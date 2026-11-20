"""年度封存的 HTTP 路由（`/api/v1/accounting/archives`），只在正式模式掛上（模組 `accounting`）。

讀取（`accounting:read`）：
- `GET /archives` → `{items: [年度列（同 `GET /years`）], actions: [{verb: "export_all", label:
  "匯出全部年度封存包", file_name}（能執行 `archive.export_all` 時）, {verb: "manual", label:
  "下載會計作業說明", file_name}]}`；`file_name` 是下載檔名，開頭是公司統一編號
  （沒有時用公司名稱），與下載回應的檔名相同；
- `GET /archives/manual.pdf` → 「會計作業說明」（`manual_pdf`）；
- `GET /archives/exports/{id}` → 匯出的 zip；只給建立它的帳號，24 小時後過期
  （404 `record_missing`）。

寫入：`POST /archives/export-all {}`（`archive.export_all`，`accounting:read`，create）→
`{result: export id}`：同步把已年結年度的封存包合成一個 zip（不重新產生），完成後才回應。合成在
取得公司寫入鎖之前（`before_lock`）做，命令只把檔案改名到建立者的資料夾。
"""

import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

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
    # 取回資料：公司唯讀時照樣可以匯出（`limits.READ_ONLY_REQUIRED`）
    Command(
        EXPORT_ALL, "accounting:read", "create", label=EXPORT_LABEL, allowed_when_read_only=True
    ),
)

router = APIRouter(prefix="/api/v1/accounting/archives")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("accounting:read"))


@router.post("/export-all", name=EXPORT_ALL)
def export_all(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    """匯出檔在取得公司寫入鎖之前合成（`before_lock`，只讀年度列與封存包檔案；重送時不做），
    命令在鎖內比對已年結的年度沒有變，再把它改名到建立者的資料夾，不佔著公司的寫入鎖複製檔案。
    請求結束時刪掉沒有改名的暫存檔（命令沒有執行、回滾、鎖衝突 429 或 409）；提交後它已經改名，
    刪除不會動到。"""
    prepared: dict[str, package.PreparedExport] = {}

    def before_lock(company_id: uuid.UUID) -> None:
        prepared["export"] = package.prepare_export(
            request.app.state.engine, request.app.state.settings, company_id
        )

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        master.require_module(ctx, MODULE)
        if body:
            raise Problem(422, "payload_invalid", "欄位不正確")
        return package.export_all(ctx, prepared.get("export"))

    try:
        return pipeline.mutate(
            request,
            raw,
            action=EXPORT_ALL,
            handler=handler,
            module=MODULE,
            before_lock=before_lock,
        )
    finally:
        if "export" in prepared:
            package.discard(prepared["export"].path)


@router.get("", dependencies=[Gate])
def list_archives(ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    actions: list[dict[str, Any]] = []
    if routes.may_run(ctx, EXPORT_ALL):
        actions.append(
            {
                "verb": "export_all",
                "label": EXPORT_LABEL,
                "file_name": package.export_file_name(ctx.db, company_id),
            }
        )
    actions.append(
        {
            "verb": "manual",
            "label": MANUAL_LABEL,
            "file_name": package.manual_file_name(ctx.db, company_id),
        }
    )
    return {
        "items": [
            year.year_out(ctx.db, company_id, fy, root=Path(ctx.settings.app.storage_dir))
            for fy in year.list_years(ctx.db, company_id)
        ],
        "actions": actions,
    }


@router.get("/manual.pdf", dependencies=[Gate])
def manual(ctx: CommandContext = Read) -> Response:
    master.require_module(ctx, MODULE)
    content = manual_pdf.render(ctx)
    name = package.manual_file_name(ctx.db, ctx.require_workspace().id)
    disposition = f"attachment; filename=\"accounting-manual.pdf\"; filename*=UTF-8''{quote(name)}"
    return Response(
        content, media_type="application/pdf", headers={"Content-Disposition": disposition}
    )


@router.get("/exports/{export_id}", dependencies=[Gate])
def export_file(export_id: str, ctx: CommandContext = Read) -> FileResponse:
    master.require_module(ctx, MODULE)
    return package.export_file(ctx, export_id)
