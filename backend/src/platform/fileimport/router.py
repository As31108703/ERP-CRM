"""檔案匯入的 HTTP（正式模式，由 `erp.routers.ROUTERS` 掛上；模擬模式沒有這些路徑）。

- `POST /api/v1/imports/{kind}/upload {file_name, content_base64, params}` → 命令結果是批次 id。
  body 最多讀 `UPLOAD_BODY_LIMIT`（nginx 的 `/api/v1/imports/` 放寬到 30m）；解碼後超過
  `reader.MAX_FILE_BYTES` 413 `file_too_large`；未登記的種類 404 `not_available_in_production`。
- `GET /api/v1/imports/batches/{id}`（種類的 `read_permission`）→ 批次（見 `service.batch_out`）
- `POST /api/v1/imports/batches/{id}/mapping|skip|recheck|confirm`（種類的 `permission`）
- `POST /api/v1/imports/batches/{id}/params {params}`：修改匯入選項並重跑預檢（只有
  `params_editable` 的種類宣告這個命令，其他種類 404 `not_available_in_production`）
- `GET /api/v1/imports/batches/{id}/problems`：問題清單下載
- `GET /api/v1/imports/{kind}/info`（種類的 `read_permission`）→ `{kind, label, extensions,
  formats_label}`：選檔前要知道的接受副檔名（匯入精靈不寫死）

批次的路由先以 id 查出種類，才知道是哪個命令（`import.{kind}.{verb}`）與權限；
查不到時 404 `import_batch_missing`，與別家公司的批次相同。
"""

import uuid
from collections.abc import Callable
from typing import Any, NoReturn
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core.problem import Problem
from src.platform import commands, permissions, registry
from src.platform.context import CommandContext
from src.platform.fileimport import reader, service
from src.platform.fileimport.entity import ImpBatchRow
from src.platform.fileimport.kinds import ImportKind, action, get_kind, info_out
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    _production_account,
    company_read,
    get_pipeline,
    parse_body,
    raw_body,
)

# 20 MiB 的檔案以 base64 編碼約 26.7 MiB，加上 JSON 的其他欄位
UPLOAD_BODY_LIMIT = 28 * 1024 * 1024
# 批次命令的 body（欄位設定、略過的列號）
BATCH_BODY_LIMIT = 1024 * 1024

router = APIRouter(prefix="/api/v1/imports")


async def raw_upload(request: Request) -> bytes:
    """上傳路由的原始 body：最多讀到 `UPLOAD_BODY_LIMIT` 多一點就停，超過的由管線回 413。"""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        chunks.append(chunk)
        size += len(chunk)
        if size > UPLOAD_BODY_LIMIT:
            break
    return b"".join(chunks)


def _batch_missing(request: Request) -> NoReturn:
    """查不到批次：先確認已登入（未登入一律 401），才回 404，不讓未登入的人探測批次是否存在。"""
    _production_account(request, request.app.state.settings)
    raise service.batch_missing()


def _batch_kind(request: Request, batch_id: str) -> tuple[ImportKind, uuid.UUID]:
    """路徑的批次 id → (種類, id)。只查種類（不含任何內容），身分與公司由之後的步驟檢查。"""
    try:
        key = uuid.UUID(batch_id)
    except ValueError:
        _batch_missing(request)
    with Session(request.app.state.engine) as db:
        batch = db.get(ImpBatchRow, key)
        kind = batch.kind if batch is not None else None
    k = get_kind(kind) if kind is not None else None
    if k is None:
        _batch_missing(request)
    return k, key


def _read_ctx(
    request: Request,
    found: tuple[ImportKind, uuid.UUID],
    ctx: CommandContext,
) -> tuple[ImportKind, ImpBatchRow]:
    """讀取：功能可用、模組已啟用、種類的讀取權限、批次屬於目前公司。"""
    k, key = found
    settings: Settings = request.app.state.settings
    commands.require_available(settings, action(k.kind, "upload"), k.module)
    workspace = ctx.require_workspace()
    permissions.check(ctx, k.read_permission)
    _module_gate(k, workspace.modules)
    return k, service.owned_batch(ctx, k, key)


def _module_gate(k: ImportKind, enabled: list[str]) -> None:
    """讀取路由的模組閘：只檢查有 ModuleSpec 的業務模組（與命令管線相同，裁定 R-1）；
    平台功能（例如搬遷）不會出現在公司啟用的模組裡。"""
    if registry.get_spec(k.module, registry.PRODUCTION) is not None and k.module not in enabled:
        raise Problem(403, "module_disabled", "模組未啟用")


@router.post("/{kind}/upload")
def upload(
    kind: str,
    request: Request,
    raw: bytes = Depends(raw_upload),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    k = get_kind(kind)
    prepared: list[service.PreparedUpload] = []

    def prepare(_company_id: uuid.UUID) -> None:
        # 鎖外：解碼、讀檔、找表頭、列數與 sha256（身分與公司標頭已檢查過）
        if k is None:  # 未登記的種類已由 require_available 回 404
            raise commands.not_available()
        prepared.append(service.prepare_upload(k, parse_body(raw, UPLOAD_BODY_LIMIT)))

    def handler(ctx: CommandContext, _body: dict[str, Any]) -> str:
        if k is None or not prepared:
            raise commands.not_available()
        return service.upload(ctx, k, prepared[0])

    return pipeline.mutate(
        request,
        raw,
        action=action(kind, "upload"),
        handler=handler,
        module=k.module if k is not None else None,
        body_limit=UPLOAD_BODY_LIMIT,
        before_lock=prepare,
    )


@router.get("/batches/{batch_id}")
def read_batch(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    ctx: CommandContext = Depends(company_read("company:read")),
) -> dict[str, Any]:
    k, batch = _read_ctx(request, found, ctx)
    return service.batch_out(ctx, k, batch)


@router.get("/batches/{batch_id}/problems")
def download_problems(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    ctx: CommandContext = Depends(company_read("company:read")),
) -> Response:
    k, batch = _read_ctx(request, found, ctx)
    content, media_type, name = service.problems_file(ctx, k, batch)
    ext = "xlsx" if media_type == service.XLSX_MEDIA_TYPE else "csv"
    disposition = f"attachment; filename=\"problems.{ext}\"; filename*=UTF-8''{quote(name)}"
    return Response(content, media_type=media_type, headers={"Content-Disposition": disposition})


BatchHandler = Callable[[CommandContext, ImportKind, ImpBatchRow, dict[str, Any]], str]


def _batch_command(
    request: Request,
    raw: bytes,
    pipeline: CommandPipeline,
    found: tuple[ImportKind, uuid.UUID],
    verb: str,
    run: BatchHandler,
    before_lock: Callable[[uuid.UUID], None] | None = None,
) -> MutationResponse:
    k, key = found

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return run(ctx, k, service.owned_batch(ctx, k, key), body)

    return pipeline.mutate(
        request,
        raw,
        action=action(k.kind, verb),
        handler=handler,
        module=k.module,
        body_limit=BATCH_BODY_LIMIT,
        before_lock=before_lock,
    )


@router.post("/batches/{batch_id}/mapping")
def set_mapping(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    k, key = found
    tables: list[reader.Table | None] = []

    def prepare(company_id: uuid.UUID) -> None:
        # 鎖外：重新讀取原檔，只讀已驗證公司的批次（別家公司的批次由鎖內的 owned_batch 回 404）
        with Session(request.app.state.engine) as db:
            found_file = db.exec(
                select(ImpBatchRow.file_data, ImpBatchRow.file_name).where(
                    ImpBatchRow.id == key, ImpBatchRow.company_id == company_id
                )
            ).first()
        source = (
            (found_file[0], found_file[1])
            if found_file is not None and found_file[0] is not None
            else None
        )
        tables.append(service.prepare_table(k, source))

    def run(ctx: CommandContext, kind: ImportKind, batch: ImpBatchRow, body: dict[str, Any]) -> str:
        return service.apply_mapping(ctx, kind, batch, body, tables[0] if tables else None)

    return _batch_command(request, raw, pipeline, found, "map", run, prepare)


@router.post("/batches/{batch_id}/skip")
def skip_rows(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _batch_command(request, raw, pipeline, found, "skip", service.skip_rows)


@router.post("/batches/{batch_id}/recheck")
def recheck(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _batch_command(
        request, raw, pipeline, found, "recheck", lambda c, k, b, _body: service.recheck(c, k, b)
    )


@router.post("/batches/{batch_id}/params")
def update_params(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _batch_command(request, raw, pipeline, found, "params", service.update_params)


@router.post("/batches/{batch_id}/confirm")
def confirm(
    request: Request,
    found: tuple[ImportKind, uuid.UUID] = Depends(_batch_kind),
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _batch_command(
        request, raw, pipeline, found, "confirm", lambda c, k, b, _body: service.confirm(c, k, b)
    )


@router.get("/{kind}/info")
def kind_info(
    kind: str,
    request: Request,
    ctx: CommandContext = Depends(company_read("company:read")),
) -> dict[str, Any]:
    """種類的接受副檔名；未登記的種類 404 `not_available_in_production`。"""
    k = get_kind(kind)
    if k is None:
        raise commands.not_available()
    settings: Settings = request.app.state.settings
    commands.require_available(settings, action(k.kind, "upload"), k.module)
    workspace = ctx.require_workspace()
    permissions.check(ctx, k.read_permission)
    _module_gate(k, workspace.modules)
    return info_out(k)
