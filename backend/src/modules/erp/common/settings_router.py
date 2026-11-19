"""開帳日設定 API（子專案 2 §5.3），只在正式模式掛上。模組 `"erp"` 是平台功能（沒有
ModuleSpec），不需要啟用模組。

- `GET /api/v1/erp/settings`（`company:read`）→ `{opening_date, row_version, opening_date_locked}`
- `PATCH /api/v1/erp/settings {opening_date}`（`erp_setting.update`，`company:manage`，需要
  `If-Match-Record`）：不是某月 1 號 422 `opening_date_invalid`；已有過帳單據（作廢的不算）
  409 `opening_date_locked`。
"""

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import ensure
from src.modules.erp.common import docs, settings
from src.modules.erp.common.routes import parse_date
from src.modules.erp.common.settings import ErpCompanySettingRow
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
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "erp"
UPDATE = "erp_setting.update"

commands.register_production(
    MODULE, Command(UPDATE, "company:manage", "update", label="修改開帳日")
)

router = APIRouter(prefix="/api/v1/erp")


def _row(db: Session, company_id: uuid.UUID) -> ErpCompanySettingRow:
    row = db.get(ErpCompanySettingRow, company_id)
    if row is None:
        raise RuntimeError("公司沒有正式版設定（erp_company_setting）")
    return row


def settings_out(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    row = _row(db, company_id)
    return {
        "opening_date": row.opening_date.isoformat(),
        "row_version": row.row_version,
        "opening_date_locked": docs.has_posted_docs(db, company_id),
    }


def parse_opening_date(body: dict[str, Any]) -> date:
    """body `{opening_date}` → 開帳日：欄位不符 422 payload_invalid；不是日期或不是某月 1 號
    422 opening_date_invalid（搬遷精靈的 `migration.set_opening_date` 也用這裡）。"""
    ensure(set(body) == {"opening_date"}, 422, "payload_invalid", "參數不符")
    invalid = settings.opening_date_invalid()
    opening = parse_date(body["opening_date"], invalid.code, invalid.message)
    settings.require_month_start(opening)
    return opening


def update_settings(ctx: CommandContext, body: dict[str, Any], record_version: str | None) -> str:
    """依序檢查：欄位 → 開帳日格式 → `If-Match-Record`（428）→ 版本（409 record_stale）→
    已有過帳單據或傳票（`docs.has_posted_docs`，含其他模組登記的檢查；409 opening_date_locked）。
    檢查與寫入在服務層 `settings.set_opening_date`。"""
    opening = parse_opening_date(body)
    version = parse_record_version(record_version)
    settings.set_opening_date(ctx, opening, version)
    return str(ctx.require_workspace().id)


@router.get("/settings")
def read_settings(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    company = ctx.require_workspace()
    return settings_out(ctx.db, company.id)


@router.patch("/settings")
def patch_settings(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return update_settings(ctx, body, header)

    return pipeline.mutate(request, raw, action=UPDATE, handler=handler, module=None)
