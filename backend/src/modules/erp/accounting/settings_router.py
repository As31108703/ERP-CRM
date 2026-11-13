"""會計設定 API，只在正式模式掛上（模組 `accounting`；未啟用的公司 403 `module_disabled`）。

- `GET /api/v1/accounting/settings`（`accounting:read`）→ `{coa_template, coa_template_label,
  fiscal_start_month, vat_cycle, vat_cycle_label, require_review_before_close, opening_skipped,
  row_version, fiscal_year_locked, vat_cycle_locked}`。`fiscal_year_locked`：已有過帳傳票，
  會計年度開始月份不能再改；`vat_cycle_locked`：已有申報過的營業稅期別。
- `PATCH /api/v1/accounting/settings {fiscal_start_month?, vat_cycle?,
  require_review_before_close?}`（`accounting_setting.update`，`accounting:settings`，需要
  `If-Match-Record`）。檢查順序：欄位（`coa_template`、`opening_skipped` 或其他欄位 422
  `payload_invalid`）→ 值 → 428 → 409 `record_stale` → 改開始月份而已有過帳傳票 409
  `fiscal_year_locked` → 改申報週期而已有申報過的期別 409 `vat_period_filed`。改申報週期時，
  還沒申報、已準備完成的期別依舊週期計算，一併刪除（之後依新週期重新準備）。
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting import module as _module  # noqa: F401
from src.modules.erp.accounting import settings
from src.modules.erp.accounting.settings import AccSettingRow
from src.modules.erp.accounting.vat import periods as vat_periods
from src.modules.erp.common import master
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

MODULE = "accounting"
UPDATE = "accounting_setting.update"

commands.register_production(
    MODULE, Command(UPDATE, "accounting:settings", "update", label="修改會計設定")
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))

EDITABLE = frozenset({"fiscal_start_month", "vat_cycle", "require_review_before_close"})


def settings_out(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    row = settings.get(db, company_id)
    return {
        "coa_template": row.coa_template,
        "coa_template_label": settings.COA_TEMPLATE_LABELS[row.coa_template],
        "fiscal_start_month": row.fiscal_start_month,
        "vat_cycle": row.vat_cycle,
        "vat_cycle_label": settings.VAT_CYCLE_LABELS[row.vat_cycle],
        "require_review_before_close": row.require_review_before_close,
        "opening_skipped": row.opening_skipped,
        "row_version": row.row_version,
        "fiscal_year_locked": settings.has_posted_vouchers(db, company_id),
        "vat_cycle_locked": settings.has_filed_vat_period(db, company_id),
    }


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _check_body(body: dict[str, Any]) -> None:
    if "coa_template" in body:
        raise _invalid(
            "科目表範本在建立公司時就依開始年度決定，不能修改。要調整科目，請到科目表新增或封存科目"
        )
    if "opening_skipped" in body:
        raise _invalid("「沒有期初餘額」要在期初餘額頁面選擇，不能在這裡修改")
    if not body or not set(body) <= EDITABLE:
        raise _invalid("參數不符：只能修改會計年度開始月份、營業稅申報週期與月結前是否需要確認")
    if "fiscal_start_month" in body:
        month = body["fiscal_start_month"]
        if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
            raise _invalid("會計年度開始月份要是 1 到 12 的整數，例如 1 表示 1 月 1 日開始")
    if "vat_cycle" in body and body["vat_cycle"] not in settings.VAT_CYCLE_LABELS:
        raise _invalid("營業稅申報週期只能選每兩個月或每個月")
    if "require_review_before_close" in body and not isinstance(
        body["require_review_before_close"], bool
    ):
        raise _invalid("月結前是否需要確認只能選是或否")


def _locked_row(ctx: CommandContext, version: int) -> AccSettingRow:
    """加列鎖讀取公司的會計設定並比對紀錄版本，不符 409 record_stale。"""
    company = ctx.require_workspace()
    row = ctx.db.get(AccSettingRow, company.id, with_for_update=True, populate_existing=True)
    if row is None:
        raise RuntimeError("公司沒有會計設定（acc_company_setting）")
    if row.row_version != version:
        raise Problem(
            409,
            "record_stale",
            "這筆資料剛被別人修改，請重新整理後再改",
            detail={"current_version": row.row_version},
        )
    return row


def update_settings(ctx: CommandContext, body: dict[str, Any], record_version: str | None) -> str:
    _check_body(body)
    version = parse_record_version(record_version)
    company = ctx.require_workspace()
    row = _locked_row(ctx, version)
    month = body.get("fiscal_start_month", row.fiscal_start_month)
    if month != row.fiscal_start_month and settings.has_posted_vouchers(ctx.db, company.id):
        raise Problem(
            409,
            "fiscal_year_locked",
            "已經有過帳的傳票，會計年度的開始月份不能再改，否則已記的帳會跨到不同年度。"
            "如果年度真的要改，請洽記帳士協助處理",
        )
    cycle = body.get("vat_cycle", row.vat_cycle)
    if cycle != row.vat_cycle:
        if settings.has_filed_vat_period(ctx.db, company.id):
            raise Problem(
                409,
                "vat_period_filed",
                "已經有申報過的營業稅期別，申報週期不能再改。"
                "國稅局核准改變申報週期時，請洽記帳士協助處理",
            )
        settings.discard_unfiled_vat_periods(ctx.db, company.id)
        # 存起來的申報期別依新週期換算（Task 18 I1）
        vat_periods.rebase_periods(ctx.db, company.id, cycle)
    row.fiscal_start_month = month
    row.vat_cycle = cycle
    row.require_review_before_close = body.get(
        "require_review_before_close", row.require_review_before_close
    )
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    return str(company.id)


@router.get("/settings", dependencies=[Gate])
def read_settings(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return settings_out(ctx.db, ctx.require_workspace().id)


@router.patch("/settings")
def patch_settings(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        return update_settings(ctx, body, header)

    return pipeline.mutate(request, raw, action=UPDATE, handler=handler, module=MODULE)
