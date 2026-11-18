"""營業稅期的四個下載檔（細部設計 §5.13 第 6 步）：401 申報書檔、進銷項媒體檔、人看的 401 試算表
PDF、進銷項明細 Excel。

- `entries(tax_id, period, *, mixed_exempt)`：`files` 清單 `[{key, label, url, file_name}]`
  （契約形狀）；兼營（有免稅銷售）時沒有 401 申報書檔（要用 403，作業要點第十九點（一））；
- `missing_filer`：申報檔需要、會計設定還沒填的申報人資料（第 6 步只在缺少時提醒）；
- `build(ctx, key, period, result, cycle) -> (內容, media type, 檔名)`：401 與試算表讀準備完成時的
  `VatResult` 快照；媒體檔與明細讀本期計入的進項憑證（`media.input_rows`）與已註冊來源的銷項明細
  （逐頁取完 `period_details`）。準備之後有變動時路由先擋下（`vat_periods.stale_reasons`），所以兩邊
  一致。已申報的期別的媒體檔是標記已申報時存下的那一份（`acc_vat_period.media_snapshot`）。

**檔名**（待查證 2）：作業要點第十六點（103 年版）規定主檔名是營業人統一編號、媒體檔副檔名 `TXT`、
申報書檔副檔名 `TET`，所以是 `{統編}.TET`、`{統編}.TXT`；107 年申報書檔改為分隔格式後副檔名是否
改變**未查證**。試算表與明細是 `401試算表_{期別}.pdf`、`進銷項明細_{期別}.xlsx`。
"""

import uuid
from typing import Any

from sqlmodel import Session

from src.modules.erp.accounting import settings
from src.modules.erp.accounting.ledger import pdf, xlsx
from src.modules.erp.accounting.ledger.export import header
from src.modules.erp.accounting.vat import form401, media, media_layout, output_sources, periods
from src.modules.erp.accounting.vat import form401_layout as layout401
from src.modules.erp.accounting.vat.compute import VatResult
from src.modules.erp.accounting.vat.input_docs import DEDUCTION_LABELS, FORMAT_CODE_LABELS
from src.platform.context import CommandContext

FORM401 = "form401"
MEDIA = "media"
WORKSHEET = "worksheet"
DETAILS = "details"
# （鍵, 網址最後一段, 按鈕文字）
SPECS: tuple[tuple[str, str, str], ...] = (
    (FORM401, "401", "下載 401 申報書檔"),
    (MEDIA, "media", "下載進銷項媒體檔"),
    (WORKSHEET, "worksheet.pdf", "下載 401 試算表（PDF）"),
    (DETAILS, "details.xlsx", "下載進銷項明細（Excel）"),
)
PATHS = {path: key for key, path, _label in SPECS}
TEXT_TYPE = "text/plain; charset=utf-8"
MEDIA_TYPE = "text/plain; charset=us-ascii"
# 永遠會列在試算表上的代號（其他代號是 0 時省略）
WORKSHEET_ALWAYS = frozenset({"21", "22", "25", "44", "45", "46", "47", "101", "107", "108"})
WORKSHEET_ALWAYS |= {"110", "111", "112", "113", "114", "115"}
MIXED_EXEMPT_NOTICE = "兼營免稅銷售要用 403 申報，申報書請記帳士在申報系統填寫"
NEGATIVE_NOTICE = "申報書有負數欄位，上傳前請在申報系統確認"
# 申報檔需要的申報人資料（會計設定）與白話名稱
FILER_REQUIRED: tuple[tuple[str, str], ...] = (
    ("vat_tax_registration_no", "稅籍編號"),
    ("vat_county_code", "縣市別"),
    ("vat_filer_mode", "自行或委任申報"),
    ("vat_filer_id", "申報人身分證統一編號"),
    ("vat_filer_name", "申報人姓名"),
    ("vat_filer_phone", "申報人電話"),
)


def file_name(key: str, tax_id: str, period: str) -> str:
    if key == FORM401:
        return f"{tax_id}.TET"
    if key == MEDIA:
        return f"{tax_id}.TXT"
    if key == WORKSHEET:
        return f"401試算表_{period}.pdf"
    return f"進銷項明細_{period}.xlsx"


def entries(tax_id: str, period: str, *, mixed_exempt: bool = False) -> list[dict[str, Any]]:
    """下載清單；兼營（有免稅銷售）時不給 401 申報書檔（要用 403）。"""
    base = f"/api/v1/accounting/vat-periods/{period}/files"
    return [
        {
            "key": key,
            "label": label,
            "url": f"{base}/{path}",
            "file_name": file_name(key, tax_id, period),
        }
        for key, path, label in SPECS
        if not (mixed_exempt and key == FORM401)
    ]


def missing_filer(db: Session, company_id: uuid.UUID) -> list[str]:
    """申報檔需要、會計設定還沒填的申報人資料（白話名稱）。"""
    row = settings.get(db, company_id)
    out = [label for key, label in FILER_REQUIRED if not getattr(row, key)]
    if row.vat_filer_mode == settings.FILER_AGENT and not row.vat_agent_registration_no:
        out.append("代理申報人登錄（文）字號")
    return out


def missing_notice(missing: list[str]) -> str:
    return f"申報檔還缺少{'、'.join(missing)}，請到會計設定補上（沒有補上時檔案裡這幾欄是空白）"


def negative_codes(result: VatResult) -> list[str]:
    """申報書上是負數的代號（附件六沒有說明負數的寫法）。"""
    return [code for code, amount in form401.amounts(result).items() if amount < 0]


def filer(ctx: CommandContext, cycle: str) -> form401.Filer:
    company = ctx.require_workspace()
    row = settings.get(ctx.db, company.id)
    return form401.Filer(
        tax_id=company.tax_id or "",
        cycle=cycle,
        tax_registration_no=row.vat_tax_registration_no or "",
        county_code=row.vat_county_code or "",
        filer_mode=row.vat_filer_mode or "",
        filer_id=row.vat_filer_id or "",
        filer_name=row.vat_filer_name or "",
        phone_area=row.vat_filer_phone_area or "",
        phone=row.vat_filer_phone or "",
        phone_ext=row.vat_filer_phone_ext or "",
        agent_registration_no=row.vat_agent_registration_no or "",
    )


def _outputs(ctx: CommandContext, period: str) -> list[output_sources.VatDetailRow]:
    company_id = ctx.require_workspace().id
    source = output_sources.for_company(ctx.db, company_id)
    if source is None:
        return []
    return output_sources.all_details(source, ctx.db, company_id, period)


def _worksheet(ctx: CommandContext, period: str, result: VatResult, cycle: str) -> bytes:
    codes = form401.amounts(result)
    rows = [
        {"cells": {"code": spec.code, "label": spec.name, "amount": codes[spec.code]}}
        for spec in layout401.FIELDS
        if spec.code is not None and (codes[spec.code] or spec.code in WORKSHEET_ALWAYS)
    ]
    columns = [
        {"key": "code", "label": "代號", "numeric": False},
        {"key": "label", "label": "項目", "numeric": False},
        {"key": "amount", "label": "金額", "numeric": True},
    ]
    head = header(ctx, periods.label(period, cycle))
    return pdf.render("401 試算表", head, columns, rows, font_path=ctx.settings.app.pdf_font)


def _details(ctx: CommandContext, period: str, cycle: str) -> bytes:
    company_id = ctx.require_workspace().id
    inputs = media.input_rows(ctx.db, company_id, period)
    input_columns = [
        {"key": "format", "label": "格式", "numeric": False},
        {"key": "doc_no", "label": "發票號碼", "numeric": False},
        {"key": "allowance_no", "label": "退出折讓證明單號碼", "numeric": False},
        {"key": "doc_date", "label": "日期", "numeric": False},
        {"key": "seller", "label": "賣方統編", "numeric": False},
        {"key": "net", "label": "未稅金額", "numeric": True},
        {"key": "tax", "label": "稅額", "numeric": True},
        {"key": "deduction", "label": "扣抵", "numeric": False},
    ]
    input_rows = [
        {
            "cells": {
                "format": f"{r.format_code} {FORMAT_CODE_LABELS.get(r.format_code, '')}".strip(),
                "doc_no": r.doc_no,
                "allowance_no": r.allowance_no,
                "doc_date": r.doc_date.isoformat(),
                "seller": r.seller_tax_id,
                "net": r.net,
                "tax": r.tax,
                "deduction": f"{r.deduction_code} {DEDUCTION_LABELS.get(r.deduction_code, '')}",
            }
        }
        for r in inputs
    ]
    output_columns = [
        {"key": "format", "label": "格式", "numeric": False},
        {"key": "invoice_no", "label": "發票號碼", "numeric": False},
        {"key": "invoice_date", "label": "日期", "numeric": False},
        {"key": "buyer", "label": "買方統編", "numeric": False},
        {"key": "net", "label": "銷售額", "numeric": True},
        {"key": "tax", "label": "稅額", "numeric": True},
        {"key": "category", "label": "課稅別", "numeric": False},
    ]
    output_rows = []
    for r in _outputs(ctx, period):
        code = media.output_format(r.invoice_kind)
        category = media_layout.VOIDED if r.voided else r.tax_category
        output_rows.append(
            {
                "cells": {
                    "format": f"{code} {media_layout.OUTPUT_FORMAT_LABELS.get(code, '')}".strip(),
                    "invoice_no": r.invoice_no,
                    "invoice_date": r.invoice_date.isoformat(),
                    "buyer": r.buyer_tax_id or "",
                    "net": 0 if r.voided else r.net,
                    "tax": 0 if r.voided else r.tax,
                    "category": media_layout.TAX_CATEGORY_LABELS.get(category, category),
                }
            }
        )
    head = header(ctx, periods.label(period, cycle))
    return xlsx.render_sheets(
        head, [("進項", input_columns, input_rows), ("銷項", output_columns, output_rows)]
    )


def media_content(ctx: CommandContext, period: str, cycle: str) -> bytes:
    """這一期的進銷項媒體檔內容（即時產生；已申報的期別改用標記已申報時存的那一份）。"""
    company_id = ctx.require_workspace().id
    inputs = media.input_rows(ctx.db, company_id, period)
    return media.render_media(filer(ctx, cycle), period, inputs, _outputs(ctx, period))


def build(
    ctx: CommandContext,
    key: str,
    period: str,
    result: VatResult,
    cycle: str,
    *,
    media_snapshot: bytes | None = None,
) -> tuple[bytes, str, str]:
    """（內容, media type, 檔名）。`media_snapshot` 是已申報期別存下的媒體檔（有就用它）。
    資料寫不進固定格式時 `media.MediaError` / ValueError。"""
    the_filer = filer(ctx, cycle)
    name = file_name(key, the_filer.tax_id, period)
    if key == FORM401:
        return form401.render(the_filer, period, result), TEXT_TYPE, name
    if key == MEDIA:
        if media_snapshot is not None:
            return bytes(media_snapshot), MEDIA_TYPE, name
        return media_content(ctx, period, cycle), MEDIA_TYPE, name
    if key == WORKSHEET:
        return _worksheet(ctx, period, result, cycle), pdf.MEDIA_TYPE, name
    return _details(ctx, period, cycle), xlsx.MEDIA_TYPE, name
