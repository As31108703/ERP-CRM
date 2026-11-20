"""電子發票的背景工作與系統命令（細部設計 §5.6、§5.9；Task 3）。payload 只放 id。

- `einvoice.issue`（`max_attempts=48`）`{company_id, invoice_id, generation}`，三段：
  1. 系統命令 `einvoice.job.issue`（key `einvoice.issue:{id}:{世代}:{第幾次}:begin`）：
     `issuing.begin` 回 `send`、`query` 或 `skip`；
  2. 交易外呼叫加值中心：`query` 先以 RelateNumber 查詢，查到就當成開立成功，沒查到才送出；
     送出前一刻才組請求（`issuing.to_issue_request`，解開載具號碼）；
  3. 系統命令（同一個 action，key `…:result`）：`issuing.finish` 記下結果。`retryable` 與
     `ambiguous` 記錄後拋例外，讓工作退避重試（下一次 `ambiguous` 會先查詢）。
  加值中心（設定與金鑰）在開始段**之前**取得：拿不到時工作直接退避重試，發票不會被改成
  `issuing` + `needs_query`（SP4 最終審查 M-2）。作廢、註銷與折讓的工作相同。
  查詢本身失敗、或加值中心回 RelateNumber 重複時一律當成 `ambiguous`：不知道開了沒，
  下一次先查詢，絕不在不確定時清掉 `needs_query`。
- `einvoice.query`（`max_attempts=48`）`{company_id, invoice_id}` 或 `{company_id, allowance_id}`：
  查詢已開立的發票或折讓（依開立時的 API，`issue_api`），加值中心已上傳大平台時以系統命令
  `einvoice.job.query` 記為 `stored`、寫 `stored_at`（Task 13 的存證確認 `reconcile.sweep` 排入）。
  查詢失敗不重試，下一個時段的掃描會再排入。
- `einvoice.callback`（`max_attempts=20`）`{company_id, request_id, op, number, date, result}`：
  以系統身分執行子專案 2 的 `sales.invoice_issued|invoice_voided|invoice_adjusted`（裁定 R-3：
  命令 payload 只帶子專案 2 認得的鍵），key `einvoice.callback:{op}:{request_id}:{number}`。

- `einvoice.void`、`einvoice.cancel`（`max_attempts=48`）`{company_id, void_id, generation}`
  （Task 5）：同三段。`query` 先查詢發票，加值中心已作廢（或註銷）就當成完成；註銷時加值中心
  不支援註銷（`capabilities().cancel_for_reissue` 為 False）就送一般作廢。系統命令
  `einvoice.job.void|cancel`。
- `einvoice.allowance`（`max_attempts=48`）`{company_id, allowance_id, generation}`：開立折讓。
  `query` 以折讓單號查詢（綠界需要它自己的折讓單號）；查詢不支援（送出沒有回應、沒拿到綠界的
  折讓單號）時不重送，記為 `allowance_unconfirmed` 等人確認（見 `allowances`）。綠界回了折讓
  單號但沒有時間時以該單號查詢時間。系統命令 `einvoice.job.allowance`。
- `einvoice.void_allowance`（`max_attempts=48`）`{company_id, allowance_id, generation, reason}`：
  作廢折讓；`query` 查到已作廢就當成完成；查詢不支援時不再重試，折讓回到已開立並記為
  `allowance_void_unconfirmed` 等人確認。系統命令 `einvoice.job.void_allowance`。

週期工作（Task 13，規則見 `reconcile`）：`einvoice.store_sweep`（每 30 分鐘，排入存證確認的
`einvoice.query`）、`einvoice.daily_reconcile`（每日 04:00，為每家 `live` 公司排入
`einvoice.reconcile`），系統命令 `einvoice.job.reconcile`（「每日發票比對」）。

工作屬於某家公司，系統命令一律經 `JobContext.run_system`（公司固定為工作所屬的公司）。
"""

import uuid
from datetime import date, time
from typing import Any

from loguru import logger
from sqlmodel import Session, select

from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice import allowances, issuing, reconcile, voiding
from src.modules.einvoice.entity import (
    EinvoiceAllowanceLineRow,
    EinvoiceAllowanceRow,
    EinvoiceRow,
    EinvoiceVoidRow,
)
from src.modules.einvoice.periods import taipei_date
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import (
    AllowanceRequest,
    AllowanceResult,
    EInvoiceProvider,
    IssueRequest,
    IssueResult,
    ProviderAck,
    ProviderError,
    ProviderRef,
    ProviderUnavailable,
    VoidAllowanceRequest,
    VoidRequest,
)
from src.platform import commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.jobs import JobContext

MODULE = "einvoice"
ACTION_ISSUE = "einvoice.job.issue"
ACTION_QUERY = "einvoice.job.query"
ACTION_VOID = "einvoice.job.void"
ACTION_CANCEL = "einvoice.job.cancel"
ACTION_ALLOWANCE = "einvoice.job.allowance"
ACTION_VOID_ALLOWANCE = "einvoice.job.void_allowance"
VOID_ACTIONS = {"void": ACTION_VOID, "cancel": ACTION_CANCEL}
CALLBACK_ACTIONS = {
    "issued": "sales.invoice_issued",
    "voided": "sales.invoice_voided",
    "adjusted": "sales.invoice_adjusted",
}
DUPLICATE_RELATE_NUMBER = "duplicate_relate_number"

commands.register_production(
    MODULE,
    Command(
        ACTION_ISSUE,
        "einvoice:issue",
        "system",
        label="背景送出發票",
        allow_system=True,
        allowed_when_read_only=True,
    ),
    Command(
        ACTION_QUERY,
        "einvoice:issue",
        "system",
        label="背景查詢發票狀態",
        allow_system=True,
        allowed_when_read_only=True,
    ),
    Command(
        reconcile.ACTION_RECONCILE,
        "einvoice:manage",
        "system",
        label="每日發票比對",
        allow_system=True,
        allowed_when_read_only=True,
    ),
    *(
        Command(
            action,
            "einvoice:void",
            "system",
            label=label,
            allow_system=True,
            allowed_when_read_only=True,
        )
        for action, label in (
            (ACTION_VOID, "背景作廢發票"),
            (ACTION_CANCEL, "背景註銷發票"),
            (ACTION_ALLOWANCE, "背景開立折讓單"),
            (ACTION_VOID_ALLOWANCE, "背景作廢折讓單"),
        )
    ),
)


class RetryLater(Exception):
    """加值中心這次沒有給出確定的結果；讓背景工作退避重試（訊息不含任何資料內容）。"""


def _ids(payload: dict[str, Any]) -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.UUID(str(payload["company_id"])), uuid.UUID(str(payload["invoice_id"]))


def _as_ambiguous(err: ProviderError) -> ProviderError:
    return ProviderError("ambiguous", err.code, err.message)


def _call(
    provider: EInvoiceProvider, inv: EinvoiceRow, req: IssueRequest | ProviderError, step: str
) -> IssueResult | ProviderError:
    """交易外呼叫加值中心；錯誤以 `ProviderError` 回傳（見模組說明）。`req` 組不出來時是那個
    錯誤：查詢仍然照做，只有確定沒開過才回這個錯誤。"""
    if step == issuing.QUERY:
        try:
            found = provider.query(
                ProviderRef(
                    relate_number=issuing.relate_number(inv.id),
                    kind=inv.kind,  # type: ignore[arg-type]
                    number=None,
                    issued_on=None,
                )
            )
        except ProviderError as err:
            return _as_ambiguous(err)
        if found.found and found.number and found.random_number:
            return IssueResult(
                found.number,
                found.random_number,
                found.issued_at or clock.utcnow(),
                api=found.api,
            )
    if isinstance(req, ProviderError):
        return req
    try:
        return provider.issue(req)
    except ProviderError as err:
        return _as_ambiguous(err) if err.code == DUPLICATE_RELATE_NUMBER else err


def _superseded(jctx: JobContext, model: Any, row_id: uuid.UUID, generation: int) -> bool:
    """這筆工作的世代已不是紀錄目前的世代（紀錄已重新排入或不存在）：先比對再取得加值中心，
    舊世代的工作不會因為金鑰問題（例如輪換金鑰期間）一直退避重試到失敗（SP4 轉交事項，
    preflight R-43）。"""
    with Session(jctx.engine) as db:
        row = db.get(model, row_id)
        current = None if row is None else row.send_generation
        db.rollback()
    return current != generation


def _provider(jctx: JobContext, company_id: uuid.UUID) -> EInvoiceProvider:
    """開始段之前先取得加值中心（讀完設定與金鑰就結束讀取交易，SP4 最終審查 M-2）：拿不到
    （沒有設定、金鑰不存在或解不開）時直接拋錯讓工作退避重試，紀錄維持原狀，不會被標成「可能
    已送出」（`needs_query`）。"""
    with Session(jctx.engine, expire_on_commit=False) as db:
        provider = factory.get_provider(jctx.settings, db, company_id, environment="live")
        db.rollback()
    return provider


def issue_job(jctx: JobContext) -> None:
    company_id, invoice_id = _ids(jctx.job.payload)
    generation = int(jctx.job.payload["generation"])
    attempt = jctx.job.attempts
    base = {"invoice_id": str(invoice_id), "generation": generation}
    if _superseded(jctx, EinvoiceRow, invoice_id, generation):
        return
    provider = _provider(jctx, company_id)
    step = jctx.run_system(
        company_id=company_id,
        action=ACTION_ISSUE,
        handler=lambda ctx, _p: issuing.begin(ctx, invoice_id, generation),
        payload={**base, "step": "begin"},
        key=issuing.issue_key(invoice_id, generation, attempt, "begin"),
    ).result
    if step not in (issuing.SEND, issuing.QUERY):
        return
    secrets: list[str] = []
    with Session(jctx.engine, expire_on_commit=False) as db:
        inv = db.get(EinvoiceRow, invoice_id)
        if inv is None:
            return
        req: IssueRequest | ProviderError
        try:
            req = issuing.to_issue_request(db, jctx.settings, inv)
        except ProviderError as err:
            req = err
        db.expunge_all()  # 保留已讀的值，結束讀取的交易後才呼叫加值中心
        db.rollback()
    if jctx.lease_lost or inv.send_generation != generation:
        # 工作已被別的工作程序取走，或發票已重新排入：交給那一筆，不呼叫加值中心
        return
    if isinstance(req, IssueRequest) and req.carrier_id is not None:
        secrets.append(req.carrier_id.get_secret_value())
    outcome = _call(provider, inv, req, step)
    jctx.run_system(
        company_id=company_id,
        action=ACTION_ISSUE,
        handler=lambda ctx, _p: issuing.finish(ctx, invoice_id, outcome, secrets, step),
        payload={**base, "step": "result"},
        key=issuing.issue_key(invoice_id, generation, attempt, "result"),
    )
    if isinstance(outcome, ProviderError) and outcome.kind in ("retryable", "ambiguous"):
        raise RetryLater(f"加值中心這次沒有確定的結果（{outcome.kind}），稍後重試")


CREDENTIAL_UNAVAILABLE = frozenset({"credential_missing", "credential_unreadable"})


def query_job(jctx: JobContext) -> None:
    """存證確認（Task 13 的 `einvoice.store_sweep` 排入）：payload 有 `allowance_id` 時查折讓，
    否則查發票。查詢失敗不重試（下一個 30 分鐘時段的掃描會再排入），查到已上傳才寫入。
    沒有加值中心可用時直接結束、不重試：只限 `ProviderUnavailable`（沒有設定、沒有特店編號）與
    金鑰不存在或解不開（`credential_missing`、`credential_unreadable`），記一筆 log；其他錯誤
    照常由背景工作記錄並重試（T13 RR-M3）。"""
    payload = jctx.job.payload
    company_id = uuid.UUID(str(payload["company_id"]))
    allowance_id = payload.get("allowance_id")
    with Session(jctx.engine, expire_on_commit=False) as db:
        row: EinvoiceAllowanceRow | None = None
        if allowance_id is not None:
            row = db.get(EinvoiceAllowanceRow, uuid.UUID(str(allowance_id)))
            if row is None or row.company_id != company_id or row.status != "issued":
                return
            inv = db.get(EinvoiceRow, row.invoice_id)
        else:
            inv = db.get(EinvoiceRow, uuid.UUID(str(payload["invoice_id"])))
        if inv is None or inv.company_id != company_id or inv.issued_at is None:
            return
        if row is None and inv.status != "issued":
            return
        try:
            provider = factory.get_provider(jctx.settings, db, company_id, environment="live")
        except ProviderUnavailable:
            # 沒有設定或特店編號：重試也不會好，直接結束（T13 M-5、RR-M3）
            logger.info("存證確認略過：公司 {} 沒有可用的加值中心設定", company_id)
            return
        except Problem as exc:
            if exc.code not in CREDENTIAL_UNAVAILABLE:
                raise
            logger.info("存證確認略過：公司 {} 的金鑰不存在或無法解開", company_id)
            return
        db.expunge_all()  # 保留已讀的值，結束讀取的交易後才呼叫加值中心
        db.rollback()
    try:
        status = provider.query(_ref(inv, row))
    except ProviderError:
        return
    if not (status.found and status.uploaded):
        return
    if row is not None:
        target = row.id
        jctx.run_system(
            company_id=company_id,
            action=ACTION_QUERY,
            handler=lambda ctx, _p: allowances.record_stored(ctx, target),
            payload={"allowance_id": str(target)},
            key=f"{issuing.QUERY_KIND}:allowance:{target}:stored",
        )
        return
    invoice_id = inv.id
    jctx.run_system(
        company_id=company_id,
        action=ACTION_QUERY,
        handler=lambda ctx, _p: issuing.record_stored(ctx, invoice_id),
        payload={"invoice_id": str(invoice_id)},
        key=f"{issuing.QUERY_KIND}:{invoice_id}:stored",
    )


def _callback_handler(op: str) -> Any:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> None:
        from src.modules.erp.sales import api as sales_api

        request_id = int(body["request_id"])
        if op == "issued":
            sales_api.invoice_issued(
                ctx, request_id, body["invoice_no"], date.fromisoformat(body["invoice_date"])
            )
        elif op == "voided":
            sales_api.invoice_voided(ctx, request_id, body["invoice_no"])
        else:
            sales_api.invoice_adjusted(
                ctx, request_id, body["result"], body["number"], date.fromisoformat(body["date"])
            )

    return handler


def callback_body(payload: dict[str, Any]) -> dict[str, Any]:
    """工作 payload → 子專案 2 命令的 payload（只帶它認得的鍵，裁定 R-3）。"""
    op, request_id = payload["op"], int(payload["request_id"])
    if op == "issued":
        return {
            "request_id": request_id,
            "invoice_no": payload["number"],
            "invoice_date": payload["date"],
        }
    if op == "voided":
        return {"request_id": request_id, "invoice_no": payload["number"]}
    if op == "adjusted":
        return {
            "request_id": request_id,
            "result": payload["result"],
            "number": payload["number"],
            "date": payload["date"],
        }
    raise ValueError(f"不認得的回呼種類：{op}")


def callback_job(jctx: JobContext) -> None:
    payload = jctx.job.payload
    op = str(payload["op"])
    jctx.run_system(
        company_id=uuid.UUID(str(payload["company_id"])),
        action=CALLBACK_ACTIONS[op],
        handler=_callback_handler(op),
        payload=callback_body(payload),
        key=issuing.callback_key(op, int(payload["request_id"]), str(payload["number"])),
    )


# --- 作廢、註銷、折讓（Task 5）-------------------------------------------------------------


def _ref(inv: EinvoiceRow, row: EinvoiceAllowanceRow | None = None) -> ProviderRef:
    assert inv.issued_at is not None
    return ProviderRef(
        relate_number=issuing.relate_number(inv.id),
        kind=inv.kind,  # type: ignore[arg-type]
        number=inv.number,
        issued_on=taipei_date(inv.issued_at),
        allowance_number=row.allowance_number if row is not None else None,
        provider_allowance_no=row.provider_allowance_no if row is not None else None,
        issued_via=inv.issue_api,
    )


def _three_phase(
    jctx: JobContext,
    *,
    action: str,
    record: tuple[Any, uuid.UUID],
    key: Any,
    begin: Any,
    read: Any,
    call: Any,
    finish: Any,
) -> None:
    """開始段（系統命令）→ 交易外呼叫加值中心 → 結果段（系統命令）。`record` 是（資料表, id），
    世代已不是目前的就直接結束（`_superseded`）。`read(db)` 讀出送出需要的
    資料（回 None 表示不送），`call(provider, data, step)` 回結果或 `ProviderError`。"""
    payload = jctx.job.payload
    company_id = uuid.UUID(str(payload["company_id"]))
    generation = int(payload["generation"])
    attempt = jctx.job.attempts
    model, row_id = record
    if _superseded(jctx, model, row_id, generation):
        return
    provider = _provider(jctx, company_id)
    step = jctx.run_system(
        company_id=company_id,
        action=action,
        handler=lambda ctx, _p: begin(ctx, generation),
        payload={"generation": generation, "step": "begin"},
        key=key(generation, attempt, "begin"),
    ).result
    if step not in (issuing.SEND, issuing.QUERY):
        return
    with Session(jctx.engine, expire_on_commit=False) as db:
        data = read(db)
        if data is None:
            return
        db.expunge_all()  # 保留已讀的值，結束讀取的交易後才呼叫加值中心
        db.rollback()
    if jctx.lease_lost or data[0].send_generation != generation:
        return
    outcome = call(provider, data, step)
    jctx.run_system(
        company_id=company_id,
        action=action,
        handler=lambda ctx, _p: finish(ctx, outcome, step),
        payload={"generation": generation, "step": "result"},
        key=key(generation, attempt, "result"),
    )
    if isinstance(outcome, ProviderError) and outcome.kind in ("retryable", "ambiguous"):
        raise RetryLater(f"加值中心這次沒有確定的結果（{outcome.kind}），稍後重試")


def _void_call(
    provider: EInvoiceProvider, data: tuple[EinvoiceVoidRow, EinvoiceRow], step: str
) -> ProviderAck | ProviderError:
    row, inv = data
    if step == issuing.QUERY:
        try:
            found = provider.query(_ref(inv))
        except ProviderError as err:
            return _as_ambiguous(err)
        if found.found and found.voided:
            return ProviderAck(None)
    req: VoidRequest = voiding.to_void_request(inv, row)
    try:
        if row.kind == "cancel" and provider.capabilities().cancel_for_reissue:
            return provider.cancel_for_reissue(req)
        # 加值中心不支援註銷：送一般作廢，之後照樣重開（紀錄的 kind 仍是 cancel）
        return provider.void(req)
    except ProviderError as err:
        return err


def void_job(jctx: JobContext) -> None:
    payload = jctx.job.payload
    void_id = uuid.UUID(str(payload["void_id"]))

    def read(db: Session) -> tuple[EinvoiceVoidRow, EinvoiceRow] | None:
        row = db.get(EinvoiceVoidRow, void_id)
        inv = db.get(EinvoiceRow, row.invoice_id) if row is not None else None
        return (row, inv) if row is not None and inv is not None else None

    kind = "cancel" if jctx.job.kind == voiding.CANCEL_KIND else "void"
    _three_phase(
        jctx,
        action=VOID_ACTIONS[kind],
        record=(EinvoiceVoidRow, void_id),
        key=lambda gen, attempt, step: voiding.job_key(kind, void_id, gen, attempt, step),
        begin=lambda ctx, gen: voiding.begin(ctx, void_id, gen),
        read=read,
        call=_void_call,
        finish=lambda ctx, outcome, step: voiding.finish(ctx, void_id, outcome, step),
    )


def _allowance_date(
    provider: EInvoiceProvider, inv: EinvoiceRow, row: EinvoiceAllowanceRow, result: AllowanceResult
) -> AllowanceResult:
    """加值中心回了折讓單號但沒有時間：以該單號查詢時間，查不到才用現在（Task 4 交接）。"""
    if result.issued_at is not None:
        return result
    issued_at = None
    if result.provider_allowance_no:
        ref = _ref(inv, row)
        try:
            found = provider.query(
                ProviderRef(
                    relate_number=ref.relate_number,
                    kind=ref.kind,
                    number=ref.number,
                    issued_on=ref.issued_on,
                    allowance_number=row.allowance_number,
                    provider_allowance_no=result.provider_allowance_no,
                    issued_via=ref.issued_via,
                )
            )
            issued_at = found.issued_at if found.found else None
        except ProviderError:
            issued_at = None
    return AllowanceResult(result.provider_allowance_no, issued_at or clock.utcnow())


def _allowance_call(
    provider: EInvoiceProvider,
    data: tuple[EinvoiceAllowanceRow, EinvoiceRow, AllowanceRequest],
    step: str,
) -> AllowanceResult | ProviderError:
    row, inv, req = data
    if step == issuing.QUERY:
        try:
            found = provider.query(_ref(inv, row))
        except ProviderError as err:
            if err.kind == "unsupported":
                # 查不到也不能重送（可能已經開出）：等人確認（見 allowances 模組說明）
                return ProviderError("rejected", allowances.UNCONFIRMED, allowances.MSG_UNCONFIRMED)
            return _as_ambiguous(err)
        if found.found:
            return AllowanceResult(row.provider_allowance_no, found.issued_at or clock.utcnow())
    try:
        result = provider.allowance(req)
    except ProviderError as err:
        return err
    return _allowance_date(provider, inv, row, result)


def allowance_job(jctx: JobContext) -> None:
    allowance_id = uuid.UUID(str(jctx.job.payload["allowance_id"]))

    def read(db: Session) -> tuple[EinvoiceAllowanceRow, EinvoiceRow, AllowanceRequest] | None:
        row = db.get(EinvoiceAllowanceRow, allowance_id)
        inv = db.get(EinvoiceRow, row.invoice_id) if row is not None else None
        if row is None or inv is None:
            return None
        lines = list(
            db.execute(
                select(EinvoiceAllowanceLineRow)
                .where(EinvoiceAllowanceLineRow.allowance_id == row.id)
                .order_by(EinvoiceAllowanceLineRow.seq)  # type: ignore[arg-type]
            ).scalars()
        )
        return row, inv, allowances.to_allowance_request(lines, inv, row)

    _three_phase(
        jctx,
        action=ACTION_ALLOWANCE,
        record=(EinvoiceAllowanceRow, allowance_id),
        key=lambda gen, attempt, step: allowances.job_key(
            allowances.ALLOWANCE_KIND, allowance_id, gen, attempt, step
        ),
        begin=lambda ctx, gen: allowances.begin_issue(ctx, allowance_id, gen),
        read=read,
        call=_allowance_call,
        finish=lambda ctx, outcome, step: allowances.finish_issue(ctx, allowance_id, outcome, step),
    )


def _void_allowance_call(
    provider: EInvoiceProvider,
    data: tuple[EinvoiceAllowanceRow, EinvoiceRow, VoidAllowanceRequest],
    step: str,
) -> ProviderAck | ProviderError:
    row, inv, req = data
    if step == issuing.QUERY:
        try:
            found = provider.query(_ref(inv, row))
        except ProviderError as err:
            if err.kind == "unsupported":
                # 查不到也不能確定有沒有作廢：轉人工確認（折讓回到已開立並寫上原因），不再重試
                return ProviderError(
                    "rejected", allowances.VOID_UNCONFIRMED, allowances.MSG_VOID_UNCONFIRMED
                )
            return _as_ambiguous(err)
        if found.found and found.voided:
            return ProviderAck(None)
    try:
        return provider.void_allowance(req)
    except ProviderError as err:
        return err


def void_allowance_job(jctx: JobContext) -> None:
    allowance_id = uuid.UUID(str(jctx.job.payload["allowance_id"]))
    reason = str(jctx.job.payload.get("reason") or "")

    def read(db: Session) -> tuple[EinvoiceAllowanceRow, EinvoiceRow, VoidAllowanceRequest] | None:
        row = db.get(EinvoiceAllowanceRow, allowance_id)
        inv = db.get(EinvoiceRow, row.invoice_id) if row is not None else None
        if row is None or inv is None:
            return None
        return row, inv, allowances.to_void_request(inv, row, reason)

    _three_phase(
        jctx,
        action=ACTION_VOID_ALLOWANCE,
        record=(EinvoiceAllowanceRow, allowance_id),
        key=lambda gen, attempt, step: allowances.job_key(
            allowances.VOID_ALLOWANCE_KIND, allowance_id, gen, attempt, step
        ),
        begin=lambda ctx, gen: allowances.begin_void(ctx, allowance_id, gen),
        read=read,
        call=_void_allowance_call,
        finish=lambda ctx, outcome, step: allowances.finish_void(ctx, allowance_id, outcome, step),
    )


jobs.register_kind(issuing.ISSUE_KIND, issue_job, max_attempts=48)
jobs.register_kind(voiding.VOID_KIND, void_job, max_attempts=48)
jobs.register_kind(voiding.CANCEL_KIND, void_job, max_attempts=48)
jobs.register_kind(allowances.ALLOWANCE_KIND, allowance_job, max_attempts=48)
jobs.register_kind(allowances.VOID_ALLOWANCE_KIND, void_allowance_job, max_attempts=48)
jobs.register_kind(issuing.QUERY_KIND, query_job, max_attempts=48)
jobs.register_kind(issuing.CALLBACK_KIND, callback_job, max_attempts=20)

# 週期工作（Task 13，Asia/Taipei；平台層工作以 insert_job 為每家公司排入，裁定 R-8）
jobs.register_kind(reconcile.SWEEP_KIND, reconcile.sweep_job)
jobs.schedule(reconcile.SWEEP_KIND, every=reconcile.SWEEP_EVERY)
jobs.register_kind(reconcile.DAILY_KIND, reconcile.daily_job)
jobs.schedule(reconcile.DAILY_KIND, daily_at=time(4, 0))
jobs.register_kind(reconcile.RECONCILE_KIND, reconcile.run_reconcile, max_attempts=8)
