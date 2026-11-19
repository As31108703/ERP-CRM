"""webhook 投遞（子專案 5 §5.12）：背景工作送出、重試排程、手動重送、投遞紀錄與連線摘要。

工作 `developer.deliver_webhook {delivery_id}`（兩種模式都執行）：
1. 短交易讀投遞、端點與事件，解開密鑰後結束交易（送出期間不持有任何鎖或連線）；
   端點已停用時投遞直接標 `failed`（「端點已停用」）。
2. 以 `http.request_webhook` 送出（每次送出前再檢查一次網址並只解析一次 DNS）。本文只產生一次，
   簽章與送出用同一份 bytes。標頭：`Content-Type`、`Erp-Event-Id`、`Erp-Event-Type`、
   `Erp-Signature`、`User-Agent: ERP-CRM-Webhook/1`。
3. 另一個短交易鎖住投遞列記錄結果：2xx → `delivered` 並清除端點的 `consecutive_failure_since`；
   其他（3xx、4xx、5xx、逾時、連不上、SSRF 拒絕）→ 記下狀態碼、遮蔽過的錯誤與回應開頭
   （最多 512 字元，本次用到的密鑰與簽章都換成 `***`），從這次實際送出的時間往後排下一次
   （`next_attempt_at`），超過 `GIVE_UP_AFTER`（自這一輪的第一次送出起算）就標 `failed`。
   HTTP 失敗不拋例外。手動重送開始新的一輪（`round_base_attempt`），`attempt` 不歸零。
4. 端點第一次失敗時記下 `consecutive_failure_since`，並排入 `developer.endpoint_health`
   （3 天後執行，裁定 R-19）：到時仍是同一段連續失敗就自動停用端點；正式模式以系統身分執行
   `webhook_endpoint.auto_disable`（寄信給 owner），模擬模式直接停用。
5. 端點斷路器（最終審查 I-3）：端點連續送不到 `BREAKER_AFTER` 次之後，同一個端點同時只送一筆
   「探測」（`probe_after` 是探測的租期，探測失敗之後是冷卻期，依 `jobs.backoff` 加長到 30 分鐘）；
   其他投遞順延到 `probe_after`，不實際送出，也不算重試次數（`attempt`、這一輪的重試排程與
   3 天期限都不變）。探測送達時斷路器關閉，順延的投遞到時照常送出。一個卡住的官網端點因此最多
   同時佔一個工作程序，不會拖住其他公司的背景工作。送出的連線階段另有較短的逾時
   （`CONNECT_TIMEOUT`），總時限照舊。
6. 正式模式的公司已封存或關閉了 developer 模組時，不再送出：等待中的投遞標 `failed`
   （「公司已封存」／「開發者模組未啟用」），之後可以手動重送；端點檢查工作不做任何事。
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.developer import common, outbound, signing, webhooks
from src.modules.developer.entity import OutboundEventRow, WebhookDeliveryRow, WebhookEndpointRow
from src.platform import audit, http, jobs, secretbox
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.integrations import ssrf
from src.platform.jobs import JobContext

RETRY_DELAYS = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=6),
    timedelta(hours=12),
)
LATER_DELAY = timedelta(hours=24)
GIVE_UP_AFTER = timedelta(days=3)
DELIVER_KIND = outbound.DELIVER_KIND
HEALTH_KIND = "developer.endpoint_health"
AUTO_DISABLE = "webhook_endpoint.auto_disable"
USER_AGENT = "ERP-CRM-Webhook/1"
EXCERPT_MAX = 512
STATUS_LABELS = {"pending": "等待送出", "delivered": "已送達", "failed": "送不到"}
RETRYING_LABEL = "等待重試"
ENDPOINT_DISABLED = "端點已停用"
_SECRET_UNAVAILABLE = "無法解開 webhook 密鑰，請輪換密鑰後再手動重送"
# 斷路器：連續送不到幾次之後只送探測；探測送出期間的租期（大於送出的總時限）
BREAKER_AFTER = 5
PROBE_LEASE = timedelta(seconds=60)
# 送出的總時限與連線階段的逾時（秒）
SEND_TIMEOUT = 10.0
CONNECT_TIMEOUT = 3.0
# 等待中的投遞超過這段時間還沒送出（例如背景工作連續出錯而停止），可以手動重送
STALE_PENDING = timedelta(hours=1)
PAGE_DEFAULT = 50
PAGE_MAX = 100

audit.register_target("webhook_delivery", "webhook 通知")

# 測試用：取代 DNS 解析（None 表示用系統的解析）
_resolver: ssrf.Resolver | None = None


def set_resolver_for_tests(resolver: ssrf.Resolver | None) -> None:
    global _resolver
    _resolver = resolver


def _delay(index: int) -> timedelta:
    return RETRY_DELAYS[index] if index < len(RETRY_DELAYS) else LATER_DELAY


def next_attempt_at(first: datetime, attempt: int, last: datetime | None = None) -> datetime | None:
    """這一輪已經送了 `attempt` 次之後，下一次送出的時間；距 `first`（這一輪的第一次送出）超過
    `GIVE_UP_AFTER` 時為 None。

    間隔依序是 `RETRY_DELAYS`，之後每 24 小時一次。`last`（上一次實際送出的時間）有值時從它
    往後算，工作程序延誤之後也不會連續補送；沒有時依排程從 `first` 累加。"""
    if attempt <= 0:
        return first
    if last is None:
        last = first + sum((_delay(i) for i in range(attempt - 1)), timedelta(0))
    upcoming = last + _delay(attempt - 1)
    return upcoming if upcoming - first <= GIVE_UP_AFTER else None


# --- 送出 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    ok: bool
    status: int | None
    error: str | None
    excerpt: str | None


@dataclass(frozen=True)
class _Prepared:
    delivery_id: int
    workspace_id: uuid.UUID
    endpoint_id: uuid.UUID
    attempt: int
    url: str
    event_id: str
    event_type: str
    # 本文與密鑰原文不出現在 repr（日誌或追蹤訊息）
    body: bytes = field(repr=False)
    secrets: list[str] | None = field(repr=False)


def _status_error(status: int) -> str:
    if 300 <= status < 400:
        return f"官網回應轉址（HTTP {status}），webhook 不跟隨轉址，請改填最終的網址"
    return f"官網回應 HTTP {status}"


def _send(settings: Settings, prepared: _Prepared, now: datetime) -> _Outcome:
    if prepared.secrets is None:
        return _Outcome(False, None, _SECRET_UNAVAILABLE, None)
    t = int(now.timestamp())
    header = signing.signature_header(t, prepared.secrets, prepared.body)
    # 遮蔽本次用到的密鑰與簽章（接收端可能把收到的標頭原樣回傳）
    hidden = [*prepared.secrets, *(signing.sign(s, t, prepared.body) for s in prepared.secrets)]
    headers = {
        "Content-Type": "application/json",
        "Erp-Event-Id": prepared.event_id,
        "Erp-Event-Type": prepared.event_type,
        "Erp-Signature": header,
        "User-Agent": USER_AGENT,
    }
    try:
        response = http.request_webhook(
            settings,
            prepared.url,
            body=prepared.body,
            headers=headers,
            timeout=SEND_TIMEOUT,
            connect_timeout=CONNECT_TIMEOUT,
            resolver=_resolver,
        )
    except http.OutboundError as exc:
        return _Outcome(False, None, http.mask(exc.safe_message, hidden), None)
    except Problem as exc:
        # 網址規則或 SSRF（解析到內部網路）：不會送出任何請求
        return _Outcome(False, None, http.mask(exc.message, hidden), None)
    excerpt = None
    if response.body:
        excerpt = http.mask(response.body.decode("utf-8", "replace"), hidden)[:EXCERPT_MAX]
    if 200 <= response.status < 300:
        return _Outcome(True, response.status, None, excerpt)
    return _Outcome(False, response.status, _status_error(response.status), excerpt)


def _prepare(jc: JobContext, delivery_id: int, now: datetime) -> _Prepared | None:
    """讀出這次要送的內容（短交易，結束時不持有任何鎖）；不需要送時回 None。"""
    with Session(jc.engine, expire_on_commit=False) as db:
        try:
            delivery = db.get(WebhookDeliveryRow, delivery_id)
            if delivery is None or delivery.status != "pending":
                return None
            if jc.job.company_id is not None and delivery.workspace_id != jc.job.company_id:
                raise RuntimeError("背景工作只能處理它所屬的公司")
            # 早到的工作（例如手動重送已排了別的時間）：等到投遞自己的時間
            if delivery.next_attempt_at is not None and delivery.next_attempt_at > now:
                return None
            reason = None
            if jc.settings.app.mode == "production":
                reason = common.inactive_reason(db.get(WorkspaceRow, delivery.workspace_id))
            endpoint = db.get(
                WebhookEndpointRow,
                {"workspace_id": delivery.workspace_id, "id": delivery.endpoint_id},
            )
            event = db.get(OutboundEventRow, delivery.event_id)
            assert endpoint is not None and event is not None
            if reason is None and endpoint.status != "active":
                reason = ENDPOINT_DISABLED
            if reason is not None:
                _fail(db, delivery_id, reason)
                db.commit()
                return None
            if endpoint.consecutive_failures >= BREAKER_AFTER:
                if not _claim_probe(db, delivery_id, endpoint, now):
                    db.commit()
                    return None
                # 這一筆是探測：先提交探測的租期，送出期間不持有任何鎖
                db.commit()
            try:
                keys: list[str] | None = webhooks.secrets_for(jc.settings, endpoint, now)
            except (secretbox.DecryptError, RuntimeError):
                # 密文搬錯列、APP__SECRET_KEY 換過或被移除：記成這次送不到，不讓工作反覆失敗
                keys = None
            return _Prepared(
                delivery_id=delivery_id,
                workspace_id=delivery.workspace_id,
                endpoint_id=endpoint.id,
                attempt=delivery.attempt + 1,
                url=endpoint.url,
                event_id=event.id,
                event_type=event.type,
                body=outbound.body_bytes(event),
                secrets=keys,
            )
        finally:
            db.rollback()


def _claim_probe(
    db: Session, delivery_id: int, endpoint: WebhookEndpointRow, now: datetime
) -> bool:
    """斷路器打開時（鎖的順序：投遞列 → 端點列）：沒有探測在送、也過了冷卻期時，這一筆成為
    探測（回 True）；否則把這一筆順延到 `probe_after`（不送出、不算次數），回 False。"""
    delivery = db.get(WebhookDeliveryRow, delivery_id, with_for_update=True, populate_existing=True)
    if delivery is None or delivery.status != "pending":
        return False
    row = db.get(
        WebhookEndpointRow,
        {"workspace_id": endpoint.workspace_id, "id": endpoint.id},
        with_for_update=True,
        populate_existing=True,
    )
    assert row is not None
    if row.consecutive_failures < BREAKER_AFTER:
        # 剛被別的投遞送達而關閉
        return True
    if row.probe_after is not None and row.probe_after > now:
        _defer(db, delivery, row.probe_after, now)
        return False
    row.probe_after = now + PROBE_LEASE
    return True


def _defer(db: Session, delivery: WebhookDeliveryRow, wake: datetime, now: datetime) -> None:
    """斷路器打開：投遞順延到 `wake`，不送出、不算次數（重試排程與 3 天期限都不變）。"""
    assert delivery.id is not None
    delivery.next_attempt_at = wake
    jobs.insert_job(
        db,
        DELIVER_KIND,
        {"delivery_id": delivery.id},
        company_id=delivery.workspace_id,
        run_after=wake,
        dedup_key=f"defer:{delivery.id}:{int(wake.timestamp() * 1000)}",
        now=now,
    )


def _fail(db: Session, delivery_id: int, reason: str) -> None:
    """不送出，投遞直接標 `failed`（之後可以手動重送）。"""
    delivery = db.get(WebhookDeliveryRow, delivery_id, with_for_update=True, populate_existing=True)
    if delivery is not None and delivery.status == "pending":
        delivery.status = "failed"
        delivery.last_error = reason
        delivery.next_attempt_at = None


def _record(jc: JobContext, prepared: _Prepared, outcome: _Outcome, now: datetime) -> None:
    """記錄這次送出的結果（鎖的順序：投遞列 → 端點列）。投遞在送出期間被改過時不覆寫。"""
    with Session(jc.engine, expire_on_commit=False) as db:
        try:
            delivery = db.get(
                WebhookDeliveryRow,
                prepared.delivery_id,
                with_for_update=True,
                populate_existing=True,
            )
            if (
                delivery is None
                or delivery.status != "pending"
                or delivery.attempt != prepared.attempt - 1
            ):
                db.rollback()
                return
            endpoint = db.get(
                WebhookEndpointRow,
                {"workspace_id": prepared.workspace_id, "id": prepared.endpoint_id},
                with_for_update=True,
                populate_existing=True,
            )
            assert endpoint is not None
            first = delivery.first_attempt_at or now
            delivery.attempt = prepared.attempt
            delivery.first_attempt_at = first
            delivery.last_attempt_at = now
            delivery.last_status_code = outcome.status
            delivery.last_response_excerpt = outcome.excerpt
            if outcome.ok:
                delivery.status = "delivered"
                delivery.delivered_at = now
                delivery.next_attempt_at = None
                delivery.last_error = None
                webhooks.reset_failures(endpoint)
            else:
                delivery.last_error = outcome.error
                _schedule_retry(db, delivery, first, now)
                endpoint.consecutive_failures += 1
                # 達到門檻之後（含探測失敗）：冷卻一段時間才再探測，期間其他投遞順延
                endpoint.probe_after = (
                    now + jobs.backoff(endpoint.consecutive_failures - BREAKER_AFTER + 1)
                    if endpoint.consecutive_failures >= BREAKER_AFTER
                    else None
                )
                if endpoint.status == "active" and endpoint.consecutive_failure_since is None:
                    endpoint.consecutive_failure_since = now
                    _schedule_health(db, endpoint, now)
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _schedule_retry(
    db: Session, delivery: WebhookDeliveryRow, first: datetime, now: datetime
) -> None:
    assert delivery.id is not None
    upcoming = next_attempt_at(first, delivery.attempt - delivery.round_base_attempt, last=now)
    delivery.next_attempt_at = upcoming
    if upcoming is None:
        delivery.status = "failed"
        return
    jobs.insert_job(
        db,
        DELIVER_KIND,
        {"delivery_id": delivery.id},
        company_id=delivery.workspace_id,
        run_after=upcoming,
        dedup_key=outbound.deliver_key(delivery.id, delivery.attempt + 1),
        now=now,
    )


def _schedule_health(db: Session, endpoint: WebhookEndpointRow, since: datetime) -> None:
    jobs.insert_job(
        db,
        HEALTH_KIND,
        {"endpoint_id": str(endpoint.id), "since": clock.iso(since)},
        company_id=endpoint.workspace_id,
        run_after=since + webhooks.DISABLE_AFTER,
        dedup_key=f"health:{endpoint.id}:{int(since.timestamp())}",
        now=since,
    )


def deliver_job(jc: JobContext) -> None:
    delivery_id = int(jc.job.payload["delivery_id"])
    now = clock.utcnow()
    prepared = _prepare(jc, delivery_id, now)
    if prepared is None:
        return
    outcome = _send(jc.settings, prepared, now)
    _record(jc, prepared, outcome, now)


def endpoint_health_job(jc: JobContext) -> None:
    """連續失敗滿 3 天仍未恢復時自動停用端點（裁定 R-19）。"""
    endpoint_id = uuid.UUID(jc.job.payload["endpoint_id"])
    since = datetime.fromisoformat(jc.job.payload["since"])
    company_id = jc.job.company_id
    if company_id is None:
        raise RuntimeError("端點檢查工作缺少所屬的公司")
    key = {"workspace_id": company_id, "id": endpoint_id}
    if jc.settings.app.mode == "production":
        with Session(jc.engine) as db:
            # 公司已封存或關閉了 developer：不送出也不停用（系統身分會被拒絕），什麼都不做
            inactive = common.inactive_reason(db.get(WorkspaceRow, company_id)) is not None
            failing = webhooks.still_failing(db.get(WebhookEndpointRow, key), since)
            db.rollback()
        if inactive:
            # 這段連續失敗不再追蹤：清除起點，恢復之後再失敗時會排入新的檢查工作
            if failing:
                with Session(jc.engine) as db:
                    row = db.get(
                        WebhookEndpointRow, key, with_for_update=True, populate_existing=True
                    )
                    if row is not None and webhooks.still_failing(row, since):
                        row.consecutive_failure_since = None
                    db.commit()
            return
        if failing:
            jc.run_system(
                company_id=company_id,
                action=AUTO_DISABLE,
                handler=webhooks.auto_disable,
                payload={"endpoint_id": str(endpoint_id), "since": jc.job.payload["since"]},
                key=f"autodisable:{endpoint_id}:{int(since.timestamp())}",
            )
        return
    # 模擬模式（沙盒）：直接停用，不寄信、不寫 history
    with Session(jc.engine) as db:
        row = db.get(WebhookEndpointRow, key, with_for_update=True, populate_existing=True)
        if row is not None and webhooks.still_failing(row, since):
            webhooks.mark_auto_disabled(row)
        db.commit()


jobs.register_kind(DELIVER_KIND, deliver_job, max_attempts=3, simulation=True)
jobs.register_kind(HEALTH_KIND, endpoint_health_job, max_attempts=3, simulation=True)


# --- 手動重送 ------------------------------------------------------------------------


def _missing() -> Problem:
    return Problem(404, "webhook_delivery_missing", "找不到這筆通知")


def _delivery_id(value: object) -> int | None:
    text_value = str(value) if isinstance(value, int | str) else ""
    if not text_value.isascii() or not text_value.isdigit() or len(text_value) > 18:
        return None
    return int(text_value)


def _resendable(delivery: WebhookDeliveryRow, now: datetime) -> bool:
    """送不到的投遞，或等待中卻超過 `STALE_PENDING` 還沒送出的投遞（背景工作已停止）。"""
    if delivery.status == "failed":
        return True
    return (
        delivery.status == "pending"
        and delivery.next_attempt_at is not None
        and delivery.next_attempt_at < now - STALE_PENDING
    )


def redeliver(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    """送不到（`failed`，或卡住的 `pending`）的投遞重設為 `pending` 並立刻排入，開始新的一輪
    重試排程；`attempt` 不歸零。"""
    workspace_id = common.require(ctx)
    common.only_fields(body, ())
    delivery_id = _delivery_id(rid)
    if delivery_id is None:
        raise _missing()
    delivery = ctx.db.get(
        WebhookDeliveryRow, delivery_id, with_for_update=True, populate_existing=True
    )
    if delivery is None or delivery.workspace_id != workspace_id:
        raise _missing()
    ensure(
        _resendable(delivery, ctx.now),
        409,
        "webhook_delivery_not_failed",
        "只有送不到、或等待超過 1 小時還沒送出的通知可以手動重送",
    )
    endpoint = webhooks.load(ctx, str(delivery.endpoint_id))
    ensure(
        endpoint.status == "active",
        409,
        "webhook_endpoint_disabled",
        "這個端點已停用，請先重新啟用再重送",
    )
    delivery.status = "pending"
    delivery.next_attempt_at = ctx.now
    # 新的一輪：重試間隔與 3 天期限從這次重送後的第一次送出重新計算
    delivery.round_base_attempt = delivery.attempt
    delivery.first_attempt_at = None
    ctx.db.flush()
    stamp = int(ctx.now.timestamp() * 1000)
    jobs.enqueue(
        ctx,
        DELIVER_KIND,
        {"delivery_id": delivery_id},
        run_after=ctx.now,
        dedup_key=f"redeliver:{delivery_id}:{delivery.attempt + 1}:{stamp}",
    )
    audit.note(ctx, target_kind="webhook_delivery", target_id=str(delivery_id), changes=None)
    return str(delivery_id)


# --- 讀取 ---------------------------------------------------------------------------


def status_label(row: WebhookDeliveryRow) -> str:
    if row.status == "pending" and row.attempt > 0:
        return RETRYING_LABEL
    return STATUS_LABELS[row.status]


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def list_deliveries(
    ctx: CommandContext,
    *,
    endpoint_id: str | None,
    status: str | None,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    workspace_id = common.require(ctx)
    size = PAGE_DEFAULT if limit is None else limit
    if not 1 <= size <= PAGE_MAX:
        raise _query_invalid()
    stmt = (
        select(WebhookDeliveryRow, OutboundEventRow.type)
        .join(OutboundEventRow, col(OutboundEventRow.id) == col(WebhookDeliveryRow.event_id))
        .where(WebhookDeliveryRow.workspace_id == workspace_id)
    )
    if endpoint_id:
        parsed = common.parse_uuid(endpoint_id)
        if parsed is None:
            raise _query_invalid()
        stmt = stmt.where(WebhookDeliveryRow.endpoint_id == parsed)
    if status:
        if status not in STATUS_LABELS:
            raise _query_invalid()
        stmt = stmt.where(WebhookDeliveryRow.status == status)
    if cursor:
        before = _delivery_id(cursor)
        if before is None:
            raise _query_invalid()
        stmt = stmt.where(col(WebhookDeliveryRow.id) < before)
    rows = ctx.db.exec(stmt.order_by(col(WebhookDeliveryRow.id).desc()).limit(size + 1)).all()
    items = [_view(row, event_type, ctx.now) for row, event_type in rows[:size]]
    more = len(rows) > size
    return {"items": items, "next_cursor": str(items[-1]["id"]) if more else None}


def _view(row: WebhookDeliveryRow, event_type: str, now: datetime) -> dict[str, Any]:
    return {
        "id": row.id,
        "endpoint_id": str(row.endpoint_id),
        "event_id": row.event_id,
        "event_type": event_type,
        "attempt": row.attempt,
        "status": row.status,
        "status_label": status_label(row),
        "last_status_code": row.last_status_code,
        "last_error": row.last_error,
        "last_response_excerpt": row.last_response_excerpt,
        "next_attempt_at": common.iso(row.next_attempt_at),
        "delivered_at": common.iso(row.delivered_at),
        "created_at": common.iso(row.created_at),
        # 能不能手動重送（與 `redeliver` 同一個規則；端點停用時重送會回 409 並說明）
        "can_redeliver": _resendable(row, now),
    }


_WEBSITE_ORDERS = text(
    "SELECT count(*) FILTER (WHERE o.created_at >= :since) AS recent, "
    "max(o.created_at) AS last_at "
    "FROM channel_order o JOIN sal_channel_account a "
    "ON a.company_id = o.workspace_id AND a.id = o.channel_account_id "
    "WHERE o.workspace_id = :w AND a.kind = 'website'"
)
# 沙盒（模擬模式）：這個工作區的沙盒訂單（Task 12）
_SANDBOX_ORDERS = text(
    "SELECT count(*) FILTER (WHERE created_at >= :since) AS recent, max(created_at) AS last_at "
    "FROM dev_sandbox_order WHERE workspace_id = :w"
)
_FAILURES = text(
    "SELECT count(*) FROM webhook_delivery WHERE workspace_id = :w "
    "AND status <> 'delivered' AND attempt > 0 AND last_attempt_at >= :since"
)
_ACTIVE = text(
    "SELECT count(*) FROM webhook_endpoint WHERE workspace_id = :w AND status = 'active'"
)


def summary(ctx: CommandContext) -> dict[str, Any]:
    """官網連線摘要。訂單數：正式模式是自家官網的平台訂單，模擬模式是沙盒訂單。"""
    workspace_id = common.require(ctx)
    since = ctx.now - timedelta(hours=24)
    params = {"w": workspace_id, "since": since}
    orders = _WEBSITE_ORDERS if common.is_production(ctx) else _SANDBOX_ORDERS
    row = ctx.db.execute(orders, params).one()
    orders_24h, last_order_at = row.recent, row.last_at
    return {
        "orders_24h": orders_24h,
        "failures_24h": ctx.db.execute(_FAILURES, params).scalar_one(),
        "last_order_at": common.iso(last_order_at),
        "endpoints_active": ctx.db.execute(_ACTIVE, params).scalar_one(),
        "worker_ok": jobs.worker_ok(ctx.db, ctx.now),
    }
