"""電子發票的背景工作與系統命令（細部設計 §5.6、§5.9；Task 3）。payload 只放 id。

- `einvoice.issue`（`max_attempts=48`）`{company_id, invoice_id, generation}`，三段：
  1. 系統命令 `einvoice.job.issue`（key `einvoice.issue:{id}:{世代}:{第幾次}:begin`）：
     `issuing.begin` 回 `send`、`query` 或 `skip`；
  2. 交易外呼叫加值中心：`query` 先以 RelateNumber 查詢，查到就當成開立成功，沒查到才送出；
     送出前一刻才組請求（`issuing.to_issue_request`，解開載具號碼）；
  3. 系統命令（同一個 action，key `…:result`）：`issuing.finish` 記下結果。`retryable` 與
     `ambiguous` 記錄後拋例外，讓工作退避重試（下一次 `ambiguous` 會先查詢）。
  查詢本身失敗、或加值中心回 RelateNumber 重複時一律當成 `ambiguous`：不知道開了沒，
  下一次先查詢，絕不在不確定時清掉 `needs_query`。
- `einvoice.query`（`max_attempts=48`）`{company_id, invoice_id}`：查詢已開立的發票，加值中心
  已上傳大平台時以系統命令 `einvoice.job.query` 記為 `stored`（Task 13 的存證確認排入）。
- `einvoice.callback`（`max_attempts=20`）`{company_id, request_id, op, number, date, result}`：
  以系統身分執行子專案 2 的 `sales.invoice_issued|invoice_voided|invoice_adjusted`（裁定 R-3：
  命令 payload 只帶子專案 2 認得的鍵），key `einvoice.callback:{op}:{request_id}:{number}`。

工作屬於某家公司，系統命令一律經 `JobContext.run_system`（公司固定為工作所屬的公司）。
"""

import uuid
from datetime import date
from typing import Any

from sqlmodel import Session

from src.core import clock
from src.modules.einvoice import issuing
from src.modules.einvoice.entity import EinvoiceRow
from src.modules.einvoice.periods import taipei_date
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import (
    EInvoiceProvider,
    IssueRequest,
    IssueResult,
    ProviderError,
    ProviderRef,
)
from src.platform import commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.jobs import JobContext

MODULE = "einvoice"
ACTION_ISSUE = "einvoice.job.issue"
ACTION_QUERY = "einvoice.job.query"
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
            return IssueResult(found.number, found.random_number, found.issued_at or clock.utcnow())
    if isinstance(req, ProviderError):
        return req
    try:
        return provider.issue(req)
    except ProviderError as err:
        return _as_ambiguous(err) if err.code == DUPLICATE_RELATE_NUMBER else err


def issue_job(jctx: JobContext) -> None:
    company_id, invoice_id = _ids(jctx.job.payload)
    generation = int(jctx.job.payload["generation"])
    attempt = jctx.job.attempts
    base = {"invoice_id": str(invoice_id), "generation": generation}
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
        provider = factory.get_provider(jctx.settings, db, company_id, environment="live")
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


def query_job(jctx: JobContext) -> None:
    company_id, invoice_id = _ids(jctx.job.payload)
    with Session(jctx.engine, expire_on_commit=False) as db:
        inv = db.get(EinvoiceRow, invoice_id)
        if inv is None or inv.company_id != company_id or inv.status != "issued":
            return
        provider = factory.get_provider(jctx.settings, db, company_id, environment="live")
        db.expunge_all()  # 保留已讀的值，結束讀取的交易後才呼叫加值中心
        db.rollback()
    assert inv.issued_at is not None
    status = provider.query(
        ProviderRef(
            relate_number=issuing.relate_number(inv.id),
            kind=inv.kind,  # type: ignore[arg-type]
            number=inv.number,
            issued_on=taipei_date(inv.issued_at),
        )
    )
    if not (status.found and status.uploaded):
        return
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


jobs.register_kind(issuing.ISSUE_KIND, issue_job, max_attempts=48)
jobs.register_kind(issuing.QUERY_KIND, query_job, max_attempts=48)
jobs.register_kind(issuing.CALLBACK_KIND, callback_job, max_attempts=20)
