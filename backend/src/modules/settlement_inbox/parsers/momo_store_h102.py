"""mo店+ H102 扣款明細表 → `kind="payout"` 的撥款資料，每列都是 `adjustment`（細部設計 §5.16）。
欄名寫在 mo店+ 轉接器（`channels.adapters.momo_store.H102`，待樣本校正）。

- 每列：訂單金額 0、費用「扣款金額」（`FEE_COLUMNS` 宣告為 `other`：扣款名稱由 momo 決定、種類
  很多，不比對文字），淨額是負的扣款金額；`detail = {"欄位": <扣款名稱>}`，子專案 3 的畫面照登並
  標「請確認」。
- 依（扣款單號, 扣款日期）分成多份；沒有扣款單號時 `file:<sha256>:<扣款日期>`。
"""

import uuid
from collections.abc import Iterable
from typing import Any

from src.modules.channels.adapters.momo_store import H102
from src.modules.channels.unified import RowError
from src.modules.erp.accounting.recon.api import PayoutLineIn, PayoutStatementIn
from src.modules.settlement_inbox.parsers.base import (
    ParsedSettlement,
    Sheet,
    SheetRow,
    day,
    fees_of,
    group_statements,
    optional,
    statement_key,
    text,
)

REPORT = H102
FEE_COLUMNS: dict[str, str] = dict(REPORT.fee_columns)
KNOWN_COLUMNS: frozenset[str] = REPORT.known_columns


def parse(
    sheet: Sheet, rows: Iterable[SheetRow], channel_account_id: uuid.UUID
) -> list[ParsedSettlement]:
    def line_of(row: SheetRow) -> PayoutLineIn:
        name = text(row, "deduction_name")
        fees, detail = fees_of(REPORT, sheet, row, other_name=lambda _column: name)
        return PayoutLineIn(
            line_seq=row.row_no,
            line_kind="adjustment",
            gross=0,
            fees=fees,
            net=-sum(f.amount for f in fees),
            channel_order_no=None,
            detail=detail,
        )

    def group_of(row: SheetRow) -> tuple[Any, ...]:
        payout_date = day(row, "payout_date")
        if payout_date is None:
            raise RowError(row.row_no, "payout_date", "payout_date_missing", {"row_no": row.row_no})
        return (optional(row, "payout_id"), payout_date)

    def build(
        group: tuple[Any, ...], lines: list[PayoutLineIn], _rows: list[SheetRow]
    ) -> PayoutStatementIn:
        payout_id, payout_date = group
        return PayoutStatementIn(
            channel_account_id=channel_account_id,
            kind="payout",
            statement_key=statement_key(payout_id, sheet.file_sha256, payout_date),
            period_from=payout_date,
            period_to=payout_date,
            net_amount=sum(line.net for line in lines),
            lines=lines,
            payout_date=payout_date,
            source="file",
            source_ref=sheet.source_ref,
        )

    return group_statements(rows, line_of, group_of, build)
