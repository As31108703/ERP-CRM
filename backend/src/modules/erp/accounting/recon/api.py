"""撥款資料契約（藍圖 #43–#45，子專案 3 §5.10）：子專案 5 把各平台的撥款報表或 API 回應解析成
`PayoutStatementIn` 後以 `ingest_payout_statement` 寫入；預檢畫面以 `payout_status` 先看結果。

- 金額一律整數元。`FeeIn.amount` 正數是平台向商家扣的錢、負數是平台補給商家的錢；
  `PayoutLineIn.net` ＝ `gross − Σ fees.amount`（不符的列號回在 `mismatched_lines`，仍寫入）。
- `fee_kind` 是固定列舉（`FEE_KINDS`）：子專案 5 依平台報表的欄位決定種類，不比對文字；
  `other` 的列在 `detail` 放平台原始欄位（`{"欄位": "<原始欄位名稱>", …}`），
  畫面照登並標「請確認」。
- `statement_key`：平台的撥款編號或對帳單號；沒有時子專案 5 以 `file:<來源檔 sha256>:<撥款日>`
  產生，畫面註明「這份報表沒有撥款編號」。
- `LINES_MAX`、`KIND_LABELS`：一份撥款資料的列數上限、種類的白話；`file_keyed_statements`：唯讀，
  同一個通路帳號同一個撥款日以檔案為鍵的撥款資料（子專案 5 提醒可能重複）。
- `payout_status(db, company_id, stmt)`：唯讀，`new`／`unchanged`／`new_version`；
  `ingest_payout_statement(ctx, stmt)`：`created`／`unchanged`／`new_version`（兩者共用
  `payouts.content_hash` 與同一個「取最新版」查詢，結果一一對應）。通路帳號不屬於這家公司時
  404 `record_missing`（不洩漏名稱）。`ingest_payout_statement` 不檢查角色權限
  （呼叫方的命令已檢查）。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from sqlmodel import Session

from src.platform.context import CommandContext

FEE_KINDS: tuple[str, ...] = (
    "commission",
    "payment_fee",
    "service_fee",
    "shipping_fee",
    "shipping_subsidy",
    "ad_fee",
    "penalty",
    "voucher_subsidy",
    "invoice_fee",
    "other",
)
LINE_KINDS: tuple[str, ...] = ("order", "refund", "adjustment")
STATEMENT_KINDS: tuple[str, ...] = ("payout", "monthly_settlement")
ISSUE_VIA: tuple[str, ...] = ("system", "platform_value_center")
SOURCES: tuple[str, ...] = ("file", "api")
# 一份撥款資料最多幾列（`ingest_payout_statement` 超過時 422；子專案 5 預檢先擋）
LINES_MAX = 5000
# 撥款資料種類的白話（撥款頁與子專案 5 的預檢摘要共用）
KIND_LABELS: dict[str, str] = {"payout": "撥款", "monthly_settlement": "月結對帳單"}


@dataclass
class FeeIn:
    fee_kind: str
    amount: int
    tax_included: bool = True


@dataclass
class PayoutLineIn:
    line_seq: int
    line_kind: Literal["order", "refund", "adjustment"]
    gross: int
    fees: list[FeeIn]
    net: int
    channel_order_no: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class InvoiceSplitIn:
    label: str
    amount: int
    issue_via: Literal["system", "platform_value_center"]


@dataclass
class PayoutStatementIn:
    channel_account_id: uuid.UUID
    kind: Literal["payout", "monthly_settlement"]
    statement_key: str
    period_from: date
    period_to: date
    net_amount: int
    lines: list[PayoutLineIn]
    payout_date: date | None = None
    invoice_split: list[InvoiceSplitIn] = field(default_factory=list)
    source: Literal["file", "api"] = "file"
    source_ref: str | None = None
    schema: int = 1


@dataclass
class PayoutIngestResult:
    status: Literal["created", "unchanged", "new_version"]
    statement_id: uuid.UUID
    mismatched_lines: list[int]


def payout_status(
    db: Session, company_id: uuid.UUID, stmt: PayoutStatementIn
) -> Literal["new", "unchanged", "new_version"]:
    from src.modules.erp.accounting.recon import payouts

    return payouts.payout_status(db, company_id, stmt)


def ingest_payout_statement(ctx: CommandContext, stmt: PayoutStatementIn) -> PayoutIngestResult:
    from src.modules.erp.accounting.recon import payouts

    return payouts.ingest_payout_statement(ctx, stmt)


@dataclass
class FileKeyedStatement:
    statement_key: str
    created_at: datetime


def file_keyed_statements(
    db: Session, company_id: uuid.UUID, channel_account_id: uuid.UUID, payout_date: date
) -> list[FileKeyedStatement]:
    """唯讀：這個通路帳號這個撥款日、以檔案內容為鍵（`file:` 開頭）的撥款資料（每個鍵一筆、帶第一次
    寫入的時間，依時間排序）。子專案 5 的預檢用它提醒「這個撥款日已經從另一份檔案匯入過」。"""
    from src.modules.erp.accounting.recon import payouts

    return payouts.file_keyed_statements(db, company_id, channel_account_id, payout_date)
