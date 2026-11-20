"""電子發票模組匯入時的登記（子專案 4 Task 2）。

- 模組 `einvoice` 的 ModuleSpec（正式版、`production_ready=True`）：與其他正式版模組相同，沒有
  快照與還原（`snapshot` 回 `{}`、`restore` 拋 RuntimeError）、`invariants=()`。由
  `erp.modules` 匯入這個模組，讓只載入 `erp` 的入口也有登錄。
- 建立公司的掛鉤 `"einvoice.settings"`：公司啟用 `einvoice` 時，在建立公司的同一個交易寫入
  電子發票設定（加值中心綠界、尚未設定、出貨時自動開立、預設使用加值中心會員載具）。
  公司模組不 import 電子發票，由這裡登記。
- 稽核目標名詞：發票、折讓單、電子發票設定、測試發票（Task 8 試開）。
- 子專案 2 發票請求的處理器（Task 3）：`invoice_hooks.register(EInvoiceRequestHandler())`；
  匯入 `jobs` 登記背景工作 `einvoice.issue|query|callback` 與系統命令。
- 綠界金鑰的憑證種類（Task 4）：`ecpay_einvoice_test`、`ecpay_einvoice_live`，欄位 HashKey、
  HashIV，畫面顯示 HashKey 的末四碼。
- 外部發票登錄（Task 10）：門市發票登錄處理器
  `store_invoice_hooks.register(EInvoiceStoreHandler())`、匯入種類
  `fileimport.kinds.register_kind(external.IMPORT_KIND)`（`einvoice_external`）。
- 記帳士待辦的「發票異常」（Task 13，裁定 R-2）：
  `register_pending_extra("einvoice_attention", "發票異常", attention.count)`（裁定 R-27：子專案 3
  公開的登記處 `accounting.api.register_pending_extra`）。
- 401 銷項資料來源（Task 12）：`vat.output_sources.register(EInvoiceVatSource())`（裁定 R-27：
  可以 import 子專案 3 的登記處 `accounting.vat.output_sources`）。

只做登記；除了子專案 3 公開的登記處（裁定 R-27），不 import 子專案 2 以外的業務模組。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlmodel import Session

from src.modules.company import hooks
from src.modules.einvoice import attention, external
from src.modules.einvoice import jobs as _jobs  # noqa: F401  (登記背景工作與系統命令)
from src.modules.einvoice.entity import (
    CARRIER_POLICY_VENDOR,
    LIVE,
    NOT_CONFIGURED,
    PROVIDER_ECPAY,
    EinvoiceSettingRow,
)
from src.modules.einvoice.handler import EInvoiceRequestHandler
from src.modules.einvoice.providers.ecpay.provider import (
    CREDENTIAL_FIELDS,
    CREDENTIAL_KINDS,
    CREDENTIAL_LABELS,
)
from src.modules.einvoice.store_handler import EInvoiceStoreHandler
from src.modules.einvoice.vat_source import EInvoiceVatSource
from src.modules.erp import invoice_hooks, store_invoice_hooks
from src.modules.erp.accounting.api import register_pending_extra
from src.modules.erp.accounting.vat import output_sources
from src.platform import audit, credentials, registry
from src.platform.context import WorkspaceRow
from src.platform.fileimport.kinds import register_kind
from src.platform.registry import ModuleSpec

MODULE = "einvoice"
HOOK_NAME = "einvoice.settings"
ATTENTION_KEY = "einvoice_attention"
ATTENTION_LABEL = "發票異常"


def _snapshot(_db: Session, _workspace_id: str) -> dict[str, Any]:
    return {}


def _restore(_db: Session, _workspace_id: str, _data: dict[str, Any]) -> None:
    raise RuntimeError("正式版模組不提供快照還原")


registry.register_production(
    ModuleSpec(
        MODULE,
        _snapshot,
        _restore,
        invariants=(),
        production_ready=True,
        label="電子發票",
        description="透過加值中心開立、作廢與折讓電子發票，出貨時自動開立。",
    )
)


def create_setting(db: Session, company: WorkspaceRow, now: datetime) -> None:
    """寫入公司的電子發票設定（建立公司的掛鉤呼叫，與建立公司同一個交易）。"""
    db.add(
        EinvoiceSettingRow(
            company_id=company.id,
            provider=PROVIDER_ECPAY,
            status=NOT_CONFIGURED,
            auto_issue=True,
            default_carrier_policy=CARRIER_POLICY_VENDOR,
            wizard_acks={},
            row_version=1,
            updated_at=now,
        )
    )


def _on_company_created(db: Session, company: WorkspaceRow, now: datetime) -> None:
    if MODULE not in company.modules:
        return
    create_setting(db, company, now)


hooks.register(HOOK_NAME, _on_company_created)

# 電子發票設定精靈的頁面（前端路由 `/erp/einvoice/setup`）
SETUP_PATH = "/erp/einvoice/setup"


def _on_enabled(db: Session, company: WorkspaceRow, now: datetime) -> None:
    """建立公司之後才啟用電子發票：補上設定（已有時不重寫）。"""
    if db.get(EinvoiceSettingRow, company.id) is None:
        create_setting(db, company, now)


def _enable_setup(db: Session, company_id: uuid.UUID) -> dict[str, str] | None:
    setting = db.get(EinvoiceSettingRow, company_id)
    if setting is not None and setting.status == LIVE:
        return None
    return {
        "label": "完成電子發票設定",
        "to": SETUP_PATH,
        "explanation": "填寫賣方資料、加值中心金鑰與字軌並試開成功後，才能開立電子發票",
    }


hooks.register_enable(MODULE, hooks.EnableSpec(apply=_on_enabled, setup=_enable_setup))

audit.register_target("einvoice", "電子發票")
audit.register_target("einvoice_allowance", "折讓單")
audit.register_target("einvoice_setting", "電子發票設定")
audit.register_target("einvoice_trial", "測試發票")

invoice_hooks.register(EInvoiceRequestHandler())
store_invoice_hooks.register(EInvoiceStoreHandler())
register_kind(external.IMPORT_KIND)
output_sources.register(EInvoiceVatSource())
register_pending_extra(ATTENTION_KEY, ATTENTION_LABEL, attention.count)

for _kind in CREDENTIAL_KINDS.values():
    credentials.register_kind(_kind, CREDENTIAL_FIELDS, "hash_key", CREDENTIAL_LABELS)
