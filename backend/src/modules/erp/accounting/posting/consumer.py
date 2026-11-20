"""事件讀取方 `accounting.posting`（細部設計 §5.4）。

`handle(db, event, settings)` 以 `events.run_system(db.get_bind(), settings, event,
action="posting.post_event", …, key=f"posting:{event.id}", on_behalf_of_account_id=
event.actor_account_id)` 進入命令管線（公司固定是事件所屬的公司），由 `engine.post_event` 入帳；
入帳失敗記在 `acc_posting_log`（`failed`），不拋出、不卡住游標。沒有啟用會計的公司的事件直接略過
（不寫入帳紀錄）。

代表的帳號已被移出公司時，`run_system` 在執行命令前回 403 `permission_denied`（收據還沒寫入）。
入帳不能因此被擋：只在「事件有觸發者、收到 403 `permission_denied`」時，以**同一把 key、同一份
payload**、`on_behalf_of_account_id=None` 重試一次，以純系統身分入帳（傳票仍記原操作人）。
不在執行前先查成員資格：查與執行之間仍有競爭，「先照原樣執行、被拒再降級」與 `run_system` 的
檢查一致。其他錯誤（不是 Problem 的例外、管線本身的 429／403）：命令交易已回滾，另開交易把
事件記為 `failed`（`posting_error`，`engine.record_failure`），讓它出現在入帳待處理；例外照樣
往外丟（`consume` 記 `evt_consumer_failure`、游標前進）。

命令 `posting.post_event`（`accounting:write`，transition，「自動入帳」，`allow_system=True`）；
手動觸發：`python -m src.cli jobs run-once --kind events.consume:accounting.posting`。

**建立公司之後才啟用會計（SP6 使用者決定 (c)，補上 SP3 裁定 T6-M5 的缺口）**：會計沒有啟用時
這個讀取方照樣讀過公司的事件（不寫入帳紀錄、游標照常前進）。啟用會計的命令排入背景工作
`accounting.posting_backfill`（`backfill`），在命令提交之後把這家公司的游標退回 0，讓讀取方從頭
再讀一次公司所有的事件，經過同一個 `engine.post_event` 補上傳票（每筆記在單據當天；已入帳或
不需要入帳的事件直接略過，同一把收據 key，重複處理不會重複入帳）。退回游標不在啟用命令的
交易裡做：讀取方處理事件時先鎖游標、再進命令管線鎖公司列，啟用命令已持有公司列鎖，在命令裡
等游標鎖會互相等待。最近一筆工作還沒完成（`queued|running|failed|dead`）時，讀取方對這家公司
暫停（`events.Paused`，不推進游標），所以啟用之後的新事件不會比它們的原單據先入帳。工作放棄
（`dead`）時入帳待處理與月結第 1 步顯示問題，命令 `posting.backfill_retry`（「重新補傳票」）
再排一次。開帳日改早、因開帳日而不需要入帳的事件要重新處理時也排入同一個工作。
"""

import uuid
from datetime import datetime
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.erp.accounting.posting import engine
from src.platform import commands, events, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

NAME = "accounting.posting"
MODULE = "accounting"
ACTION = "posting.post_event"
BACKFILL = "accounting.posting_backfill"

commands.register_production(
    MODULE,
    # 唯讀前已過帳單據的自動入帳不能因唯讀而停（子專案 6，`limits.READ_ONLY_REQUIRED`）
    Command(
        ACTION,
        "accounting:write",
        "transition",
        label="自動入帳",
        allow_system=True,
        allowed_when_read_only=True,
    ),
)


def key_of(event_id: int, generation: int | None = None) -> str:
    """系統身分的收據 key。開帳日改早、要重新處理的事件（`opening_moved`）帶入帳紀錄的
    `row_version`，否則上一次（記為不需要入帳）的收據會讓命令不再執行。"""
    return f"posting:{event_id}" if generation is None else f"posting:{event_id}:{generation}"


_REOPENED = text(
    "SELECT row_version FROM acc_posting_log"
    " WHERE event_id = :e AND status = 'failed' AND code = :code"
)


def _generation(db: Session, event: BusinessEventRow) -> int | None:
    value = db.execute(_REOPENED, {"e": event.id, "code": engine.CODE_OPENING_MOVED}).scalar()
    return int(value) if isinstance(value, int) else None


def post_event_command(ctx: CommandContext, payload: dict[str, Any]) -> str | None:
    """命令 `posting.post_event` 的 handler：`payload = {event_id, original_actor_account_id}`。"""
    event_id = payload.get("event_id")
    raw_actor = payload.get("original_actor_account_id")
    actor = uuid.UUID(raw_actor) if isinstance(raw_actor, str) and raw_actor else None
    outcome = engine.post_event(ctx, event_id, original_actor_account_id=actor)  # type: ignore[arg-type]
    return str(outcome.voucher_id) if outcome.voucher_id is not None else None


def _accounting_enabled(db: Session, company_id: uuid.UUID) -> bool:
    modules = db.execute(
        text("SELECT modules FROM workspace WHERE id = :c"), {"c": company_id}
    ).scalar()
    return isinstance(modules, list) and MODULE in modules


_BACKFILL_STATUS = text(
    "SELECT status FROM bg_job WHERE kind = :k AND company_id = :c ORDER BY id DESC LIMIT 1"
)
DEAD = "dead"
BACKFILL_DEAD_MESSAGE = (
    "補上傳票的背景工作沒有完成，系統暫停這家公司的自動入帳。請按「重新補傳票」；"
    "一直失敗請聯絡系統管理員"
)
BACKFILL_DEAD_SHORT = "補上傳票的背景工作沒有完成，自動入帳暫停中"


def backfill_status(db: Session, company_id: uuid.UUID) -> str | None:
    """這家公司最近一筆補傳票工作的狀態；沒有（或已完成、完成紀錄已清掉）時 None。"""
    value = db.execute(_BACKFILL_STATUS, {"k": BACKFILL, "c": company_id}).scalar()
    return value if isinstance(value, str) and value != "done" else None


def _backfill_pending(db: Session, company_id: uuid.UUID) -> bool:
    # 最近一筆補傳票的工作還沒完成（含已放棄的 `dead`：不悄悄跳過補傳票，改由入帳待處理與月結
    # 顯示問題、按「重新補傳票」再排一次）
    return backfill_status(db, company_id) is not None


def enqueue_backfill(db: Session, company_id: uuid.UUID, now: datetime) -> None:
    """排入補傳票的工作（在呼叫端的交易內）。"""
    jobs.insert_job(
        db,
        BACKFILL,
        {},
        company_id=company_id,
        dedup_key=f"{BACKFILL}:{now.isoformat()}",
        now=now,
    )


RETRY_BACKFILL = "posting.backfill_retry"
commands.register_production(
    MODULE,
    Command(RETRY_BACKFILL, "accounting:write", "transition", label="重新補傳票"),
)


def retry_backfill(ctx: CommandContext, _payload: dict[str, Any]) -> str:
    """命令 `posting.backfill_retry`：最近一筆補傳票的工作已放棄（`dead`）時再排一次；
    其他情況 409 `backfill_not_failed`。"""
    company_id = ctx.require_workspace().id
    if backfill_status(ctx.db, company_id) != DEAD:
        raise Problem(
            409, "backfill_not_failed", "補上傳票的工作沒有失敗，不需要重新執行；請重新整理"
        )
    enqueue_backfill(ctx.db, company_id, ctx.now)
    return str(company_id)


def handle(db: Session, event: BusinessEventRow, settings: Settings) -> None:
    # 沒有啟用會計的公司：事件不入帳（游標照常前進，不記失敗）
    if not _accounting_enabled(db, event.company_id):
        return
    # 剛啟用會計、補傳票的工作還沒把游標退回：停在這個事件，等退回後從頭依序處理（原單據一定
    # 先於作廢、折讓入帳）；不記失敗、下一輪再試
    if _backfill_pending(db, event.company_id):
        raise events.Paused()
    key = key_of(event.id, _generation(db, event))
    actor = event.actor_account_id
    payload = {
        "event_id": event.id,
        "original_actor_account_id": str(actor) if actor else None,
    }

    def run(on_behalf: uuid.UUID | None) -> None:
        events.run_system(
            db.get_bind(),  # type: ignore[arg-type]
            settings,
            event,
            action=ACTION,
            handler=post_event_command,
            payload=payload,
            key=key,
            on_behalf_of_account_id=on_behalf,
        )

    try:
        try:
            run(actor)
        except Problem as exc:
            if actor is None or exc.status != 403 or exc.code != "permission_denied":
                raise
            # 代表的帳號已不在公司：同一把 key、同一份 payload，以純系統身分重試一次
            run(None)
    except Exception as exc:
        # 命令交易已整筆回滾（入帳紀錄也一起）：另開交易記為 failed，讓它出現在入帳待處理；
        # 例外照樣往外丟，`consume` 記下 evt_consumer_failure（診斷用）並推進游標
        kind = exc.code if isinstance(exc, Problem) else type(exc).__name__
        try:
            engine.record_failure(db.get_bind(), event, kind)  # type: ignore[arg-type]
        except Exception:
            # 連失敗紀錄都寫不進去（例如資料庫斷線）時，保留原本的例外讓 evt_consumer_failure 記下
            logger.exception("無法記錄入帳失敗：event {}", event.id)
        raise


_REWIND = text(
    "UPDATE evt_consumer_cursor SET last_seq = 0, paused_until = NULL, updated_at = now()"
    " WHERE consumer = :n AND company_id = :c"
)


def backfill(ctx: jobs.JobContext) -> None:
    """背景工作 `accounting.posting_backfill`：把這家公司 `accounting.posting` 的游標退回 0
    （還沒有游標時讀取方本來就從頭讀）。只改讀取方的游標，不寫業務資料。"""
    company_id = ctx.job.company_id
    if company_id is None:
        return
    with ctx.engine.begin() as conn:
        conn.execute(_REWIND, {"n": NAME, "c": company_id})


jobs.register_kind(BACKFILL, backfill)
