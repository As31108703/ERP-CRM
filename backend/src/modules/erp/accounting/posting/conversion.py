"""工費（直接人工、製造費用）與總帳（藍圖 #27，細部設計 §5.4 月底成本傳票）。

科目的工費類別是科目表的 `cost_class`（官方三級 514 → `mfg_labor`，515-516 → `mfg_overhead`，
子科目沿用母科目），不是對照表。

- `activity(db, company_id, yyyymm, cost_class) -> {account_id: 元}`：該月（期間 `yyyymm`）已過帳
  傳票中這一類科目的借減貸，**排除**月底成本傳票（`source_event_type == "cost.period_closed"`，
  沖回與更正傳票沿用原傳票的來源事件型別，所以也排除）。只列這個月有分錄的科目。
- `conversion_costs(db, company_id, yyyymm) -> {"labor_minor", "overhead_minor"} | None`：成本結算
  第 2 步「輸入工費」的預設值（分 = 元 × 100；負數視為 0）；兩者都是 0 時 None。以
  `costing.hooks.set_conversion_costs` 登記（`module.py`）。
- `unallocated(db, company_id, yyyymm) -> {"labor", "overhead"}`（元）：本月發生額減月底成本傳票
  沖轉的金額（即這一類科目本月的淨借餘），給月結第 7 步。
- `rule_extra(db, company_id, yyyymm)`：入帳引擎在呼叫成本傳票規則之前放進 `RuleInput.extra` 的
  `labor_weights`、`overhead_weights`（這一類**可入帳、未封存**的科目，依代碼排序，本月發生額
  為權重，沒有發生額或為負數時 0）與 `account_names`（這些科目與角色所在科目的名稱，摘要的
  尾差說明用）。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.coa.templates import COST_CLASS_LABELS, LABOR, OVERHEAD

COST_CLOSED = "cost.period_closed"

_ACTIVITY = (
    "SELECT l.account_id, COALESCE(SUM(l.debit - l.credit), 0) AS net"
    " FROM acc_voucher_line l"
    " JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id"
    " JOIN acc_account a ON a.company_id = l.company_id AND a.id = l.account_id"
    " WHERE l.company_id = :c AND v.period = :p AND v.status = 'posted'"
    " AND a.cost_class = :k{extra}"
    " GROUP BY l.account_id"
)
_EXCLUDE_COST = " AND v.source_event_type IS DISTINCT FROM :e"


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def _net(
    db: Session, company_id: uuid.UUID | str, yyyymm: str, cost_class: str, *, with_cost: bool
) -> dict[uuid.UUID, int]:
    assert cost_class in COST_CLASS_LABELS, f"不認得的工費類別 {cost_class}"
    sql = _ACTIVITY.format(extra="" if with_cost else _EXCLUDE_COST)
    params: dict[str, Any] = {"c": _key(company_id), "p": yyyymm, "k": cost_class}
    if not with_cost:
        params["e"] = COST_CLOSED
    return {row.account_id: int(row.net) for row in db.execute(text(sql), params)}


def activity(
    db: Session, company_id: uuid.UUID | str, yyyymm: str, cost_class: str
) -> dict[uuid.UUID, int]:
    """這一類科目本月的借減貸（元），不含月底成本傳票與它的沖回／更正。"""
    return _net(db, company_id, yyyymm, cost_class, with_cost=False)


def conversion_costs(
    db: Session, company_id: uuid.UUID | str, yyyymm: str
) -> dict[str, int] | None:
    labor = max(0, sum(activity(db, company_id, yyyymm, LABOR).values()))
    overhead = max(0, sum(activity(db, company_id, yyyymm, OVERHEAD).values()))
    if labor == 0 and overhead == 0:
        return None
    return {"labor_minor": labor * 100, "overhead_minor": overhead * 100}


def unallocated(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[str, int]:
    """本月發生額減月底成本傳票沖轉額（元）：這一類科目本月含成本傳票的淨借餘。"""
    return {
        "labor": sum(_net(db, company_id, yyyymm, LABOR, with_cost=True).values()),
        "overhead": sum(_net(db, company_id, yyyymm, OVERHEAD, with_cost=True).values()),
    }


_CLASS_ACCOUNTS = text(
    "SELECT id, name FROM acc_account WHERE company_id = :c AND cost_class = :k"
    " AND postable AND archived_at IS NULL ORDER BY code"
)
_ROLE_ACCOUNTS = text(
    "SELECT a.id, a.name FROM acc_account_role r"
    " JOIN acc_account a ON a.company_id = r.company_id AND a.id = r.account_id"
    " WHERE r.company_id = :c"
)


def _weights(
    db: Session,
    company_id: uuid.UUID,
    yyyymm: str,
    cost_class: str,
    names: dict[uuid.UUID, str],
) -> dict[uuid.UUID, int]:
    """可入帳、未封存的這一類科目（依代碼排序）→ 本月發生額（元，負數為 0）。"""
    got = activity(db, company_id, yyyymm, cost_class)
    out: dict[uuid.UUID, int] = {}
    for row in db.execute(_CLASS_ACCOUNTS, {"c": company_id, "k": cost_class}):
        out[row.id] = max(0, got.get(row.id, 0))
        names[row.id] = row.name
    return out


def rule_extra(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[str, Any]:
    cid = _key(company_id)
    names: dict[uuid.UUID, str] = {
        row.id: row.name for row in db.execute(_ROLE_ACCOUNTS, {"c": cid})
    }
    return {
        "labor_weights": _weights(db, cid, yyyymm, LABOR, names),
        "overhead_weights": _weights(db, cid, yyyymm, OVERHEAD, names),
        "account_names": names,
    }
