"""平台撥款報表上傳的 HTTP（正式模式，模組 `settlement_inbox`；由 `erp.routers.ROUTERS` 掛上，
裁定 R-17）。與通路訂單報表的上傳（`channels.imports.router`）同一個組合（裁定 R-3）：

- `POST /api/v1/settlement-inbox/imports {file_name, content_base64, channel_account_id?,
  import_kind?}`（`settlement_import.upload`，`recon:write`，「上傳撥款報表」）：使用者不必先選
  平台。管線的 `before_lock` 在公司列鎖之外解碼、讀檔（`detect.read_report`，有列數上限）、辨識
  （`detect.detect_table`），再以框架的 `prepare_upload` 準備批次：
  - 辨識不出 → 422 `file_kind_unknown`；多個撥款報表格式都符合 → 409 `file_kind_ambiguous`
    （`detail.candidates = [{import_kind, adapter_kind, kind, label}]`，只列撥款報表），
    使用者選定後帶 `import_kind` 重送；選的不是撥款報表 422 `payload_invalid`、檔案不符 422
    `file_kind_mismatch`；
  - 是訂單報表 → 409 `file_is_orders`「這是訂單報表，請到『通路』頁上傳」。
  鎖內 `detect.resolve_account` 決定賣場（給了別家公司的通路帳號 404 `record_missing`），再以
  框架的 `upload` 建立批次（預檢在這裡完成，不寫撥款資料）。回應是管線結果加上
  `{batch_id, import_kind, label, channel_account_id}`。
- `GET /api/v1/settlement-inbox/imports/{batch_id}/summary`（`recon:write`）→ `{batch_id,
  import_kind, status, label, channel_account: {id, display_name}, headline, statements:
  [{statement_key, key_from_file, key_note, kind, kind_label, payout_date, period_from, period_to,
  lines, net_amount, mismatched_lines: [row_no], status: "new"|"unchanged"|"new_version"|null,
  status_label, problem: {code, message} | null, warnings: [{code, label}]}], other_fee_columns:
  [name], notices, unparsable_rows, previous_upload, details_purged, details_purged_note,
  results: [{statement_key, kind, kind_label, status, status_label, statement_id,
  mismatched_lines}]}`。`status` 在確認前是子專案 3
  `payout_status` 的結果（它拒絕這份撥款資料時是 null，原因在 `problem`），確認後是 null（看
  `results`）。確認超過 7 天、檔案明細已清除時 `details_purged` 為 true（說明句在
  `details_purged_note`），`headline` 改由 `results` 組成。別家公司、過期或不是
  撥款報表的批次 404 `import_batch_missing`。

確認與略過列沿用框架的 `POST /api/v1/imports/batches/{id}/confirm|skip`（命令
`import.payout_<平台>_<報表>.*`，`recon:write`）。
"""

import uuid
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.channels.adapters.base import FileKind
from src.modules.channels.imports import detect
from src.modules.erp.common import master
from src.modules.settlement_inbox import kinds
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport import service
from src.platform.fileimport.entity import ImpBatchRow
from src.platform.fileimport.kinds import ImportKind
from src.platform.fileimport.router import UPLOAD_BODY_LIMIT, raw_upload
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    parse_body,
)

MODULE = kinds.MODULE
UPLOAD = "settlement_import.upload"
UPLOAD_KEYS = frozenset({"file_name", "content_base64", "channel_account_id", "import_kind"})

commands.register_production(
    MODULE, Command(UPLOAD, kinds.PERMISSION, "create", label="上傳撥款報表")
)

router = APIRouter(
    prefix="/api/v1/settlement-inbox/imports", dependencies=[Depends(commands.available(MODULE))]
)


def _invalid(message: str = "參數不符") -> Problem:
    return Problem(422, "payload_invalid", message)


def _candidate(fk: FileKind) -> dict[str, str]:
    return {
        "import_kind": fk.import_kind,
        "adapter_kind": fk.adapter_kind,
        "kind": fk.kind,
        "label": fk.label,
    }


def _chosen(value: Any) -> FileKind | None:
    """使用者選定的撥款報表（`import_kind`）；沒給時 None。"""
    if value is None:
        return None
    fk = detect.file_kind_of(value) if isinstance(value, str) else None
    if fk is None or fk.kind != "settlement":
        raise _invalid("選擇的報表種類不正確")
    return fk


def _pick(found: detect.DetectResult, chosen: FileKind | None) -> FileKind:
    if chosen is not None and not found.candidates:
        raise Problem(
            422,
            "file_kind_mismatch",
            f"這份檔案不是『{chosen.label}』的格式，請確認下載的報表與選擇的種類相同，"
            "而且沒有改過第一列的欄位名稱",
        )
    if not found.candidates:
        raise Problem(
            422,
            "file_kind_unknown",
            "認不出這份檔案是哪個平台的哪種報表。請確認下載的是平台後台的『撥款／對帳報表』，"
            "而且沒有改過第一列的欄位名稱",
        )
    # 只考慮撥款報表（訂單報表不能在這裡選，裁定 T14 M-1）
    settlements = [fk for fk in found.candidates if fk.kind == "settlement"]
    if not settlements:
        raise Problem(409, "file_is_orders", "這是訂單報表，請到『通路』頁上傳")
    if len(settlements) > 1:
        raise Problem(
            409,
            "file_kind_ambiguous",
            "這份檔案有不只一個平台的報表格式都符合，請選擇是哪一種",
            detail={"candidates": [_candidate(fk) for fk in settlements]},
        )
    return settlements[0]


def _given(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("通路帳號不正確")
    return value


class _Prepared:
    kind: ImportKind
    file_kind: FileKind
    upload: service.PreparedUpload
    given: str | None


@router.post("")
def upload(
    request: Request,
    raw: bytes = Depends(raw_upload),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    prepared: list[_Prepared] = []

    def prepare(_company_id: uuid.UUID) -> None:
        # 鎖外：解碼、讀檔、辨識（身分、權限、模組閘與公司已檢查過）
        body = parse_body(raw, UPLOAD_BODY_LIMIT)
        if not {"file_name", "content_base64"} <= set(body) <= UPLOAD_KEYS:
            raise _invalid()
        file_name = service.clean_file_name(body["file_name"])
        data = service.decode_content(body["content_base64"])
        table = detect.read_report(data, file_name)
        if not table.rows:
            raise _invalid("檔案沒有任何資料")
        chosen = _chosen(body.get("import_kind"))
        fk = _pick(detect.detect_table(table, file_name, chosen), chosen)
        k = kinds.settlement_kind(fk.import_kind)
        if k is None:
            raise RuntimeError(f"撥款報表 {fk.import_kind} 沒有登記匯入種類")
        out = _Prepared()
        out.kind, out.file_kind = k, fk
        out.upload = service.prepare_upload(
            k, {"file_name": file_name, "content_base64": body["content_base64"], "params": {}}
        )
        out.given = _given(body.get("channel_account_id"))
        prepared.append(out)

    def handler(ctx: CommandContext, _body: dict[str, Any]) -> str:
        if not prepared:
            raise commands.not_available()
        p = prepared[0]
        # 撥款報表沒有賣場編號欄：同種類有多個賣場時請使用者選
        account_id = detect.resolve_account(ctx, p.file_kind.adapter_kind, p.given, [])
        params = {"channel_account_id": str(account_id)}
        return service.upload(ctx, p.kind, replace(p.upload, params=params))

    response: MutationResponse = pipeline.mutate(
        request,
        raw,
        action=UPLOAD,
        handler=handler,
        module=MODULE,
        body_limit=UPLOAD_BODY_LIMIT,
        before_lock=prepare,
    )
    out: dict[str, Any] = dict(response)
    batch_id = response["result"]
    with Session(request.app.state.engine) as db:
        batch = db.get(ImpBatchRow, uuid.UUID(batch_id)) if batch_id else None
        k = kinds.settlement_kind(batch.kind) if batch is not None else None
        if batch is not None and k is not None:
            out.update(
                {
                    "batch_id": str(batch.id),
                    "import_kind": batch.kind,
                    "label": k.label,
                    "channel_account_id": batch.params.get("channel_account_id"),
                }
            )
    return out


@router.get("/{batch_id}/summary")
def read_summary(
    batch_id: str, ctx: CommandContext = Depends(company_read(kinds.PERMISSION))
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    try:
        key = uuid.UUID(batch_id)
    except ValueError:
        raise service.batch_missing() from None
    found = ctx.db.get(ImpBatchRow, key)
    k = kinds.settlement_kind(found.kind) if found is not None else None
    if k is None:
        raise service.batch_missing()
    batch = service.owned_batch(ctx, k, key)
    return kinds.summary_out(ctx, k, batch)
