"""傳票確認（記帳士）：依來源分組、有警示的排在最前面並列出原因、整批確認。

**分組**（`groups(db, company_id, period)`）：一個期間已過帳、等記帳士確認（`review_status =
pending`）的傳票，依來源分成出貨、進貨、門市、成本、撥款、收付款、費用、手動（與其他）。來源以
傳票自己的欄位判斷：自動入帳的傳票看業務事件型別的模組（`sales.`、`purchasing.`、`retail.`、
`cost.`），其他看 `source_kind`（各模組自己的常數），手動傳票看 `kind`。每組
`{source_group, label, clean_ids, items, warnings}`：`items` 是沒有警示、可以整批確認的傳票
（`clean_ids` 是它們的 id），`warnings` 是有警示的傳票與原因 `reasons: [{code, label}]`：

- `platform_fee_other`：平台新增的扣款項目（傳票帶的提醒，名稱取自登記的提醒）；
- `rounding_over_limit`：尾差（`rounding` 角色的科目）超過 `checks.ROUNDING_LIMIT` 元；
- `manual_voucher`：手動輸入的傳票；
- `rare_expense_account`：費用類科目在這張傳票日期之前一年（含這張）用不到 `RARE_USES` 次
  （尾差角色的科目不算，尾差另有上一條規則）。

每張傳票 `{voucher_id, doc_no, voucher_date, summary, amount, reasons?, actions}`；`actions`
由呼叫端依身分過濾（`voucher_actions`）。

**整批確認**（`review(ctx, body)`，命令 `voucher.review`，`accounting:review`）：`{voucher_ids}`
（1–`REVIEW_MAX` 張），依 id 排序加列鎖（FOR UPDATE）；有任何一張不屬於這家公司 404
`record_missing`，還沒過帳 409 `voucher_not_posted`。只改 `review_status = reviewed` 與確認欄位
（確認者、時間、事務所），已確認的不變；正在等客戶回覆（`question`，例如畫面開著時另一位記帳士
詢問了）的不確認，寫入回應的 `warnings` 加 `review_skipped_question` 說明哪幾張略過。
稽核紀錄記下傳票 id（以記帳士身分操作時有事務所）。
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.accounting.arap import checks as arap_checks
from src.modules.erp.accounting.arap import payments, receipts, settlements
from src.modules.erp.accounting.closing import checks as closing_checks
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.coa.roles import EXPENSE
from src.modules.erp.accounting.expense import expenses
from src.modules.erp.accounting.ledger import common
from src.modules.erp.accounting.posting import engine as posting_engine
from src.modules.erp.accounting.recon import bank_resolve, fees, payout_match
from src.modules.erp.accounting.vat import input_import
from src.modules.erp.accounting.voucher import messages
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.common import docs, notices, routes
from src.platform import audit
from src.platform.context import CommandContext

REVIEW = "voucher.review"
ASK = "voucher.question"
ADJUST = "voucher.adjust"
REVIEW_MAX = 500
RARE_USES = 3
RARE_WINDOW_DAYS = 365
BULK_LABEL = "整批確認"
ONE_LABEL = "確認這張"
ADJUST_LABEL = "調整"
ASK_LABEL = "詢問客戶"
VOUCHER_PATH = "/erp/accounting/vouchers"

ROUNDING_OVER = "rounding_over_limit"
MANUAL_VOUCHER = "manual_voucher"
RARE_EXPENSE = "rare_expense_account"
# 整批確認時略過正在等客戶回覆的傳票（寫入回應的 `warnings`）
WAITING_SKIPPED = "review_skipped_question"


@dataclass(frozen=True)
class Group:
    key: str
    label: str


SHIPMENT = Group("shipment", "出貨")
PURCHASE = Group("purchase", "進貨")
STORE = Group("store", "門市")
COST = Group("cost", "成本")
PAYOUT = Group("payout", "撥款")
CASH = Group("cash", "收付款")
EXPENSES = Group("expense", "費用")
MANUAL = Group("manual", "手動")
OTHER = Group("other", "其他")
ORDER = (SHIPMENT, PURCHASE, STORE, COST, PAYOUT, CASH, EXPENSES, MANUAL, OTHER)

# 自動入帳的傳票：業務事件型別的模組（型別的第一段，例如 `sales.shipment_posted`）
_EVENT_MODULES = {"sales": SHIPMENT, "purchasing": PURCHASE, "retail": STORE, "cost": COST}
# 其他來源：各模組自己的 `source_kind` 常數
_SOURCE_KINDS = {
    payout_match.SOURCE_KIND: PAYOUT,
    input_import.PLATFORM_FEE: PAYOUT,
    receipts.KIND: CASH,
    payments.KIND: CASH,
    settlements.KIND: CASH,
    arap_checks.KIND: CASH,
    bank_resolve.SOURCE_KIND: CASH,
    expenses.KIND: EXPENSES,
}


def group_of(voucher: VoucherRow) -> Group:
    if voucher.source_kind == posting_engine.SOURCE_KIND:
        module = (voucher.source_event_type or "").split(".", 1)[0]
        return _EVENT_MODULES.get(module, OTHER)
    found = _SOURCE_KINDS.get(voucher.source_kind)
    if found is not None:
        return found
    return MANUAL if voucher.kind == messages.MANUAL else OTHER


# --- 警示 -------------------------------------------------------------------------------------


def _rounding_accounts(db: Session, company_id: uuid.UUID) -> list[uuid.UUID]:
    """尾差角色（`rounding`）的科目與它的細項。"""
    role = coa.role_map(db, company_id).get("rounding")
    return common.Chart(db, company_id).expand([role]) if role is not None else []


def _rounding(
    db: Session, company_id: uuid.UUID, ids: list[uuid.UUID], accounts: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """每張傳票記在尾差科目（含細項）的金額。"""
    if not accounts:
        return {}
    rows = db.execute(
        text(
            "SELECT voucher_id, sum(debit + credit) FROM acc_voucher_line"
            " WHERE company_id = :c AND voucher_id = ANY(:v) AND account_id = ANY(:a)"
            " GROUP BY voucher_id"
        ),
        {"c": company_id, "v": ids, "a": accounts},
    ).all()
    return {vid: int(total) for vid, total in rows}


_RARE = text(
    """
    SELECT l.voucher_id, a.name,
           (SELECT count(DISTINCT v2.id) FROM acc_voucher_line l2
            JOIN acc_voucher v2 ON v2.company_id = l2.company_id AND v2.id = l2.voucher_id
            WHERE l2.company_id = l.company_id AND l2.account_id = l.account_id
              AND v2.status = 'posted'
              AND v2.voucher_date > v.voucher_date - :window
              AND v2.voucher_date <= v.voucher_date) AS uses
    FROM acc_voucher_line l
    JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
    JOIN acc_account a ON a.company_id = l.company_id AND a.id = l.account_id
    WHERE l.company_id = :c AND l.voucher_id = ANY(:v) AND a.category = :expense
      AND NOT (l.account_id = ANY(:skip))
    ORDER BY l.voucher_id, l.seq
    """
)


def _rare(
    db: Session, company_id: uuid.UUID, ids: list[uuid.UUID], skip: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """費用類科目一年內用不到 `RARE_USES` 次。尾差科目不算（沒有人選它，金額另有尾差的規則）。"""
    out: dict[uuid.UUID, list[str]] = defaultdict(list)
    params = {
        "c": company_id,
        "v": ids,
        "window": RARE_WINDOW_DAYS,
        "expense": EXPENSE,
        "skip": skip,
    }
    for vid, name, uses in db.execute(_RARE, params).all():
        if uses < RARE_USES and name not in out[vid]:
            out[vid].append(name)
    return out


def _reasons(
    voucher: VoucherRow, rounding: dict[uuid.UUID, int], rare: dict[uuid.UUID, list[str]]
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if fees.OTHER_WARNING in voucher.warnings:
        out += messages.warnings_out([fees.OTHER_WARNING])
    over = rounding.get(voucher.id, 0)
    if over > closing_checks.ROUNDING_LIMIT:
        out.append(
            {
                "code": ROUNDING_OVER,
                "label": f"尾差 {messages.yuan(over)} 元，超過 "
                f"{closing_checks.ROUNDING_LIMIT} 元，請看一下是不是記錯",
            }
        )
    if voucher.kind == messages.MANUAL:
        out.append({"code": MANUAL_VOUCHER, "label": "手動輸入的傳票，請看一下金額與記帳的項目"})
    for name in rare.get(voucher.id, []):
        out.append(
            {
                "code": RARE_EXPENSE,
                "label": f"「{name}」過去一年用不到 {RARE_USES} 次，請確認費用歸類是否正確",
            }
        )
    return out


# --- 分組 -------------------------------------------------------------------------------------


def _amounts(db: Session, company_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    rows = db.execute(
        text(
            "SELECT voucher_id, sum(debit) FROM acc_voucher_line"
            " WHERE company_id = :c AND voucher_id = ANY(:v) GROUP BY voucher_id"
        ),
        {"c": company_id, "v": ids},
    ).all()
    return {vid: int(total) for vid, total in rows}


def _voucher(voucher: VoucherRow, amount: int, reasons: list[dict[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "voucher_id": str(voucher.id),
        "doc_no": voucher.doc_no,
        "voucher_date": voucher.voucher_date.isoformat(),
        "summary": voucher.summary,
        "amount": amount,
        "actions": [],
    }
    if reasons:
        out["reasons"] = reasons
    return out


def pending_vouchers(db: Session, company_id: uuid.UUID, period: str) -> list[VoucherRow]:
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == company_id,  # type: ignore[arg-type]
            VoucherRow.period == period,  # type: ignore[arg-type]
            VoucherRow.status == messages.POSTED,  # type: ignore[arg-type]
            VoucherRow.review_status == messages.PENDING,  # type: ignore[arg-type]
        )
        .order_by(VoucherRow.voucher_date, VoucherRow.seq)  # type: ignore[arg-type]
    )
    return list(db.execute(stmt).scalars())


def groups(db: Session, company_id: uuid.UUID, period: str) -> list[dict[str, Any]]:
    vouchers = pending_vouchers(db, company_id, period)
    ids = [v.id for v in vouchers]
    rounding_accounts = _rounding_accounts(db, company_id) if ids else []
    rounding = _rounding(db, company_id, ids, rounding_accounts) if ids else {}
    rare = _rare(db, company_id, ids, rounding_accounts) if ids else {}
    amounts = _amounts(db, company_id, ids) if ids else {}
    by_group: dict[str, dict[str, Any]] = {}
    for v in vouchers:
        group = group_of(v)
        entry = by_group.setdefault(
            group.key,
            {
                "source_group": group.key,
                "label": group.label,
                "clean_ids": [],
                "items": [],
                "warnings": [],
            },
        )
        reasons = _reasons(v, rounding, rare)
        out = _voucher(v, amounts.get(v.id, 0), reasons)
        if reasons:
            entry["warnings"].append(out)
        else:
            entry["clean_ids"].append(out["voucher_id"])
            entry["items"].append(out)
    return [by_group[g.key] for g in ORDER if g.key in by_group]


def voucher_actions(ctx: CommandContext, out: dict[str, Any], *, warned: bool) -> None:
    """每張傳票的按鈕（依目前身分）：有警示的可以單張確認；都可以調整（連到傳票頁）與詢問客戶。"""
    actions: list[dict[str, str]] = []
    if warned and routes.may_run(ctx, REVIEW):
        actions.append({"verb": "review", "label": ONE_LABEL})
    if routes.may_run(ctx, ADJUST):
        actions.append(
            {"verb": "adjust", "label": ADJUST_LABEL, "to": f"{VOUCHER_PATH}/{out['voucher_id']}"}
        )
    if routes.may_run(ctx, ASK):
        actions.append({"verb": "question", "label": ASK_LABEL})
    out["actions"] = actions


def default_period(db: Session, company_id: uuid.UUID, fallback: str) -> str:
    """沒有指定期間時：最早有待確認傳票的期間；沒有時是最近一個已結帳的期間，
    再沒有時 `fallback`。"""
    rows = db.execute(
        text(
            "SELECT DISTINCT period FROM acc_voucher WHERE company_id = :c"
            " AND status = 'posted' AND review_status = 'pending'"
        ),
        {"c": company_id},
    ).scalars()
    found = list(rows)
    if found:
        return min(found, key=common.Calendar(db, company_id).key)
    return closing_month.latest_locked(db, company_id) or fallback


# --- 命令 -------------------------------------------------------------------------------------


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這張傳票，可能已被刪除或不屬於這家公司")


def _ids(body: dict[str, Any]) -> list[uuid.UUID]:
    if set(body) != {"voucher_ids"}:
        raise Problem(422, "payload_invalid", "請選擇要確認的傳票")
    raw = body["voucher_ids"]
    if not isinstance(raw, list) or not raw or len(raw) > REVIEW_MAX:
        raise Problem(422, "payload_invalid", f"一次可以確認 1 到 {REVIEW_MAX} 張傳票")
    out: set[uuid.UUID] = set()
    for value in raw:
        try:
            out.add(uuid.UUID(value) if isinstance(value, str) else uuid.UUID(""))
        except ValueError:
            raise _missing() from None
    return sorted(out)


def review(ctx: CommandContext, body: dict[str, Any]) -> int:
    """確認傳票；回傳這次實際確認的張數（已確認、等客戶回覆的不算）。"""
    ids = _ids(body)
    company_id = ctx.require_workspace().id
    stmt = (
        select(VoucherRow)
        .where(
            VoucherRow.company_id == company_id,  # type: ignore[arg-type]
            VoucherRow.id.in_(ids),  # type: ignore[attr-defined]
        )
        .order_by(VoucherRow.id)  # type: ignore[arg-type]
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = list(ctx.db.execute(stmt).scalars())
    if len(rows) != len(ids):
        raise _missing()
    if any(r.status != messages.POSTED for r in rows):
        raise Problem(409, "voucher_not_posted", "有傳票還沒過帳，過帳之後才能確認")
    reviewer = docs.account_id(ctx)
    changed: list[str] = []
    waiting: list[str] = []
    for row in rows:
        if row.review_status == messages.REVIEWED:
            continue
        if row.review_status == messages.QUESTION:
            # 正在等客戶回覆（畫面開著時被詢問）：不確認，回覆後回到待確認再看
            waiting.append(row.doc_no or str(row.id))
            continue
        row.review_status = messages.REVIEWED
        row.reviewed_by = reviewer
        row.reviewed_at = ctx.now
        row.reviewer_firm_id = ctx.firm_id
        docs.touch(ctx, row)
        changed.append(row.doc_no or str(row.id))
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind="voucher",
        target_id=str(ids[0]) if len(ids) == 1 else None,
        changes={
            "voucher_ids": {"from": None, "to": [str(i) for i in ids]},
            "review_status": {"from": None, "to": messages.REVIEWED},
            "reviewed": {"from": None, "to": changed},
            "skipped_waiting": {"from": None, "to": waiting},
        },
    )
    if waiting:
        notices.add(
            ctx,
            notices.warning(
                WAITING_SKIPPED,
                f"{'、'.join(waiting)} 正在等客戶回覆，這次沒有確認；客戶回覆後會回到待確認",
                voucher_doc_nos=waiting,
            ),
        )
    return len(changed)
