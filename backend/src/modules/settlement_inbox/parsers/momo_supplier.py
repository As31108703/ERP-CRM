"""momo 購物網供應商的對帳／付款報表 → `kind="payout"` 的撥款資料，依（付款單號, 日期）
分成多份（細部設計 §5.16）。欄名與費用欄寫在轉接器
（`channels.adapters.momo_supplier.SETTLEMENT`，全部待樣本校正）。"""

import uuid
from collections.abc import Iterable

from src.modules.channels.adapters.momo_supplier import SETTLEMENT
from src.modules.settlement_inbox.parsers.base import (
    ParsedSettlement,
    Sheet,
    SheetRow,
    parse_payouts,
)

REPORT = SETTLEMENT
FEE_COLUMNS: dict[str, str] = dict(REPORT.fee_columns)
KNOWN_COLUMNS: frozenset[str] = REPORT.known_columns


def parse(
    sheet: Sheet, rows: Iterable[SheetRow], channel_account_id: uuid.UUID
) -> list[ParsedSettlement]:
    return parse_payouts(REPORT, sheet, rows, channel_account_id)
