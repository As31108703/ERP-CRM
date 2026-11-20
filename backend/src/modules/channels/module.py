"""通路模組匯入時的登記（子專案 5 Task 3）。

- 模組 `channels` 的 ModuleSpec（正式版、`production_ready=True`）：與其他正式版模組相同，沒有
  快照與還原（`snapshot` 回 `{}`、`restore` 拋 RuntimeError）、`invariants=()`。由
  `erp.modules` 匯入，讓只載入 `erp` 的入口也有登錄。
- 轉接器（`adapters` 套件匯入時登記官網）。
- 平台 API 的憑證種類（細部設計 §5.17）：`momo_supplier_api`（顯示主帳號密碼的末四碼）、
  `pchome_24h_api`（顯示 Encrypt Key 的末四碼）。值以通路帳號 id 為 `ref` 存進保管庫。

只做登記，不 import 子專案 2 以外的業務模組（平台名稱取自 `einvoice.platforms` 的常數，
裁定 R-9 允許）。
"""

from typing import Any

from sqlmodel import Session

from src.modules.channels import adapters as _adapters  # noqa: F401  (登記轉接器)
from src.platform import credentials, registry
from src.platform.registry import ModuleSpec

MODULE = "channels"

CREDENTIAL_KINDS: dict[str, tuple[tuple[str, ...], str, dict[str, str]]] = {
    "momo_supplier_api": (
        ("vendor_code", "password", "otp_last3"),
        "password",
        {"vendor_code": "供應商編號", "password": "主帳號密碼", "otp_last3": "OTP 序號末三碼"},
    ),
    "pchome_24h_api": (
        ("vendor_id", "encrypt_key", "encrypt_iv"),
        "encrypt_key",
        {"vendor_id": "Vendor ID", "encrypt_key": "Encrypt Key", "encrypt_iv": "Encrypt IV"},
    ),
}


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
        label="通路",
        description="串接蝦皮、momo、PChome 等通路，匯入訂單並回傳出貨。",
    )
)

for _kind, (_fields, _display, _labels) in CREDENTIAL_KINDS.items():
    credentials.register_kind(_kind, _fields, _display, _labels)
