"""電子發票設定精靈與累積待送的 HTTP（Task 8；只在正式模式掛上，模擬模式沒有這些路徑）。

讀取 `einvoice:read`；命令一律 `einvoice:manage`。規則見 `settings_service`、`trial`、`backlog`。

- `GET /api/v1/einvoice/settings` → `{provider, status, seller_name, seller_address,
  person_in_charge, phone, default_carrier_policy, auto_issue, default_zero_tax_reason,
  default_customs_clearance_mark, wizard_acks, merchant_id_test, merchant_id_live,
  credentials: {test, live: {configured, last4, updated_at}}, test_ok_at, live_ok_at, activated_at,
  suspended_reason, trial: {b2c_issued, b2b_issued, all_voided, items: [{id, kind, number,
  issued_at, status}]}, steps: [{key, done}], stub, row_version}`；金鑰只回是否已設定與末四碼。
- `PATCH /api/v1/einvoice/settings`（`einvoice.setting.update`，`If-Match-Record`）。
- `PUT /api/v1/einvoice/credentials/{test|live} {merchant_id, hash_key, hash_iv}`
  （`einvoice.credential.update`）→ 寫入回應另帶 `credential: {configured, last4, updated_at}`。
- `POST /api/v1/einvoice/settings/test-connection {environment}`
  （`einvoice.setting.test_connection`）：失敗 502 `provider_error`。
- `POST /api/v1/einvoice/trials {kind: "b2c"|"b2b"}`（`einvoice.trial.issue`）→ `result` 是試開紀錄
  id；`POST /api/v1/einvoice/trials/{id}/void {}`（`einvoice.trial.void`）。失敗 502
  `provider_error`。
- `POST /api/v1/einvoice/settings/activate {confirm: true}`（`einvoice.setting.activate`）：
  409 `einvoice_not_ready`（`detail.missing`）；`POST …/settings/suspend {reason}`
  （`einvoice.setting.suspend`）；`POST …/settings/resume {}`（`einvoice.setting.resume`）。
- `GET /api/v1/einvoice/backlog?limit=&requests_cursor=&invoices_cursor=` →
  `{pending_requests: [{request_id, kind, source_doc_no, total, occurred_at}], held_invoices:
  [{invoice_id, source_doc_no, total_amount, held_reason}], pending_requests_next_cursor,
  held_invoices_next_cursor, store_sales: [{store_sale_id, doc_no, business_date, invoice_count}]}`
  （`store_sales` 是還沒登錄發票的門市銷售單，Task 10；補登見 `router` 的
  `POST /backlog/store-sales`）。
- `POST /api/v1/einvoice/backlog/release {request_ids, invoice_ids}`（`einvoice.backlog.release`）
  → `result` 是處理的筆數；設定不是 `live` 409 `einvoice_not_live`。

連線測試、試開與作廢在取得公司寫入鎖之前呼叫加值中心（命令管線的 `before_lock`；重送同一個
Idempotency-Key 時不會再呼叫）。
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.einvoice import backlog, settings_service, trial
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    parse_body,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER

MODULE = "einvoice"
READ = "einvoice:read"
MANAGE = "einvoice:manage"

UPDATE = "einvoice.setting.update"
CREDENTIAL = "einvoice.credential.update"
TEST_CONNECTION = "einvoice.setting.test_connection"
TRIAL_ISSUE = "einvoice.trial.issue"
TRIAL_VOID = "einvoice.trial.void"
ACTIVATE = "einvoice.setting.activate"
SUSPEND = "einvoice.setting.suspend"
RESUME = "einvoice.setting.resume"
RELEASE = "einvoice.backlog.release"

commands.register_production(
    MODULE,
    Command(UPDATE, MANAGE, "update", label="修改電子發票設定"),
    Command(CREDENTIAL, MANAGE, "update", label="更新加值中心金鑰"),
    Command(TEST_CONNECTION, MANAGE, "update", label="測試加值中心連線"),
    Command(TRIAL_ISSUE, MANAGE, "create", label="試開測試發票"),
    Command(TRIAL_VOID, MANAGE, "transition", label="作廢測試發票"),
    Command(ACTIVATE, MANAGE, "transition", label="啟用電子發票"),
    # 金鑰外洩等緊急情況要能停止送出，公司唯讀時也可以暫停
    Command(SUSPEND, MANAGE, "transition", label="暫停電子發票", allowed_when_read_only=True),
    Command(RESUME, MANAGE, "transition", label="恢復電子發票"),
    Command(RELEASE, MANAGE, "transition", label="送出啟用前累積的發票"),
)

router = APIRouter(prefix="/api/v1/einvoice", dependencies=[Depends(commands.available(MODULE))])


def _company(ctx: CommandContext) -> uuid.UUID:
    company = ctx.require_workspace()
    ensure(MODULE in company.modules, 403, "module_disabled", "模組未啟用")
    return company.id


# --- 讀取 ---------------------------------------------------------------------------------


@router.get("/settings")
def read_settings(ctx: CommandContext = Depends(company_read(READ))) -> dict[str, Any]:
    _company(ctx)
    return settings_service.settings_out(ctx)


@router.get("/backlog")
def read_backlog(
    limit: str | None = None,
    requests_cursor: str | None = None,
    invoices_cursor: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    _company(ctx)
    query = {
        "limit": limit,
        "requests_cursor": requests_cursor,
        "invoices_cursor": invoices_cursor,
    }
    return backlog.page(ctx, query)


# --- 命令 ---------------------------------------------------------------------------------


@router.patch("/settings", name=UPDATE)
def patch_settings(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    header = request.headers.get(RECORD_VERSION_HEADER)

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        return settings_service.update(ctx, body, header)

    return pipeline.mutate(request, raw, action=UPDATE, handler=handler, module=MODULE)


@router.put("/credentials/{environment}", name=CREDENTIAL)
def put_credentials(
    environment: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> dict[str, Any]:
    status: dict[str, Any] = {}

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        # 環境要在登入檢查之後才驗證，未登入的請求一律先回 401
        env = settings_service.environment_of(environment)
        company_id = _company(ctx)
        status["credential"] = settings_service.put_credentials(ctx, env, body)
        return str(company_id)

    response = pipeline.mutate(request, raw, action=CREDENTIAL, handler=handler, module=MODULE)
    env = settings_service.environment_of(environment)
    if "credential" not in status and response["result"] is not None:
        # 重送同一個 Idempotency-Key：handler 沒有執行，回目前的狀態（結果是公司 id）
        with Session(request.app.state.engine) as db:
            try:
                status["credential"] = settings_service.credential_status(
                    db, uuid.UUID(response["result"]), env
                )
            finally:
                db.rollback()
    return {**response, "credential": status.get("credential")}


@router.post("/settings/test-connection", name=TEST_CONNECTION)
def test_connection(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    prepared: dict[str, settings_service.ConnectionCheck] = {}

    def before_lock(company_id: uuid.UUID) -> None:
        environment = settings_service.parse_connection_body(parse_body(raw))
        prepared["check"] = settings_service.prepare_connection(
            request.app.state.engine, request.app.state.settings, company_id, environment
        )

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        environment = settings_service.parse_connection_body(body)
        check = prepared.get("check")
        if check is None or check.environment != environment:
            raise RuntimeError("連線測試必須先經過 before_lock")
        return settings_service.record_connection(ctx, check)

    return pipeline.mutate(
        request,
        raw,
        action=TEST_CONNECTION,
        handler=handler,
        module=MODULE,
        before_lock=before_lock,
    )


@router.post("/trials", name=TRIAL_ISSUE)
def issue_trial(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    prepared: dict[str, trial.PreparedIssue] = {}

    def before_lock(company_id: uuid.UUID) -> None:
        kind = trial.parse_issue_body(parse_body(raw))
        prepared["issue"] = trial.prepare_issue(
            request, request.app.state.settings, company_id, kind
        )

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        kind = trial.parse_issue_body(body)
        issued = prepared.get("issue")
        if issued is None or issued.kind != kind:
            raise RuntimeError("試開必須先經過 before_lock")
        return trial.record_issue(ctx, issued)

    return pipeline.mutate(
        request, raw, action=TRIAL_ISSUE, handler=handler, module=MODULE, before_lock=before_lock
    )


@router.post("/trials/{rid}/void", name=TRIAL_VOID)
def void_trial(
    rid: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    prepared: dict[str, trial.PreparedVoid] = {}

    def before_lock(company_id: uuid.UUID) -> None:
        prepared["void"] = trial.prepare_void(
            request.app.state.engine, request.app.state.settings, company_id, rid, parse_body(raw)
        )

    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        _company(ctx)
        if body:
            raise Problem(422, "payload_invalid", "欄位不正確")
        return trial.record_void(ctx, prepared.get("void"), rid)

    return pipeline.mutate(
        request, raw, action=TRIAL_VOID, handler=handler, module=MODULE, before_lock=before_lock
    )


def _simple(path: str, action: str, fn: Any) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            _company(ctx)
            return fn(ctx, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=["POST"], name=action)


def _release(ctx: CommandContext, body: dict[str, Any]) -> str:
    setting = settings_service.lock_setting(ctx)
    return str(backlog.release(ctx, setting, body))


_simple("/settings/activate", ACTIVATE, settings_service.activate)
_simple("/settings/suspend", SUSPEND, settings_service.suspend)
_simple("/settings/resume", RESUME, settings_service.resume)
_simple("/backlog/release", RELEASE, _release)
