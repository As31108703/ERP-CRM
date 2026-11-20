"""選項清單（`GET /api/v1/erp/options`，`company:read`），只在正式模式掛上。

前端的下拉選單與顯示名稱都取自後端自己的定義，不在前端另存對照表：
`{"item_types": [{value, label, stocked}], "ledger_item_types": [{value, label, stocked}],
"channel_kinds": [{value, label}], "tax_types": [{value, label}],
"replenish_kinds": [{value, label}], "vat_cycles": [{value, label}],
"account_roles": [{value, label}], "normal_sides": [{value, label}]}`。
`stocked` 表示該種類有庫存（`bundles.STOCKED_TYPES`；勞務、組合商品沒有）。
商品種類的半成品、製成品只有啟用製造模組的公司才列出。`ledger_item_types` 是存貨明細帳
可篩選的商品種類：只有有庫存的種類（`bundles.STOCKED_TYPES`，與明細帳的檢查同一份定義）。
`tax_types` 是稅別（`core.tax.TAX_TYPE_LABELS`，與單據、商品接受的稅別同一份定義）。
`warehouse_kinds` 是倉庫種類（`inventory.warehouses.KIND_LABELS`）；`payment_terms` 是客戶與供應商的
收付款條件（`parties.service.PAYMENT_TERMS_LABELS`），都與主檔接受的值同一份定義。
`replenish_kinds` 是補貨方式（`items.REPLENISH_LABELS`，與商品接受的補貨方式同一份定義）。
`vat_cycles` 是營業稅申報週期（`accounting.settings.VAT_CYCLE_LABELS`，與會計設定接受的值同一份
定義）。`vat_counties` 是營業稅申報書的縣市別代號（`accounting.vat.counties.COUNTY_LABELS`，作業要點
附件七的法規列舉）；`vat_filer_modes` 是自行或委任申報（`settings.VAT_FILER_MODE_LABELS`）。
`account_roles` 是會計科目的系統角色（`accounting.coa.roles.ROLES`，依宣告順序）；
`normal_sides` 是科目的正常餘額方向（`roles.NORMAL_SIDE_LABELS`）。
`voucher_statuses`、`voucher_review_statuses`、`voucher_kinds` 是傳票的狀態、確認狀態與種類
（`accounting.voucher.messages`，與傳票輸出的 `*_label` 同一份定義）。
`invoice_formats` 是費用單的發票種類（`accounting.vat.input_docs.INVOICE_FORMAT_LABELS`，與費用單、
進項憑證接受的值同一份定義；`tax_included_label` 不是 null 的種類可以勾
「金額含稅」，`tax_included_default` 是選這個種類時的預設勾選）；`input_deduction_codes` 是
進項憑證的扣抵代號（`DEDUCTION_LABELS`）；
`deduction_codes` 是費用發票能不能扣抵的選項（`accounting.expense.expenses.DEDUCTION_LABELS`）。
`money_methods` 是收付款方式（`accounting.arap.common.METHOD_LABELS`，與收款單、付款單接受的
值同一份定義）；`check_statuses` 是支票狀態（`accounting.arap.checks.STATUS_LABELS`）。
`einvoice_carrier_types` 是發票的載具類型（`sales.orders.CARRIER_TYPE_LABELS`，與訂單、手動開立
接受的值同一份定義；`pattern` 是號碼格式、`verify` 是要向加值中心驗證的種類或 null；子專案 4
Task 13）。`einvoice_external_kinds`（外部發票種類）、`einvoice_default_carrier_policies`（B2C 沒有
載具也不捐贈時的預設）、`einvoice_zero_tax_reasons`（零稅率原因 71–79）、`einvoice_customs_marks`
（通關方式）的名稱在 `erp.einvoice_labels`，與電子發票模組接受的值同一份定義。
`payout_statuses` 是撥款資料的狀態（`accounting.recon.payouts.STATUS_LABELS`，與撥款清單的
`status_label` 同一份定義）。
`trial_balance_bases` 是試算表的計算方式（`accounting.ledger.books.BASIS_LABELS`，第一個是預設，
與試算表接受的 `basis` 同一份定義）。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.core.tax import TAX_TYPE_LABELS
from src.modules.erp.accounting.arap import checks as arap_checks
from src.modules.erp.accounting.arap import common as arap_common
from src.modules.erp.accounting.coa import roles as account_roles
from src.modules.erp.accounting.expense import expenses
from src.modules.erp.accounting.ledger import books as ledger_books
from src.modules.erp.accounting.recon import payouts
from src.modules.erp.accounting.settings import VAT_CYCLE_LABELS, VAT_FILER_MODE_LABELS
from src.modules.erp.accounting.vat import input_docs
from src.modules.erp.accounting.vat.counties import COUNTY_LABELS
from src.modules.erp.accounting.voucher import messages as voucher_messages
from src.modules.erp.einvoice_labels import (
    CARRIER_POLICY_LABELS,
    CUSTOMS_MARK_LABELS,
    EXTERNAL_KIND_LABELS,
    ZERO_TAX_REASON_LABELS,
)
from src.modules.erp.inventory import bundles, items, warehouses
from src.modules.erp.parties import service as parties
from src.modules.erp.sales import channels
from src.modules.erp.sales.orders import CARRIER_TYPE_HINTS, CARRIER_TYPE_LABELS
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MANUFACTURING = "manufacturing"

router = APIRouter(prefix="/api/v1/erp")


@router.get("/options")
def read_options(ctx: CommandContext = Depends(company_read("company:read"))) -> dict[str, Any]:
    company = ctx.require_workspace()
    making = MANUFACTURING in company.modules
    item_types = [
        {"value": value, "label": label, "stocked": value in bundles.STOCKED_TYPES}
        for value, label in items.ITEM_TYPE_LABELS.items()
        if making or value not in items.MANUFACTURING_TYPES
    ]
    return {
        "item_types": item_types,
        "ledger_item_types": [t for t in item_types if t["value"] in bundles.STOCKED_TYPES],
        "channel_kinds": [
            {"value": value, "label": label} for value, label in channels.KIND_LABELS.items()
        ],
        "tax_types": [{"value": value, "label": label} for value, label in TAX_TYPE_LABELS.items()],
        "warehouse_kinds": voucher_messages.options(warehouses.KIND_LABELS),
        "payment_terms": voucher_messages.options(parties.PAYMENT_TERMS_LABELS),
        "replenish_kinds": [
            {"value": value, "label": label} for value, label in items.REPLENISH_LABELS.items()
        ],
        "vat_cycles": [
            {"value": value, "label": label} for value, label in VAT_CYCLE_LABELS.items()
        ],
        "vat_counties": voucher_messages.options(COUNTY_LABELS),
        "vat_filer_modes": voucher_messages.options(VAT_FILER_MODE_LABELS),
        "account_roles": account_roles.options(),
        "normal_sides": [
            {"value": value, "label": label}
            for value, label in account_roles.NORMAL_SIDE_LABELS.items()
        ],
        "voucher_statuses": voucher_messages.options(voucher_messages.STATUS_LABELS),
        "voucher_review_statuses": voucher_messages.options(voucher_messages.REVIEW_STATUS_LABELS),
        "voucher_kinds": voucher_messages.options(voucher_messages.KIND_LABELS),
        "money_methods": voucher_messages.options(arap_common.METHOD_LABELS),
        "check_statuses": voucher_messages.options(arap_checks.STATUS_LABELS),
        "trial_balance_bases": voucher_messages.options(ledger_books.BASIS_LABELS),
        "invoice_formats": input_docs.invoice_format_options(),
        "input_deduction_codes": voucher_messages.options(input_docs.DEDUCTION_LABELS),
        "deduction_codes": voucher_messages.options(expenses.DEDUCTION_LABELS),
        "payout_statuses": voucher_messages.options(payouts.STATUS_LABELS),
        "einvoice_carrier_types": [
            {"value": value, "label": label, **CARRIER_TYPE_HINTS[value]}
            for value, label in CARRIER_TYPE_LABELS.items()
        ],
        "einvoice_external_kinds": voucher_messages.options(EXTERNAL_KIND_LABELS),
        "einvoice_default_carrier_policies": voucher_messages.options(CARRIER_POLICY_LABELS),
        "einvoice_zero_tax_reasons": voucher_messages.options(ZERO_TAX_REASON_LABELS),
        "einvoice_customs_marks": voucher_messages.options(CUSTOMS_MARK_LABELS),
    }
