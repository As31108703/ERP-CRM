"""「從舊系統搬資料」的 HTTP（細部設計 §5.3），只在正式模式掛上（模擬模式沒有這些路徑）。

模組 `migration` 是平台功能（沒有 ModuleSpec，不需要啟用；裁定 R-2）。

- `GET /api/v1/migration/status`（`migration:read`）→ `{opening_date, opening_date_locked,
  opening_status, completed_at, accounting_enabled, steps, row_version}`：
  - `row_version` 是開帳日設定（`erp_company_setting`）的紀錄版本，`migration.set_opening_date`
    的 `If-Match-Record` 用它；
  - `steps` 依精靈順序 `[{key, label, order, status, batches: [{id, status, rows, committed_at,
    voided}], skipped}]`，`status` 是 `todo`｜`done`（有寫入完成的批次）｜`skipped`（使用者略過）｜
    `locked`（這一步要的模組沒有啟用：會計步驟要會計模組、會員要門市模組）。
    `batches` 是這一步還沒過期的匯入批次（`rows` 是沒有略過的列數，`voided` 是批次建立的
    期初資料已經作廢重匯）；確認的批次全部作廢時，這一步回到 `todo`。
- `GET /api/v1/migration/templates/{kind}.xlsx`（`migration:read`）：範本下載，檔名
  「{種類名稱}範本.xlsx」；不是搬遷種類 404 `migration_kind_missing`。
- `POST /api/v1/migration/opening-date {opening_date}`（`migration.set_opening_date`，
  `migration:complete`，需要 `If-Match-Record`）：與 `PATCH /api/v1/erp/settings` 同一個服務層
  （`erp.common.settings.set_opening_date`）。
- `POST /api/v1/migration/skip {kind}`、`/unskip {kind}`（`migration.skip_step`／`unskip_step`）：
  略過或取消略過一個步驟；命令權限是 `migration:read`，另外要有那一步的權限
  （`KindDef.permission`）。已完成開帳 409 `opening_completed`。
- `POST /api/v1/migration/void-opening-batch {batch_id}`（`migration.void_opening_batch`，
  `migration:inventory`）：作廢期初庫存批次建立的期初開帳單，之後可以重新匯入
  （`opening_stock.void_batch`）；批次結果記下 `voided_at`、`voided_docs`。已完成開帳 409
  `opening_completed`；開帳傳票已過帳 409 `opening_posted`（先到期初餘額沖回開帳傳票）；
  批次不存在 404 `import_batch_missing`。

搬遷種類的問題說明由框架的批次輸出帶出（`rows[].message`；裁定 R-15），這裡不另給訊息清單。
"""

import uuid
from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import func, select
from sqlmodel import Session, col

from src.core.problem import Problem, ensure
from src.modules.erp.common import docs, settings
from src.modules.erp.common.settings_router import parse_opening_date
from src.modules.migration import fields, opening_stock, state, templates
from src.modules.migration import master as _master  # noqa: F401  （登記主檔的搬遷種類）
from src.modules.migration import open_items as _open_items  # noqa: F401  （期初應收應付）
from src.platform import commands, permissions
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.service import COMMITTED, COMMITTING, RETENTION
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "migration"
READ = "migration:read"
SET_OPENING_DATE = "migration.set_opening_date"
SKIP_STEP = "migration.skip_step"
UNSKIP_STEP = "migration.unskip_step"

commands.register_production(
    MODULE,
    Command(SET_OPENING_DATE, "migration:complete", "update", label="設定開帳日"),
    Command(SKIP_STEP, READ, "update", label="略過搬遷步驟"),
    Command(UNSKIP_STEP, READ, "update", label="取消略過搬遷步驟"),
    Command(
        opening_stock.VOID_ACTION,
        fields.OPENING_STOCK.permission,
        "transition",
        label="作廢搬遷的期初庫存",
    ),
)

router = APIRouter(prefix="/api/v1/migration")

TODO = "todo"
DONE = "done"
SKIPPED = "skipped"
LOCKED = "locked"


def _live(batch: ImpBatchRow, now: datetime) -> bool:
    """與框架相同的過期規則：未確認的批次上傳 7 天後視同不存在。"""
    return batch.status in (COMMITTED, COMMITTING) or batch.created_at + RETENTION > now


def _batches(db: Session, company_id: uuid.UUID, now: datetime) -> dict[str, list[ImpBatchRow]]:
    rows = db.execute(
        select(ImpBatchRow)
        .where(
            col(ImpBatchRow.company_id) == company_id,
            col(ImpBatchRow.kind).in_(list(fields.KINDS)),
        )
        .order_by(col(ImpBatchRow.created_at), col(ImpBatchRow.id))
    ).scalars()
    out: dict[str, list[ImpBatchRow]] = {}
    for batch in rows:
        if _live(batch, now):
            out.setdefault(batch.kind, []).append(batch)
    return out


def _row_counts(db: Session, batch_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not batch_ids:
        return {}
    rows = db.execute(
        select(ImpRowRow.batch_id, func.count())
        .where(col(ImpRowRow.batch_id).in_(batch_ids), col(ImpRowRow.skipped).is_(False))
        .group_by(col(ImpRowRow.batch_id))
    ).all()
    return {batch_id: int(count) for batch_id, count in rows}


def _step_status(
    kdef: fields.KindDef, modules: list[str], batches: list[ImpBatchRow], skipped: list[str]
) -> str:
    if kdef.requires_module is not None and kdef.requires_module not in modules:
        return LOCKED
    # 已作廢的批次（作廢重匯的期初庫存）不算完成：全部作廢時這一步回到 todo
    if any(b.status == COMMITTED and not opening_stock.voided(b) for b in batches):
        return DONE
    if kdef.kind in skipped:
        return SKIPPED
    return TODO


def status_out(ctx: CommandContext) -> dict[str, Any]:
    company = ctx.require_workspace()
    db = ctx.db
    setting = db.get(settings.ErpCompanySettingRow, company.id)
    if setting is None:
        raise RuntimeError("公司沒有正式版設定（erp_company_setting）")
    mig = state.read(db, company.id)
    skipped = list(mig.skipped) if mig is not None else []
    by_kind = _batches(db, company.id, ctx.now)
    counts = _row_counts(db, [b.id for batches in by_kind.values() for b in batches])
    steps = []
    for kdef in fields.KINDS.values():
        batches = by_kind.get(kdef.kind, [])
        steps.append(
            {
                "key": kdef.kind,
                "label": kdef.label,
                "order": kdef.order,
                "status": _step_status(kdef, company.modules, batches, skipped),
                "batches": [
                    {
                        "id": str(b.id),
                        "status": b.status,
                        "rows": counts.get(b.id, 0),
                        "committed_at": b.committed_at.isoformat() if b.committed_at else None,
                        "voided": opening_stock.voided(b),
                    }
                    for b in batches
                ],
                "skipped": kdef.kind in skipped,
            }
        )
    return {
        "opening_date": setting.opening_date.isoformat(),
        "opening_date_locked": docs.has_posted_docs(db, company.id),
        "opening_status": mig.opening_status if mig is not None else state.NOT_STARTED,
        "completed_at": mig.completed_at.isoformat() if mig and mig.completed_at else None,
        "accounting_enabled": "accounting" in company.modules,
        "steps": steps,
        "row_version": setting.row_version,
    }


def _step(body: dict[str, Any]) -> fields.KindDef:
    ensure(set(body) == {"kind"}, 422, "payload_invalid", "參數不符")
    kdef = fields.get(body["kind"]) if isinstance(body["kind"], str) else None
    if kdef is None:
        raise Problem(422, "payload_invalid", "沒有這個搬遷步驟")
    return kdef


def set_skipped(ctx: CommandContext, body: dict[str, Any], *, skipped: bool) -> str:
    """略過或取消略過一個步驟（重複略過不改變任何東西）。"""
    kdef = _step(body)
    permissions.check(ctx, kdef.permission)
    company = ctx.require_workspace()
    row = state.ensure(ctx.db, company.id)
    if row.opening_status == state.COMPLETED:
        raise state.opening_completed_problem()
    current = list(row.skipped)
    if skipped:
        wanted = current if kdef.kind in current else [*current, kdef.kind]
    else:
        wanted = [k for k in current if k != kdef.kind]
    if wanted != current:
        row.skipped = wanted
        row.row_version += 1
        ctx.db.add(row)
    return str(company.id)


@router.get("/status")
def read_status(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    return status_out(ctx)


@router.get("/templates/{kind}.xlsx")
def download_template(kind: str, ctx: CommandContext = Depends(company_read(READ))) -> Response:
    if fields.get(kind) is None:
        raise Problem(404, "migration_kind_missing", "沒有這種搬遷資料的範本")
    content = templates.build_template(ctx, kind)
    name = templates.file_name(kind)
    disposition = f"attachment; filename=\"template.xlsx\"; filename*=UTF-8''{quote(name)}"
    return Response(
        content,
        media_type=templates.XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": disposition},
    )


@router.post("/opening-date")
def set_opening_date(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        opening = parse_opening_date(body)
        version = parse_record_version(header)
        settings.set_opening_date(ctx, opening, version)
        return str(ctx.require_workspace().id)

    return pipeline.mutate(request, raw, action=SET_OPENING_DATE, handler=handler, module=None)


@router.post("/skip")
def skip_step(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return set_skipped(ctx, body, skipped=True)

    return pipeline.mutate(request, raw, action=SKIP_STEP, handler=handler, module=None)


@router.post("/unskip")
def unskip_step(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return set_skipped(ctx, body, skipped=False)

    return pipeline.mutate(request, raw, action=UNSKIP_STEP, handler=handler, module=None)


@router.post("/void-opening-batch")
def void_opening_batch(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return pipeline.mutate(
        request,
        raw,
        action=opening_stock.VOID_ACTION,
        handler=opening_stock.void_batch,
        module=None,
    )
