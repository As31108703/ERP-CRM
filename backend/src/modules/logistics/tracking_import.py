"""託運單號檔案（細部設計 §5.10「黑貓、新竹」的第 1 種方式）：沿用檔案匯入框架。

匯入種類 `logistics_tracking`（模組 `logistics`、`logistics:write`／`logistics:read`、
「託運單號」）：
- 欄位 `order_no`「訂單編號」、`tracking_no`「託運單號」，都是必填文字。檔案的表頭不是這兩個名稱
  時，由使用者在預覽畫面點選哪一欄是訂單編號、哪一欄是託運單號（框架的「點選欄位」，存成匯入
  格式；這是檔案格式的欄位指定，不是資料比對的別名表）。
- 上傳參數 `{carrier: "tcat" | "hct" | "other"}`（必填）。

預檢（只讀）：
| 結果 | 等級 |
|---|---|
| 訂單編號找不到（`order_ref.resolve` 404） | error `order_ref_unknown` |
| 多個通路都有這個編號、平台訂單還沒轉成銷售訂單等其他 4xx | error（`order_ref` 的錯誤碼） |
| 託運單號格式不對 | error `tracking_invalid` |
| 單號已用在別的訂單 | error `tracking_taken {order}` |
| 同一個檔案裡同一個單號配了不同的訂單 | error `tracking_duplicated {row}` |
| 同一張訂單同一個單號（已帶回過，或檔案裡重複的列） | existing |

確認：排入背景工作 `logistics.tracking_commit {batch_id}`；工作逐列（列號順序，略過、error、
existing 都不處理）以 `JobContext.run_system(action="consignment.attach_tracking",
key=f"tracking:{batch_id}:{row_no}", on_behalf_of_account_id=上傳者)` 執行（代表者已不在公司時
以純系統身分重試一次）。4xx 記在這一列的結果、繼續下一列；其他錯誤讓工作依退避重試（已寫入的列
以同一把冪等鍵回放）。結果寫在 `imp_batch.result`：`{rows, done, failed: [{row_no, code}],
finished}`（每 50 列更新一次進度；失敗帶 `params.message`，遮蔽後的白話訊息）。
"""

import uuid
from typing import Any

from sqlmodel import Session, col, select

from src.core.problem import Problem
from src.modules.logistics import consignments, labels, order_ref
from src.modules.logistics.entity import MODULE
from src.platform import jobs, redact
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowResult,
    register_kind,
)

KIND = "logistics_tracking"
JOB_KIND = "logistics.tracking_commit"
CARRIER_PARAMS = labels.TRACKING_FILE_CARRIERS
ORDER = "order_no"
# 每處理這麼多列寫一次進度
PROGRESS_EVERY = 50
MESSAGE_MAX = 300
TRACKING = "tracking_no"

MESSAGES: dict[str, str] = {
    "order_ref_unknown": "找不到訂單 {ref}",
    "order_ref_ambiguous": "有多個通路都有訂單 {ref}，請改用銷售訂單單號",
    "order_ref_invalid": "訂單編號不正確",
    "tracking_invalid": "託運單號只能是英文字母、數字與「-」，最多 50 字",
    "tracking_taken": "這張託運單號已經用在訂單 {order}",
    "tracking_duplicated": "這張託運單號在第 {row} 列已經配給另一張訂單",
    "already_attached": "這張訂單已經帶回過這個託運單號",
}


def key_of(batch_id: uuid.UUID | str, row_no: int) -> str:
    return f"tracking:{batch_id}:{row_no}"


def _params(_ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    carrier = body.get("carrier") if isinstance(body, dict) else None
    if carrier not in CARRIER_PARAMS:
        raise Problem(422, "payload_invalid", "請選擇物流業者（黑貓、新竹或其他）")
    return {"carrier": carrier}


def _problem_result(row_no: int, ref: str, exc: Problem) -> RowResult:
    params: dict[str, Any] = {"ref": ref}
    if exc.code not in MESSAGES:
        params["message"] = exc.message
    return RowResult(row_no, "error", exc.code, params)


def _precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    """一次查好整個檔案的訂單與單號（查詢數量與列數無關），再逐列判斷。"""
    carrier = str(batch.params.get("carrier"))
    out: list[RowResult] = []
    parsed: list[tuple[int, str, str]] = []
    for r in rows:
        try:
            tracking = consignments.normalize_tracking(r.values.get(TRACKING))
            ref = order_ref.normalize(r.values.get(ORDER))
        except Problem as exc:
            out.append(RowResult(r.row_no, "error", exc.code, {}))
            continue
        parsed.append((r.row_no, ref, tracking))
    resolved_of = order_ref.resolve_many(ctx, {ref for _n, ref, _t in parsed})
    taken_of = consignments.find_many_by_tracking(ctx, carrier, {t for _n, _r, t in parsed})
    # 這個檔案裡已出現的單號 → (銷售訂單 id, 列號)
    seen: dict[str, tuple[uuid.UUID, int]] = {}
    for row_no, ref, tracking in parsed:
        resolved = resolved_of[ref]
        if isinstance(resolved, Problem):
            out.append(_problem_result(row_no, ref, resolved))
            continue
        prior = seen.get(tracking)
        if prior is not None:
            if prior[0] != resolved.sales_order_id:
                out.append(RowResult(row_no, "error", "tracking_duplicated", {"row": prior[1]}))
            else:
                out.append(RowResult(row_no, "existing", "already_attached", {}))
            continue
        seen[tracking] = (resolved.sales_order_id, row_no)
        existing = taken_of.get(tracking)
        if existing is None:
            continue
        if consignments.same_order(existing, resolved):
            out.append(RowResult(row_no, "existing", "already_attached", {}))
            continue
        order = consignments.order_no_of(ctx, existing)
        out.append(RowResult(row_no, "error", "tracking_taken", {"order": order}))
    return sorted(out, key=lambda r: r.row_no)


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    todo = [r for r in rows if r.level != "existing"]
    jobs.enqueue(ctx, JOB_KIND, {"batch_id": str(batch.id)}, dedup_key=f"tracking:{batch.id}")
    return CommitResult(
        str(batch.id),
        {"rows": len(todo), "done": 0, "failed": [], "finished": False},
    )


KIND_DEF = ImportKind(
    kind=KIND,
    module=MODULE,
    permission="logistics:write",
    read_permission="logistics:read",
    label="託運單號",
    fields=(
        FieldDef(ORDER, "訂單編號", True, "text"),
        FieldDef(TRACKING, "託運單號", True, "text"),
    ),
    max_rows=20000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    template_columns=("訂單編號", "託運單號"),
    messages=MESSAGES,
)
register_kind(KIND_DEF)


# --- 背景寫入 -----------------------------------------------------------------------------


def _attach_payload(batch_id: uuid.UUID, row: ImpRowRow, carrier: str) -> dict[str, Any]:
    return {
        "batch_id": str(batch_id),
        "row_no": row.row_no,
        "order_ref": row.values.get(ORDER),
        "carrier": carrier,
        "tracking_number": row.values.get(TRACKING),
    }


def _failure(exc: Exception, settings: Any) -> dict[str, Any]:
    """一列的失敗：錯誤碼與遮蔽後的訊息（訊息讓畫面說得出是哪張訂單；不帶 detail）。"""
    if isinstance(exc, Problem):
        message = redact.redact(exc.message, redact.settings_secrets(settings))[:MESSAGE_MAX]
        return {"code": exc.code, "params": {"message": message}}
    return {"code": "internal_error", "params": {"message": "背景寫入多次失敗"}}


def _one(
    ctx: jobs.JobContext, batch: ImpBatchRow, row: ImpRowRow, carrier: str
) -> dict[str, Any] | None:
    """寫入一列；成功回 None，失敗回 `{code, params}`。4xx 記成這一列的失敗；死結（429）、5xx
    與其他例外照拋讓工作重試，但工作的最後一次嘗試一律記在這一列並繼續（與通路訂單匯入的
    `commit_job` 相同），批次一定會走到 `finished`。"""
    body = {
        "order_ref": row.values.get(ORDER),
        "carrier": carrier,
        "tracking_number": row.values.get(TRACKING),
    }

    def handler(cctx: CommandContext, _payload: dict[str, Any]) -> str:
        return consignments.attach_tracking(cctx, body, source="file")

    def run(on_behalf: uuid.UUID | None) -> None:
        ctx.run_system(
            company_id=batch.company_id,
            action=consignments.ATTACH,
            handler=handler,
            payload=_attach_payload(batch.id, row, carrier),
            key=key_of(batch.id, row.row_no),
            on_behalf_of_account_id=on_behalf,
        )

    last_attempt = ctx.job.attempts >= ctx.job.max_attempts
    try:
        try:
            run(batch.created_by)
        except Problem as exc:
            if batch.created_by is None or exc.status != 403 or exc.code != "permission_denied":
                raise
            # 上傳的人已不在公司：同一把 key、同一份 payload，以純系統身分重試一次
            run(None)
    except Problem as exc:
        if (exc.status == 429 or exc.status >= 500) and not last_attempt:
            raise
        return _failure(exc, ctx.settings)
    except Exception as exc:
        if not last_attempt:
            raise
        return _failure(exc, ctx.settings)
    return None


def _save(engine: Any, batch_id: uuid.UUID, result: dict[str, Any]) -> None:
    with Session(engine) as db:
        stored = db.get(ImpBatchRow, batch_id, with_for_update=True)
        assert stored is not None
        stored.result = result
        db.add(stored)
        db.commit()


def run(ctx: jobs.JobContext) -> None:
    batch_id = uuid.UUID(str(ctx.job.payload["batch_id"]))
    with Session(ctx.engine, expire_on_commit=False) as db:
        batch = db.get(ImpBatchRow, batch_id)
        if batch is None or batch.kind != KIND:
            raise RuntimeError("找不到託運單號匯入批次")
        if ctx.job.company_id is not None and batch.company_id != ctx.job.company_id:
            raise RuntimeError("匯入批次不屬於這筆工作的公司")
        rows = list(
            db.exec(
                select(ImpRowRow)
                .where(
                    ImpRowRow.batch_id == batch_id,
                    col(ImpRowRow.skipped).is_(False),
                    col(ImpRowRow.level).in_(("ok", "warning")),
                )
                .order_by(col(ImpRowRow.row_no))
            ).all()
        )
    carrier = str(batch.params.get("carrier"))
    failed: list[dict[str, Any]] = []
    done = 0
    for n, row in enumerate(rows, start=1):
        if ctx.lease_lost:
            return
        failure = _one(ctx, batch, row, carrier)
        if failure is None:
            done += 1
        else:
            failed.append({"row_no": row.row_no, **failure})
        ctx.extend_lease()
        if n % PROGRESS_EVERY == 0 and n < len(rows):
            # 進度：畫面看得到已處理幾列（重跑時已寫入的列以冪等鍵回放，計數照樣正確）
            _save(
                ctx.engine,
                batch_id,
                {"rows": len(rows), "done": done, "failed": failed, "finished": False},
            )
    _save(
        ctx.engine,
        batch_id,
        {"rows": len(rows), "done": done, "failed": failed, "finished": True},
    )


jobs.register_kind(JOB_KIND, run)


__all__ = ["JOB_KIND", "KIND", "KIND_DEF", "key_of", "run"]
