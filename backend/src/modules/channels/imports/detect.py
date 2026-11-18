"""平台報表的辨識與賣場的決定（細部設計 §5.4「檔案辨識」）。

- `detect_file(file_name, data)`：讀檔（檔案匯入框架的 `reader.read_table`，編碼判斷與副檔名規則
  相同）、以框架的 `find_header_row` 找表頭列，再問每個轉接器的 `detect`（必要欄名全部出現才算）。
  只看表頭，不解析資料列；使用者不必先選平台。
- `resolve_account(ctx, adapter_kind, given, rows_preview)`：這份報表是哪個通路帳號的。
  - 給了 id：不屬於本公司或種類不符 → 404 `record_missing`（不透露是否存在）；封存的帳號照樣回傳，
    預檢時每張訂單是 `record_archived` 的錯誤；
  - 沒給：該種類唯一未封存的帳號；有多個時以檔案中的賣場編號（`rows_preview`，報表有賣場編號欄
    時才有值）**完全相等**比對 `external_shop_id`；
  - 仍無法決定 → 409 `channel_account_required`，`detail = {"kind", "accounts": [{id,
    display_name}]}`，訊息「這份{平台}報表是哪個賣場的？請選擇」。
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.channels.adapters.base import FileKind, all_adapters
from src.modules.channels.connections import load_account, record_missing
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.channels import KIND_LABELS
from src.platform.context import CommandContext
from src.platform.fileimport import reader
from src.platform.fileimport.header import HEADER_SCAN_ROWS, find_header_row

# 每份平台訂單報表的資料列上限（與匯入種類的 `max_rows` 相同）
MAX_ROWS = 100000
# 平台報表接受的副檔名（與檔案匯入框架的預設相同）
EXTENSIONS = reader.DEFAULT_EXTENSIONS


@dataclass
class DetectResult:
    candidates: list[FileKind]
    headers: list[str]
    header_row: int


def file_kind_of(import_kind: str) -> FileKind | None:
    """匯入種類名稱 → 登記中的轉接器報表；沒有時 None。"""
    return next(
        (
            fk
            for adapter in all_adapters()
            for fk in adapter.file_kinds()
            if fk.import_kind == import_kind
        ),
        None,
    )


def detect_table(table: reader.Table, file_name: str, only: FileKind | None = None) -> DetectResult:
    """已讀好的表格 → 辨識結果。給了 `only`（使用者選定的報表，裁定 T9-M3）時只問那個轉接器，
    而且只有辨識出同一種報表才算候選。"""
    header_row = find_header_row(table.rows)
    headers = list(table.rows[header_row]) if header_row < len(table.rows) else []
    adapters = all_adapters()
    if only is not None:
        adapters = [a for a in adapters if a.kind == only.adapter_kind]
    candidates = [
        found
        for adapter in adapters
        if (found := adapter.detect(headers, file_name)) and (only is None or found == only)
    ]
    return DetectResult(candidates, headers, header_row)


def read_report(data: bytes, file_name: str) -> reader.Table:
    """讀出平台報表；非空白列超過 `MAX_ROWS + HEADER_SCAN_ROWS` 時讀到一半就 422
    `payload_invalid`（與框架上傳的上限相同）。"""
    return reader.read_table(
        data, file_name, max_rows=MAX_ROWS + HEADER_SCAN_ROWS, extensions=EXTENSIONS
    )


def detect_file(file_name: str, data: bytes) -> DetectResult:
    return detect_table(read_report(data, file_name), file_name)


def _accounts(ctx: CommandContext, kind: str) -> list[ChannelAccountRow]:
    return list(
        ctx.db.execute(
            select(ChannelAccountRow)
            .where(
                ChannelAccountRow.company_id == ctx.require_workspace().id,
                ChannelAccountRow.kind == kind,
                ChannelAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
            )
            .order_by(ChannelAccountRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )


def resolve_account(
    ctx: CommandContext,
    adapter_kind: str,
    given: uuid.UUID | str | None,
    rows_preview: Sequence[str],
) -> uuid.UUID:
    company_id = ctx.require_workspace().id
    if given is not None:
        account = load_account(ctx.db, company_id, given)
        if account.kind != adapter_kind:
            raise record_missing()
        return account.id
    accounts = _accounts(ctx, adapter_kind)
    if len(accounts) == 1:
        return accounts[0].id
    shops = {s.strip() for s in rows_preview if s and s.strip()}
    if accounts and len(shops) == 1:
        (shop,) = shops
        matched = [a for a in accounts if a.external_shop_id == shop]
        if len(matched) == 1:
            return matched[0].id
    platform = platform_name(adapter_kind, KIND_LABELS.get(adapter_kind))
    message = (
        f"這份{platform}報表是哪個賣場的？請選擇"
        if accounts
        else f"還沒有{platform}的通路帳號。請先到通路頁新增賣場，再上傳這份報表"
    )
    raise Problem(
        409,
        "channel_account_required",
        message,
        detail={
            "kind": adapter_kind,
            "accounts": [{"id": str(a.id), "display_name": a.display_name} for a in accounts],
        },
    )
