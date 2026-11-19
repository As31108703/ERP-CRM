"""正式版的 router，只在 `APP__MODE=production` 時由 `create_app` 掛上（模擬模式沒有這些路徑）。

之後每個 Task 在 `ROUTERS` 加一行。匯入這個模組時一併登錄正式版模組（`modules`）、
單據日期檢查（`date_guard`）與建立公司的掛鉤（`common.settings`）。
"""

from fastapi import APIRouter

from src.modules.channels.imports.router import router as channels_imports_router
from src.modules.channels.router import router as channels_router
from src.modules.einvoice.router import router as einvoice_router
from src.modules.einvoice.settings_router import router as einvoice_settings_router
from src.modules.erp import date_guard as _date_guard  # noqa: F401
from src.modules.erp import modules as _modules  # noqa: F401
from src.modules.erp.accounting.arap.router import router as accounting_arap_router
from src.modules.erp.accounting.archive.attachments_router import (
    router as accounting_attachments_router,
)
from src.modules.erp.accounting.archive.router import router as accounting_archive_router
from src.modules.erp.accounting.closing.recurring import router as accounting_recurring_router
from src.modules.erp.accounting.closing.router import router as accounting_closing_router
from src.modules.erp.accounting.closing.year_router import router as accounting_year_router
from src.modules.erp.accounting.coa.router import router as accounting_coa_router
from src.modules.erp.accounting.expense.router import router as accounting_expense_router
from src.modules.erp.accounting.ledger.router import router as accounting_ledger_router
from src.modules.erp.accounting.opening.router import router as accounting_opening_router
from src.modules.erp.accounting.posting.router import router as accounting_posting_router
from src.modules.erp.accounting.recon.bank_router import router as accounting_bank_router
from src.modules.erp.accounting.recon.payout_router import router as accounting_payout_router
from src.modules.erp.accounting.settings_router import router as accounting_settings_router
from src.modules.erp.accounting.vat.input_router import router as accounting_input_docs_router
from src.modules.erp.accounting.vat.router import router as accounting_vat_router
from src.modules.erp.accounting.voucher.router import router as accounting_voucher_router
from src.modules.erp.accounting.workspace.router import router as accounting_workspace_router
from src.modules.erp.common.settings_router import router as settings_router
from src.modules.erp.costing.router import reports_router as inventory_reports_router
from src.modules.erp.costing.router import router as costing_router
from src.modules.erp.events_router import router as events_router
from src.modules.erp.inventory import bootstrap as _inventory_bootstrap  # noqa: F401
from src.modules.erp.inventory import count_import as _count_import  # noqa: F401
from src.modules.erp.inventory.docs_router import router as inventory_docs_router
from src.modules.erp.inventory.master_router import router as inventory_master_router
from src.modules.erp.manufacturing.docs_router import router as manufacturing_docs_router
from src.modules.erp.manufacturing.mrp_router import router as mrp_router
from src.modules.erp.manufacturing.router import router as manufacturing_router
from src.modules.erp.options_router import router as options_router
from src.modules.erp.parties.router import router as parties_router
from src.modules.erp.purchasing.router import router as purchasing_router
from src.modules.erp.retail.router import router as retail_router
from src.modules.erp.sales.channel_router import router as channel_router
from src.modules.erp.sales.router import router as sales_router
from src.modules.erp.sales.shipment_router import router as shipment_router
from src.modules.logistics.router import router as logistics_router
from src.modules.settlement_inbox.router import router as settlement_inbox_router
from src.platform.fileimport.router import router as fileimport_router

ROUTERS: list[APIRouter] = [
    settings_router,
    # 選項清單（商品種類、通路種類的白話名稱）
    options_router,
    events_router,
    # 主檔（§5.3）：商品與倉庫、供應商與客戶交易資料、通路帳號
    inventory_master_router,
    parties_router,
    channel_router,
    # 庫存帳與庫存單據（§5.4）：期初開帳、調撥、調整、盤點，以及庫存查詢
    inventory_docs_router,
    # 採購（§5.5）：採購單、進貨、進貨退出與補貨建議
    purchasing_router,
    # 銷售（§5.8）：報價單、訂單與訂金
    sales_router,
    # 出貨與銷貨退回（§5.8）：出貨單、銷貨退回單與發票請求回呼
    shipment_router,
    # 零售（§5.12）：會員、價格規則、門市銷售單（門市銷售匯入種類由 retail 登記）
    retail_router,
    # 成本結算與庫存報表（§5.6、§5.7）：月加權平均成本、重新開啟、存貨明細帳、庫存現況、呆滯品
    costing_router,
    inventory_reports_router,
    # 製造（§5.9）：BOM（多階、版本、循環檢查、展開試算）
    manufacturing_router,
    # 製造單據（§5.9）：工單、領料單、退料單
    manufacturing_docs_router,
    # 物料需求規劃（§5.9）：多階展開、建議採購與生產、轉單
    mrp_router,
    # 檔案匯入框架（§5.18 第 4 項）；各匯入種類由自己的模組以 register_kind 登記
    fileimport_router,
    # 會計（子專案 3）：會計設定（科目表範本、會計年度開始月份、營業稅申報週期）
    accounting_settings_router,
    # 會計（子專案 3）：科目表（官方範本、系統角色、子科目、標準科目）與銀行帳戶
    accounting_coa_router,
    # 會計（子專案 3）：傳票（過帳、沖回、調整）
    accounting_voucher_router,
    # 會計（子專案 3）：期初餘額與開帳傳票、期初未沖項目
    accounting_opening_router,
    # 會計（子專案 3）：自動入帳的入帳待處理（重新入帳、手動完成）與入帳紀錄
    accounting_posting_router,
    # 會計（子專案 3）：收款、付款、支票、沖帳、呆帳、帳齡與往來餘額
    accounting_arap_router,
    # 會計（子專案 3）：帳簿、報表（含追查）、Excel 與 PDF 匯出、老闆看板
    accounting_ledger_router,
    # 會計（子專案 3）：費用登錄、進項憑證與原始憑證附件
    accounting_expense_router,
    accounting_input_docs_router,
    accounting_attachments_router,
    # 會計（子專案 3）：月結（步驟、結帳鎖定、重新開啟、勾選日後處理）
    accounting_closing_router,
    # 會計（子專案 3）：銀行對帳（對帳單匯入、自動比對、人工處理、銀行調節表、月結第 3 步）
    accounting_bank_router,
    # 會計（子專案 3）：平台撥款對帳（撥款資料契約、比對入帳、重做）、通路結算發票請求、
    # 銀行明細的平台撥款、月結第 4、5 步
    accounting_payout_router,
    # 會計（子專案 3）：營業稅期（401 計算、帳與發票的差異、準備完成）與大平台進項發票核對
    accounting_vat_router,
    # 會計（子專案 3）：記帳士工作畫面（傳票確認、詢問客戶、首頁提醒、傳票與科目餘額匯出）；
    # 記帳士客戶清單的會計待辦由 workspace.pending_summary 登記到事務所的掛鉤
    accounting_workspace_router,
    # 會計（子專案 3）：年結與決算調整期、年度封存包（下載、匯出全部、會計作業說明）、定期傳票
    accounting_year_router,
    accounting_archive_router,
    accounting_recurring_router,
    # 電子發票（子專案 4）：發票請求的開立狀態（依請求、依來源單據）
    einvoice_router,
    # 電子發票（子專案 4）：設定精靈（賣方資料、金鑰、連線測試、試開、啟用與暫停）與累積待送
    einvoice_settings_router,
    # 通路（子專案 5）：通路帳號的連線方式、暫停與恢復、平台憑證、平台能力與連線環境
    channels_router,
    # 通路（子專案 5）：平台報表上傳（自動辨識平台與賣場）與預檢摘要；確認沿用檔案匯入框架
    channels_imports_router,
    # 物流（子專案 5）：物流帳號、待出貨、託運單（帶回單號、刷單號、作廢）與物流業者；
    # 託運單號檔案沿用檔案匯入框架（匯入種類 logistics_tracking）
    logistics_router,
    # 撥款報表進件（子專案 5）：平台撥款報表上傳（自動辨識平台與賣場）與預檢摘要；確認沿用檔案
    # 匯入框架，寫入子專案 3 的撥款資料
    settlement_inbox_router,
]
