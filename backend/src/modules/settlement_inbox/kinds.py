"""平台撥款報表的匯入種類（細部設計 §5.16；沿用子專案 2 的檔案匯入框架）。

每個轉接器的每個 `FileKind(kind="settlement")` 登記一個 `ImportKind`：
`kind=f"payout_{adapter}_{report}"`（就是 `FileKind.import_kind`）、模組 `settlement_inbox`、
`recon:write`（讀寫同一個權限，與子專案 3 的對帳相同）、`max_rows=100000`，欄位是轉接器的
`fields(file_kind)`，解析器是 `parsers.PARSERS[import_kind]`。上傳參數 `{channel_account_id}`：
不屬於本公司或種類不符 404 `record_missing`。

**預檢**（只讀）：解析器把列組成撥款資料。解析得了的列是 `ok`；`gross − Σfees != net` 的列是
`warning`／`net_mismatch`（仍可匯入，子專案 3 在比對時列為「金額不同」）；沒有撥款編號的撥款，
同一個通路帳號同一個撥款日已經有另一份以檔案為鍵的撥款資料時 `warning`／`possible_duplicate`
（裁定 T14 I-2，標在那份撥款的一列）；一份撥款超過子專案 3 的 `recon.api.LINES_MAX` 時它的每一列
`error`／`statement_too_large`（I-3）；解析不了的列 `error`（`RowError` 的代碼，要略過才能確認，
略過的列不算進撥款資料）。批次提示：歸到 `other` 的未知欄「已先歸到『其他費用』」，其他有數字的
未知欄「沒有算進費用」（I-1，規則見 `parsers.base.decide_other`）。預檢依檔案內容與子專案 3 的
現況而定。

**確認**（`commit`，在確認命令的交易內）：以沒有略過、沒有錯誤的列重組撥款資料，對每一份呼叫
`recon.api.ingest_payout_statement(ctx, stmt)`，結果寫一列 `settlement_import`
（`results = [{statement_key, status, statement_id, mismatched_lines}]`），也放在批次的 `result`。

**摘要**（`summary_out`）：`GET /api/v1/settlement-inbox/imports/{batch_id}/summary`，見 `router`。
"""

import uuid
from collections.abc import Callable
from dataclasses import replace
from types import ModuleType
from typing import Any

from sqlmodel import col, select

from src.core.problem import Problem
from src.modules.channels.adapters.base import ChannelAdapter, FileKind, all_adapters
from src.modules.channels.connections import load_account, record_missing
from src.modules.channels.imports.detect import MAX_ROWS
from src.modules.erp.accounting.recon import api as recon_api
from src.modules.erp.accounting.recon.api import (
    PayoutStatementIn,
    file_keyed_statements,
    ingest_payout_statement,
    payout_status,
)
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.settlement_inbox.entity import SettlementImportRow
from src.modules.settlement_inbox.parsers import PARSERS
from src.modules.settlement_inbox.parsers.base import (
    ParseOutcome,
    Sheet,
    SheetRow,
    key_from_file,
    net_matches,
)
from src.platform.context import CommandContext
from src.platform.fileimport import service
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    ImportKind,
    NormalizedRow,
    RowResult,
    get_kind,
    register_kind,
)

MODULE = "settlement_inbox"
PERMISSION = "recon:write"
KIND_PREFIX = "payout_"
NET_MISMATCH = "net_mismatch"
POSSIBLE_DUPLICATE = "possible_duplicate"
TOO_LARGE = "statement_too_large"
KEY_NOTE = "這份報表沒有撥款編號，系統用檔案內容與撥款日辨認，同一份檔案重傳不會重複"
KIND_COUNT = {"payout": "撥款 {n} 次", "monthly_settlement": "月結對帳單 {n} 份"}
# 預檢時每份撥款資料的狀態（子專案 3 `payout_status`）與確認結果（`ingest_payout_statement`）
STATUS_LABELS: dict[str, str] = {
    "new": "新的撥款",
    "unchanged": "已經匯入過，沒有變動",
    "new_version": "平台更新過，會成為新版本",
}
RESULT_LABELS: dict[str, str] = {
    "created": "已匯入",
    "unchanged": "已經匯入過，沒有變動",
    "new_version": "已匯入為新版本",
}
DUPLICATE_LABEL = "這個撥款日已經從另一份檔案匯入過撥款資料，請確認不是同一次撥款"

MESSAGES: dict[str, str] = {
    NET_MISMATCH: (
        "第 {row_no} 列：訂單金額 {gross} 元扣掉費用 {fees} 元是 {expected} 元，與淨額 {net} 元"
        "差 {diff} 元。仍會匯入，對帳時會列為「金額不同」"
    ),
    "amount_invalid": "第 {row_no} 列的「{field_label}」不是金額，看到的是「{value}」",
    "amount_not_integer": (
        "第 {row_no} 列的「{field_label}」是 {value}，平台撥款金額應該是整數元。"
        "請確認下載的是平台後台的撥款報表、而且沒有改過內容"
    ),
    "period_invalid": "第 {row_no} 列的對帳期間不正確（迄日早於起日或沒有填）",
    "payout_date_missing": "第 {row_no} 列沒有撥款日",
    POSSIBLE_DUPLICATE: (
        "第 {row_no} 列所屬的撥款（{when}）：這個撥款日已經從另一份檔案匯入過撥款資料"
        "（{first_at}），請確認不是同一次撥款。這份報表沒有撥款編號，系統分不出來"
    ),
    TOO_LARGE: (
        "第 {row_no} 列所屬的撥款（{when}）有 {lines} 筆，超過一份撥款資料最多 {max} 筆的上限，"
        "請在平台後台縮小匯出範圍後再上傳"
    ),
}


def import_kind_prefix(adapter_kind: str) -> str:
    return f"{KIND_PREFIX}{adapter_kind}_"


def _sheet(batch: ImpBatchRow) -> Sheet:
    return Sheet(
        headers=list(batch.headers),
        mapping=dict(batch.mapping),
        file_sha256=batch.file_sha256,
        source_ref=f"settlement_import:{batch.id}",
    )


def _account_id(batch: ImpBatchRow) -> uuid.UUID:
    return uuid.UUID(str(batch.params["channel_account_id"]))


def parse_rows(k: ImportKind, batch: ImpBatchRow, rows: list[SheetRow]) -> ParseOutcome:
    parser = PARSERS[k.kind]
    return parser.parse(_sheet(batch), rows, _account_id(batch))  # type: ignore[no-any-return]


def _stored(rows: list[ImpRowRow]) -> list[SheetRow]:
    return [SheetRow(r.row_no, dict(r.values or {}), list(r.raw)) for r in rows]


def mismatched(stmt: PayoutStatementIn) -> list[int]:
    return [line.line_seq for line in stmt.lines if not net_matches(line)]


def _when(stmt: PayoutStatementIn) -> str:
    day = stmt.payout_date or stmt.period_to
    return day.isoformat()


def duplicates(
    ctx: CommandContext, company_id: uuid.UUID, stmt: PayoutStatementIn
) -> list[recon_api.FileKeyedStatement]:
    """裁定 T14 I-2：沒有撥款編號的這份撥款，同一個通路帳號同一個撥款日已經有另一份以檔案為鍵
    的撥款資料（例如期間重疊的兩次匯出）。"""
    if not key_from_file(stmt.statement_key) or stmt.payout_date is None:
        return []
    found = file_keyed_statements(ctx.db, company_id, stmt.channel_account_id, stmt.payout_date)
    return [f for f in found if f.statement_key != stmt.statement_key]


def _precheck(
    k: ImportKind,
) -> Callable[[CommandContext, ImpBatchRow, list[NormalizedRow]], list[RowResult]]:
    def precheck(
        ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
    ) -> list[RowResult]:
        company_id = ctx.require_workspace().id
        sheet_rows = [SheetRow(r.row_no, r.values, r.raw) for r in rows]
        out: dict[int, RowResult] = {}
        for parsed in parse_rows(k, batch, sheet_rows).settlements:
            if parsed.error is not None:
                err = parsed.error
                params = {"row_no": err.row_no, "field": err.field, **err.params}
                out[parsed.row_nos[0]] = RowResult(parsed.row_nos[0], "error", err.code, params)
                continue
            stmt = parsed.statement
            assert stmt is not None
            if len(stmt.lines) > recon_api.LINES_MAX:
                # 子專案 3 一份撥款資料的上限：確認一定失敗，預檢就擋（裁定 T14 I-3）
                for row_no in parsed.row_nos:
                    params = {
                        "row_no": row_no,
                        "when": _when(stmt),
                        "lines": len(stmt.lines),
                        "max": recon_api.LINES_MAX,
                    }
                    out[row_no] = RowResult(row_no, "error", TOO_LARGE, params)
                continue
            for line in stmt.lines:
                if net_matches(line):
                    continue
                fees = sum(f.amount for f in line.fees)
                params = {
                    "row_no": line.line_seq,
                    "gross": line.gross,
                    "fees": fees,
                    "expected": line.gross - fees,
                    "net": line.net,
                    "diff": line.net - (line.gross - fees),
                }
                out[line.line_seq] = RowResult(line.line_seq, "warning", NET_MISMATCH, params)
            prior = duplicates(ctx, company_id, stmt)
            if prior:
                # 標在這份撥款第一個還沒有提示的列（都有時標第一列）
                row_no = next((n for n in parsed.row_nos if n not in out), parsed.row_nos[0])
                params = {
                    "row_no": row_no,
                    "when": _when(stmt),
                    "first_at": prior[0].created_at.date().isoformat(),
                }
                out[row_no] = RowResult(row_no, "warning", POSSIBLE_DUPLICATE, params)
        return [out[n] for n in sorted(out)]

    return precheck


def _active(rows: list[ImpRowRow]) -> list[ImpRowRow]:
    return [r for r in rows if not r.skipped and r.level not in (None, "error")]


def _notices(
    k: ImportKind,
) -> Callable[[CommandContext, ImpBatchRow, list[ImpRowRow]], list[str]]:
    def notices(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> list[str]:
        return parse_rows(k, batch, _stored(_active(rows))).notices()

    return notices


def _statements(outcome: ParseOutcome, k: ImportKind) -> list[PayoutStatementIn]:
    out: list[PayoutStatementIn] = []
    for parsed in outcome.settlements:
        if parsed.error is not None:
            # 確認只拿到沒有錯誤的列，預檢與確認用同一份解析，這裡不會發生
            raise RuntimeError(f"撥款報表 {k.kind} 的確認拿到解析不了的列")
        assert parsed.statement is not None
        out.append(parsed.statement)
    return out


def _commit(
    k: ImportKind,
) -> Callable[[CommandContext, ImpBatchRow, list[ImpRowRow]], CommitResult]:
    def commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
        company_id = ctx.require_workspace().id
        account = load_account(ctx.db, company_id, batch.params.get("channel_account_id"))
        results: list[dict[str, Any]] = []
        # 任何一份失敗（Problem）時整個確認命令回滾，批次維持未確認
        for stmt in _statements(parse_rows(k, batch, _stored(rows)), k):
            outcome = ingest_payout_statement(ctx, stmt)
            results.append(
                {
                    "statement_key": stmt.statement_key,
                    "kind": stmt.kind,
                    "status": outcome.status,
                    "statement_id": str(outcome.statement_id),
                    "mismatched_lines": list(outcome.mismatched_lines),
                }
            )
        ctx.db.add(
            SettlementImportRow(
                batch_id=batch.id,
                workspace_id=company_id,
                channel_account_id=account.id,
                results=results,
                created_at=ctx.now,
            )
        )
        ctx.db.flush()
        return CommitResult(str(batch.id), {"results": results})

    return commit


def _params(adapter_kind: str) -> Callable[[CommandContext, dict[str, Any]], dict[str, Any]]:
    def params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
        if set(body) != {"channel_account_id"} or not isinstance(body["channel_account_id"], str):
            raise Problem(422, "payload_invalid", "請指定這份報表是哪個通路帳號的")
        account = load_account(ctx.db, ctx.require_workspace().id, body["channel_account_id"])
        if account.kind != adapter_kind:
            raise record_missing()
        return {"channel_account_id": str(account.id)}

    return params


def register_settlements(adapter: ChannelAdapter) -> None:
    """登記轉接器的撥款報表（同名重複登記時取代）。每種撥款報表都要有解析器。"""
    for fk in adapter.file_kinds():
        if fk.kind != "settlement":
            continue
        parser: ModuleType | None = PARSERS.get(fk.import_kind)
        if (
            parser is None
            or parser.REPORT.file_kind != fk
            or not fk.import_kind.startswith(import_kind_prefix(adapter.kind))
        ):
            raise ValueError(f"通路 {adapter.kind} 的撥款報表 {fk.import_kind} 沒有對應的解析器")
        k = ImportKind(
            kind=fk.import_kind,
            module=MODULE,
            permission=PERMISSION,
            read_permission=PERMISSION,
            label=fk.label,
            fields=adapter.fields(fk),
            max_rows=MAX_ROWS,
            params=_params(adapter.kind),
            precheck=lambda *_a: [],
            commit=lambda *_a: "",
            messages=MESSAGES,
        )
        register_kind(replace(k, precheck=_precheck(k), commit=_commit(k), notices=_notices(k)))


def settlement_kind(kind: str) -> ImportKind | None:
    """匯入種類名稱 → 撥款報表的匯入種類；不是撥款報表時 None。"""
    k = get_kind(kind)
    return k if k is not None and k.kind in PARSERS else None


def file_kind_of(k: ImportKind) -> FileKind:
    return PARSERS[k.kind].REPORT.file_kind  # type: ignore[no-any-return]


# --- 摘要 ---------------------------------------------------------------------------------


def _status(
    ctx: CommandContext, company_id: uuid.UUID, stmt: PayoutStatementIn
) -> tuple[str | None, dict[str, str] | None]:
    """子專案 3 的預檢狀態；它拒絕這份撥款資料時（例如撥款編號太長）回傳它的問題，不吞掉
    （裁定 T14 I-3）。"""
    try:
        return payout_status(ctx.db, company_id, stmt), None
    except Problem as exc:
        return None, {"code": exc.code, "message": exc.message}


def _headline(label: str, statements: list[PayoutStatementIn]) -> str:
    counts: dict[str, int] = {}
    for stmt in statements:
        counts[stmt.kind] = counts.get(stmt.kind, 0) + 1
    parts = [KIND_COUNT[kind].format(n=n) for kind, n in counts.items()] or ["沒有撥款資料"]
    orders = {
        line.channel_order_no
        for stmt in statements
        for line in stmt.lines
        if line.channel_order_no is not None
    }
    adjustments = sum(1 for s in statements for line in s.lines if line.line_kind == "adjustment")
    text = f"這是{label}：{'、'.join(parts)}、共 {len(orders)} 筆訂單"
    if adjustments:
        text += f"、平台調整 {adjustments} 筆"
    total = sum(s.net_amount for s in statements)
    return f"{text}，淨額合計 {total:,} 元"


def _purged_headline(label: str, results: list[dict[str, Any]]) -> str:
    """確認超過 7 天、檔案明細已由檔案匯入框架清除時的摘要（撥款明細仍在子專案 3）。"""
    return (
        f"這是{label}：已匯入 {len(results)} 份撥款資料。檔案的逐列明細已清除，"
        "撥款明細請到撥款頁查看"
    )


def results_of(ctx: CommandContext, batch: ImpBatchRow) -> list[dict[str, Any]]:
    row = ctx.db.get(SettlementImportRow, batch.id)
    if row is None:
        return []
    return [
        {
            **r,
            "kind_label": recon_api.KIND_LABELS.get(r.get("kind", "")),
            "status_label": RESULT_LABELS[r["status"]],
        }
        for r in row.results
    ]


def summary_out(ctx: CommandContext, k: ImportKind, batch: ImpBatchRow) -> dict[str, Any]:
    fk = file_kind_of(k)
    account: ChannelAccountRow = load_account(
        ctx.db, batch.company_id, batch.params.get("channel_account_id")
    )
    rows = list(
        ctx.db.exec(
            select(ImpRowRow).where(ImpRowRow.batch_id == batch.id).order_by(col(ImpRowRow.row_no))
        ).all()
    )
    checked = batch.status != service.NEEDS_MAPPING
    outcome = parse_rows(k, batch, _stored(_active(rows))) if checked else None
    statements = _statements(outcome, k) if outcome is not None else []
    committed = batch.status == service.COMMITTED
    results = results_of(ctx, batch)
    out_statements = []
    for stmt in statements:
        # 確認後以 results 為準（這時再問子專案 3 只會得到「未變更」）
        status, problem = (None, None) if committed else _status(ctx, batch.company_id, stmt)
        warnings = (
            [{"code": POSSIBLE_DUPLICATE, "label": DUPLICATE_LABEL}]
            if not committed and duplicates(ctx, batch.company_id, stmt)
            else []
        )
        out_statements.append(
            {
                "statement_key": stmt.statement_key,
                "key_from_file": key_from_file(stmt.statement_key),
                "key_note": KEY_NOTE if key_from_file(stmt.statement_key) else None,
                "kind": stmt.kind,
                "kind_label": recon_api.KIND_LABELS[stmt.kind],
                "payout_date": stmt.payout_date.isoformat() if stmt.payout_date else None,
                "period_from": stmt.period_from.isoformat(),
                "period_to": stmt.period_to.isoformat(),
                "lines": len(stmt.lines),
                "net_amount": stmt.net_amount,
                "mismatched_lines": mismatched(stmt),
                "status": status,
                "status_label": STATUS_LABELS[status] if status is not None else None,
                "problem": problem,
                "warnings": warnings,
            }
        )
    purged = committed and not rows
    return {
        "batch_id": str(batch.id),
        "import_kind": batch.kind,
        "status": batch.status,
        "label": fk.label,
        "channel_account": {"id": str(account.id), "display_name": account.display_name},
        "headline": (
            _purged_headline(fk.label, results) if purged else _headline(fk.label, statements)
        ),
        "details_purged": purged,
        # 明細已清除時畫面顯示的說明（天數取自檔案匯入框架的保存期限）
        "details_purged_note": (
            f"這份檔案的明細已經清除（確認超過 {service.RETENTION.days} 天），以下是確認時的結果。"
            if purged
            else None
        ),
        "statements": out_statements,
        "other_fee_columns": outcome.other_fees if outcome is not None else [],
        "notices": outcome.notices() if outcome is not None else [],
        "unparsable_rows": sum(1 for r in rows if r.level == "error" and not r.skipped),
        "previous_upload": service.previous_upload(ctx.db, batch),
        "results": results,
    }


for _adapter in all_adapters():
    register_settlements(_adapter)
