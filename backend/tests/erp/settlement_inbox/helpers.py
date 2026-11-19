"""撥款報表測試的輔助：不經資料庫，把一份檔案照檔案匯入框架的規則（表頭完全相符對上欄位、日期欄
以框架的 `parse_date` 解析）轉成解析器的輸入，再交給解析器。"""

import hashlib
import uuid
from dataclasses import asdict
from datetime import date
from typing import Any

from src.modules.channels.adapters.base import find_adapter
from src.modules.channels.imports.detect import detect_table
from src.modules.settlement_inbox.parsers import PARSERS
from src.modules.settlement_inbox.parsers.base import (
    ParsedSettlement,
    ParseOutcome,
    Sheet,
    SheetRow,
)
from src.platform.fileimport import reader
from src.platform.fileimport.header import normalize_header
from src.platform.fileimport.values import parse_date
from tests.erp.channels.helpers import ChnUser
from tests.erp.settlement_inbox import fixture_builder as fb

ACCOUNT = uuid.UUID("00000000-0000-0000-0000-000000000014")


def sheet_of(data: bytes, file_name: str) -> tuple[str, Sheet, list[SheetRow]]:
    """檔案 → （匯入種類, Sheet, 列）。辨識必須恰好一個撥款報表。"""
    table = reader.read_table(data, file_name)
    found = detect_table(table, file_name)
    assert len(found.candidates) == 1, found.candidates
    (fk,) = found.candidates
    assert fk.kind == "settlement"
    adapter = find_adapter(fk.adapter_kind)
    assert adapter is not None
    fields = adapter.fields(fk)
    index = {normalize_header(h): i for i, h in enumerate(found.headers)}
    mapping = {
        f.key: index[normalize_header(f.label)]
        for f in fields
        if normalize_header(f.label) in index
    }
    rows: list[SheetRow] = []
    for i, raw in enumerate(table.rows):
        if i <= found.header_row or not any(raw):
            continue
        values: dict[str, Any] = {}
        for f in fields:
            col = mapping.get(f.key)
            text = raw[col].strip() if col is not None and col < len(raw) else ""
            if f.type == "date":
                values[f.key] = (
                    parse_date(text, serial=col in table.numeric_cols(i)) if text else None
                )
            else:
                values[f.key] = text or None
        rows.append(SheetRow(i + 1, values, raw))
    sha = hashlib.sha256(data).hexdigest()
    return fk.import_kind, Sheet(list(found.headers), mapping, sha), rows


def outcome_of(data: bytes, file_name: str) -> ParseOutcome:
    kind, sheet, rows = sheet_of(data, file_name)
    return PARSERS[kind].parse(sheet, rows, ACCOUNT)  # type: ignore[no-any-return]


def parse_bytes(data: bytes, file_name: str) -> tuple[list[ParsedSettlement], Sheet, str]:
    kind, sheet, rows = sheet_of(data, file_name)
    return PARSERS[kind].parse(sheet, rows, ACCOUNT).settlements, sheet, kind


def parse_fixture(kind: str) -> tuple[list[ParsedSettlement], Sheet]:
    path = fb.report_path(kind)
    parsed, sheet, _k = parse_bytes(path.read_bytes(), path.name)
    return parsed, sheet


def statement_json(parsed: ParsedSettlement) -> dict[str, Any]:
    """撥款資料 → 期望 JSON 的形狀（不含通路帳號、來源與版本）。"""
    assert parsed.statement is not None, parsed.error
    data = asdict(parsed.statement)
    for key in ("channel_account_id", "source", "source_ref", "schema"):
        data.pop(key)
    for key in ("period_from", "period_to", "payout_date"):
        value = data[key]
        data[key] = value.isoformat() if isinstance(value, date) else value
    return data


def expected_with_sha(kind: str, sha: str) -> list[dict[str, Any]]:
    out = fb.expected_of(kind)
    for stmt in out:
        stmt["statement_key"] = stmt["statement_key"].replace(fb.SHA, sha)
    return out


def xlsx(rows: list[list[str]]) -> bytes:
    return fb.xlsx_bytes(rows)


# --- HTTP ---------------------------------------------------------------------------------------

INBOX = "/api/v1/settlement-inbox/imports"


class PayUser(ChnUser):
    """正式模式的使用者，加上撥款報表的上傳、摘要與確認。"""

    def upload_settlement(
        self, data: bytes, file_name: str, channel_account_id: str | None = None, **body: Any
    ) -> Any:
        import base64

        payload: dict[str, Any] = {
            "file_name": file_name,
            "content_base64": base64.b64encode(data).decode("ascii"),
            **body,
        }
        if channel_account_id is not None:
            payload["channel_account_id"] = channel_account_id
        return self.post(INBOX, payload)

    def settlement_summary(self, batch_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{INBOX}/{batch_id}/summary"))

    def batch(self, batch_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"/api/v1/imports/batches/{batch_id}"))
