"""蝦皮「我的進帳」報表 → `kind="payout"` 的撥款資料，依撥款日（有撥款編號時依撥款編號）分成多份
（細部設計 §5.16）。欄名與費用欄寫在蝦皮轉接器（`channels.adapters.shopee.INCOME`，全部待樣本
校正，見該模組）。"""

import uuid
from collections.abc import Iterable

from src.modules.channels.adapters.shopee import INCOME
from src.modules.settlement_inbox.parsers.base import (
    ParsedSettlement,
    Sheet,
    SheetRow,
    parse_payouts,
)

REPORT = INCOME
FEE_COLUMNS: dict[str, str] = dict(REPORT.fee_columns)
KNOWN_COLUMNS: frozenset[str] = REPORT.known_columns


def parse(
    sheet: Sheet, rows: Iterable[SheetRow], channel_account_id: uuid.UUID
) -> list[ParsedSettlement]:
    return parse_payouts(REPORT, sheet, rows, channel_account_id)
