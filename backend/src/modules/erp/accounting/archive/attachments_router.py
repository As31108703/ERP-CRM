"""原始憑證附件的 HTTP 路由（`/api/v1/accounting/attachments`），只在正式模式掛上
（模組 `accounting`）。

- `POST /attachments {file_name, content_base64}`（`attachment.upload`，`expense:write`，body 上限
  15 MB：單檔 10 MB 以 base64 放進 JSON 約 13.4 MB）→ `{result: 附件 id}`（重複上傳回傳既有的 id）；
- `POST /attachments/link {owner_kind, owner_id, attachment_id}`（`attachment.link`，
  `expense:write`；擁有者是傳票時另要 `accounting:write`，收款單、沖帳單另要 `arap:write`，
  付款單另要 `arap:write` 與 `purchasing:read`）→ `{result: 附件 id}`；
- `GET /attachments/{id}` → 檔案本身（`Content-Type` 是附件的類型），要有掛上的任一張單據的讀取權限
  （還沒掛上的要 `expense:write`）。
"""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from src.modules.erp.accounting.archive import attachments
from src.modules.erp.accounting.archive import owners as _owners  # noqa: F401  (登記擁有者)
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
WRITE = attachments.UPLOAD_PERMISSION
PREFIX = "attachment"
BODY_LIMIT = 15 * 1024 * 1024

commands.register_production(
    MODULE,
    Command(f"{PREFIX}.upload", WRITE, "create", label="上傳憑證附件"),
    Command(f"{PREFIX}.link", WRITE, "update", label="附加憑證"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("company:read"))


@router.post("/attachments")
def upload_attachment(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return attachments.upload(ctx, body)

    return pipeline.mutate(
        request,
        raw,
        action=f"{PREFIX}.upload",
        handler=handler,
        module=MODULE,
        body_limit=BODY_LIMIT,
    )


@router.post("/attachments/link")
def link_attachment(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return attachments.link(ctx, body)

    return pipeline.mutate(request, raw, action=f"{PREFIX}.link", handler=handler, module=MODULE)


@router.get("/attachments/{attachment_id}", dependencies=[Gate])
def read_attachment(attachment_id: str, ctx: CommandContext = Read) -> Response:
    row, data = attachments.read_file(ctx, attachment_id)
    return Response(
        content=data,
        media_type=row.mime,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(row.file_name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
