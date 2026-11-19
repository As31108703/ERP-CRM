"""綠界物流的貨態通知（細部設計 §5.3、§5.10，子專案 5 Task 15）。

以 `inbound.register_source(InboundSource(name="ecpay_logistics", ...))` 登記，網址是
`/api/hooks/ecpay_logistics/{route_token}`（建單時的 `ServerReplyURL`，由 `APP__PUBLIC_URL` 組成，
見 `adapter.status_reply_url`）。

- `verify`：以 `route_token` 找綠界物流帳號（找不到、不是綠界、沒有憑證一律 `HookRejected`，
  回 401，不分原因）；以這個帳號的憑證驗特店編號與檢查碼（`verify_status_push`，常數時間比較），
  所以別家公司的金鑰簽的通知打到這個網址也是 401。`dedup_key` 是
  `AllPayLogisticsID:RtnCode:UpdateStatusDate`（`push_dedup_key`）；存進資料庫的本文只有
  `push_body(form)`（不含檢查碼、金鑰與收件人個資）。回應本文 `1|OK`（`text/plain`）。
- `processor`：以存下的本文找託運單（同一家公司、綠界、`provider_ref = AllPayLogisticsID`），以
  `run_system(action="consignment.apply_status", key=f"push:{inbound_event_id}")` 套用。找不到
  託運單時拋出（建單結果可能還沒提交），由背景工作稍後重試。
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.logistics import consignments
from src.modules.logistics.entity import ConsignmentRow, LogisticsAccountRow
from src.modules.logistics.providers.ecpay.adapter import (
    CREDENTIAL_KIND,
    HOOK_SOURCE,
    PROVIDER,
    EcpayLogisticsAdapter,
    push_body,
    push_dedup_key,
    push_event,
)
from src.platform import credentials, jobs
from src.platform.integrations import inbound
from src.platform.integrations.inbound import (
    HookRejected,
    InboundEventRow,
    InboundSource,
    VerifiedInbound,
)

OK_BODY = "1|OK"


def find_account(db: Session, route_token: str) -> LogisticsAccountRow | None:
    return db.execute(
        select(LogisticsAccountRow).where(
            LogisticsAccountRow.route_token == route_token,
            LogisticsAccountRow.provider == PROVIDER,
        )
    ).scalar_one_or_none()


def verify(
    db: Session, settings: Settings, route_token: str, fields: dict[str, str], _raw: bytes
) -> VerifiedInbound:
    account = find_account(db, route_token)
    if account is None:
        raise HookRejected("路由碼不符")
    try:
        creds = credentials.load(
            db, settings, account.workspace_id, CREDENTIAL_KIND, ref=str(account.id)
        )
    except Problem:
        raise HookRejected("沒有憑證") from None
    EcpayLogisticsAdapter(settings).verify_status_push(account, creds, fields)
    return VerifiedInbound(
        workspace_id=account.workspace_id,
        dedup_key=push_dedup_key(fields),
        body=push_body(fields),
    )


def find_consignment(db: Session, company_id: uuid.UUID, provider_ref: str) -> uuid.UUID | None:
    return db.execute(
        select(ConsignmentRow.id).where(
            ConsignmentRow.workspace_id == company_id,
            ConsignmentRow.provider == PROVIDER,
            ConsignmentRow.provider_ref == provider_ref,
        )
    ).scalar_one_or_none()


def process(ctx: jobs.JobContext, row: InboundEventRow) -> None:
    body: dict[str, Any] = dict(row.body or {})
    event = push_event({k: str(v) for k, v in body.items()})
    if event is None or event.provider_ref is None:
        # 驗證時已檢查過欄位；存下的內容不完整就沒有可以套用的貨態
        return
    with Session(ctx.engine) as db:
        consignment_id = find_consignment(db, row.workspace_id, event.provider_ref)
    if consignment_id is None:
        raise RuntimeError("找不到這則貨態通知對應的寄件單，稍後重試")
    ctx.run_system(
        company_id=row.workspace_id,
        action=consignments.APPLY_STATUS,
        handler=consignments.apply_handler(consignment_id, event, "push"),
        payload=consignments.status_payload(consignment_id, event, "push"),
        key=f"push:{row.id}",
    )


inbound.register_source(
    InboundSource(
        name=HOOK_SOURCE,
        verify=verify,
        ok_body=OK_BODY,
        ok_media_type="text/plain",
        processor=process,
    )
)
