"""會計設定 API，只在正式模式掛上（模組 `accounting`；未啟用的公司 403 `module_disabled`）。

- `GET /api/v1/accounting/settings`（`accounting:read`）→ `{coa_template, coa_template_label,
  fiscal_start_month, vat_cycle, vat_cycle_label, require_review_before_close, opening_skipped,
  row_version, fiscal_year_locked, vat_cycle_locked}`。`fiscal_year_locked`：已有過帳傳票，
  會計年度開始月份不能再改；`vat_cycle_locked`：已有申報過的營業稅期別。
- 營業稅申報人資料（Task 19）：`vat_tax_registration_no`（9 位數字）、`vat_county_code`
  （`counties.COUNTY_LABELS`）、`vat_filer_mode`（`1` 自行／`2` 委任）、`vat_filer_id`
  （10 位英數字）、
  `vat_filer_name`（12 字內）、`vat_filer_phone_area`／`vat_filer_phone`／`vat_filer_phone_ext`
  （4／11／5 位內數字）、`vat_agent_registration_no`（50 字內）；GET 另有 `vat_county_label`、
  `vat_filer_mode_label`。空字串或 null 表示清掉；格式不對 422 `payload_invalid`（訊息不帶輸入值）。
- `PATCH /api/v1/accounting/settings {fiscal_start_month?, vat_cycle?,
  require_review_before_close?, 申報人資料?}`（`accounting_setting.update`，
  `accounting:settings`，需要 `If-Match-Record`）。檢查順序：欄位（`coa_template`、
  `opening_skipped` 或其他欄位 422
  `payload_invalid`）→ 值 → 428 → 409 `record_stale` → 改開始月份而已有過帳傳票 409
  `fiscal_year_locked` → 改申報週期而已有申報過的期別 409 `vat_period_filed`。改申報週期時，
  還沒申報、已準備完成的期別依舊週期計算，一併刪除（之後依新週期重新準備）。
"""

import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting import module as _module  # noqa: F401
from src.modules.erp.accounting import settings
from src.modules.erp.accounting.settings import AccSettingRow
from src.modules.erp.accounting.vat import periods as vat_periods
from src.modules.erp.accounting.vat.counties import COUNTY_LABELS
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

EDITABLE = frozenset(
    {"fiscal_start_month", "vat_cycle", "require_review_before_close", *settings.VAT_FILER_FIELDS}
)
_DIGITS = re.compile(r"[0-9]+", re.ASCII)
_FILER_ID = re.compile(r"[A-Z0-9]{10}", re.ASCII)
# 申報人資料的格式（作業要點第十九點、附件六的長度）；錯誤訊息不帶輸入值
_FILER_RULES: dict[str, tuple[str, str]] = {
    "vat_tax_registration_no": (
        "digits9",
        "稅籍編號要是 9 位數字（營業稅稅籍編號，可以在國稅局的稅籍資料或之前的申報書上找到）",
    ),
    "vat_filer_id": ("filer_id", "申報人身分證統一編號要是 10 位英數字"),
    "vat_filer_name": ("text12", "申報人姓名請填 12 個字以內，不能有換行、定位字元或「|」"),
    "vat_filer_phone_area": ("digits4", "電話區域碼要是 4 位以內的數字，例如 02"),
    "vat_filer_phone": ("digits11", "電話要是 11 位以內的數字，不要加「-」"),
    "vat_filer_phone_ext": ("digits5", "分機要是 5 位以內的數字"),
    "vat_agent_registration_no": (
        "text50",
        "代理申報人登錄（文）字號請填 50 個字以內，不能有換行、定位字元或「|」",
    ),
}


def filer_out(row: AccSettingRow) -> dict[str, Any]:
    out: dict[str, Any] = {key: getattr(row, key) for key in settings.VAT_FILER_FIELDS}
    out["vat_county_label"] = COUNTY_LABELS.get(row.vat_county_code or "")
    out["vat_filer_mode_label"] = settings.VAT_FILER_MODE_LABELS.get(row.vat_filer_mode or "")
    return out


def settings_out(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    row = settings.get(db, company_id)
    return {
        **filer_out(row),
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
        raise _invalid(
            "參數不符：只能修改會計年度開始月份、營業稅申報週期、月結前是否需要確認與營業稅申報人資料"
        )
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


def _filer_value(key: str, value: object) -> str | None:
    """申報人資料的一欄：空字串或 null 表示清掉；格式不對 422（訊息不帶輸入值）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("營業稅申報人資料的格式不正確")
    text = value.strip()
    if text == "":
        return None
    if key == "vat_county_code":
        if text not in COUNTY_LABELS:
            raise _invalid("縣市別請從清單選擇")
        return text
    if key == "vat_filer_mode":
        if text not in settings.VAT_FILER_MODE_LABELS:
            raise _invalid("申報方式只能選自行申報或委任申報")
        return text
    rule, message = _FILER_RULES[key]
    if rule == "filer_id":
        text = text.upper()
        ok = _FILER_ID.fullmatch(text) is not None
    elif rule.startswith("digits"):
        width = int(rule.removeprefix("digits"))
        ok = _DIGITS.fullmatch(text) is not None and (
            len(text) == width if key == "vat_tax_registration_no" else len(text) <= width
        )
    else:
        # 401 申報書檔以「|」分隔、欄位內容不可含換行（附件六說明），定位字元也擋
        ok = len(text) <= int(rule.removeprefix("text")) and not any(
            ch in text for ch in ("|", "\t", "\r", "\n")
        )
    if not ok:
        raise _invalid(message)
    return text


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
    filer = {k: _filer_value(k, body[k]) for k in settings.VAT_FILER_FIELDS if k in body}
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
        # 存起來的申報期別依新週期換算（Task 18 I1）；先改進項憑證、再刪期別列，與進項憑證的
        # 寫入（先鎖憑證、再以共享鎖讀期別列，Task 19 I1）同一個加鎖順序
        vat_periods.rebase_periods(ctx.db, company.id, cycle)
        settings.discard_unfiled_vat_periods(ctx.db, company.id)
    row.fiscal_start_month = month
    row.vat_cycle = cycle
    row.require_review_before_close = body.get(
        "require_review_before_close", row.require_review_before_close
    )
    for key, value in filer.items():
        setattr(row, key, value)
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
