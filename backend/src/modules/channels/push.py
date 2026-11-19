"""平台推播（細部設計 §5.6，子專案 5 Task 17）：`register_channel_push(adapter_kind)`。

以 `inbound.register_source` 登記來源 `channel_{kind}`
（`POST /api/hooks/channel_{kind}/{路由碼}`）：
- 驗章：呼叫轉接器的 `verify_push(InboundRequest)`；轉接器回傳的 `VerifiedInbound.body` 必須有
  `channel_account_id` 與 `external_order_id`，而且這個通路帳號屬於驗出來的公司、種類相同，否則
  一律當成簽章不符（`HookRejected`，不存任何內容）。`inbound_event.body` 只存這兩個識別，
  轉接器交出的其他內容一律丟掉。
- 處理（背景工作 `integrations.process_inbound`）：**不使用推播本文的金額或任何訂單內容**，以推播
  中的訂單編號呼叫 `fetch_order` 取得完整資料（之前 `ratelimit.take`），再以
  `run_system(action="channels.ingest_order", key=f"push:{inbound_event_id}")` 進件，最後更新
  `channel_connection.last_push_at`（抓單排程據此略過剛推播過的帳號）。
- 轉接器拋 `RateLimited` → `backoff_until = now + retry_after` 並拋出，由背景工作依退避重試；
  拋 `AuthFailed` → 與抓單相同，以系統命令中斷連線（`disconnected`），這則推播不再重試。
- 進件遇到這張訂單本身的 4xx → 與抓單相同記在帳號上（`polling.record_order_failure`），不再重試；
  429／5xx 照常拋出重試。

第一版沒有任何平台登記推播（蝦皮 API 延後、mo店+ 待規格書），只有測試的假轉接器使用。
"""

import uuid
from typing import Any

from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.channels import polling
from src.modules.channels.adapters.base import (
    AuthFailed,
    InboundRequest,
    find_adapter,
    has_capability,
)
from src.modules.channels.connections import load_account
from src.modules.channels.ratelimit import RateLimited
from src.platform import jobs
from src.platform.integrations import inbound
from src.platform.integrations.inbound import HookRejected, InboundEventRow, VerifiedInbound


def source_name(adapter_kind: str) -> str:
    return f"channel_{adapter_kind}"


def _ids(body: dict[str, Any]) -> tuple[uuid.UUID, str]:
    account = body.get("channel_account_id")
    order = body.get("external_order_id")
    try:
        account_id = uuid.UUID(str(account))
    except ValueError:
        raise HookRejected("推播沒有通路帳號") from None
    if not isinstance(order, str) or not 1 <= len(order) <= 100:
        raise HookRejected("推播沒有訂單編號")
    return account_id, order


def _verifier(adapter_kind: str) -> Any:
    def verify(
        db: Session, _settings: Settings, route_token: str, fields: dict[str, str], raw: bytes
    ) -> VerifiedInbound:
        adapter = find_adapter(adapter_kind)
        if not has_capability(adapter, "push_orders"):
            raise HookRejected("這個平台沒有推播")
        assert adapter is not None
        verified = adapter.verify_push(InboundRequest(route_token, dict(fields), raw))
        account_id, external_order_id = _ids(verified.body)
        try:
            account = load_account(db, verified.workspace_id, account_id)
        except Problem:
            raise HookRejected("推播的通路帳號不屬於這家公司") from None
        if account.kind != adapter_kind:
            raise HookRejected("推播的通路帳號不是這個平台")
        # 只存這兩個識別：處理時一律重新向平台取資料，推播本文的其他內容（可能含買方個資或
        # 簽章欄位）不寫進 inbound_event
        return VerifiedInbound(
            verified.workspace_id,
            verified.dedup_key,
            {"channel_account_id": str(account_id), "external_order_id": external_order_id},
        )

    return verify


def process(job: jobs.JobContext, event: InboundEventRow) -> None:
    """以推播的訂單編號重新向平台取完整訂單後進件。"""
    account_id, external_order_id = _ids(event.body)
    company_id = event.workspace_id
    with Session(job.engine, expire_on_commit=False) as db:
        account = load_account(db, company_id, account_id)
        db.expunge(account)
        db.rollback()
    adapter = find_adapter(account.kind)
    if adapter is None or not has_capability(adapter, "push_orders"):
        raise RuntimeError("這個平台沒有推播")
    try:
        polling.acquire(job.engine, account_id, adapter)
        order = adapter.fetch_order(account, external_order_id)
    except RateLimited as exc:
        polling.set_backoff(job.engine, company_id, account_id, clock.utcnow() + exc.retry_after)
        raise
    except AuthFailed:
        # 平台拒絕憑證：與抓單相同，中斷連線（重試也沒有用；這則推播視為處理完畢）
        polling.disconnect(job, company_id, account_id)
        return
    if (
        order.source.channel_account_id != str(account_id)
        or order.source.external_order_id != external_order_id
    ):
        raise RuntimeError("平台回傳的訂單與推播不符")
    try:
        polling.ingest_order(
            job,
            company_id,
            order,
            source="inbound",
            key=f"push:{event.id}",
            extra={"inbound_event_id": event.id},
        )
    except Problem as exc:
        if not polling.permanent(exc):
            raise
        # 這張訂單本身的問題：與抓單相同，記在帳號上讓人看得到（重試也一樣，不再重試）
        polling.record_order_failure(
            job.engine, company_id, account_id, external_order_id, exc.code
        )
        return
    polling.clear_order_failure(job.engine, company_id, account_id, external_order_id)
    polling.set_last_push(job.engine, company_id, account_id, clock.utcnow())


def register_channel_push(adapter_kind: str) -> None:
    """登記平台 `adapter_kind` 的推播來源（轉接器要有 `push_orders` 能力）。"""
    inbound.register_source(
        inbound.InboundSource(
            name=source_name(adapter_kind),
            verify=_verifier(adapter_kind),
            ok_body="OK",
            ok_media_type="text/plain",
            processor=process,
        )
    )


def unregister_channel_push(adapter_kind: str) -> None:
    """移除登記（測試用）。"""
    inbound.unregister_source(source_name(adapter_kind))
