"""mo店+ H101 對帳明細表 → `kind="monthly_settlement"` 的撥款資料（細部設計 §5.16、子專案 4 §5.8）。
欄名寫在 mo店+ 轉接器（`channels.adapters.momo_store.H101`）。

- 每列：訂單金額 `gross` ＝「商品貨款」＋「代收運費」（公告的 A＋B），費用「代扣運費」C
  （`shipping_fee`）與「手續費」D（`commission`），淨額「入帳金額」E（E＝A＋B－C－D，所以
  `gross − Σfees = net`）。
- 依（對帳單號, 對帳起日, 對帳迄日, 入帳日）分成多份；`statement_key` 有對帳單號用它，否則
  `file:<sha256>:<入帳日或對帳迄日>`。
- `invoice_split` 三項（子專案 3 據此產生開給 momo 的彙總發票請求，點數折抵由 momo 加值中心
  開立）：「代收金額」欄是消費者付的全部（含 mo 點／mo 幣折抵與抵用券），所以
  `[代收金額 − mo幣折抵 − 抵用券（system）, mo幣折抵（platform_value_center）, 抵用券（system）]`，
  三項合計等於「代收金額」欄的合計。這個語意待樣本校正。
"""

import uuid
from collections.abc import Iterable
from typing import Any

from src.modules.channels.adapters.momo_store import H101
from src.modules.channels.unified import RowError
from src.modules.erp.accounting.recon.api import InvoiceSplitIn, PayoutLineIn, PayoutStatementIn
from src.modules.settlement_inbox.parsers.base import (
    ParsedSettlement,
    Sheet,
    SheetRow,
    amount,
    day,
    fees_of,
    group_statements,
    line_kind,
    optional,
    statement_key,
)

REPORT = H101
FEE_COLUMNS: dict[str, str] = dict(REPORT.fee_columns)
KNOWN_COLUMNS: frozenset[str] = REPORT.known_columns
COLLECTED_LABEL = "代收金額"
POINTS_LABEL = "mo 點／mo 幣折抵"
COUPON_LABEL = "抵用券"


def parse(
    sheet: Sheet, rows: Iterable[SheetRow], channel_account_id: uuid.UUID
) -> list[ParsedSettlement]:
    splits: dict[int, tuple[int, int, int]] = {}

    def line_of(row: SheetRow) -> PayoutLineIn:
        order_no = optional(row, "order_id")
        gross = amount(REPORT, row, "goods") + amount(REPORT, row, "shipping_collected")
        fees, detail = fees_of(REPORT, sheet, row)
        splits[row.row_no] = (
            amount(REPORT, row, "collected"),
            amount(REPORT, row, "points"),
            amount(REPORT, row, "coupon"),
        )
        return PayoutLineIn(
            line_seq=row.row_no,
            line_kind=line_kind(order_no, gross),  # type: ignore[arg-type]
            gross=gross,
            fees=fees,
            net=amount(REPORT, row, "net"),
            channel_order_no=order_no,
            detail=detail,
        )

    def group_of(row: SheetRow) -> tuple[Any, ...]:
        start, end = day(row, "period_from"), day(row, "period_to")
        if start is None or end is None or end < start:
            raise RowError(row.row_no, "period_to", "period_invalid", {"row_no": row.row_no})
        return (optional(row, "payout_id"), start, end, day(row, "payout_date"))

    def build(
        group: tuple[Any, ...], lines: list[PayoutLineIn], group_rows: list[SheetRow]
    ) -> PayoutStatementIn:
        payout_id, start, end, payout_date = group
        collected = sum(splits[r.row_no][0] for r in group_rows)
        points = sum(splits[r.row_no][1] for r in group_rows)
        coupon = sum(splits[r.row_no][2] for r in group_rows)
        return PayoutStatementIn(
            channel_account_id=channel_account_id,
            kind="monthly_settlement",
            statement_key=statement_key(payout_id, sheet.file_sha256, payout_date or end),
            period_from=start,
            period_to=end,
            net_amount=sum(line.net for line in lines),
            lines=lines,
            payout_date=payout_date,
            invoice_split=[
                InvoiceSplitIn(COLLECTED_LABEL, collected - points - coupon, "system"),
                InvoiceSplitIn(POINTS_LABEL, points, "platform_value_center"),
                InvoiceSplitIn(COUPON_LABEL, coupon, "system"),
            ],
            source="file",
            source_ref=sheet.source_ref,
        )

    return group_statements(rows, line_of, group_of, build)
