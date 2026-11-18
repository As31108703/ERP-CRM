"""字軌：同步、新增與剩餘號碼（細部設計 §5.4 第 5 步、§5.5、§5.10；Task 9）。

號碼由加值中心配發，`einvoice_track` 只是加值中心字軌設定的快照，用來顯示剩餘號碼、預估用完
日期與號碼不足提醒。

- 用哪個環境：正式環境連線測試成功過（`live_ok_at`）就用正式環境，否則用測試環境（設定精靈
  第 5 步用測試金鑰同步，§2 情境 1）。
- `prepare_sync`／`record_sync`（`einvoice.track.sync`）：在取得公司寫入鎖之前以 `list_tracks`
  查本期與下期（或指定的一期），鎖內寫入快照。同一段（期別、字軌、起號）以加值中心的資料為準；
  這次沒有列出的舊資料列標記為 `absent`（字軌不能刪除），畫面與統計都略過。
- `prepare_add`／`record_sync`（`einvoice.track.add`）：先檢查區間（`validate_range`，綠界以 50 張
  為一組，§10 F10），通過後 `add_track`（可以安全重送）再同步該期。加值中心退回 422
  `track_rejected`，其他錯誤 502 `provider_error`；訊息都已遮蔽金鑰。
- `listing`：`{items, synced_at, warnings, actions}`。每列 `remaining = end − start + 1 − used`；
  `low` 與 `estimated_run_out` 以**整期**計算（同一期的每一段都相同，因為號碼不足是整期的事），
  而且只算現在就能開立的字軌（`entity.track_usable`：使用中或沒有狀態；大平台已授權但還沒設定、
  未啟用、暫停、審核中、停用的都不算，修正回合 1 I-1）：
  - `low`：該期能開立的剩餘張數少於該期能開立總張數的 10%；
  - `estimated_run_out`：最近 14 天系統開出的發票（不含撤回、外部登錄）的每日平均張數推估
    該期剩餘號碼用完的日期（`max(今天, 期初) + ceil(剩餘 ÷ 每日平均)`）；沒有開立紀錄或該期
    已經結束時為 null；晚於期末時為 null 並以 `enough_for_period: true` 表示夠用到期末
    （`run_out_label` 是畫面的一句話）。
  - 提醒：本期沒有能開立的字軌 `track_missing`、號碼不足 `track_low`、大平台已配號但還沒在
    加值中心設定或啟用 `track_not_set`。
"""

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice.entity import (
    TRACK_ABSENT,
    EinvoiceRow,
    EinvoiceTrackRow,
    track_usable,
)
from src.modules.einvoice.periods import (
    invoice_period,
    is_period,
    next_period,
    period_label,
    period_range,
    taipei_date,
)
from src.modules.einvoice.providers.base import EInvoiceProvider, ProviderError, TrackRange
from src.modules.einvoice.settings_service import (
    Environment,
    get_setting,
    open_provider,
    provider_problem,
)
from src.modules.erp.common import routes
from src.platform import audit, redact
from src.platform.context import CommandContext

SYNC = "einvoice.track.sync"
ADD = "einvoice.track.add"
TARGET = "einvoice_track"

MSG_RANGE = "起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）"
MSG_TRACK = "字軌是兩個英文大寫字母，例如 AB"
MSG_PERIOD = "期別是民國年加雙數月，例如 11512 代表 115 年 11–12 月"
MSG_FIELDS = "請填期別、字軌、起始號碼與結束號碼"
GROUP = 50
NUMBER_MAX = 99_999_999
RATE_DAYS = 14
LOW_PERCENT = 10
# 大平台已配號、還沒在加值中心設定（authorized）或還沒啟用（not_enabled）：提醒去設定
NOT_SET = frozenset({"authorized", "not_enabled"})
STATUS_LABELS: dict[str, str] = {
    "in_use": "使用中",
    "not_enabled": "已設定、尚未啟用",
    "disabled": "已停用",
    "paused": "暫停使用",
    "pending_review": "審核中",
    "review_rejected": "審核不通過",
    "authorized": "已授權、尚未設定",
    "unknown": "狀態不明（請到綠界廠商後台確認）",
}
_TRACK_RE = re.compile(r"[A-Z]{2}", re.ASCII)
ADD_KEYS = frozenset({"period", "track", "start_no", "end_no"})

audit.register_target(TARGET, "字軌")


def _range_invalid(message: str = MSG_RANGE) -> Problem:
    return Problem(422, "track_range_invalid", message)


def environment_for(db: Session, company_id: uuid.UUID) -> Environment:
    row = get_setting(db, company_id)
    return "live" if row.live_ok_at is not None else "test"


def default_periods(now: datetime) -> list[str]:
    current = invoice_period(taipei_date(now))
    return [current, next_period(current)]


# --- 檢查 -----------------------------------------------------------------------------------


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _range_invalid()
    if not 0 <= value <= NUMBER_MAX:
        raise _range_invalid()
    return value


def validate_range(body: dict[str, Any]) -> TrackRange:
    """新增字軌區間的內容；不對 422 `track_range_invalid`。"""
    if set(body) != ADD_KEYS:
        raise _range_invalid(MSG_FIELDS)
    period, track = body["period"], body["track"]
    if not is_period(period):
        raise _range_invalid(MSG_PERIOD)
    if not isinstance(track, str) or _TRACK_RE.fullmatch(track) is None:
        raise _range_invalid(MSG_TRACK)
    start, end = _number(body["start_no"]), _number(body["end_no"])
    if start % GROUP != 0 or end % GROUP != GROUP - 1 or end <= start:
        raise _range_invalid()
    return TrackRange(period=period, track=track, start_no=start, end_no=end)


def parse_sync_body(body: dict[str, Any]) -> list[str] | None:
    """`{period?}`；沒給期別回 None（同步本期與下期）。"""
    if not set(body) <= {"period"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    if "period" not in body or body["period"] is None:
        return None
    if not is_period(body["period"]):
        raise Problem(422, "payload_invalid", MSG_PERIOD)
    return [body["period"]]


# --- 呼叫加值中心（鎖外）---------------------------------------------------------------------


@dataclass(frozen=True)
class PreparedSync:
    periods: tuple[str, ...]
    ranges: dict[str, list[TrackRange]]
    added: TrackRange | None = None


def provider_for(engine: Engine, settings: Settings, company_id: uuid.UUID) -> EInvoiceProvider:
    """這家公司目前環境的加值中心（讀完就結束讀取交易；同步字軌與每日比對共用）。"""
    with Session(engine) as db:
        try:
            environment = environment_for(db, company_id)
        finally:
            db.rollback()
    provider, _print = open_provider(engine, settings, company_id, environment)
    return provider


def fetch_ranges(
    provider: EInvoiceProvider, periods: list[str], settings: Settings
) -> dict[str, list[TrackRange]]:
    """向加值中心查各期的字軌；失敗 502 `provider_error`（同步字軌與每日比對共用）。"""
    try:
        return {period: list(provider.list_tracks(period)) for period in periods}
    except ProviderError as err:
        raise provider_problem(settings, err) from None


def prepare_sync(
    engine: Engine, settings: Settings, company_id: uuid.UUID, body: dict[str, Any]
) -> PreparedSync:
    """`before_lock`：查加值中心的字軌設定（不寫入）。"""
    periods = parse_sync_body(body) or default_periods(clock.utcnow())
    provider = provider_for(engine, settings, company_id)
    return PreparedSync(tuple(periods), fetch_ranges(provider, periods, settings))


def prepare_add(
    engine: Engine, settings: Settings, company_id: uuid.UUID, body: dict[str, Any]
) -> PreparedSync:
    """`before_lock`：檢查區間 → `add_track` → 查該期字軌（不寫入）。"""
    rng = validate_range(body)
    provider = provider_for(engine, settings, company_id)
    try:
        provider.add_track(rng)
    except ProviderError as err:
        if err.kind == "rejected":
            message = redact.redact(err.message, redact.settings_secrets(settings))
            raise Problem(422, "track_rejected", message[: redact.ERROR_MAX]) from None
        raise provider_problem(settings, err) from None
    return PreparedSync((rng.period,), fetch_ranges(provider, [rng.period], settings), rng)


# --- 寫入快照（鎖內）-------------------------------------------------------------------------


def _key(rng: TrackRange) -> tuple[str, str, int]:
    return (rng.period, rng.track, rng.start_no)


def record_sync(ctx: CommandContext, prepared: PreparedSync) -> str:
    company_id = ctx.require_workspace().id
    seen: dict[tuple[str, str, int], TrackRange] = {}
    for period in prepared.periods:
        for rng in prepared.ranges.get(period, []):
            if rng.period == period:
                seen[_key(rng)] = rng
    for rng in seen.values():
        row = ctx.db.get(EinvoiceTrackRow, (company_id, rng.period, rng.track, rng.start_no))
        if row is None:
            row = EinvoiceTrackRow(
                company_id=company_id,
                period=rng.period,
                track=rng.track,
                start_no=rng.start_no,
                end_no=rng.end_no,
            )
        row.end_no = rng.end_no
        row.invoice_type = rng.invoice_type
        row.provider_status = rng.status
        row.used_count = max(0, rng.used_count)
        row.synced_at = ctx.now
        ctx.db.add(row)
    stale = ctx.db.execute(
        select(EinvoiceTrackRow).where(
            EinvoiceTrackRow.company_id == company_id,
            EinvoiceTrackRow.period.in_(prepared.periods),  # type: ignore[attr-defined]
        )
    ).scalars()
    for row in stale:
        if (row.period, row.track, row.start_no) not in seen:
            row.provider_status = TRACK_ABSENT
            row.synced_at = ctx.now
            ctx.db.add(row)
    ctx.db.flush()
    changes: dict[str, Any] = {"periods": list(prepared.periods), "ranges": len(seen)}
    if prepared.added is not None:
        added = prepared.added
        changes["added"] = {
            "period": added.period,
            "track": added.track,
            "start_no": added.start_no,
            "end_no": added.end_no,
        }
    audit.note(ctx, target_kind=TARGET, target_id=str(company_id), changes=changes)
    return str(company_id)


# --- 讀取 -----------------------------------------------------------------------------------


def daily_rate_count(db: Session, company_id: uuid.UUID, now: datetime) -> int:
    """最近 14 天系統開出的發票張數（占用字軌號碼的：不含撤回與外部登錄）。"""
    count = db.execute(
        select(func.count())
        .select_from(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.origin == "system",
            EinvoiceRow.number.is_not(None),  # type: ignore[union-attr]
            EinvoiceRow.status != "withdrawn",
            EinvoiceRow.issued_at >= now - timedelta(days=RATE_DAYS),  # type: ignore[operator]
        )
    ).scalar_one()
    return int(count)


def remaining_of(row: EinvoiceTrackRow) -> int:
    return max(0, row.end_no - row.start_no + 1 - row.used_count)


@dataclass(frozen=True)
class PeriodStat:
    total: int
    remaining: int
    low: bool
    estimated_run_out: date | None
    # 依目前的開立量，該期能開立的字軌夠用到期末（這時 `estimated_run_out` 為 None）
    enough_for_period: bool
    # 大平台已配號、還沒在加值中心設定或啟用的段數
    not_set: int


def period_stat(
    period: str, rows: list[EinvoiceTrackRow], issued_recent: int, today: date
) -> PeriodStat:
    usable = [r for r in rows if track_usable(r.provider_status)]
    total = sum(r.end_no - r.start_no + 1 for r in usable)
    remaining = sum(remaining_of(r) for r in usable)
    low = total > 0 and remaining * 100 < total * LOW_PERCENT
    not_set = sum(1 for r in rows if r.provider_status in NOT_SET)
    first, last = period_range(period)
    estimate: date | None = None
    enough = False
    if issued_recent > 0 and last >= today and total > 0:
        days = -(-remaining * RATE_DAYS // issued_recent)  # 無條件進位
        estimate = max(today, first) + timedelta(days=days)
        if estimate > last:
            # 字軌號碼只在該期有效：期末以後才用完，就是這一期夠用
            estimate, enough = None, True
    return PeriodStat(total, remaining, low, estimate, enough, not_set)


def run_out_label(stat: PeriodStat) -> str | None:
    if stat.estimated_run_out is not None:
        day = stat.estimated_run_out
        return f"依最近 14 天的開立量，預估 {day.month} 月 {day.day} 日用完"
    if stat.enough_for_period:
        return "依最近 14 天的開立量，目前的字軌夠用到期末"
    return None


def listing(ctx: CommandContext, period: str | None) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    if period is not None and not is_period(period):
        raise Problem(422, "query_invalid", "查詢條件不正確")
    periods = [period] if period is not None else default_periods(ctx.now)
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
    today = taipei_date(ctx.now)
    issued_recent = daily_rate_count(ctx.db, company_id, ctx.now)
    stats = {
        p: period_stat(p, [r for r in rows if r.period == p], issued_recent, today) for p in periods
    }
    items = [
        {
            "period": r.period,
            "period_label": period_label(r.period),
            "track": r.track,
            "start_no": r.start_no,
            "end_no": r.end_no,
            "status": r.provider_status,
            "status_label": STATUS_LABELS.get(r.provider_status or "", r.provider_status),
            "usable": track_usable(r.provider_status),
            "used_count": r.used_count,
            "remaining": remaining_of(r),
            "low": stats[r.period].low,
            "estimated_run_out": (
                stats[r.period].estimated_run_out.isoformat()
                if stats[r.period].estimated_run_out is not None
                else None
            ),
            "enough_for_period": stats[r.period].enough_for_period,
            "run_out_label": run_out_label(stats[r.period]),
        }
        for r in rows
    ]
    synced = max((r.synced_at for r in rows), default=None)
    return {
        "items": items,
        "synced_at": clock.iso(synced) if synced is not None else None,
        "warnings": _warnings(periods, stats, today),
        "actions": {
            "sync": routes.may_run(ctx, SYNC),
            "add": routes.may_run(ctx, ADD),
        },
    }


def _warnings(
    periods: list[str], stats: dict[str, PeriodStat], today: date
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    current = invoice_period(today)
    for p in periods:
        stat = stats[p]
        if p == current and stat.total == 0:
            out.append(
                {
                    "code": "track_missing",
                    "period": p,
                    "label": f"{period_label(p)}還沒有可用的字軌，請先在財政部電子發票整合服務平台"
                    "取號並授權給加值中心，再按「同步字軌」",
                }
            )
        elif stat.low:
            out.append(
                {
                    "code": "track_low",
                    "period": p,
                    "label": f"{period_label(p)}的字軌只剩 {stat.remaining} 張，少於一成；"
                    "請向國稅局申請增加配號，取號後在這裡新增字軌區間",
                }
            )
        if stat.not_set:
            out.append(
                {
                    "code": "track_not_set",
                    "period": p,
                    "label": f"{period_label(p)}有 {stat.not_set} 段字軌財政部已配號，"
                    "尚未在加值中心設定／啟用，還不能開立；請按「新增字軌區間」設定",
                }
            )
    return out
