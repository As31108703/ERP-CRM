"""開帳核對、過帳開帳傳票、完成與重新開帳，以及開帳月的月結前置條件（細部設計 §5.3.1、§5.3.8）。

- `reconciliation(db, company_id) -> dict`：
  `{controls: [{role, label, detail_total, ledger_amount, diff, ok}], debit_total, credit_total,
  balanced, suspense_amount,
  stock_summary: [{warehouse_code, item_count, qty_total, value_total_minor}],
  ar_aging: [{bucket, label, amount}], ap_aging, trial_balance_ok, blockers, warnings}`。
  - 統制科目（子專案 3 的 `CONTROL_ROLES`）：`detail_total` 是明細帳（期初未沖項目合計、庫存
    期初開帳單依商品種類合計後四捨五入到元，`accounting.opening.status().control[].amount`）；
    `ledger_amount` 是總帳：開帳傳票已過帳時是傳票上這個科目的淨額，還沒過帳時是使用者填的
    數字（沒填時開帳傳票會用明細合計）。金額都是整數元。
  - `debit_total`／`credit_total`：子專案 3 的合計（已過帳時是開帳傳票，含期初待確認）；
    `suspense_amount` 是開帳傳票記到期初待確認的金額。
  - `stock_summary`：各倉庫期初開帳異動的商品數、數量與金額（`value_total_minor` 是分，庫存的
    金額單位，也是回應裡唯一以分計的欄位；作廢的反向異動一併相加）。
  - `ar_aging`／`ap_aging`：開帳日當天的應收／應付帳齡合計（子專案 3 的帳齡表；期初未沖項目的
    單據日期可以是開帳日當天）。
  - `blockers`：完成開帳前要處理的事（寫入中的搬遷批次、會計啟用時開帳傳票還沒過帳、借貸不平衡、
    統制科目與明細不符）；`warnings`：寫入失敗的搬遷批次（整批回滾，沒有寫入資料；裁定 I-3）、
    開帳日不是 1 月 1 日、期初待確認、開帳傳票已過帳後要改期初資料要先沖回。
  沒有啟用會計時，會計相關的欄位是空的或 0，只看搬遷批次。
- 命令（模組 `migration`，router 掛上）：
  - `post_opening(ctx, body)`：`migration.post_opening {suspense?}` → `accounting.opening.post`；
  - `complete(ctx, version)`：`migration.complete`，`blockers` 不為空 409 `opening_not_ready`
    （`detail.reasons`）；
  - `reopen(ctx, body, version)`：`migration.reopen {reason}`，開帳月已結帳（總帳期間鎖定）或
    已結算成本 409 `reopen_blocked`（`detail.links`：盤點、調整傳票；沖回開帳傳票不能解除這兩種
    鎖定，所以不列）；不自動沖回開帳傳票（裁定 R-18）。
  完成與重新開帳以 `mig_settings.row_version`（狀態的 `opening_version`）作 `If-Match-Record`，
  並鎖住這一列（FOR UPDATE）；搬遷的寫入（`state.require_not_completed`）鎖同一列。成本結算命令
  的前置條件以 FOR SHARE 讀這一列，與重新開帳依序執行；月結的前置條件只做一般讀取（月結與
  重新開帳經由總帳期間列依序執行，再鎖這一列會形成反向的鎖順序）；檢查頁等讀取一律不加鎖。
- 前置條件（藍圖 #66）：開帳日所在月份還沒完成開帳時，成本結算與月結都擋下，原因
  `NOT_COMPLETED`。月結那一條在子專案 3 自己的「期初餘額還沒完成」已經出現時不重複
  （裁定 R-20）；成本結算那一條不論會計狀態一律檢查。
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session, col

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.erp.accounting import api as accounting_api
from src.modules.erp.accounting.arap import reports as arap_reports
from src.modules.erp.accounting.closing import preconditions as closing_preconditions
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.opening import service as acc_opening
from src.modules.erp.accounting.voucher import messages as voucher_messages
from src.modules.erp.accounting.voucher import service as vouchers
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.settings import opening_date
from src.modules.erp.costing import api as costing_api
from src.modules.erp.costing.compute import month_of
from src.modules.migration import accounts, fields, state
from src.modules.migration.open_items import not_available
from src.platform import audit
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.fileimport.entity import ImpBatchRow
from src.platform.fileimport.service import COMMITTED, COMMITTING, FAILED, RETENTION

ACCOUNTING = "accounting"
INVENTORY = "inventory"
POST_OPENING = "migration.post_opening"
COMPLETE = "migration.complete"
REOPEN = "migration.reopen"
PRECONDITION = "migration.opening_completed"
NOT_COMPLETED = "還沒完成開帳，請先到『從舊系統搬資料』完成最後一步"
REASON_MAX = 200

COUNT_PATH = "/erp/inventory/counts"
ADJUST_VOUCHER_PATH = "/erp/accounting/vouchers/new"


# --- 搬遷批次 ---------------------------------------------------------------------------------


def live(batch: ImpBatchRow, now: datetime) -> bool:
    """與框架相同的過期規則：未確認的批次上傳 7 天後視同不存在。"""
    return batch.status in (COMMITTED, COMMITTING) or batch.created_at + RETENTION > now


def live_batches(db: Session, company_id: uuid.UUID, now: datetime) -> dict[str, list[ImpBatchRow]]:
    """搬遷種類 → 還沒過期的匯入批次（上傳順序）。"""
    rows = db.execute(
        select(ImpBatchRow)
        .where(
            col(ImpBatchRow.company_id) == company_id,
            col(ImpBatchRow.kind).in_(list(fields.KINDS)),
        )
        .order_by(col(ImpBatchRow.created_at), col(ImpBatchRow.id))
    ).scalars()
    out: dict[str, list[ImpBatchRow]] = {}
    for batch in rows:
        if live(batch, now):
            out.setdefault(batch.kind, []).append(batch)
    return out


def _batch_problems(by_kind: dict[str, list[ImpBatchRow]]) -> tuple[list[str], list[str]]:
    """（blockers, warnings）：寫入中的批次擋下完成開帳；寫入失敗、而且之後沒有同種類批次寫入
    完成的批次只提醒（寫入失敗整批回滾，沒有寫進任何資料；`#n` 是精靈列出的順序）。"""
    blockers: list[str] = []
    warnings: list[str] = []
    committing = sum(1 for batches in by_kind.values() for b in batches if b.status == COMMITTING)
    if committing:
        blockers.append(f"還有 {committing} 個搬遷批次正在寫入")
    for kind, batches in by_kind.items():
        for n, batch in enumerate(batches, start=1):
            later = batches[n:]
            if batch.status == FAILED and not any(b.status == COMMITTED for b in later):
                warnings.append(
                    f"{fields.KINDS[kind].label}批次 #{n} 寫入失敗，沒有寫入任何資料；"
                    "需要這份資料的話請重新檢查後再確認"
                )
    return blockers, warnings


# --- 核對 -------------------------------------------------------------------------------------


def _voucher_nets(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, int] | None:
    """開帳傳票上各科目的（借 − 貸）；沒有過帳的開帳傳票時 None。"""
    voucher = acc_opening.opening_voucher(db, company_id)
    if voucher is None:
        return None
    out: dict[uuid.UUID, int] = {}
    for line in vouchers.lines_of(db, company_id, voucher.id):
        out[line.account_id] = out.get(line.account_id, 0) + line.debit - line.credit
    return out


def _side_net(net: int, side: str) -> int:
    return net if side == "debit" else -net


def _controls(
    status: dict[str, Any], nets: dict[uuid.UUID, int] | None
) -> tuple[list[dict[str, Any]], list[str]]:
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    y = voucher_messages.yuan
    for c in status["control"]:
        detail = c["amount"]
        if nets is not None:
            ledger = _side_net(nets.get(uuid.UUID(c["account_id"]), 0), c["normal_side"])
        else:
            ledger = c["user_amount"] if c["user_amount"] is not None else detail
        diff = ledger - detail
        out.append(
            {
                "role": c["role"],
                "label": c["label"],
                "detail_total": detail,
                "ledger_amount": ledger,
                "diff": diff,
                "ok": diff == 0,
            }
        )
        if diff:
            detail_label, _doc = accounts.control_labels(c["role"])
            problems.append(
                f"{c['label']}：總帳 {y(ledger)}，{detail_label}合計 {y(detail)}，差 {y(abs(diff))}"
            )
    return out, problems


def _aging(db: Session, company_id: uuid.UUID, side: str, as_of: Any) -> list[dict[str, Any]]:
    totals = arap_reports.aging(db, company_id, side, as_of)["totals"]
    return [
        {"bucket": b.key, "label": b.label, "amount": totals[b.key]} for b in arap_reports.BUCKETS
    ]


_STOCK = text(
    "SELECT w.code, count(*) FILTER (WHERE s.qty <> 0) AS items, sum(s.qty) AS qty,"
    " sum(s.value) AS value FROM ("
    " SELECT warehouse_id, item_id, sum(qty) AS qty, sum(COALESCE(inflow_value_minor, 0)) AS value"
    " FROM inv_move WHERE workspace_id = :c AND move_kind = 'opening'"
    " GROUP BY warehouse_id, item_id) s"
    " JOIN inv_warehouse w ON w.workspace_id = :c AND w.id = s.warehouse_id"
    " GROUP BY w.code, w.seq HAVING sum(s.qty) <> 0 OR sum(s.value) <> 0 ORDER BY w.seq"
)


def stock_summary(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    return [
        {
            "warehouse_code": r.code,
            "item_count": int(r.items),
            "qty_total": format_qty(Decimal(r.qty)),
            "value_total_minor": int(r.value),
        }
        for r in db.execute(_STOCK, {"c": company_id})
    ]


def _accounting_part(
    db: Session, company_id: uuid.UUID, opening_status: str
) -> tuple[dict[str, Any], list[str], list[str]]:
    status = acc_opening.status(db, company_id)
    nets = _voucher_nets(db, company_id)
    controls, problems = _controls(status, nets)
    debit, credit = status["debit_total"], status["credit_total"]
    balanced = debit == credit
    suspense = 0
    if nets is not None:
        suspense_id = coa.role_map(db, company_id).get("opening_suspense")
        suspense = abs(nets.get(suspense_id, 0)) if suspense_id is not None else 0
    day = opening_date(db, company_id)
    as_of = day
    part = {
        "controls": controls,
        "debit_total": debit,
        "credit_total": credit,
        "balanced": balanced,
        "suspense_amount": suspense,
        "ar_aging": _aging(db, company_id, arap_reports.AR, as_of),
        "ap_aging": _aging(db, company_id, arap_reports.AP, as_of),
        "trial_balance_ok": balanced and not problems,
    }
    y = voucher_messages.yuan
    blockers: list[str] = []
    warnings: list[str] = []
    if not balanced:
        blockers.append(
            f"借方合計 {y(debit)}、貸方合計 {y(credit)}，差 {y(abs(debit - credit))}。"
            "差額通常是本期損益還沒結轉到保留盈餘，請跟記帳士確認"
        )
    blockers += problems
    if status["state"] == acc_opening.DRAFT:
        blockers.append(
            "開帳傳票還沒過帳：核對無誤後請過帳開帳傳票；沒有期初餘額的話，"
            "請到『期初餘額』選「從今天開始，沒有期初餘額」"
        )
    if (day.month, day.day) != (1, 1):
        warnings.append("開帳日不是 1 月 1 日：損益類科目請填今年 1 月 1 日到開帳日前一天的累計數")
    if suspense:
        warnings.append(f"期初待確認還有 {y(suspense)} 元，之後請記帳士調整")
    if nets is not None and opening_status != state.COMPLETED:
        warnings.append(
            "開帳傳票已經過帳：要再修改期初庫存或期初應收應付，請先到『期初餘額』沖回開帳傳票"
        )
    return part, blockers, warnings


def reconciliation(
    db: Session, company_id: uuid.UUID, now: datetime | None = None
) -> dict[str, Any]:
    company = db.get(WorkspaceRow, company_id)
    if company is None:
        raise RuntimeError("公司不存在")
    mig = state.read(db, company_id)
    opening_status = mig.opening_status if mig is not None else state.NOT_STARTED
    blockers, warnings = _batch_problems(live_batches(db, company_id, now or clock.utcnow()))
    if ACCOUNTING in company.modules:
        part, more_blockers, more_warnings = _accounting_part(db, company_id, opening_status)
        blockers += more_blockers
        warnings += more_warnings
    else:
        part = {
            "controls": [],
            "debit_total": 0,
            "credit_total": 0,
            "balanced": True,
            "suspense_amount": 0,
            "ar_aging": [],
            "ap_aging": [],
            "trial_balance_ok": True,
        }
    stock = stock_summary(db, company_id) if INVENTORY in company.modules else []
    return {**part, "stock_summary": stock, "blockers": blockers, "warnings": warnings}


# --- 命令 -------------------------------------------------------------------------------------


def _check_version(row: state.MigSettingsRow, version: int) -> None:
    if row.row_version != version:
        raise Problem(
            409,
            "record_stale",
            "開帳狀態剛被別人修改，請重新整理後再操作",
            detail={"current_version": row.row_version},
        )


def post_opening(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`migration.post_opening {suspense?}`：過帳開帳傳票（子專案 3 的 422 `opening_unbalanced`
    照樣回傳），回傳開帳傳票 id。"""
    ensure(set(body) <= {"suspense"}, 422, "payload_invalid", "參數不符")
    suspense = body.get("suspense", False)
    ensure(isinstance(suspense, bool), 422, "payload_invalid", "suspense 必須是 true 或 false")
    company = ctx.require_workspace()
    if ACCOUNTING not in company.modules:
        raise not_available()
    if state.ensure(ctx.db, company.id).opening_status == state.COMPLETED:
        raise state.opening_completed_problem()
    return str(acc_opening.post(ctx, suspense=suspense))


def complete(ctx: CommandContext, version: int) -> str:
    """`migration.complete`：完成開帳（見模組說明），回傳公司 id。"""
    company = ctx.require_workspace()
    row = state.ensure(ctx.db, company.id)
    _check_version(row, version)
    if row.opening_status == state.COMPLETED:
        raise Problem(409, "opening_completed", "已經完成開帳了")
    # 會計啟用時開帳傳票要已過帳或選了沒有期初餘額：還是草稿時 `blockers` 有這一條
    reasons = list(reconciliation(ctx.db, company.id, ctx.now)["blockers"])
    if reasons:
        raise Problem(
            409,
            "opening_not_ready",
            "還不能完成開帳：" + "；".join(reasons),
            detail={"reasons": reasons},
        )
    row.opening_status = state.COMPLETED
    row.completed_at = ctx.now
    row.completed_by = docs.account_id(ctx)
    row.row_version += 1
    ctx.db.add(row)
    return str(company.id)


def _reason(body: dict[str, Any]) -> str:
    ensure(set(body) == {"reason"}, 422, "payload_invalid", "請填重新開帳的原因")
    reason = body["reason"]
    ensure(
        isinstance(reason, str) and reason.strip() != "",
        422,
        "payload_invalid",
        "請填重新開帳的原因",
    )
    reason = reason.strip()
    ensure(len(reason) <= REASON_MAX, 422, "payload_invalid", f"原因最多 {REASON_MAX} 個字")
    return reason


def reopen_blocked(db: Session, company: WorkspaceRow) -> Problem | None:
    """開帳月已結帳（總帳期間鎖定）或已結算成本時的 409 `reopen_blocked`；可以重新開帳時 None。"""
    month = month_of(opening_date(db, company.id))
    if accounting_api.period_locked_for_command(db, company.id, month):
        done = "結帳"
    elif costing_api.period_status(db, company.id, month) == costing_api.CLOSED:
        done = "結算成本"
    else:
        return None
    links: list[dict[str, str]] = []
    if INVENTORY in company.modules:
        links.append({"label": "去盤點", "path": COUNT_PATH})
    if ACCOUNTING in company.modules:
        links.append({"label": "新增調整傳票", "path": ADJUST_VOUCHER_PATH})
    return Problem(
        409,
        "reopen_blocked",
        f"開帳月已經{done}，不能重新開帳。數量錯誤請用盤點或調整單，金額錯誤請記帳士做調整傳票",
        detail={"links": links},
    )


def reopen(ctx: CommandContext, body: dict[str, Any], version: int) -> str:
    """`migration.reopen {reason}`：完成開帳後改回 `in_progress`（見模組說明），回傳公司 id。"""
    reason = _reason(body)
    company = ctx.require_workspace()
    row = state.ensure(ctx.db, company.id)
    _check_version(row, version)
    if row.opening_status != state.COMPLETED:
        raise Problem(409, "opening_not_completed", "還沒完成開帳，不需要重新開帳")
    blocked = reopen_blocked(ctx.db, company)
    if blocked is not None:
        raise blocked
    row.opening_status = state.IN_PROGRESS
    row.reopened_count += 1
    row.row_version += 1
    ctx.db.add(row)
    audit.note(
        ctx,
        target_kind="migration",
        target_id=str(company.id),
        changes={
            "opening_status": {"from": state.COMPLETED, "to": state.IN_PROGRESS},
            "reopened_count": {"from": row.reopened_count - 1, "to": row.reopened_count},
            "reason": {"to": reason},
        },
    )
    return str(company.id)


# --- 前置條件（藍圖 #66） -----------------------------------------------------------------------


def _opening_month_open(
    db: Session, company_id: uuid.UUID, yyyymm: str, *, share_lock: bool = False
) -> bool:
    """`yyyymm` 是開帳月而且還沒完成開帳。"""
    if yyyymm != month_of(opening_date(db, company_id)):
        return False
    return not state.opening_completed(db, company_id, share_lock=share_lock)


def _cost_precondition(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    # 只在成本結算命令內加共享鎖（與重新開帳的 FOR UPDATE 依序執行，不會出現「開帳月已結算、
    # 開帳狀態卻是進行中」）；檢查頁是一般讀取，不等搬遷寫入的列鎖
    lock = costing_api.in_close_command(db)
    return [NOT_COMPLETED] if _opening_month_open(db, company_id, yyyymm, share_lock=lock) else []


def _closing_precondition(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    # 一般讀取、不加鎖：月結先鎖期間列（FOR UPDATE）再跑前置條件，重新開帳與過帳開帳傳票先鎖
    # 開帳狀態列再讀期間列（FOR SHARE）；這裡再鎖開帳狀態列會形成反向的鎖順序。月結與重新開帳
    # 已經經由期間列依序執行
    if not _opening_month_open(db, company_id, yyyymm):
        return []
    # 子專案 3 自己的「期初餘額還沒完成」已經擋下開帳月時不重複（裁定 R-20）
    opening_state, _voucher = acc_opening.state_of(db, company_id)
    return [] if opening_state == acc_opening.DRAFT else [NOT_COMPLETED]


costing_api.close_preconditions.register(PRECONDITION, _cost_precondition)
closing_preconditions.register(PRECONDITION, _closing_precondition)
