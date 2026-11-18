"""平台撥款報表的解析器（細部設計 §5.16）。每個模組是一種報表：`REPORT`（轉接器宣告的格式，
`REPORT.file_kind.import_kind` 是它的匯入種類）、`FEE_COLUMNS`、`KNOWN_COLUMNS` 與
`parse(sheet, rows, channel_account_id) -> list[ParsedSettlement]`。

`PARSERS`：匯入種類 → 解析器模組（由各模組的 `REPORT` 產生，不是手寫的對照）。
"""

from types import ModuleType

from src.modules.settlement_inbox.parsers import (
    momo_store_h101,
    momo_store_h102,
    momo_supplier,
    pchome_24h,
    shopee_income,
)

PARSERS: dict[str, ModuleType] = {
    m.REPORT.file_kind.import_kind: m
    for m in (shopee_income, momo_store_h101, momo_store_h102, momo_supplier, pchome_24h)
}
