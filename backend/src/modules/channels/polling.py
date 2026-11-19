"""平台 API 抓單（細部設計 §5.6，子專案 5 Task 17）：排程 `channels.poll_orders` 每 10 分鐘。

對每個 `connection="api"`、`status="active"`、`backoff_until` 已過、未封存、公司啟用 `channels`
模組的通路帳號（模組關閉的公司不呼叫平台，不浪費平台的額度）：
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
- 進件一張訂單遇到暫時的錯誤（429 `rate_limit`：死結或鎖逾時，例如推播同時進件同一張；5xx）→
  同樣結束這個帳號、`last_synced_at` 不前進，下一次重抓（與 `commit_job._transient` 相同）；
- 進件一張訂單遇到其他 4xx（這張訂單本身的問題，例如平台送來的內容不合規，重抓也一樣）→
  `record_order_failure`：連線附表的 `ingest_failures + 1`，記下最近一張的平台訂單編號與錯誤碼
  （不記內容），通路頁的帳號以 `status_label` 與 `ingest_failures` 顯示；繼續其他訂單，時間窗照常
  前進（不會因為一張壞訂單卡住整個帳號）。之後這張訂單成功寫入（平台修正後、推播或重抓）時
  清除；使用者恢復同步時也清除；
- 帳號層級的 403／404／409（帳號封存、公司不存在）→ 結束這個帳號；
- 轉接器拋 `AuthFailed`（平台拒絕憑證，例如授權被撤銷）→ 以系統命令
  `channel_connection.disconnect` 把連線狀態改成 `disconnected`（通路頁看得到「已中斷」，
  稽核記一筆），之後不再抓單，直到使用者恢復同步；
- 其他平台錯誤（連不上、平台回錯誤）→ `poll_failures + 1`，`backoff_until = now +
  failure_backoff(次數)`（10 分鐘起倍增，最多 6 小時）；
- 全部頁數抓完 → `last_synced_at` 設成這次開始抓的時間，`poll_failures` 歸零。

連線附表的這三個時間（`last_synced_at`、`last_push_at`、`backoff_until`）、`poll_failures` 與
寫入失敗的記錄（`ingest_failures`、`last_failed_order`、`last_failed_code`）是作業紀錄，
由工作直接以短交易更新（與 `last_import_at` 相同，不加 `row_version`，計畫裁定 7）；
訂單一律經命令管線。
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
from src.modules.channels import connections
from src.modules.channels import ingest as ingest_module
from src.modules.channels.adapters.base import (
    AuthFailed,
    ChannelAdapter,
    find_adapter,
    require_capability,
)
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
# 平台錯誤的退避：第一次 10 分鐘，之後倍增，最多 6 小時
FAILURE_BACKOFF = timedelta(minutes=10)
FAILURE_BACKOFF_MAX = timedelta(hours=6)

_ACCOUNTS = text(
    "SELECT a.company_id, a.id, a.kind, c.last_synced_at, c.last_push_at "
    "FROM channel_connection c JOIN sal_channel_account a "
    "ON a.company_id = c.workspace_id AND a.id = c.channel_account_id "
    "JOIN workspace w ON w.id = a.company_id AND 'channels' = ANY(w.modules) "
    "WHERE c.connection = 'api' AND c.status = 'active' AND a.archived_at IS NULL "
    "AND (c.backoff_until IS NULL OR c.backoff_until <= :now) "
    "ORDER BY a.company_id, a.id"
)


class _Transient(Exception):
    """進件時的暫時錯誤（429、5xx）：結束這個帳號，`last_synced_at` 不前進。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def failure_backoff(failures: int) -> timedelta:
    """連續第 `failures` 次平台錯誤之後的退避。"""
    if failures <= 1:
        return FAILURE_BACKOFF
    if failures > 6:
        return FAILURE_BACKOFF_MAX
    return min(FAILURE_BACKOFF * 2 ** (failures - 1), FAILURE_BACKOFF_MAX)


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


def _synced(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, at: datetime) -> None:
    """抓單完成：寫 `last_synced_at`，連續失敗次數歸零。"""
    with Session(engine) as db:
        db.execute(
            text(
                "UPDATE channel_connection SET last_synced_at = :at, poll_failures = 0 "
                "WHERE workspace_id = :w AND channel_account_id = :a"
            ),
            {"at": at, "w": company_id, "a": account_id},
        )
        db.commit()


def record_order_failure(
    engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, external_order_id: str, code: str
) -> None:
    """一張訂單因為自己的問題（4xx）寫不進去：計數加一，記下平台訂單編號與錯誤碼（不記內容）。"""
    with Session(engine) as db:
        db.execute(
            text(
                "UPDATE channel_connection SET ingest_failures = ingest_failures + 1, "
                "last_failed_order = :e, last_failed_code = :c "
                "WHERE workspace_id = :w AND channel_account_id = :a"
            ),
            {"e": external_order_id[:100], "c": code[:64], "w": company_id, "a": account_id},
        )
        db.commit()
    logger.warning("channels: account {} order not ingested ({})", account_id, code)


def clear_order_failure(
    engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, external_order_id: str
) -> None:
    """記下的那張失敗訂單後來成功寫入：清除失敗記錄。"""
    with Session(engine) as db:
        db.execute(
            text(
                "UPDATE channel_connection SET ingest_failures = 0, last_failed_order = NULL, "
                "last_failed_code = NULL WHERE workspace_id = :w AND channel_account_id = :a "
                "AND last_failed_order = :e"
            ),
            {"e": external_order_id, "w": company_id, "a": account_id},
        )
        db.commit()


def permanent(exc: Problem) -> bool:
    """這張訂單本身的問題（重試也一樣）：4xx，但不是 429 與帳號層級的 403／404／409。"""
    return 400 <= exc.status < 500 and exc.status != 429 and exc.status not in _ACCOUNT_STOP


def _failed(engine: Any, company_id: uuid.UUID, account_id: uuid.UUID, now: datetime) -> int:
    """平台錯誤：連續失敗次數加一並依次數退避，回傳新的次數。"""
    with Session(engine) as db:
        failures = db.execute(
            text(
                "UPDATE channel_connection SET poll_failures = poll_failures + 1 "
                "WHERE workspace_id = :w AND channel_account_id = :a RETURNING poll_failures"
            ),
            {"w": company_id, "a": account_id},
        ).scalar_one()
        db.execute(
            text(
                "UPDATE channel_connection SET backoff_until = :until "
                "WHERE workspace_id = :w AND channel_account_id = :a"
            ),
            {"until": now + failure_backoff(failures), "w": company_id, "a": account_id},
        )
        db.commit()
    return int(failures)


def disconnect(job: jobs.JobContext, company_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """平台拒絕憑證：以系統命令把連線狀態改成 `disconnected`（稽核記一筆）。"""
    job.run_system(
        company_id=company_id,
        action=connections.DISCONNECT,
        handler=connections.disconnect_handler(account_id),
        payload={"channel_account_id": str(account_id)},
        key=f"disconnect:{account_id}:{job.job.id}:{job.job.attempts}",
    )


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
                    if not permanent(exc):
                        raise _Transient(exc.code) from None
                    # 這張訂單本身的問題：記在帳號上讓人看得到，不擋其他訂單，時間窗照常前進
                    record_order_failure(
                        job.engine,
                        company_id,
                        account_id,
                        order.source.external_order_id,
                        exc.code,
                    )
                    continue
                clear_order_failure(
                    job.engine, company_id, account_id, order.source.external_order_id
                )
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
    except _Transient as exc:
        # 死結、鎖逾時或伺服器錯誤：這次停在這裡，下一次從同一個時間點重抓
        logger.info("channels poll: account {} stopped ({})", account_id, exc.code)
        return count
    _synced(job.engine, company_id, account_id, started)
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
        except AuthFailed:
            logger.warning("channels poll: account {} credentials rejected", row.id)
            try:
                disconnect(job, row.company_id, row.id)
            except Problem as exc:
                logger.info("channels poll: account {} not disconnected ({})", row.id, exc.code)
        except Exception as exc:
            # 平台連不上、轉接器錯誤：只略過這個帳號並退避；只記例外種類（訊息可能帶平台的原文）
            failures = _failed(job.engine, row.company_id, row.id, clock.utcnow())
            logger.warning(
                "channels poll: account {} failed ({}, {} in a row)",
                row.id,
                type(exc).__name__,
                failures,
            )
        job.extend_lease()


jobs.register_kind(KIND, run, max_attempts=3)
jobs.schedule(KIND, every=EVERY)
