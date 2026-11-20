"""成本結算對其他模組與子專案的介面（藍圖 #23、#66）。

- `period_status(db, company_id, yyyymm)`：開帳日所在月份之前 `not_applicable`、已結算 `closed`、
  其他 `open`。
- `close_preconditions.register(name, fn, *, code=None)`：結算前置條件，`fn(db, company_id, yyyymm)`
  回傳不通過的原因（空清單表示通過）；檢查頁以 `{code, message}` 列出（`code` 預設為 `name`）。
  `in_close_command(db)`：是否在結算命令內執行（要加鎖的條件只在命令內加鎖）。
  內建 `prior_closed`（代碼 `prior_month_open`，「上個月份尚未結算」）與 `no_negative_stock`。
- `closed_payload(db, company_id, yyyymm)`：已結算月份的 `cost.period_closed` payload（金額是分，
  含 `ending_inventory`、`wip_ending_minor`）；沒有結算時 None。給會計月結的數字檢查。
- `estimates(db, company_id, item_ids)`：暫估單位成本（每庫存單位，分），只供畫面顯示毛利。
- `doc_line_costs(db, company_id, doc_kind, doc_id, move_kinds)`：單據各明細的存貨金額增減。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlmodel import Session

from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.settings import opening_date
from src.modules.erp.costing import compute
from src.modules.erp.costing.entity import CostPeriodRow

Status = Literal["open", "closed", "not_applicable"]
Precondition = Callable[[Session, uuid.UUID, str], list[str]]

CLOSED = "closed"
OPEN = "open"
NOT_APPLICABLE = "not_applicable"
# 月份狀態的白話名稱（輸出的 `status_label`）
STATUS_LABELS: dict[str, str] = {OPEN: "未結算", CLOSED: "已結算", NOT_APPLICABLE: "不適用"}
PRIOR_OPEN = "上個月份尚未結算"


def _key(company_id: uuid.UUID | str) -> uuid.UUID:
    return company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))


def opening_month(db: Session, company_id: uuid.UUID | str) -> str:
    return compute.month_of(opening_date(db, _key(company_id)))


def closed_months(db: Session, company_id: uuid.UUID | str) -> list[str]:
    rows = db.execute(
        text("SELECT yyyymm FROM cst_period WHERE workspace_id = :c AND status = 'closed'"),
        {"c": _key(company_id)},
    ).scalars()
    return sorted(rows)


def is_closed(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> bool:
    row = db.get(CostPeriodRow, {"workspace_id": _key(company_id), "yyyymm": yyyymm})
    return row is not None and row.status == CLOSED


def period_status(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> Status:
    if yyyymm < opening_month(db, company_id):
        return NOT_APPLICABLE
    return CLOSED if is_closed(db, company_id, yyyymm) else OPEN


def closed_payload(db: Session, company_id: uuid.UUID | str, yyyymm: str) -> dict[str, Any] | None:
    row = db.get(CostPeriodRow, {"workspace_id": _key(company_id), "yyyymm": yyyymm})
    if row is None or row.status != CLOSED or row.close_event_id is None:
        return None
    payload = db.execute(
        text("SELECT payload FROM evt_business_event WHERE id = :e"), {"e": row.close_event_id}
    ).scalar()
    return payload if isinstance(payload, dict) else None


def last_closed(db: Session, company_id: uuid.UUID | str) -> str | None:
    months = closed_months(db, company_id)
    return months[-1] if months else None


# --- 結算前置條件 -------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    code: str
    fn: Precondition


class Preconditions:
    """結算前置條件的登記（依登記順序執行；同名重複登記時取代原本的設定）。"""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    def register(self, name: str, fn: Precondition, *, code: str | None = None) -> None:
        self._entries[name] = _Entry(code or name, fn)

    def unregister(self, name: str) -> None:
        self._entries.pop(name, None)

    def run(
        self, db: Session, company_id: uuid.UUID, yyyymm: str, *, skip: frozenset[str] = frozenset()
    ) -> list[tuple[str, str]]:
        """不通過的 (代碼, 原因)。"""
        out: list[tuple[str, str]] = []
        for name, entry in self._entries.items():
            if name in skip:
                continue
            out.extend((entry.code, reason) for reason in entry.fn(db, company_id, yyyymm))
        return out


close_preconditions = Preconditions()

# 結算命令執行前置條件時在 `db.info` 標記（檢查頁等讀取不標記）：需要與其他命令依序執行的條件
# （例如搬遷的「開帳月要完成開帳」）只在命令內加鎖，讀取頁不會等背景寫入的列鎖
CLOSE_COMMAND_KEY = "costing.close_command"


def in_close_command(db: Session) -> bool:
    return bool(db.info.get(CLOSE_COMMAND_KEY))


PRIOR_CLOSED = "prior_closed"
NO_NEGATIVE_STOCK = "no_negative_stock"
NEGATIVE_LISTED = 5


def _prior_closed(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    if yyyymm <= opening_month(db, company_id):
        return []
    return [] if is_closed(db, company_id, compute.prev_month(yyyymm)) else [PRIOR_OPEN]


def negative_stock(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[dict[str, Any]]:
    """月底（依異動的單據日期）任何倉庫數量為負的商品。"""
    _, end = docs.month_range(yyyymm)
    rows = db.execute(
        text(
            "SELECT i.id, i.name, w.name, s.qty FROM ("
            "SELECT item_id, warehouse_id, sum(qty) AS qty FROM inv_move "
            "WHERE workspace_id = :c AND doc_date < :e GROUP BY item_id, warehouse_id"
            ") s JOIN inv_item i ON i.workspace_id = :c AND i.id = s.item_id "
            "JOIN inv_warehouse w ON w.workspace_id = :c AND w.id = s.warehouse_id "
            "WHERE s.qty < 0 ORDER BY i.seq, w.seq"
        ),
        {"c": company_id, "e": end},
    ).all()
    return [
        {
            "item_id": str(r[0]),
            "item_name": r[1],
            "warehouse_name": r[2],
            "on_hand": format_qty(Decimal(r[3])),
        }
        for r in rows
    ]


def _no_negative_stock(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    rows = negative_stock(db, company_id, yyyymm)
    reasons = [
        f"{r['warehouse_name']}的『{r['item_name']}』月底數量是 {r['on_hand']}，請先處理負庫存"
        for r in rows[:NEGATIVE_LISTED]
    ]
    if len(rows) > NEGATIVE_LISTED:
        reasons.append(f"另有 {len(rows) - NEGATIVE_LISTED} 項商品月底數量為負")
    return reasons


close_preconditions.register(PRIOR_CLOSED, _prior_closed, code="prior_month_open")
close_preconditions.register(NO_NEGATIVE_STOCK, _no_negative_stock)


# --- 暫估成本 -----------------------------------------------------------------------------


def estimates(
    db: Session, company_id: uuid.UUID | str, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """`{unit_cost_minor, source}`：最近一個已結算月份的平均成本（`last_close`），沒有或不大於 0
    時用最近進價
    （`purchase_price`），都沒有為 None。組合商品是組成單品暫估成本 × 每組數量的合計（任一組成沒有
    成本時為 None；全部來自結算時才是 `last_close`）。只供畫面顯示毛利，不寫入、不產生事件。"""
    company = _key(company_id)
    ids = list(dict.fromkeys(item_ids))
    if not ids:
        return {}
    items = db.execute(
        text(
            "SELECT id, item_type, purchase_price_minor FROM inv_item "
            "WHERE workspace_id = :c AND id = ANY(:items)"
        ),
        {"c": company, "items": ids},
    ).all()
    kinds = {r[0]: r[1] for r in items}
    bundle_ids = [i for i, t in kinds.items() if t == "bundle"]
    parts = db.execute(
        text(
            "SELECT b.bundle_item_id, b.component_item_id, b.qty, i.purchase_price_minor "
            "FROM inv_bundle_line b JOIN inv_item i "
            "ON i.workspace_id = b.workspace_id AND i.id = b.component_item_id "
            "WHERE b.workspace_id = :c AND b.bundle_item_id = ANY(:items) ORDER BY b.seq"
        ),
        {"c": company, "items": bundle_ids},
    ).all()
    prices = {r[0]: r[2] for r in items} | {r[1]: r[3] for r in parts}
    singles = list(prices)
    avgs = dict(
        db.execute(
            text(
                "SELECT DISTINCT ON (item_id) item_id, avg_unit_cost FROM cst_item_cost "
                "WHERE workspace_id = :c AND item_id = ANY(:items) "
                "ORDER BY item_id, yyyymm DESC"
            ),
            {"c": company, "items": singles},
        ).all()
    )

    def single(item_id: uuid.UUID) -> tuple[Decimal | None, str | None]:
        avg = avgs.get(item_id)
        # 結算的平均成本是 0（例如那個月沒有任何有估價的取得）或沒有值時，改用最近進價
        if avg is not None and Decimal(avg) > 0:
            return Decimal(avg), "last_close"
        price = prices.get(item_id)
        if price is not None:
            return Decimal(price), "purchase_price"
        return None, None

    out: dict[uuid.UUID, dict[str, Any]] = {}
    for item_id, kind in kinds.items():
        if kind == "service":
            out[item_id] = {"unit_cost_minor": None, "source": None}
            continue
        if kind != "bundle":
            unit, source = single(item_id)
        else:
            components = [(p[1], Decimal(p[2])) for p in parts if p[0] == item_id]
            got = [(single(c), q) for c, q in components]
            if not components or any(u is None for (u, _s), _q in got):
                unit, source = None, None
            else:
                with decimal_context():
                    unit = sum((u * q for (u, _s), q in got if u is not None), Decimal(0))
                source = (
                    "last_close"
                    if all(s == "last_close" for (_u, s), _q in got)
                    else "purchase_price"
                )
        out[item_id] = {
            "unit_cost_minor": round_half_up(unit) if unit is not None else None,
            "source": source,
        }
    return out


# --- 單據的成本欄位 -----------------------------------------------------------------------


def doc_line_costs(
    db: Session,
    company_id: uuid.UUID | str,
    doc_kind: str,
    doc_id: uuid.UUID,
    move_kinds: tuple[str, ...],
) -> dict[uuid.UUID, int | None]:
    """單據各明細原異動（不含作廢的反向異動）的存貨金額增減 `Σ sign(qty) × cost_minor`；
    任一筆尚未結算（`cost_minor` 為 null）時該明細為 None。只算 `move_kinds` 這些種類。"""
    rows = db.execute(
        text(
            "SELECT doc_line_id, bool_and(cost_minor IS NOT NULL), "
            "sum(sign(qty) * cost_minor) FROM inv_move "
            "WHERE workspace_id = :c AND doc_kind = :k AND doc_id = :d "
            "AND reverses_move_id IS NULL AND doc_line_id IS NOT NULL "
            "AND move_kind = ANY(:kinds) GROUP BY doc_line_id"
        ),
        {"c": _key(company_id), "k": doc_kind, "d": doc_id, "kinds": list(move_kinds)},
    ).all()
    return {r[0]: (int(r[2]) if r[1] else None) for r in rows}


def doc_costs(
    db: Session,
    company_id: uuid.UUID | str,
    doc_kind: str,
    doc: Any,
    line_ids: list[uuid.UUID],
    move_kinds: tuple[str, ...],
    *,
    sign: int,
) -> tuple[list[int | None], int | None]:
    """單據輸出的明細成本與合計（分）：`sign` 把存貨金額增減轉成單據的方向（出庫單據用 -1）。
    沒有過帳過的單據全部為 None；過帳過但沒有異動的明細（勞務、純折讓）為 0；月份尚未結算時
    為 None，合計也是 None。"""
    if doc.posted_at is None:
        return [None] * len(line_ids), None
    costs = doc_line_costs(db, company_id, doc_kind, doc.id, move_kinds)
    out: list[int | None] = []
    for line_id in line_ids:
        if line_id not in costs:
            out.append(0)
            continue
        value = costs[line_id]
        out.append(sign * value if value is not None else None)
    total = None if any(v is None for v in out) else sum(v for v in out if v is not None)
    return out, total
