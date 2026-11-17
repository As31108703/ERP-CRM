"""定期傳票（細部設計 §5.3「手動傳票與定期傳票」；第一版以它代替固定資產模組，§3 第 1 項）。

把一張已過帳的傳票存成範本（`acc_recurring`：名稱、摘要、明細 `lines`、每月幾號 `day_of_month`
1–28、下一次產生日 `next_run_on`），每日工作 `accounting.recurring`（06:00，台北）在到期日產生一張
**草稿**（`kind = "recurring"`，不自動過帳；出現在月結第 1 步的傳票草稿中）。

命令（`accounting:write`）：
- `recurring.create {from_voucher_id, name, day_of_month}`（create，「建立定期傳票」）
  → 定期傳票 id；
  來源要是這家公司已過帳的傳票（草稿或已作廢 422 `voucher_not_posted`；找不到 404），而且是
  使用者自己記的傳票（`can_source`：手動或定期傳票、還沒沖回；其他 422 `voucher_not_recurring`）；
- `recurring.update {name, day_of_month}`（update，「修改定期傳票」，`If-Match-Record`）；
- `recurring.archive {}`（transition，「停用定期傳票」，`If-Match-Record`）：之後不再產生；
- `recurring.generate`（create，「產生定期傳票草稿」，`allow_system=True`，沒有 HTTP 路由）：
  工作以 `JobContext.run_system`、key `recurring:{id}:{yyyymm}` 執行；`acc_recurring_run
  (recurring_id, yyyymm)` 唯一，同一個月份重跑只回傳已產生的草稿。

`next_run_on`：建立與修改時是今天（台北）起第一個 `day_of_month`，已經產生過的月份（與它之前的
月份）不再產生；
產生後是下一個月的 `day_of_month`。工作漏跑幾天時，下次執行會依序補上每個到期的月份。

HTTP（`/api/v1/accounting/recurring`）：
- `GET` → `{items: [{id, name, summary, day_of_month, next_run_on, row_version, source_voucher:
  {id, doc_no} | null, actions: [{verb: "update"|"archive", label}], warnings: [{code, label}]}],
  create_actions: [{verb:
  "create", label: "建立定期傳票"}]}`（停用的不列出；動作依身分過濾）；
- `POST {from_voucher_id, name, day_of_month}` → `{result: id}`；
- `PATCH /{id} {name, day_of_month}`、`POST /{id}/archive {}`（`If-Match-Record`）。
"""

import uuid
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from loguru import logger
from sqlalchemy import Column, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.voucher import messages, periods, service
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import docs, master, routes
from src.modules.erp.common.master import tz
from src.platform import audit, commands, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "accounting"
WRITE = "accounting:write"
CREATE = "recurring.create"
UPDATE = "recurring.update"
ARCHIVE = "recurring.archive"
GENERATE = "recurring.generate"
CREATE_LABEL = "建立定期傳票"
UPDATE_LABEL = "修改"
ARCHIVE_LABEL = "停用"
SOURCE = "recurring"
NAME_MAX = 80
DAY_MIN, DAY_MAX = 1, 28
JOB_KIND = "accounting.recurring"

commands.register_production(
    MODULE,
    Command(CREATE, WRITE, "create", label=CREATE_LABEL),
    Command(UPDATE, WRITE, "update", label="修改定期傳票"),
    Command(ARCHIVE, WRITE, "transition", label="停用定期傳票"),
    Command(GENERATE, WRITE, "create", label="產生定期傳票草稿", allow_system=True),
)
audit.register_target("recurring", "定期傳票")
audit.register_table("acc_recurring", ("name", "day_of_month", "next_run_on", "archived_at"))


class RecurringRow(SQLModel, table=True):
    __tablename__ = "acc_recurring"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str
    summary: str
    lines: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    day_of_month: int
    next_run_on: date | None = None
    source_voucher_id: uuid.UUID | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    last_failure: str | None = None
    last_failed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    row_version: int = 1


class RecurringRunRow(SQLModel, table=True):
    __tablename__ = "acc_recurring_run"

    company_id: uuid.UUID = Field(primary_key=True)
    recurring_id: uuid.UUID = Field(primary_key=True)
    yyyymm: str = Field(primary_key=True)
    voucher_id: uuid.UUID
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


# --- 日期 -------------------------------------------------------------------------------------


def _month_after(d: date) -> tuple[int, int]:
    return (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)


def next_run(day: int, today: date, done: set[str] | None = None) -> date:
    """今天起第一個 `day` 號；已經產生過的月份（`done`，`yyyymm`）與它們之前的月份都跳過。"""
    start = today
    if done:
        last = max(done)
        start = max(today, date(*_month_after(date(int(last[:4]), int(last[4:]), 1)), 1))
    candidate = date(start.year, start.month, day)
    if candidate < start:
        candidate = date(*_month_after(candidate), day)
    return candidate


def _today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


# --- 驗證 -------------------------------------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張定期傳票，可能已被刪除或不屬於這家公司")


def _name(value: object) -> str:
    text_ = value.strip() if isinstance(value, str) else ""
    if not text_ or len(text_) > NAME_MAX:
        raise _invalid(f"請取一個名稱，例如「每月折舊」（{NAME_MAX} 字以內）")
    return text_


def _day(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not DAY_MIN <= value <= DAY_MAX:
        raise _invalid(f"每月幾號要填 {DAY_MIN} 到 {DAY_MAX} 之間的整數（29 號以後不是每個月都有）")
    return value


def _lines_json(lines: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "account_id": str(line.account_id),
            "debit": line.debit,
            "credit": line.credit,
            "party_kind": line.party_kind,
            "party_id": str(line.party_id) if line.party_id is not None else None,
            "memo": line.memo,
        }
        for line in lines
    ]


def _lines_in(raw: list[dict[str, Any]]) -> list[LineIn]:
    return [
        LineIn(
            account_id=uuid.UUID(item["account_id"]),
            debit=int(item["debit"]),
            credit=int(item["credit"]),
            party_kind=item.get("party_kind"),
            party_id=uuid.UUID(item["party_id"]) if item.get("party_id") else None,
            memo=item.get("memo"),
        )
        for item in raw
    ]


def _load(ctx: CommandContext, rid: object, expect_version: int | None = None) -> RecurringRow:
    return master.load_row(
        ctx,
        RecurringRow,
        {"company_id": ctx.require_workspace().id},
        rid,
        _missing(),
        expect_version=expect_version,
    )


def _done_months(db: Session, company_id: uuid.UUID, rid: uuid.UUID) -> set[str]:
    stmt = select(RecurringRunRow.yyyymm).where(
        RecurringRunRow.company_id == company_id, RecurringRunRow.recurring_id == rid
    )
    return set(db.execute(stmt).scalars())


def _archived() -> Problem:
    return Problem(409, "record_archived", "這張定期傳票已經停用")


# --- 命令 -------------------------------------------------------------------------------------

# 可以當定期傳票範本的傳票種類：使用者自己記的傳票（調整產生的更正傳票沿用原種類）
SOURCE_KINDS = frozenset({messages.MANUAL, messages.RECURRING})


def can_source(voucher: VoucherRow) -> bool:
    """這張傳票能不能設成定期傳票（傳票頁的「建立定期傳票」與 `recurring.create` 用同一個規則）：
    已過帳、還沒沖回、是手動傳票或定期傳票產生的傳票。結帳、營業稅結轉、開帳、沖回與業務單據的
    自動傳票由系統產生，複製成每月草稿會繞過它們的保護，也會產生沒有單據的應收應付。"""
    return (
        voucher.status == messages.POSTED
        and voucher.kind in SOURCE_KINDS
        and voucher.reversed_by_voucher_id is None
    )


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    if not set(body) <= {"from_voucher_id", "name", "day_of_month"}:
        raise _invalid("欄位不正確")
    name = _name(body.get("name"))
    day = _day(body.get("day_of_month"))
    voucher = service.load(ctx, body.get("from_voucher_id"))
    if voucher.status != messages.POSTED:
        raise Problem(
            422,
            "voucher_not_posted",
            "定期傳票要從已過帳的傳票建立；這張傳票是"
            f"『{messages.STATUS_LABELS[voucher.status]}』，請先過帳",
        )
    if not can_source(voucher):
        raise Problem(
            422,
            "voucher_not_recurring",
            "只有自己記的傳票（手動傳票或定期傳票產生的傳票）可以設成定期傳票；系統產生的傳票"
            "（結帳、營業稅結轉、開帳、沖回、單據自動產生）與已經沖回的傳票不行",
        )
    lines = service.lines_of(ctx.db, voucher.company_id, voucher.id)
    row = RecurringRow(
        company_id=voucher.company_id,
        id=uuid.uuid4(),
        name=name,
        summary=voucher.summary,
        lines=_lines_json(lines),
        day_of_month=day,
        next_run_on=next_run(day, _today(ctx)),
        source_voucher_id=voucher.id,
        created_by=docs.account_id(ctx),
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return str(row.id)


def update(ctx: CommandContext, rid: str, body: dict[str, Any], version: int) -> str:
    if not set(body) <= {"name", "day_of_month"}:
        raise _invalid("欄位不正確")
    name = _name(body.get("name"))
    day = _day(body.get("day_of_month"))
    row = _load(ctx, rid, version)
    if row.archived_at is not None:
        raise _archived()
    row.name = name
    if day != row.day_of_month:
        row.day_of_month = day
        row.next_run_on = next_run(day, _today(ctx), _done_months(ctx.db, row.company_id, row.id))
    docs.touch(ctx, row)
    ctx.db.flush()
    return str(row.id)


def archive(ctx: CommandContext, rid: str, body: dict[str, Any], version: int) -> str:
    if body:
        raise _invalid("欄位不正確")
    row = _load(ctx, rid, version)
    if row.archived_at is not None:
        raise _archived()
    row.archived_at = ctx.now
    row.next_run_on = None
    docs.touch(ctx, row)
    ctx.db.flush()
    return str(row.id)


def generate(ctx: CommandContext, body: dict[str, Any]) -> str:
    """系統命令：產生 `yyyymm` 這個月份的草稿；已產生過時回傳那張草稿的 id，停用或還沒到期時
    回傳空字串（不產生）。"""
    company_id = ctx.require_workspace().id
    yyyymm = str(body["yyyymm"])
    row = _load(ctx, body["recurring_id"])
    ctx.db.refresh(row, with_for_update=True)
    done = ctx.db.get(
        RecurringRunRow, {"company_id": company_id, "recurring_id": row.id, "yyyymm": yyyymm}
    )
    if done is not None:
        return str(done.voucher_id)
    due = row.next_run_on
    if row.archived_at is not None or due is None or periods.period_of(due) != yyyymm:
        return ""
    voucher_id = service.create_draft(
        ctx,
        VoucherIn(
            voucher_date=due,
            summary=row.summary,
            lines=_lines_in(row.lines),
            kind=messages.RECURRING,
            source_kind=SOURCE,
            source_id=f"{row.id}:{yyyymm}",
        ),
    )
    ctx.db.add(
        RecurringRunRow(
            company_id=company_id,
            recurring_id=row.id,
            yyyymm=yyyymm,
            voucher_id=voucher_id,
            created_at=ctx.now,
        )
    )
    row.next_run_on = date(*_month_after(due), row.day_of_month)
    row.last_failure = None
    row.last_failed_at = None
    docs.touch(ctx, row)
    ctx.db.flush()
    return str(voucher_id)


# --- 每日工作 ---------------------------------------------------------------------------------

_DUE = text(
    "SELECT r.company_id, r.id FROM acc_recurring r JOIN workspace w ON w.id = r.company_id"
    " WHERE r.archived_at IS NULL AND r.next_run_on <= :t AND :m = ANY(w.modules)"
    " ORDER BY r.company_id, r.id"
)
_NEXT = text("SELECT next_run_on FROM acc_recurring WHERE company_id = :c AND id = :i")
_FAILED = text(
    "UPDATE acc_recurring SET last_failure = :f, last_failed_at = :at"
    " WHERE company_id = :c AND id = :i"
)
FAILURE_TEXT = "產生草稿失敗，請檢查這筆定期傳票的科目與金額設定"


def _failure_text(exc: Exception) -> str:
    """記在定期傳票上的白話原因，不含金額：命令的錯誤只附上錯誤代碼（錯誤訊息可能帶金額，不存），
    其他錯誤只有固定的說明。"""
    if isinstance(exc, Problem):
        return f"{FAILURE_TEXT}（錯誤代碼：{exc.code}）"
    return FAILURE_TEXT


def run_job(ctx: jobs.JobContext) -> None:
    """每日 06:00：到期的定期傳票各自以系統命令產生草稿（每個月份一個命令、一個交易）。先讀出到期
    清單再關掉讀取的 session，執行命令時不同時開著其他交易。某一張失敗（任何錯誤，例如往來對象已
    刪除）時只記錯誤種類到日誌（不含金額），把不含金額的白話原因（與錯誤代碼）記在那張定期傳票上（`last_failure`，定期傳票頁
    顯示），繼續處理其他的；工作本身照常完成。"""
    today = ctx.now.astimezone(clock.TAIPEI).date()
    with Session(ctx.engine) as db:
        due = db.execute(_DUE, {"t": today, "m": MODULE}).all()
    for company_id, rid in due:
        previous: date | None = None
        while True:
            with Session(ctx.engine) as db:
                run_on = db.execute(_NEXT, {"c": company_id, "i": rid}).scalar()
            if run_on is None or run_on > today or (previous is not None and run_on <= previous):
                break
            previous = run_on
            yyyymm = periods.period_of(run_on)
            try:
                ctx.run_system(
                    company_id=company_id,
                    action=GENERATE,
                    handler=generate,
                    payload={"recurring_id": str(rid), "yyyymm": yyyymm},
                    key=f"recurring:{rid}:{yyyymm}",
                )
            except Exception as exc:  # noqa: BLE001 — 一張失敗不能擋住其他公司的定期傳票
                code = exc.code if isinstance(exc, Problem) else type(exc).__name__
                logger.warning("定期傳票產生失敗：recurring={} error={}", rid, code)
                try:
                    with Session(ctx.engine) as db:
                        db.execute(
                            _FAILED,
                            {"c": company_id, "i": rid, "f": _failure_text(exc), "at": ctx.now},
                        )
                        db.commit()
                except Exception as err:  # noqa: BLE001
                    logger.warning(
                        "記錄定期傳票失敗原因失敗：recurring={} error={}", rid, type(err).__name__
                    )
                break


# --- HTTP -------------------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1/accounting/recurring")
Gate = Depends(commands.available(MODULE))


def _item(ctx: CommandContext, row: RecurringRow, refs: dict[uuid.UUID, str | None]) -> dict:
    actions = [
        {"verb": verb, "label": label}
        for verb, action, label in (
            ("update", UPDATE, UPDATE_LABEL),
            ("archive", ARCHIVE, ARCHIVE_LABEL),
        )
        if routes.may_run(ctx, action)
    ]
    source = (
        {"id": str(row.source_voucher_id), "doc_no": refs.get(row.source_voucher_id)}
        if row.source_voucher_id is not None
        else None
    )
    return {
        "id": str(row.id),
        "name": row.name,
        "summary": row.summary,
        "day_of_month": row.day_of_month,
        "next_run_on": row.next_run_on.isoformat() if row.next_run_on else None,
        "row_version": row.row_version,
        "source_voucher": source,
        "actions": actions,
        "warnings": (
            [{"code": "recurring_failed", "label": f"上次{row.last_failure}"}]
            if row.last_failure
            else []
        ),
    }


@router.get("", dependencies=[Gate])
def list_recurring(
    ctx: CommandContext = Depends(company_read("accounting:read")),
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    rows = list(
        ctx.db.execute(
            select(RecurringRow)
            .where(RecurringRow.company_id == company_id, RecurringRow.archived_at.is_(None))  # type: ignore[union-attr]
            .order_by(RecurringRow.created_at, RecurringRow.id)
        ).scalars()
    )
    sources = {r.source_voucher_id for r in rows if r.source_voucher_id is not None}
    refs: dict[uuid.UUID, str | None] = {}
    if sources:
        refs = {
            v.id: v.doc_no
            for v in ctx.db.execute(
                select(VoucherRow).where(
                    VoucherRow.company_id == company_id,
                    VoucherRow.id.in_(sources),  # type: ignore[attr-defined]
                )
            ).scalars()
        }
    create_actions = (
        [{"verb": "create", "label": CREATE_LABEL}] if routes.may_run(ctx, CREATE) else []
    )
    return {"items": [_item(ctx, r, refs) for r in rows], "create_actions": create_actions}


def _add(path: str, method: str, action: str, fn: Any, versioned: bool) -> None:
    def endpoint(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        rid = request.path_params.get("rid")
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            if versioned:
                return fn(ctx, rid, body, parse_record_version(header))
            return fn(ctx, body)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=[method], name=action)


_add("", "POST", CREATE, create, False)
_add("/{rid}", "PATCH", UPDATE, update, True)
_add("/{rid}/archive", "POST", ARCHIVE, archive, True)
