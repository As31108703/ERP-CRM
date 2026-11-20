"""「從舊系統搬資料」的 HTTP（細部設計 §5.3），只在正式模式掛上（模擬模式沒有這些路徑）。

模組 `migration` 是平台功能（沒有 ModuleSpec，不需要啟用；裁定 R-2）。

- `GET /api/v1/migration/status`（`migration:read`）→ `{opening_date, opening_date_locked,
  opening_date_reason, opening_status, completed_at, accounting_enabled, steps, row_version,
  opening_version}`：
  - `opening_date_reason`：目前的人不能改開帳日時的一句說明（已有過帳單據、已完成開帳、
    角色沒有 `migration:complete`，依序取第一個）；可以改時 null；
  - `row_version` 是開帳日設定（`erp_company_setting`）的紀錄版本，`migration.set_opening_date`
    的 `If-Match-Record` 用它；`opening_version` 是開帳狀態（`mig_settings`）的版本，完成開帳與
    重新開帳的 `If-Match-Record` 用它；
  - `steps` 依精靈順序 `[{key, label, order, status, status_label, batches: [{id, status,
    status_label, rows, committed_at, voided}], skipped, requires_module, requires_module_label,
    locked_reason, locked_link, writable, reason}]`，
    `status` 是 `todo`｜`done`（有寫入完成的批次）｜
    `skipped`（使用者略過）｜
    `locked`（這一步要的模組沒有啟用：會計步驟要會計模組、會員要門市模組）；`status_label` 是
    狀態的白話名稱（批次的取自框架的 `STATUS_LABELS`，作廢的批次是「已作廢」）；
    `requires_module` 是這一步要啟用的模組、`requires_module_label` 是它的名稱（模組自己宣告的
    `ModuleSpec.label`；沒有限制時都是 null）。`locked` 的步驟另帶 `locked_reason`（「啟用『會計』
    模組後開放」，不能直接啟用時接著寫原因）與 `locked_link`（`{label: "前往啟用模組", to:
    "/company"}`，目前的人可以啟用時才有），由 `company.modules.locked` 給；其他步驟都是 null。
    `writable` 是目前的人的角色有沒有這一步的權限
    （搬遷種類是 `KindDef.permission`；核對是過帳開帳傳票的 `migration:finance`；完成開帳是
    `migration:complete`），沒有時 `reason` 說明要找誰（依權限表推得的角色名稱）。
    `batches` 是這一步還沒過期的匯入批次（`rows` 是沒有略過的列數，`voided` 是批次建立的
    期初資料已經作廢重匯：批次記下作廢，或它建立的期初開帳單都已作廢）；確認的批次全部作廢時，
    這一步回到 `todo`。最後兩步 `reconcile`（核對：`reconciliation` 沒有 `blockers` 或已完成
    開帳時 `done`）與 `complete`（完成開帳）不是搬遷種類，狀態由開帳核對與開帳狀態推得。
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
- `GET /api/v1/migration/reconciliation`（`migration:read`）：開帳核對
  （`completion.reconciliation`）。
- `POST /api/v1/migration/post-opening {suspense?}`（`migration.post_opening`，
  `migration:finance`）：過帳開帳傳票（子專案 3 的 `accounting.opening.post`，不平衡 422
  `opening_unbalanced`）。
- `POST /api/v1/migration/complete {}`（`migration.complete`，`migration:complete`，要
  `If-Match-Record` = `opening_version`）：還有 `blockers` 時 409 `opening_not_ready`
  （`detail.reasons`）。
- `POST /api/v1/migration/reopen {reason}`（`migration.reopen`，`migration:complete`，要
  `If-Match-Record`）：開帳月已結帳或已結算成本 409 `reopen_blocked`（`detail.links`）。

搬遷種類的問題說明由框架的批次輸出帶出（`rows[].message`；裁定 R-15），這裡不另給訊息清單。
"""

import uuid
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import func, select
from sqlmodel import Session, col

from src.core.problem import Problem, ensure
from src.modules.company import modules as company_modules
from src.modules.erp.common import docs, settings
from src.modules.erp.common.settings_router import parse_opening_date
from src.modules.migration import completion, fields, opening_stock, state, templates
from src.modules.migration import master as _master  # noqa: F401  （登記主檔的搬遷種類）
from src.modules.migration import open_items as _open_items  # noqa: F401  （期初應收應付）
from src.platform import commands, permissions, registry
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.service import COMMITTED
from src.platform.fileimport.service import STATUS_LABELS as BATCH_STATUS_LABELS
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
COMPLETE_PERMISSION = "migration:complete"
FINANCE_PERMISSION = "migration:finance"
SET_OPENING_DATE = "migration.set_opening_date"
SKIP_STEP = "migration.skip_step"
UNSKIP_STEP = "migration.unskip_step"

commands.register_production(
    MODULE,
    Command(SET_OPENING_DATE, COMPLETE_PERMISSION, "update", label="設定開帳日"),
    Command(SKIP_STEP, READ, "update", label="略過搬遷步驟"),
    Command(UNSKIP_STEP, READ, "update", label="取消略過搬遷步驟"),
    Command(
        opening_stock.VOID_ACTION,
        fields.OPENING_STOCK.permission,
        "transition",
        label="作廢搬遷的期初庫存",
    ),
    Command(
        completion.POST_OPENING, FINANCE_PERMISSION, "transition", label="過帳開帳傳票（搬遷）"
    ),
    Command(completion.COMPLETE, COMPLETE_PERMISSION, "transition", label="完成開帳"),
    Command(completion.REOPEN, COMPLETE_PERMISSION, "transition", label="重新開帳"),
)

router = APIRouter(prefix="/api/v1/migration")

TODO = "todo"
DONE = "done"
SKIPPED = "skipped"
LOCKED = "locked"
# 步驟狀態的白話名稱（後端定義，精靈照登）
STATUS_LABELS: dict[str, str] = {
    TODO: "還沒做",
    DONE: "完成",
    SKIPPED: "已略過",
    LOCKED: "還沒開放",
}
VOIDED_LABEL = "已作廢"
# 精靈最後兩步的 key（不是搬遷種類）
RECONCILE = "reconcile"
COMPLETE = "complete"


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
    kdef: fields.KindDef,
    modules: list[str],
    batches: list[ImpBatchRow],
    skipped: list[str],
    voided: set[uuid.UUID],
) -> str:
    if kdef.requires_module is not None and kdef.requires_module not in modules:
        return LOCKED
    # 已作廢的批次（作廢重匯的期初庫存）不算完成：全部作廢時這一步回到 todo
    if any(b.status == COMMITTED and b.id not in voided for b in batches):
        return DONE
    if kdef.kind in skipped:
        return SKIPPED
    return TODO


def missing_permission_reason(roles: frozenset[str], permission: str) -> str | None:
    """角色有這個權限時 None；沒有時說明要找誰（擁有這個權限的角色名稱，依權限表推得）。"""
    if permissions.has(roles, permission):
        return None
    holders = [
        permissions.role_label(role)
        for role, granted in permissions.ROLE_PERMISSIONS.items()
        if permission in granted
    ]
    # 「老闆、會計或記帳士」：最後一個前用「或」，其餘用「、」
    names = f"{'、'.join(holders[:-1])}或{holders[-1]}" if len(holders) > 1 else "".join(holders)
    return f"你的角色不能做這一步，請找{names}"


def _access(roles: frozenset[str], permission: str) -> dict[str, Any]:
    reason = missing_permission_reason(roles, permission)
    return {"writable": reason is None, "reason": reason}


def _module_label(module: str | None) -> str | None:
    if module is None:
        return None
    spec = registry.get_spec(module, registry.PRODUCTION)
    return spec.label if spec is not None and spec.label else module


def _locked_fields(ctx: CommandContext, module: str | None, status: str) -> dict[str, Any]:
    """鎖住的步驟（要啟用的模組還沒啟用）的說明與連結（`company.modules.locked`）；
    其他步驟都是 None。"""
    if status != LOCKED or module is None:
        return {"locked_reason": None, "locked_link": None}
    reason, link = company_modules.locked(ctx, module)
    return {"locked_reason": reason, "locked_link": link}


def _final_steps(
    ctx: CommandContext, company_id: uuid.UUID, opening_status: str
) -> list[dict[str, Any]]:
    """精靈最後兩步：核對（`reconciliation` 沒有 `blockers`）與完成開帳（`opening_status`）。"""
    completed = opening_status == state.COMPLETED
    ready = completed or not completion.reconciliation(ctx.db, company_id, ctx.now)["blockers"]
    return [
        {
            "key": key,
            "label": label,
            "order": order,
            "status": DONE if done else TODO,
            "status_label": STATUS_LABELS[DONE if done else TODO],
            "batches": [],
            "skipped": False,
            "requires_module": None,
            "requires_module_label": None,
            "locked_reason": None,
            "locked_link": None,
            **_access(ctx.roles, permission),
        }
        for key, label, order, done, permission in (
            (RECONCILE, "核對", "9", ready, FINANCE_PERMISSION),
            (COMPLETE, "完成開帳", "10", completed, COMPLETE_PERMISSION),
        )
    ]


def _opening_date_reason(ctx: CommandContext, locked: bool, opening_status: str) -> str | None:
    if locked:
        return settings.opening_date_locked().message
    if opening_status == state.COMPLETED:
        return state.opening_completed_problem().message
    return missing_permission_reason(ctx.roles, COMPLETE_PERMISSION)


def status_out(ctx: CommandContext) -> dict[str, Any]:
    company = ctx.require_workspace()
    db = ctx.db
    setting = db.get(settings.ErpCompanySettingRow, company.id)
    if setting is None:
        raise RuntimeError("公司沒有正式版設定（erp_company_setting）")
    mig = state.read(db, company.id)
    skipped = list(mig.skipped) if mig is not None else []
    by_kind = completion.live_batches(db, company.id, ctx.now)
    every = [b for batches in by_kind.values() for b in batches]
    counts = _row_counts(db, [b.id for b in every])
    voided = opening_stock.voided_batches(db, company.id, every)
    steps = []
    for kdef in fields.KINDS.values():
        batches = by_kind.get(kdef.kind, [])
        status = _step_status(kdef, company.modules, batches, skipped, voided)
        steps.append(
            {
                "key": kdef.kind,
                "label": kdef.label,
                "order": kdef.order,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "batches": [
                    {
                        "id": str(b.id),
                        "status": b.status,
                        "status_label": (
                            VOIDED_LABEL
                            if b.id in voided
                            else BATCH_STATUS_LABELS.get(b.status, b.status)
                        ),
                        "rows": counts.get(b.id, 0),
                        "committed_at": b.committed_at.isoformat() if b.committed_at else None,
                        "voided": b.id in voided,
                    }
                    for b in batches
                ],
                "skipped": kdef.kind in skipped,
                "requires_module": kdef.requires_module,
                "requires_module_label": _module_label(kdef.requires_module),
                **_locked_fields(ctx, kdef.requires_module, status),
                **_access(ctx.roles, kdef.permission),
            }
        )
    opening_status = mig.opening_status if mig is not None else state.NOT_STARTED
    steps += _final_steps(ctx, company.id, opening_status)
    locked = docs.has_posted_docs(db, company.id)
    return {
        "opening_date": setting.opening_date.isoformat(),
        "opening_date_locked": locked,
        "opening_date_reason": _opening_date_reason(ctx, locked, opening_status),
        "opening_status": opening_status,
        "completed_at": mig.completed_at.isoformat() if mig and mig.completed_at else None,
        "accounting_enabled": "accounting" in company.modules,
        "steps": steps,
        "row_version": setting.row_version,
        # 完成與重新開帳的 If-Match-Record（開帳狀態 `mig_settings` 的版本）
        "opening_version": mig.row_version if mig is not None else 1,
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


@router.get("/reconciliation")
def read_reconciliation(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    return completion.reconciliation(ctx.db, ctx.require_workspace().id, ctx.now)


@router.post("/post-opening")
def post_opening(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return pipeline.mutate(
        request, raw, action=completion.POST_OPENING, handler=completion.post_opening, module=None
    )


@router.post("/complete")
def complete(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(not body, 422, "payload_invalid", "參數不符")
        return completion.complete(ctx, parse_record_version(header))

    return pipeline.mutate(request, raw, action=completion.COMPLETE, handler=handler, module=None)


@router.post("/reopen")
def reopen(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return completion.reopen(ctx, body, parse_record_version(header))

    return pipeline.mutate(request, raw, action=completion.REOPEN, handler=handler, module=None)
