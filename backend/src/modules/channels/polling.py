"""平台 API 抓單（細部設計 §5.6，子專案 5 Task 17）：排程 `channels.poll_orders` 每 10 分鐘。

對每個 `connection="api"`、`status="active"`、`backoff_until` 已過、未封存的通路帳號：
- 轉接器沒有 `api_orders`（例如蝦皮第一版只有檔案；資料被改成 `api` 也一樣）→
  `require_capability` 擋下，只記帳號 id，不呼叫任何 API；
- 最近 60 分鐘內有推播（`last_push_at`）而且距上次抓單（`last_synced_at`）不到 60 分鐘 → 略過
  （推播已經即時進件）；
- `since = last_synced_at − 5 分鐘`（重疊避免漏單；第一次抓單往回 `FIRST_WINDOW`），逐頁
  `fetch_orders`。每次呼叫平台前 `ratelimit.take`（等待超過 `MAX_WAIT` 視同限流）；
- 每張訂單以 `JobContext.run_system(action="channels.ingest_order", payload=ingest_payload(order,
  "poll"), key=f"poll:{帳號}:{sha256(訂單編號 + raw_digest)[:32]}")` 進件：重疊的時間窗抓到
  同一張、內容相同的訂單時以收據回放（之後也只是 `unchanged`），不會重複；
- 轉接器拋 `RateLimited` → `backoff_until = now + retry_after`，結束這個帳號（`last_synced_at`
  不前進，下一次從同一個時間點重抓）；
- 全部頁數抓完 → `last_synced_at` 設成這次開始抓的時間。

連線附表的這三個時間（`last_synced_at`、`last_push_at`、`backoff_until`）是作業紀錄，由工作直接
以短交易更新（與 `last_import_at` 相同，不加 `row_version`，計畫裁定 7）；訂單一律經命令管線。
呼叫平台一律在交易外。日誌只記帳號 id 與錯誤種類，不記回應內容。
"""

import hashlib
import time as _time
import uuid
from datetime import datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.channels import api as channels_api
from src.modules.channels import ingest as ingest_module
from src.modules.channels.adapters.base import ChannelAdapter, find_adapter, require_capability
from src.modules.channels.ratelimit import RateLimited, take
from src.modules.channels.unified import UnifiedOrder, raw_digest
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform import jobs
from src.platform.context import CommandContext

KIND = "channels.poll_orders"
EVERY = timedelta(minutes=10)
# 推播後多久內不抓單（而且上次抓單也在這段時間內）
PUSH_QUIET = timedelta(minutes=60)
# 時間窗往前重疊的長度
OVERLAP = timedelta(minutes=5)
# 第一次抓單往回抓多久
FIRST_WINDOW = timedelta(days=3)
# 令牌不夠時最多等多久（秒內的等待就在工作裡等；更久視同限流）
MAX_WAIT = timedelta(seconds=2)
# 一個帳號一次最多抓幾頁（防止轉接器的游標出錯而無限循環）
MAX_PAGES = 200
# 停止這個帳號的錯誤（模組關閉、公司或帳號不存在、帳號已封存）
_ACCOUNT_STOP = frozenset({403, 404, 409})

_ACCOUNTS = text(
    "SELECT a.company_id, a.id, a.kind, c.last_synced_at, c.last_push_at "
    "FROM channel_connection c JOIN sal_channel_account a "
    "ON a.company_id = c.workspace_id AND a.id = c.channel_account_id "
    "WHERE c.connection = 'api' AND c.status = 'active' AND a.archived_at IS NULL "
    "AND (c.backoff_until IS NULL OR c.backoff_until <= :now) "
    "ORDER BY a.company_id, a.id"
)


# --- 連線附表的作業時間（短交易） -----------------------------------------------------------


def _set_time(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, field: str, at: datetime):
    if field not in ("last_synced_at", "last_push_at", "backoff_until"):
        raise ValueError(field)
    with Session(engine) as db:
        db.execute(
            text(
                f"UPDATE channel_connection SET {field} = :at "
                "WHERE workspace_id = :w AND channel_account_id = :a"
            ),
            {"at": at, "w": company_id, "a": account_id},
        )
        db.commit()


def set_backoff(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, until: datetime):
    _set_time(engine, company_id, account_id, "backoff_until", until)


def set_last_push(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, at: datetime):
    _set_time(engine, company_id, account_id, "last_push_at", at)


def burst_of(adapter: ChannelAdapter) -> int:
    return max(1, int(adapter.rate_per_second))


def acquire(engine: Any, account_id: uuid.UUID, adapter: ChannelAdapter) -> None:
    """取一個呼叫平台的令牌（自己的短交易）；要等超過 `MAX_WAIT` 時拋 `RateLimited`。"""
    while True:
        with Session(engine) as db:
            wait = take(db, account_id, adapter.rate_per_second, burst_of(adapter), clock.utcnow())
            db.commit()
        if wait <= timedelta(0):
            return
        if wait > MAX_WAIT:
            raise RateLimited(wait)
        _time.sleep(wait.total_seconds())


def poll_key(account_id: uuid.UUID, order: UnifiedOrder) -> str:
    """抓單進件的冪等鍵：系統身分的 key 限 100 字，訂單編號與內容雜湊縮成 32 字的雜湊。"""
    material = order.source.external_order_id + raw_digest(order)
    return f"poll:{account_id}:{hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]}"


def ingest_order(
    job: jobs.JobContext,
    company_id: uuid.UUID,
    order: UnifiedOrder,
    *,
    source: channels_api.IngestSource,
    key: str,
    extra: dict[str, Any] | None = None,
) -> Any:
    """以系統身分進件一張平台訂單（`channels.ingest_order`）。"""

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        return str(ingest_module.ingest(ctx, order).channel_order_id)

    return job.run_system(
        company_id=company_id,
        action=ingest_module.INGEST,
        handler=handler,
        payload=channels_api.ingest_payload(order, source, **(extra or {})),
        key=key,
    )


def _load_account(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID) -> ChannelAccountRow:
    with Session(engine, expire_on_commit=False) as db:
        account = db.get(ChannelAccountRow, {"company_id": company_id, "id": account_id})
        if account is None:
            raise Problem(404, "record_missing", "找不到這個通路帳號")
        db.expunge(account)
        db.rollback()
    return account


def poll_account(
    job: jobs.JobContext,
    adapter: ChannelAdapter,
    company_id: uuid.UUID,
    account_id: uuid.UUID,
    last_synced_at: datetime | None,
) -> int:
    """抓一個帳號的訂單，回傳進件的張數。"""
    started = clock.utcnow()
    account = _load_account(job.engine, company_id, account_id)
    since = (last_synced_at or started - FIRST_WINDOW) - OVERLAP
    cursor: str | None = None
    count = 0
    try:
        for _ in range(MAX_PAGES):
            if job.lease_lost:
                return count
            acquire(job.engine, account_id, adapter)
            page = adapter.fetch_orders(account, since, cursor)
            for order in page.items:
                if order.source.channel_account_id != str(account_id):
                    # 轉接器的錯誤：別的帳號的訂單不能寫進這個帳號
                    raise RuntimeError("轉接器回傳了別的通路帳號的訂單")
                try:
                    ingest_order(
                        job,
                        company_id,
                        order,
                        source="poll",
                        key=poll_key(account_id, order),
                    )
                except Problem as exc:
                    if exc.status in _ACCOUNT_STOP:
                        raise
                    # 單張訂單的問題（例如內容不合規）不擋其他訂單；下次重疊的時間窗會再試
                    logger.info(
                        "channels poll: account {} order skipped ({})", account_id, exc.code
                    )
                    continue
                count += 1
            job.extend_lease()
            cursor = page.next_cursor
            if cursor is None:
                break
        else:
            raise RuntimeError("抓單頁數超過上限")
    except RateLimited as exc:
        set_backoff(job.engine, company_id, account_id, clock.utcnow() + exc.retry_after)
        logger.info("channels poll: account {} rate limited", account_id)
        return count
    _set_time(job.engine, company_id, account_id, "last_synced_at", started)
    return count


def _due(row: Any, now: datetime) -> bool:
    """推播後 60 分鐘內、上次抓單也在 60 分鐘內 → 不需要抓。"""
    pushed = row.last_push_at is not None and row.last_push_at > now - PUSH_QUIET
    synced = row.last_synced_at is not None and row.last_synced_at > now - PUSH_QUIET
    return not (pushed and synced)


def run(job: jobs.JobContext) -> None:
    now = clock.utcnow()
    with Session(job.engine) as db:
        rows = list(db.execute(_ACCOUNTS, {"now": now}).all())
    for row in rows:
        if job.lease_lost:
            return
        adapter = find_adapter(row.kind)
        try:
            if adapter is None:
                raise RuntimeError("沒有轉接器")
            require_capability(adapter, "api_orders")
        except RuntimeError:
            # 資料被設成 API 連線、轉接器卻不能抓單（例如蝦皮第一版）：不呼叫任何 API
            logger.warning("channels poll: account {} has no api_orders capability", row.id)
            continue
        if not _due(row, now):
            continue
        try:
            poll_account(job, adapter, row.company_id, row.id, row.last_synced_at)
        except Problem as exc:
            logger.info("channels poll: account {} skipped ({})", row.id, exc.code)
        except Exception as exc:
            # 平台連不上、轉接器錯誤：只略過這個帳號；只記例外種類（訊息可能帶平台的原文）
            logger.warning("channels poll: account {} failed ({})", row.id, type(exc).__name__)
        job.extend_lease()


jobs.register_kind(KIND, run, max_attempts=3)
jobs.schedule(KIND, every=EVERY)
