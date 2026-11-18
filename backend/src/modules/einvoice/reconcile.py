"""存證確認與每日字軌比對（細部設計 §5.6「時限提醒」、§10 F3；Task 13）。週期工作（Asia/Taipei）
在 `jobs` 登記；平台層的排程工作以 `jobs.insert_job` 為每家公司排入工作（裁定 R-8）。

- `einvoice.store_sweep`（每 30 分鐘，`sweep`）：開立超過 1 小時、仍是 `issued`（還沒確認存證）的
  系統發票與折讓，各排入一筆 `einvoice.query`（`dedup_key` 含 30 分鐘時段，同一時段不重複排入）。
  只看電子發票設定為 `live`、有啟用電子發票模組的公司（T13 c6、M-5）。每家公司各取最多
  `SWEEP_PER_COMPANY` 筆（`row_number() OVER (PARTITION BY company_id …)`），沒查過的優先、查過
  的依上次排入查詢的時間（`store_checked_at`）往後排，再依開立時間；全平台每次發票與折讓各最多
  `SWEEP_BATCH` 筆，先取各家排第一的、再取排第二的。排入時寫 `store_checked_at`（只更新沒有被
  其他交易鎖住的列，`FOR UPDATE SKIP LOCKED`）。一家公司有大量查不到上傳的單據時，只會一直用掉
  自己的額度，不會擋住其他公司（T13 RR-I1）。
  查到加值中心已上傳大平台時記為 `stored`、寫 `stored_at`（`jobs.query_job`）。作廢被退件回到
  `issued` 的發票與折讓（T5 M-5）也由這裡重新確認。
- `einvoice.daily_reconcile`（每日 04:00，`schedule_reconcile`）：每家設定為 `live` 的公司排入一筆
  `einvoice.reconcile`（`dedup_key` 含日期）。
- `einvoice.reconcile`（`run_reconcile`）：先在交易外向加值中心查昨天與今天所屬期別的字軌
  （同 `tracks.prepare_sync`），再以系統命令 `einvoice.job.reconcile`（「每日發票比對」）寫入字軌
  快照、比對每段字軌加值中心的已用張數（`used_count`）與系統內號碼落在該段的發票數（含作廢、
  註銷；不含外部登錄與撤回），寫一筆 `einvoice_reconcile_run`（同一天重跑時更新那一列）。
  不符時 `detail.mismatches` 是「加值中心顯示字軌 AB 已用 120 張，系統只有 118 張」這樣的句子，
  「需要處理」清單列出最近一次不符的結果（`reconcile_mismatch`）。查加值中心之前先記下時間
  （`snapshot_at`）：比對時開立時間晚於它的發票可能不在加值中心的快照裡，「系統只有」以全部計、
  「系統卻有」只計快照之前開立的（T13 M-4，比對時剛好開出的發票不會被誤判）。
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, select

from src.core import clock
from src.modules.einvoice import issuing, tracks
from src.modules.einvoice.entity import (
    LIVE,
    TRACK_ABSENT,
    EinvoiceReconcileRunRow,
    EinvoiceTrackRow,
)
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.platform import jobs
from src.platform.context import CommandContext
from src.platform.jobs import JobContext

SWEEP_KIND = "einvoice.store_sweep"
DAILY_KIND = "einvoice.daily_reconcile"
RECONCILE_KIND = "einvoice.reconcile"
ACTION_RECONCILE = "einvoice.job.reconcile"
SWEEP_EVERY = timedelta(minutes=30)
SWEEP_AFTER = timedelta(hours=1)
SWEEP_BATCH = 1000
SWEEP_PER_COMPANY = 100
MSG_LESS = "加值中心顯示字軌 {track} 已用 {used} 張，系統只有 {count} 張"
MSG_MORE = "加值中心顯示字軌 {track} 已用 {used} 張，系統卻有 {count} 張"


def _slot(now: datetime) -> str:
    step = int(SWEEP_EVERY.total_seconds())
    epoch = int(now.timestamp())
    return clock.iso(datetime.fromtimestamp(epoch - epoch % step, tz=UTC))


# --- 存證確認 -------------------------------------------------------------------------------

_LIVE = (
    " AND EXISTS (SELECT 1 FROM einvoice_setting s JOIN workspace w ON w.id = s.company_id"
    " WHERE s.company_id = t.company_id AND s.status = 'live' AND 'einvoice' = ANY(w.modules))"
)


def _pick(table: str, where: str) -> Any:
    """每家公司各取 `:per` 筆、全部最多 `:n` 筆，寫入排入查詢的時間後回傳（company_id, id）。"""
    return text(
        f"WITH ranked AS (SELECT t.company_id, t.id, t.store_checked_at, t.issued_at,"
        f" row_number() OVER (PARTITION BY t.company_id"
        f" ORDER BY t.store_checked_at NULLS FIRST, t.issued_at, t.id) AS rn"
        f" FROM {table} t WHERE t.status = 'issued' AND t.issued_at <= :before{where}{_LIVE}),"
        f" chosen AS (SELECT id FROM ranked WHERE rn <= :per"
        f" ORDER BY rn, store_checked_at NULLS FIRST, issued_at, id LIMIT :n),"
        f" locked AS (SELECT t.id FROM {table} t JOIN chosen c ON c.id = t.id"
        f" WHERE t.status = 'issued' FOR UPDATE OF t SKIP LOCKED)"
        f" UPDATE {table} u SET store_checked_at = :now FROM locked l WHERE u.id = l.id"
        f" RETURNING u.company_id, u.id"
    )


_SWEEP_INVOICES = _pick("einvoice", " AND t.origin = 'system' AND t.number IS NOT NULL")
_SWEEP_ALLOWANCES = _pick("einvoice_allowance", "")


def sweep(engine: Any, now: datetime) -> int:
    """排入存證確認的查詢，回傳排入的筆數（同一時段已排入的不再排）。"""
    slot = _slot(now)
    count = 0
    with Session(engine) as db:
        params = {
            "before": now - SWEEP_AFTER,
            "n": SWEEP_BATCH,
            "per": SWEEP_PER_COMPANY,
            "now": now,
        }
        for company_id, invoice_id in db.execute(_SWEEP_INVOICES, params).all():
            inserted = jobs.insert_job(
                db,
                issuing.QUERY_KIND,
                {"company_id": str(company_id), "invoice_id": str(invoice_id)},
                company_id=company_id,
                dedup_key=f"{issuing.QUERY_KIND}:{invoice_id}:{slot}",
                now=now,
            )
            count += inserted is not None
        for company_id, allowance_id in db.execute(_SWEEP_ALLOWANCES, params).all():
            inserted = jobs.insert_job(
                db,
                issuing.QUERY_KIND,
                {"company_id": str(company_id), "allowance_id": str(allowance_id)},
                company_id=company_id,
                dedup_key=f"{issuing.QUERY_KIND}:allowance:{allowance_id}:{slot}",
                now=now,
            )
            count += inserted is not None
        db.commit()
    return count


def sweep_job(jctx: JobContext) -> None:
    sweep(jctx.engine, jctx.now)


# --- 每日比對 -------------------------------------------------------------------------------


def schedule_reconcile(engine: Any, now: datetime) -> int:
    """每家 `live` 公司排入一筆比對，回傳排入的筆數。"""
    run_on = taipei_date(now).isoformat()
    count = 0
    with Session(engine) as db:
        companies = db.execute(
            text(
                "SELECT s.company_id FROM einvoice_setting s"
                " JOIN workspace w ON w.id = s.company_id"
                " WHERE s.status = :live AND 'einvoice' = ANY(w.modules) ORDER BY s.company_id"
            ),
            {"live": LIVE},
        ).scalars()
        for company_id in companies:
            inserted = jobs.insert_job(
                db,
                RECONCILE_KIND,
                {"company_id": str(company_id), "run_on": run_on},
                company_id=company_id,
                dedup_key=f"{RECONCILE_KIND}:{run_on}",
                now=now,
            )
            count += inserted is not None
        db.commit()
    return count


def daily_job(jctx: JobContext) -> None:
    schedule_reconcile(jctx.engine, jctx.now)


def periods_for(now: datetime) -> list[str]:
    """比對的期別：昨天與今天所屬的期別（期初第一天也比對上一期的最後結果）。"""
    today = taipei_date(now)
    return sorted({invoice_period(today - timedelta(days=1)), invoice_period(today)})


_SYSTEM_COUNT = text(
    "SELECT count(*) AS total, count(*) FILTER (WHERE issued_at <= :at) AS before"
    " FROM einvoice WHERE company_id = :c AND period = :p AND origin = 'system'"
    " AND status <> 'withdrawn' AND number IS NOT NULL AND left(number, 2) = :t"
    " AND CAST(substr(number, 3) AS integer) BETWEEN :s AND :e"
)


def compare(
    ctx: CommandContext, periods: list[str], snapshot_at: datetime
) -> tuple[bool, dict[str, Any]]:
    company_id = ctx.require_workspace().id
    rows = list(
        ctx.db.execute(
            select(EinvoiceTrackRow)
            .where(
                EinvoiceTrackRow.company_id == company_id,
                EinvoiceTrackRow.period.in_(periods),  # type: ignore[attr-defined]
                EinvoiceTrackRow.provider_status.is_distinct_from(TRACK_ABSENT),  # type: ignore[union-attr]
            )
            .order_by(
                EinvoiceTrackRow.period,  # type: ignore[arg-type]
                EinvoiceTrackRow.track,  # type: ignore[arg-type]
                EinvoiceTrackRow.start_no,  # type: ignore[arg-type]
            )
        ).scalars()
    )
    segments: dict[tuple[str, str], int] = {}
    for row in rows:
        segments[(row.period, row.track)] = segments.get((row.period, row.track), 0) + 1
    ranges: list[dict[str, Any]] = []
    mismatches: list[str] = []
    for row in rows:
        counted = ctx.db.execute(
            _SYSTEM_COUNT,
            {
                "c": company_id,
                "p": row.period,
                "t": row.track,
                "s": row.start_no,
                "e": row.end_no,
                "at": snapshot_at,
            },
        ).one()
        total, before = int(counted.total), int(counted.before)
        # 快照之後才開出的可能不在加值中心的已用張數裡（M-4）
        system = total if total < row.used_count else min(total, max(before, row.used_count))
        ranges.append(
            {
                "period": row.period,
                "track": row.track,
                "start_no": row.start_no,
                "end_no": row.end_no,
                "provider_used": row.used_count,
                "system_count": system,
            }
        )
        if system != row.used_count:
            name = row.track
            if segments[(row.period, row.track)] > 1:
                name = f"{row.track}（{row.start_no:08d}–{row.end_no:08d}）"
            template = MSG_LESS if system < row.used_count else MSG_MORE
            mismatches.append(template.format(track=name, used=row.used_count, count=system))
    detail = {
        "periods": periods,
        "snapshot_at": clock.iso(snapshot_at),
        "ranges": ranges,
        "mismatches": mismatches,
    }
    return not mismatches, detail


def record(
    ctx: CommandContext, prepared: tracks.PreparedSync, run_on: str, snapshot_at: datetime
) -> str:
    """系統命令 `einvoice.job.reconcile`：寫入字軌快照、比對、寫比對紀錄（同一天更新）。"""
    company_id = ctx.require_workspace().id
    tracks.record_sync(ctx, prepared)
    ok, detail = compare(ctx, list(prepared.periods), snapshot_at)
    stmt = insert(EinvoiceReconcileRunRow.__table__).values(  # type: ignore[attr-defined]
        company_id=company_id,
        run_on=date.fromisoformat(run_on),
        ok=ok,
        detail=detail,
        created_at=ctx.now,
    )
    ctx.db.execute(
        stmt.on_conflict_do_update(
            index_elements=["company_id", "run_on"],
            set_={"ok": ok, "detail": detail, "created_at": ctx.now},
        )
    )
    ctx.db.flush()
    return str(company_id)


def run_reconcile(jctx: JobContext) -> None:
    payload = jctx.job.payload
    company_id = uuid.UUID(str(payload["company_id"]))
    run_on = str(payload.get("run_on") or taipei_date(jctx.now).isoformat())
    periods = periods_for(jctx.now)
    provider = tracks.provider_for(jctx.engine, jctx.settings, company_id)
    snapshot_at = clock.utcnow()
    prepared = tracks.PreparedSync(
        tuple(periods), tracks.fetch_ranges(provider, periods, jctx.settings)
    )
    jctx.run_system(
        company_id=company_id,
        action=ACTION_RECONCILE,
        handler=lambda ctx, _p: record(ctx, prepared, run_on, snapshot_at),
        payload={"run_on": run_on},
        key=f"{RECONCILE_KIND}:{run_on}:{jctx.job.id}:{jctx.job.attempts}",
    )
