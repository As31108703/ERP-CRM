"""撥款報表解析的共同機制（細部設計 §5.16）。這裡沒有任何平台的欄名：報表格式
（`channels.adapters.settlement_report.SettlementReport`）寫在各平台的轉接器，每個解析器模組以
`REPORT` 指到它，並宣告 `FEE_COLUMNS`（費用欄名 → `fee_kind`）與 `KNOWN_COLUMNS`。

- `ParsedSettlement(statement, error, row_nos)`：一份撥款資料（`statement`）與它的列號，或一列的
  錯誤（`error`，`row_nos` 只有那一列；那一列不會算進任何撥款資料）。
- `statement_key(payout_id, file_sha256, payout_date)`：有撥款編號用它，否則
  `file:<檔案 sha256>:<撥款日>`（同一份檔案重傳得到同一個鍵，子專案 3 判斷「未變更」）。
- 金額一律整數元（`unified.parse_amount`，有小數是 `amount_not_integer`，不自行四捨五入）。
  `FeeIn.amount` 正數＝平台扣商家、負數＝平台補給商家（`credit_columns` 的欄取負數）；值為 0
  的費用欄不產生 `FeeIn`。
- 檔案中不在 `KNOWN_COLUMNS` 的欄（`other_columns`）：某一列的值是數字而且不是 0 時，以
  `FeeIn("other", 值)` 計入該列，`detail = {"欄位": 欄名}`（多欄時以「、」連接），預檢提示
  `other_notice(欄名)`。
- 每列的 `line_kind`：有訂單編號且訂單金額是負數（退款）→ `refund`、有訂單編號 → `order`、
  沒有 → `adjustment`（退款以負數金額判斷，待樣本校正）。
- `line_seq` 是檔案中的列號，所以子專案 3 回報的 `mismatched_lines` 就是列號。
- 錯誤的參數只有列號、欄名與金額原值（不帶個資）。
"""

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from src.modules.channels.adapters.settlement_report import SettlementReport, fee_key
from src.modules.channels.unified import RowError, parse_amount
from src.modules.erp.accounting.recon.api import FeeIn, PayoutLineIn, PayoutStatementIn
from src.platform.fileimport.header import normalize_header
from src.platform.fileimport.values import parse_number

FILE_KEY_PREFIX = "file:"
RAW_NAME_KEY = "欄位"
# 子專案 3 的金額上限（超過的「數字」視為編號之類的文字，不當成費用）
AMOUNT_MAX = 10**12
NOTICE = "平台報表多了一欄『{name}』，已先歸到『其他費用』，請確認"


@dataclass
class ParsedSettlement:
    statement: PayoutStatementIn | None
    error: RowError | None
    row_nos: list[int]


@dataclass(frozen=True)
class Sheet:
    """一份上傳檔：表頭、檔案匯入框架的欄位對應（欄位鍵 → 欄序）、檔案 sha256、來源參照。"""

    headers: list[str]
    mapping: Mapping[str, int]
    file_sha256: str
    source_ref: str | None = None


@dataclass(frozen=True)
class SheetRow:
    """一列：列號、框架正規化後的值（欄位鍵 → 值；日期是 date 或 ISO 字串）、原始儲存格。"""

    row_no: int
    values: Mapping[str, Any]
    raw: list[str]


def statement_key(payout_id: str | None, file_sha256: str, payout_date: date) -> str:
    if payout_id is not None and payout_id.strip():
        return payout_id.strip()
    return f"{FILE_KEY_PREFIX}{file_sha256}:{payout_date.isoformat()}"


def key_from_file(key: str) -> bool:
    return key.startswith(FILE_KEY_PREFIX)


def other_notice(name: str) -> str:
    return NOTICE.format(name=name)


# --- 欄位值 -------------------------------------------------------------------------------------


def text(row: SheetRow, key: str) -> str:
    value = row.values.get(key)
    return value.strip() if isinstance(value, str) else ""


def optional(row: SheetRow, key: str) -> str | None:
    return text(row, key) or None


def day(row: SheetRow, key: str) -> date | None:
    value = row.values.get(key)
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        return date.fromisoformat(value)
    return None


def amount(report: SettlementReport, row: SheetRow, key: str) -> int:
    """整數元；空白是 0。`key` 是欄位鍵（非費用欄）或 `fee:<欄名>`。"""
    value = text(row, key)
    if not value:
        return 0
    try:
        return parse_amount(value, row_no=row.row_no, field=key)
    except RowError as exc:
        label = report.columns.get(key) or key.removeprefix("fee:")
        exc.params = {**exc.params, "row_no": row.row_no, "field_label": label}
        raise


def _is_amount(cell: str) -> bool:
    """未知欄的一格是不是費用：是數字、不是 0、不超過金額上限（超過的多半是編號）。"""
    value = parse_number(cell) if cell.strip() else None
    return value is not None and value != 0 and abs(value) <= AMOUNT_MAX


def other_columns(report: SettlementReport, sheet: Sheet) -> list[tuple[int, str]]:
    """檔案中不在 `KNOWN_COLUMNS`、也沒有對應到欄位的欄：(欄序, 欄名)。"""
    known = report.known_columns
    used = set(sheet.mapping.values())
    return [
        (i, h.strip())
        for i, h in enumerate(sheet.headers)
        if h.strip() and i not in used and normalize_header(h) not in known
    ]


def other_fee_names(report: SettlementReport, sheet: Sheet, rows: Iterable[SheetRow]) -> list[str]:
    """有任何一列是非 0 數字的未知欄名（依欄序）。"""
    columns = other_columns(report, sheet)
    rows = list(rows)
    return [
        name for i, name in columns if any(i < len(r.raw) and _is_amount(r.raw[i]) for r in rows)
    ]


def fees_of(
    report: SettlementReport,
    sheet: Sheet,
    row: SheetRow,
    *,
    other_name: Callable[[str], str] | None = None,
) -> tuple[list[FeeIn], dict[str, Any]]:
    """這一列的費用與 detail。報表宣告的費用欄依宣告順序，接著是未知欄（`other`）。
    `other_name(欄名)` 改變報表宣告為 `other` 的欄在 detail 裡的名稱（例如 H102 用扣款名稱）。"""
    fees: list[FeeIn] = []
    names: list[str] = []
    for column, fee_kind in report.fee_columns.items():
        value = amount(report, row, fee_key(column))
        if value == 0:
            continue
        fees.append(FeeIn(fee_kind, -value if column in report.credit_columns else value))
        if fee_kind == "other":
            names.append(other_name(column) if other_name is not None else column)
    for i, column in other_columns(report, sheet):
        cell = row.raw[i] if i < len(row.raw) else ""
        if not _is_amount(cell):
            continue
        try:
            value = parse_amount(cell, row_no=row.row_no, field=column)
        except RowError as exc:
            exc.params = {**exc.params, "row_no": row.row_no, "field_label": column}
            raise
        fees.append(FeeIn("other", value))
        names.append(column)
    detail = {RAW_NAME_KEY: "、".join(names)} if names else {}
    return fees, detail


def line_kind(order_no: str | None, gross: int) -> str:
    if order_no:
        return "refund" if gross < 0 else "order"
    return "adjustment"


def net_matches(line: PayoutLineIn) -> bool:
    return line.gross - sum(f.amount for f in line.fees) == line.net


# --- 一般的撥款報表：一列一筆款項，依（撥款編號, 撥款日）分成多份撥款 ---------------------


def _payout_line(report: SettlementReport, sheet: Sheet, row: SheetRow) -> PayoutLineIn:
    order_no = optional(row, "order_id")
    gross = amount(report, row, "gross")
    fees, detail = fees_of(report, sheet, row)
    return PayoutLineIn(
        line_seq=row.row_no,
        line_kind=line_kind(order_no, gross),  # type: ignore[arg-type]
        gross=gross,
        fees=fees,
        net=amount(report, row, "net"),
        channel_order_no=order_no,
        detail=detail,
    )


def group_statements(
    rows: Iterable[SheetRow],
    line_of: Callable[[SheetRow], PayoutLineIn],
    group_of: Callable[[SheetRow], tuple[Any, ...]],
    build: Callable[[tuple[Any, ...], list[PayoutLineIn], list[SheetRow]], PayoutStatementIn],
) -> list[ParsedSettlement]:
    """逐列解析（壞的列各自成為錯誤），其餘依 `group_of` 分組（保留第一次出現的順序）後以
    `build` 組成撥款資料。錯誤在前、撥款資料在後。"""
    errors: list[ParsedSettlement] = []
    groups: dict[tuple[Any, ...], list[tuple[SheetRow, PayoutLineIn]]] = {}
    for row in rows:
        try:
            line = line_of(row)
            group = group_of(row)
        except RowError as exc:
            errors.append(ParsedSettlement(None, exc, [row.row_no]))
            continue
        groups.setdefault(group, []).append((row, line))
    out = list(errors)
    for group, items in groups.items():
        lines = [line for _row, line in items]
        group_rows = [row for row, _line in items]
        out.append(
            ParsedSettlement(build(group, lines, group_rows), None, [r.row_no for r in group_rows])
        )
    return out


def parse_payouts(
    report: SettlementReport,
    sheet: Sheet,
    rows: Iterable[SheetRow],
    channel_account_id: uuid.UUID,
) -> list[ParsedSettlement]:
    """`kind="payout"` 的撥款報表（欄位鍵 `payout_id`、`payout_date`、`order_id`、`gross`、
    `net`）：依（撥款編號, 撥款日）分成多份撥款資料，期間是撥款日當天。"""

    def group_of(row: SheetRow) -> tuple[Any, ...]:
        payout_date = day(row, "payout_date")
        if payout_date is None:  # 框架已檢查必填，這裡只防萬一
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

    return group_statements(rows, lambda r: _payout_line(report, sheet, r), group_of, build)
