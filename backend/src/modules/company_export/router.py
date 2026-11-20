"""完整資料匯出包的 HTTP 與命令（正式模式，雲端版與自架版都有；只有 owner，`company:export`）。

- `POST /api/v1/company/export {}`：命令 `company_export.request`（「申請完整資料匯出包」，
  唯讀時也可以執行）。今天已經申請、還在產生或還能下載的匯出包直接回傳它的 id；否則新增一筆並
  排入背景工作 `company_export.build`（`dedup_key = export:{公司}:{日期}`）。結果是 export id。
- `GET /api/v1/company/exports`：`{explain, items}`；`explain` 是畫面照登的說明（內容與下載期限，
  期限取自 `builder.TTL`），`items` 是這家公司的匯出包 `[{id, status, status_label, created_at,
  expires_at, size_bytes, error_code}]`，新的在前（最多 20 筆）。
- `GET /api/v1/company/export/{id}`：下載 zip。別家公司或不存在的 id 404 `export_missing`；
  還在產生 409 `export_pending`；產生失敗 409 `export_failed`；超過 72 小時 410 `export_expired`
  （檔案同時刪除）。每次下載寫一筆公司稽核 `company_export.downloaded`（`changes` 記筆數）。
"""

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.company_export import builder
from src.platform import audit, commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "company_export"
REQUEST = "company_export.request"
DOWNLOADED = "company_export.downloaded"
PERMISSION = "company:export"
LIST_MAX = 20
ZIP_MEDIA = "application/zip"

commands.register_production(
    MODULE,
    Command(
        REQUEST,
        PERMISSION,
        "create",
        label="申請完整資料匯出包",
        allowed_when_read_only=True,
    ),
)
audit.register_target(MODULE, "完整資料匯出包")

router = APIRouter(prefix="/api/v1/company")

# 「完整資料匯出包」區塊的說明（畫面照登；下載期限取自 builder.TTL，內容與 builder 的資料夾一致）
EXPLAIN = (
    "匯出包包含公司所有資料：每一種主檔與單據的 Excel、機器可讀的完整資料（JSON）、"
    "帳簿與年度封存的 PDF，以及說明各檔用途的 README。"
    f"產生後 {int(builder.TTL.total_seconds() // 3600)} 小時內可以下載，請下載後妥善保存。"
)

# 匯出包狀態的白話名稱（畫面照登）
STATUS_LABELS = {
    builder.QUEUED: "產生中",
    builder.READY: "可以下載",
    builder.EXPIRED: "已過期",
    builder.FAILED: "產生失敗",
}

# 今天（台北日期）申請、還在產生或還能下載的匯出包
_TODAY = text(
    "SELECT id FROM company_export WHERE company_id = :c AND created_at >= :since "
    "AND (status = 'queued' OR (status = 'ready' AND expires_at > :now)) "
    "ORDER BY created_at DESC LIMIT 1"
)


def _taipei_midnight(ctx: CommandContext) -> Any:
    local = ctx.now.astimezone(clock.TAIPEI)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def request_export(ctx: CommandContext) -> str:
    """命令 `company_export.request` 的 handler：回傳 export id。"""
    company_id = ctx.require_workspace().id
    found = ctx.db.execute(
        _TODAY, {"c": company_id, "since": _taipei_midnight(ctx), "now": ctx.now}
    ).scalar()
    if found is not None:
        return str(found)
    export_id = uuid.uuid4()
    ctx.db.add(
        builder.ExportRow(
            id=export_id,
            company_id=company_id,
            requested_by=ctx.account.id if ctx.account is not None else None,
            status=builder.QUEUED,
            created_at=ctx.now,
        )
    )
    ctx.db.flush()
    day = ctx.now.astimezone(clock.TAIPEI).date().isoformat()
    payload = {"export_id": str(export_id)}
    inserted = jobs.enqueue(ctx, builder.KIND, payload, dedup_key=f"export:{company_id}:{day}")
    if inserted is None:
        # 今天稍早的匯出失敗了（去重鍵還在）：這一筆另外排入，不帶去重鍵（上面已確認今天沒有
        # 進行中的匯出，命令在公司列鎖內依序執行）
        jobs.enqueue(ctx, builder.KIND, payload)
    audit.note(ctx, target_kind=MODULE, target_id=str(export_id), changes=None)
    return str(export_id)


@router.post("/export")
def request_route(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(not body, 422, "payload_invalid", "參數不符")
        return request_export(ctx)

    return pipeline.mutate(request, raw, action=REQUEST, handler=handler, module=None)


def _out(row: builder.ExportRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "created_at": clock.iso(row.created_at),
        "expires_at": clock.iso(row.expires_at) if row.expires_at is not None else None,
        "size_bytes": row.size_bytes,
        "error_code": row.error_code,
    }


@router.get("/exports")
def list_exports(ctx: CommandContext = Depends(company_read(PERMISSION))) -> dict[str, Any]:
    rows = ctx.db.execute(
        text(
            "SELECT id FROM company_export WHERE company_id = :c ORDER BY created_at DESC LIMIT :n"
        ),
        {"c": ctx.require_workspace().id, "n": LIST_MAX},
    ).scalars()
    out = []
    for export_id in rows:
        row = ctx.db.get(builder.ExportRow, export_id)
        assert row is not None
        out.append(_out(row))
    return {"explain": EXPLAIN, "items": out}


def _missing() -> Problem:
    return Problem(404, "export_missing", "找不到這個匯出包")


def _expired() -> Problem:
    return Problem(410, "export_expired", "這個匯出包已經超過 72 小時，請重新申請完整資料匯出包")


def _record_download(request: Request, ctx: CommandContext, row: builder.ExportRow) -> None:
    """下載寫一筆公司稽核（讀取用的交易不能寫入，另開一個短交易）。"""
    with Session(request.app.state.engine) as db:
        audit.track(db, request)
        writer = CommandContext(
            db=db,
            session_row=None,
            workspace=ctx.workspace,
            now=clock.utcnow(),
            settings=ctx.settings,
            mode="production",
            account=ctx.account,
            firm_id=ctx.firm_id,
        )
        audit.record(
            writer,
            DOWNLOADED,
            MODULE,
            str(row.id),
            {"rows": row.row_count or 0, "size_bytes": row.size_bytes or 0},
        )
        db.commit()


@router.get("/export/{export_id}")
def download(
    export_id: str,
    request: Request,
    ctx: CommandContext = Depends(company_read(PERMISSION)),
) -> FileResponse:
    try:
        parsed = uuid.UUID(export_id)
    except ValueError:
        raise _missing() from None
    row = ctx.db.get(builder.ExportRow, parsed)
    if row is None or row.company_id != ctx.require_workspace().id:
        raise _missing()
    if row.status == builder.QUEUED:
        raise Problem(409, "export_pending", "匯出包還在產生，完成後會寄信通知")
    if row.status == builder.FAILED:
        raise Problem(409, "export_failed", "匯出包產生失敗，請重新申請或聯絡客服")
    root = Path(ctx.settings.app.storage_dir)
    now = clock.utcnow()
    if row.status == builder.EXPIRED or row.expires_at is None or row.expires_at <= now:
        builder.expire(request.app.state.engine, ctx.settings, now, export_id=row.id)
        raise _expired()
    path = root / (row.file_path or "")
    if not row.file_path or not path.is_file():
        raise Problem(404, "file_missing", "匯出包的檔案不見了，請重新申請完整資料匯出包")
    _record_download(request, ctx, row)
    company = ctx.require_workspace()
    name = f"{company.tax_id or 'company'}_完整資料匯出包.zip"
    return FileResponse(path, media_type=ZIP_MEDIA, filename=name)
