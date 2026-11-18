"""平台報表上傳的 HTTP（正式模式，模組 `channels`；由 `erp.routers.ROUTERS` 掛上，裁定 R-17）。

- `POST /api/v1/channels/imports {file_name, content_base64, channel_account_id?, import_kind?}`
  （`channel_import.upload`，`channels:write`，「上傳平台報表」）：使用者不必先選平台。
  以管線的 `before_lock` 在公司列鎖之外解碼（框架的 `decode_content`）、讀檔（`detect.read_report`，
  有列數上限，超過 422 `payload_invalid`）、辨識（`detect.detect_table`），再以框架的
  `prepare_upload` 準備批次（裁定 R-3，檔案只傳一次）：
  - 辨識不出 → 422 `file_kind_unknown`；
  - 多個轉接器都認得 → 409 `file_kind_ambiguous`（`detail.candidates = [{import_kind,
    adapter_kind, kind, label}]`，`label` 是後端的報表名稱）；使用者選定後帶 `import_kind` 重送；
  - 帶了 `import_kind`（裁定 T9-M3）：只問那個轉接器；不是登記中的報表 422 `payload_invalid`，
    檔案不符合那種報表 422 `file_kind_mismatch`；
  - 是撥款報表 → 409 `file_is_settlement`。
  鎖內 `detect.resolve_account` 決定賣場，再以框架的 `upload` 建立批次（預檢在這裡完成，不寫任何
  訂單）。回應是管線的結果加上 `{batch_id, import_kind, label, channel_account_id}`（重送時由
  批次讀回）。body 上限沿用框架的 `UPLOAD_BODY_LIMIT`（nginx 的這個路徑放寬到 30m，裁定 R-4）。
- `GET /api/v1/channels/imports/{batch_id}/summary`（`channels:read`）→ 預檢摘要
  `{batch_id, import_kind, status, label, channel_account: {id, display_name}, headline, sentence,
  orders: {total, new, existing, status_update, older_skipped, attention, skipped}, unparsable_rows,
  attention_items: [{row_no, external_order_id, level (warning|error), code, text: {problem, reason,
  fix}}],
  previous_upload: {at, by_name} | null, progress: {status, total, done, failed} | null}`。
  別家公司、過期或不是訂單報表的批次 404 `import_batch_missing`。

確認與略過列沿用框架的 `POST /api/v1/imports/batches/{id}/confirm|skip`（命令
`import.channel_orders_<平台>.*`）；批次明細是框架的 `GET /api/v1/imports/batches/{id}`。
"""

import uuid
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.channels.adapters.base import FileKind
from src.modules.channels.imports import detect, kinds
from src.modules.erp.common import master
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.fileimport import reader, service
from src.platform.fileimport.entity import ImpBatchRow
from src.platform.fileimport.header import normalize_header
from src.platform.fileimport.kinds import ImportKind
from src.platform.fileimport.router import UPLOAD_BODY_LIMIT, raw_upload
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    parse_body,
)

MODULE = "channels"
READ = "channels:read"
UPLOAD = "channel_import.upload"
UPLOAD_KEYS = frozenset({"file_name", "content_base64", "channel_account_id", "import_kind"})

commands.register_production(MODULE, Command(UPLOAD, kinds.WRITE, "create", label="上傳平台報表"))

router = APIRouter(
    prefix="/api/v1/channels/imports", dependencies=[Depends(commands.available(MODULE))]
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
    """使用者選定的報表（`import_kind`）；沒給時 None。"""
    if value is None:
        return None
    fk = detect.file_kind_of(value) if isinstance(value, str) else None
    if fk is None:
        raise _invalid("選擇的報表種類不正確")
    return fk


def _pick(found: detect.DetectResult, chosen: FileKind | None = None) -> FileKind:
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
            "認不出這份檔案是哪個平台的哪種報表。請確認下載的是平台後台的『訂單報表』，"
            "而且沒有改過第一列的欄位名稱",
        )
    if len(found.candidates) > 1:
        raise Problem(
            409,
            "file_kind_ambiguous",
            "這份檔案有不只一個平台的報表格式都符合，請選擇是哪一種",
            detail={"candidates": [_candidate(fk) for fk in found.candidates]},
        )
    fk = found.candidates[0]
    if fk.kind == "settlement":
        raise Problem(409, "file_is_settlement", "這是撥款報表，請到『撥款對帳』頁上傳")
    return fk


def _shop_ids(k: ImportKind, table: reader.Table, found: detect.DetectResult) -> list[str]:
    """報表有賣場編號欄時，檔案裡出現的賣場編號（多個賣場時決定是哪一個）。"""
    field = k.field_def(kinds.SHOP_ID)
    if field is None:
        return []
    wanted = normalize_header(field.label)
    index = next((i for i, h in enumerate(found.headers) if normalize_header(h) == wanted), None)
    if index is None:
        return []
    values = {
        row[index].strip()
        for row in table.rows[found.header_row + 1 :]
        if index < len(row) and row[index].strip()
    }
    return sorted(values)


def _given(value: Any) -> uuid.UUID | str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("通路帳號不正確")
    return value


class _Prepared:
    kind: ImportKind
    file_kind: FileKind
    upload: service.PreparedUpload
    shops: list[str]
    given: uuid.UUID | str | None


@router.post("")
def upload(
    request: Request,
    raw: bytes = Depends(raw_upload),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    prepared: list[_Prepared] = []

    def prepare(_company_id: uuid.UUID) -> None:
        # 鎖外：解碼、辨識、讀檔（身分、權限、模組閘與公司已檢查過）
        body = parse_body(raw, UPLOAD_BODY_LIMIT)
        if not {"file_name", "content_base64"} <= set(body) <= UPLOAD_KEYS:
            raise _invalid()
        file_name = service.clean_file_name(body["file_name"])
        data = service.decode_content(body["content_base64"])
        # 讀檔途中就以列數上限中止（與框架的上傳相同），不把超大的檔案整個讀進記憶體
        table = detect.read_report(data, file_name)
        if not table.rows:
            raise _invalid("檔案沒有任何資料")
        chosen = _chosen(body.get("import_kind"))
        found = detect.detect_table(table, file_name, chosen)
        fk = _pick(found, chosen)
        k = kinds.orders_kind(fk.import_kind)
        if k is None:
            raise RuntimeError(f"訂單報表 {fk.import_kind} 沒有登記匯入種類")
        out = _Prepared()
        out.kind, out.file_kind = k, fk
        out.upload = service.prepare_upload(
            k,
            {
                "file_name": file_name,
                "content_base64": body["content_base64"],
                "params": {},
            },
        )
        out.shops = _shop_ids(k, table, found)
        out.given = _given(body.get("channel_account_id"))
        prepared.append(out)

    def handler(ctx: CommandContext, _body: dict[str, Any]) -> str:
        if not prepared:
            raise commands.not_available()
        p = prepared[0]
        account_id = detect.resolve_account(ctx, p.file_kind.adapter_kind, p.given, p.shops)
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
        k = kinds.orders_kind(batch.kind) if batch is not None else None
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
    batch_id: str, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    try:
        key = uuid.UUID(batch_id)
    except ValueError:
        raise service.batch_missing() from None
    found = ctx.db.get(ImpBatchRow, key)
    k = kinds.orders_kind(found.kind) if found is not None else None
    if k is None:
        raise service.batch_missing()
    batch = service.owned_batch(ctx, k, key)
    return kinds.summary_out(ctx, k, batch)
