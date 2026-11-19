"""進站事件收件匣（子專案 5 §5.3）：外部服務呼叫 `POST /api/hooks/{source}/{route_token}` 的通知
（物流貨態、平台推播）。

- 先驗簽章才寫入：來源的 `verify` 拋 `HookRejected` 時回 401，只把 `inbound_reject` 當日計數加一，
  不存任何請求內容，也不記進日誌。
- 驗過的通知以 `(公司, 來源, dedup_key)` 去重寫進 `inbound_event`，新的一列才排入背景工作
  `integrations.process_inbound`；同一則通知重送幾次都回來源的 `ok_body`（例如綠界的 `1|OK`）。
- 本文超過 `INTEGRATIONS__HOOK_BODY_LIMIT` 回 413（邊讀邊算，不讀完）；每個（來源、路由碼）每分鐘
  超過 `INTEGRATIONS__HOOK_RATE_PER_MINUTE` 回 429。計數存在資料庫（`inbound_rate`），多個程序
  共用，各自在獨立的短交易更新。
- 只在正式模式掛上；不經 Origin／CSRF 與 session（呼叫端是外部服務）。
- 處理工作呼叫來源的 `processor`；成功寫 `processed_at`，失敗把遮蔽、截斷過的錯誤寫進 `error` 並
  拋出，由背景工作依退避重試。processor 要寫業務資料時一律經 `JobContext.run_system`。

保存期限（子專案 5 Task 17）：排程 `integrations.purge_inbound` 每日 03:45（台北）刪除收到超過
`EVENT_RETENTION`（30 天）的 `inbound_event`（綠界最多重送 3 天，之後去重已不需要），以及超過
`REJECT_RETENTION`（90 天）的 `inbound_reject` 計數。

來源以 `register_source(InboundSource(...))` 在模組匯入時登記。`verify(db, settings, route_token,
fields, raw_body)` 的 `fields`：`application/x-www-form-urlencoded` 的請求是表單欄位，其他請求是
請求標頭（鍵一律小寫）。`verify` 回傳的 `VerifiedInbound.body` 會原樣存進資料庫，來源要先移除或
遮蔽其中的密鑰與檢查碼；`HookRejected` 只帶白話原因，不帶請求內容。
"""

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from loguru import logger
from sqlalchemy import BigInteger, Column, DateTime, Engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Field, Session, SQLModel
from starlette.concurrency import run_in_threadpool

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.platform import jobs, redact
from src.platform.purge import delete_in_batches

PROCESS_KIND = "integrations.process_inbound"
PURGE_KIND = "integrations.purge_inbound"
EVENT_RETENTION = timedelta(days=30)
REJECT_RETENTION = timedelta(days=90)
PROCESS_MAX_ATTEMPTS = 8
# 路由碼只接受這些字元與長度；其他一律當成不存在的路由（也不寫進速率計數）
_ROUTE_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
_WINDOW = timedelta(minutes=1)
# 速率計數保留多久：開新視窗時順手刪掉更舊的列（亂試的路由碼不會一直累積）
_RATE_RETENTION = timedelta(hours=1)
_FORM = "application/x-www-form-urlencoded"


class InboundEventRow(SQLModel, table=True):
    __tablename__ = "inbound_event"

    id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    workspace_id: uuid.UUID
    source: str
    dedup_key: str
    received_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    body: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    processed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    attempts: int = 0
    error: str | None = None


@dataclass(frozen=True)
class VerifiedInbound:
    workspace_id: uuid.UUID
    dedup_key: str
    body: dict


class HookRejected(Exception):
    """簽章或路由碼不符。只帶白話原因，不帶請求內容（不會回給呼叫端，也不寫進資料庫）。"""


@dataclass(frozen=True)
class InboundSource:
    name: str
    verify: Callable[[Session, Settings, str, dict[str, str], bytes], VerifiedInbound]
    ok_body: str
    ok_media_type: str
    processor: Callable[[jobs.JobContext, InboundEventRow], None]


# 來源名稱 → 宣告；同名重複登記時取代
_SOURCES: dict[str, InboundSource] = {}


def register_source(src: InboundSource) -> None:
    _SOURCES[src.name] = src


def unregister_source(name: str) -> None:
    """移除來源（測試用）。"""
    _SOURCES.pop(name, None)


# --- 速率與拒絕計數（各自的短交易） ---------------------------------------------------------

# 視窗只會往前：別的程序已經開了較新的視窗時，這次請求計入那個視窗，不把它改回舊視窗
_RATE_HIT = text(
    "INSERT INTO inbound_rate (source, route_token, window_start, count) "
    "VALUES (:source, :token, :window, 1) "
    "ON CONFLICT (source, route_token) DO UPDATE SET "
    "count = CASE WHEN EXCLUDED.window_start > inbound_rate.window_start "
    "THEN 1 ELSE inbound_rate.count + 1 END, "
    "window_start = GREATEST(inbound_rate.window_start, EXCLUDED.window_start) "
    "RETURNING count, window_start"
)
# 清掉過期的計數：只刪沒有被別的交易鎖住的列（不等鎖、不會與計數的交易互相等待而死結），
# 一次最多 _PURGE_BATCH 列
_PURGE_BATCH = 500
_RATE_PURGE = text(
    "DELETE FROM inbound_rate WHERE ctid IN (SELECT ctid FROM inbound_rate "
    "WHERE window_start < :before LIMIT :batch FOR UPDATE SKIP LOCKED)"
)


def _window_start(now: datetime) -> datetime:
    return now.replace(second=0, microsecond=0)


def _purge_rate(engine: Engine, before: datetime) -> None:
    """盡力清除過期的速率計數；失敗（例如鎖逾時）就略過，不影響這次通知。"""
    try:
        with Session(engine) as db:
            db.execute(_RATE_PURGE, {"before": before, "batch": _PURGE_BATCH})
            db.commit()
    except SQLAlchemyError:
        logger.info("inbound 速率計數清理略過")


def _hit_rate(engine: Engine, source: str, token: str, now: datetime, limit: int) -> None:
    with Session(engine) as db:
        count, window = db.execute(
            _RATE_HIT, {"source": source, "token": token, "window": _window_start(now)}
        ).one()
        db.commit()
    if count == 1:
        # 計數已經提交；清理在自己的交易裡做
        _purge_rate(engine, window - _RATE_RETENTION)
    if count > limit:
        retry_ms = max(1, int((window + _WINDOW - now) / timedelta(milliseconds=1)))
        raise Problem(429, "rate_limit", "通知太頻繁，請稍後再送", retry_ms)


def _count_reject(engine: Engine, source: str, now: datetime) -> None:
    with Session(engine) as db:
        db.execute(
            text(
                "INSERT INTO inbound_reject (source, day, count) VALUES (:source, :day, 1) "
                "ON CONFLICT (source, day) DO UPDATE SET count = inbound_reject.count + 1"
            ),
            {"source": source, "day": now.astimezone(jobs.TAIPEI).date()},
        )
        db.commit()


# --- 收件 ----------------------------------------------------------------------------------

_INSERT_EVENT = text(
    "INSERT INTO inbound_event (workspace_id, source, dedup_key, received_at, body) "
    "VALUES (:workspace_id, :source, :dedup_key, :now, CAST(:body AS jsonb)) "
    "ON CONFLICT (workspace_id, source, dedup_key) DO NOTHING RETURNING id"
)


def _fields(content_type: str, headers: dict[str, str], raw: bytes) -> dict[str, str]:
    """表單請求回表單欄位，其他回請求標頭（鍵小寫）。表單解不開時拋 `HookRejected`。"""
    if content_type.split(";", 1)[0].strip().casefold() != _FORM:
        return headers
    try:
        return dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
    except (UnicodeDecodeError, ValueError):
        raise HookRejected("表單內容無法解讀") from None


def _accept(
    engine: Engine,
    settings: Settings,
    src: InboundSource,
    token: str,
    content_type: str,
    headers: dict[str, str],
    raw: bytes,
    now: datetime,
) -> None:
    """驗簽章；通過就去重寫入並排入處理工作。不通過拋 `HookRejected`，不留任何內容。"""
    with Session(engine) as db:
        verified = src.verify(db, settings, token, _fields(content_type, headers, raw), raw)
        # verify 只讀；之前的讀取交易在這裡結束，寫入在乾淨的交易裡做
        db.rollback()
        event_id = db.execute(
            _INSERT_EVENT,
            {
                "workspace_id": verified.workspace_id,
                "source": src.name,
                "dedup_key": verified.dedup_key,
                "now": now,
                "body": json.dumps(verified.body, ensure_ascii=False),
            },
        ).scalar_one_or_none()
        if event_id is not None:
            jobs.insert_job(
                db,
                PROCESS_KIND,
                {"inbound_event_id": event_id},
                company_id=verified.workspace_id,
                dedup_key=f"inbound:{event_id}",
                now=now,
            )
        db.commit()


async def _read_limited(request: Request, limit: int) -> bytes:
    """邊讀邊算，超過上限就停（宣告的 Content-Length 不可信，分段傳送也沒有它）。"""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise Problem(413, "payload_too_large", "通知內容太大")
        chunks.append(chunk)
    return b"".join(chunks)


router = APIRouter()


@router.post("/api/hooks/{source}/{route_token}")
async def receive(source: str, route_token: str, request: Request) -> Response:
    src = _SOURCES.get(source)
    if src is None or _ROUTE_TOKEN.fullmatch(route_token) is None:
        raise Problem(404, "not_found", "找不到指定的 API")
    settings: Settings = request.app.state.settings
    engine: Engine = request.app.state.engine
    config = settings.integrations
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > config.hook_body_limit:
        raise Problem(413, "payload_too_large", "通知內容太大")
    now = clock.utcnow()
    await run_in_threadpool(
        _hit_rate, engine, src.name, route_token, now, config.hook_rate_per_minute
    )
    raw = await _read_limited(request, config.hook_body_limit)
    headers = {key.casefold(): value for key, value in request.headers.items()}
    content_type = request.headers.get("content-type", "")
    try:
        await run_in_threadpool(
            _accept, engine, settings, src, route_token, content_type, headers, raw, now
        )
    except HookRejected:
        await run_in_threadpool(_count_reject, engine, src.name, now)
        # 應用程式日誌只記來源，不記路由碼、原因與內容。網址裡的路由碼另由存取日誌的過濾器
        # 遮蔽（uvicorn：core/logs.py；nginx：frontend/nginx.conf 的 log_format）
        logger.info("inbound {} rejected", src.name)
        raise Problem(401, "hook_signature_invalid", "通知的簽章不符") from None
    return Response(content=src.ok_body, media_type=src.ok_media_type)


# --- 處理 ----------------------------------------------------------------------------------


def _load(engine: Engine, event_id: int) -> InboundEventRow | None:
    with Session(engine) as db:
        row = db.get(InboundEventRow, event_id)
        if row is not None:
            db.expunge(row)
        return row


def _record(engine: Engine, event_id: int, *, processed_at: datetime | None, error: str | None):
    with Session(engine) as db:
        db.execute(
            text(
                "UPDATE inbound_event SET processed_at = :processed_at, error = :error "
                "WHERE id = :id"
            ),
            {"id": event_id, "processed_at": processed_at, "error": error},
        )
        db.commit()


def process_job(ctx: jobs.JobContext) -> None:
    event_id = int(ctx.job.payload["inbound_event_id"])
    with Session(ctx.engine) as db:
        db.execute(
            text("UPDATE inbound_event SET attempts = attempts + 1 WHERE id = :id"),
            {"id": event_id},
        )
        db.commit()
    row = _load(ctx.engine, event_id)
    if row is None or row.processed_at is not None:
        return
    src = _SOURCES.get(row.source)
    try:
        if src is None:
            raise RuntimeError(f"進站來源 {row.source} 尚未登記")
        src.processor(ctx, row)
    except Exception as exc:
        _record(ctx.engine, event_id, processed_at=None, error=redact.error_text(exc, ctx.settings))
        raise
    _record(ctx.engine, event_id, processed_at=clock.utcnow(), error=None)


jobs.register_kind(PROCESS_KIND, process_job, max_attempts=PROCESS_MAX_ATTEMPTS)


# --- 保存期限 --------------------------------------------------------------------------------


def purge(db: Session, now: datetime) -> tuple[int, int]:
    """刪除過期的通知與拒絕計數（分批、每批各自提交），回傳 (通知筆數, 計數筆數)。"""
    events = delete_in_batches(
        db, "inbound_event", "received_at < :cutoff", {"cutoff": now - EVENT_RETENTION}
    )
    rejects = delete_in_batches(
        db,
        "inbound_reject",
        "day < :day",
        {"day": (now - REJECT_RETENTION).astimezone(jobs.TAIPEI).date()},
    )
    return events, rejects


def purge_job(ctx: jobs.JobContext) -> None:
    with Session(ctx.engine) as db:
        purge(db, clock.utcnow())


jobs.register_kind(PURGE_KIND, purge_job, max_attempts=3)
jobs.schedule(PURGE_KIND, daily_at=time(3, 45))
