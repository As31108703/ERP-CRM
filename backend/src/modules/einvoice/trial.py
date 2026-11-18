"""設定精靈的試開與作廢（細部設計 §5.4 第 6 步；Task 8；Review Focus 3）。

- 一律用**測試環境**與測試金鑰（`environment="test"`），固定內容「測試商品 1 個 100 元」（含稅）：
  - B2C：以操作者 Email 的加值中心會員載具交付；
  - B2B：買方是公司自己的統編、名稱是賣方名稱，不要紙本、以操作者 Email 交付（應稅未稅 95 元、
    稅額 5 元）。
- 只寫 `einvoice_trial`：不建立 `einvoice`、不發事件、不排入工作，所以不會出現在發票清單、
  事件紀錄與 401。
- 呼叫加值中心在取得公司寫入鎖之前（命令管線的 `before_lock`）：`prepare_issue`／`prepare_void`
  以自己的唯讀交易讀設定、金鑰與操作者，結束交易後才呼叫；結果在鎖內由 `record_issue`／
  `record_void` 寫入。作廢被退回時先查詢，加值中心已經是作廢（先前那次沒記下來）就照常記下。
  加值中心失敗時 502 `provider_error`（訊息已遮蔽金鑰），不寫入任何東西：
  測試環境開出的發票不會報稅，沒有記下來的也不影響正式資料，重試會開一張新的。
- RelateNumber 由試開紀錄的 id 換算（`issuing.relate_number`），與正式發票共用格式。
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from fastapi import Request
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.auth import service as auth_service
from src.modules.einvoice import issuing
from src.modules.einvoice.entity import EinvoiceTrialRow
from src.modules.einvoice.periods import taipei_date
from src.modules.einvoice.providers.base import (
    IssueLine,
    IssueRequest,
    IssueResult,
    ProviderError,
    ProviderRef,
    VoidRequest,
)
from src.modules.einvoice.settings_service import (
    get_setting,
    open_provider,
    provider_problem,
)
from src.platform import audit
from src.platform.context import CommandContext, WorkspaceRow

KINDS = ("b2c", "b2b")
ENVIRONMENT = "test"
DESCRIPTION = "測試商品"
TOTAL = 100
B2B_NET, B2B_TAX = 95, 5
REMARK = "設定精靈試開的測試發票"
VOID_REASON = "設定精靈試開後作廢"
MSG_NO_EMAIL = "你的帳號沒有 Email，無法以會員載具試開。"
MSG_TRIAL_STATUS = "這張測試發票不是已開立的狀態，不能作廢。"


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def parse_issue_body(body: dict[str, Any]) -> str:
    if set(body) != {"kind"} or body["kind"] not in KINDS:
        raise _invalid("請選擇要試開 B2C 或 B2B 發票")
    return str(body["kind"])


def build_request(
    trial_id: uuid.UUID, kind: str, *, email: str, tax_id: str | None, seller_name: str
) -> IssueRequest:
    if kind == "b2c":
        amount, tax, buyer_tax_id, buyer_name, carrier = TOTAL, 0, None, None, "vendor"
    else:
        amount, tax, buyer_tax_id, buyer_name, carrier = B2B_NET, B2B_TAX, tax_id, seller_name, None
    line = IssueLine(1, DESCRIPTION, Decimal(1), issuing.LINE_UNIT, Decimal(amount), amount, "1")
    return IssueRequest(
        relate_number=issuing.relate_number(trial_id),
        kind=kind,  # type: ignore[arg-type]
        buyer_tax_id=buyer_tax_id,
        buyer_name=buyer_name,
        buyer_email=email,
        buyer_address=None,
        carrier_type=carrier,
        carrier_id=None,
        donate_npoban=None,
        print_mark=False,
        tax_type="1",
        zero_tax_reason=None,
        customs_clearance_mark=None,
        sales_amount=amount,
        zero_tax_sales_amount=0,
        free_tax_sales_amount=0,
        tax_amount=tax,
        total_amount=amount + tax,
        lines=[line],
        remark=REMARK,
    )


@dataclass(frozen=True)
class PreparedIssue:
    trial_id: uuid.UUID
    kind: str
    result: IssueResult


def prepare_issue(
    request: Request, settings: Settings, company_id: uuid.UUID, kind: str
) -> PreparedIssue:
    """`before_lock`：組出試開的請求並送到測試環境；失敗 502 `provider_error`。"""
    engine = request.app.state.engine
    with Session(engine) as db:
        try:
            # 只讀取、不更新工作階段；工作階段剛失效時 401 auth_required
            account, _session = auth_service.require_account(request, db, touch_session=False)
            email = account.email
            company = db.get(WorkspaceRow, company_id)
            setting = get_setting(db, company_id)
            seller_name = setting.seller_name or (company.company_name if company else "")
            tax_id = company.tax_id if company is not None else None
        finally:
            db.rollback()
    if not email:
        raise _invalid(MSG_NO_EMAIL)
    trial_id = uuid.uuid4()
    req = build_request(trial_id, kind, email=email, tax_id=tax_id, seller_name=seller_name)
    provider, _print = open_provider(engine, settings, company_id, ENVIRONMENT)
    try:
        result = provider.issue(req)
    except ProviderError as err:
        raise provider_problem(settings, err) from None
    return PreparedIssue(trial_id, kind, result)


def record_issue(ctx: CommandContext, prepared: PreparedIssue) -> str:
    row = EinvoiceTrialRow(
        id=prepared.trial_id,
        company_id=ctx.require_workspace().id,
        kind=prepared.kind,
        number=prepared.result.number,
        random_number=prepared.result.random_number,
        issued_at=prepared.result.issued_at,
        status="issued",
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind="einvoice_trial",
        target_id=str(row.id),
        changes={"kind": row.kind, "number": row.number},
    )
    return str(row.id)


# --- 作廢 ---------------------------------------------------------------------------------


def _trial_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise Problem(404, "record_missing", "找不到這張測試發票") from None


def _find(db: Session, company_id: uuid.UUID, trial_id: uuid.UUID) -> EinvoiceTrialRow:
    row = db.get(EinvoiceTrialRow, trial_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "record_missing", "找不到這張測試發票")
    return row


@dataclass(frozen=True)
class PreparedVoid:
    trial_id: uuid.UUID


def prepare_void(
    engine: Any, settings: Settings, company_id: uuid.UUID, rid: str, body: dict[str, Any]
) -> PreparedVoid:
    """`before_lock`：在測試環境作廢這張試開發票；失敗 502 `provider_error`。"""
    if body:
        raise _invalid("欄位不正確")
    trial_id = _trial_id(rid)
    with Session(engine) as db:
        try:
            row = _find(db, company_id, trial_id)
            kind, number, issued_at, status = row.kind, row.number, row.issued_at, row.status
        finally:
            db.rollback()
    if status != "issued" or number is None or issued_at is None:
        raise Problem(409, "trial_status", MSG_TRIAL_STATUS)
    provider, _print = open_provider(engine, settings, company_id, ENVIRONMENT)
    req = VoidRequest(
        relate_number=issuing.relate_number(trial_id),
        kind=kind,  # type: ignore[arg-type]
        number=number,
        issued_on=taipei_date(issued_at),
        reason=VOID_REASON,
    )
    try:
        provider.void(req)
    except ProviderError as err:
        # 先前那次已在加值中心作廢、只是沒有記下來（例如鎖內寫入失敗）：查到已作廢就照常記下
        if not _already_voided(provider, req):
            raise provider_problem(settings, err) from None
    return PreparedVoid(trial_id)


def _already_voided(provider: Any, req: VoidRequest) -> bool:
    ref = ProviderRef(
        relate_number=req.relate_number, kind=req.kind, number=req.number, issued_on=req.issued_on
    )
    try:
        status = provider.query(ref)
    except ProviderError:
        return False
    return status.found and status.voided


def record_void(ctx: CommandContext, prepared: PreparedVoid | None, rid: str) -> str:
    """鎖內記下作廢。`prepared` 是 None 表示沒有經過 `before_lock`（不應發生）。這中間已被並行
    的另一個作廢記下時 409 `trial_status`（不重複寫稽核）。"""
    company_id = ctx.require_workspace().id
    trial_id = _trial_id(rid)
    row = ctx.db.execute(
        select(EinvoiceTrialRow)
        .where(EinvoiceTrialRow.company_id == company_id, EinvoiceTrialRow.id == trial_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise Problem(404, "record_missing", "找不到這張測試發票")
    if prepared is None or prepared.trial_id != trial_id:
        raise RuntimeError("作廢測試發票必須先經過 before_lock")
    if row.status != "issued":
        # 並行的另一個作廢已經記下：這次回 409、整筆回滾，稽核只有先到的那一筆
        raise Problem(409, "trial_status", MSG_TRIAL_STATUS)
    row.status = "voided"
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind="einvoice_trial",
        target_id=str(row.id),
        changes={"status": {"from": "issued", "to": "voided"}},
    )
    return str(row.id)
