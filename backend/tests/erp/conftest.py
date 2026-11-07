"""正式版進銷存測試的共用 fixture：雲端版的正式模式 app（可以建立多家公司）。

每個測試結束、清空資料表之前，執行庫存餘額與異動的一致性檢查（`_ledger_consistent`），
以及製造計數器與異動的對帳（`_MFG_COUNTERS`、`_MFG_COMPLETED`）。"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.erp.inventory import consistency
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, SITE


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture
def owner(erp_app: TestClient, prod_engine: Engine) -> ErpUser:
    """已登入、尚未建立公司的 owner；呼叫 `owner.ready()` 建立公司。"""
    return ErpUser(erp_app.app, prod_engine, "owner@example.com")


# 工單用料的累計量必須等於異動加總（作廢的反向異動一併加總，淨額就是有效的量）：
# - `issued_qty` = −Σ `issue` 異動：領料單（明細的用料）與完工入庫的倒扣（`doc_line_id` 是用料）
# - `returned_qty` = Σ 退料單的 `material_return` 異動
# - `sent_qty` = Σ 發料到協力廠的 `subcontract_in` 異動
_MFG_COUNTERS = """
WITH mv AS (
    SELECT l.workspace_id, l.wo_material_id AS material_id, m.move_kind, m.qty
    FROM inv_move m
    JOIN mfg_issue_line l ON l.workspace_id = m.workspace_id AND l.id = m.doc_line_id
    WHERE m.doc_kind = 'mfg_issue'
    UNION ALL
    SELECT l.workspace_id, l.wo_material_id, m.move_kind, m.qty
    FROM inv_move m
    JOIN mfg_material_return_line l ON l.workspace_id = m.workspace_id AND l.id = m.doc_line_id
    WHERE m.doc_kind = 'mfg_material_return'
    UNION ALL
    SELECT m.workspace_id, m.doc_line_id, m.move_kind, m.qty
    FROM inv_move m
    WHERE m.doc_kind = 'mfg_fg_receipt' AND m.move_kind = 'issue'
), sums AS (
    SELECT workspace_id, material_id,
           COALESCE(-sum(qty) FILTER (WHERE move_kind = 'issue'), 0) AS issued,
           COALESCE(sum(qty) FILTER (WHERE move_kind = 'material_return'), 0) AS returned,
           COALESCE(sum(qty) FILTER (WHERE move_kind = 'subcontract_in'), 0) AS sent
    FROM mv GROUP BY 1, 2
)
SELECT w.id, w.issued_qty, COALESCE(s.issued, 0), w.returned_qty, COALESCE(s.returned, 0),
       w.sent_qty, COALESCE(s.sent, 0)
FROM mfg_wo_material w
LEFT JOIN sums s ON s.workspace_id = w.workspace_id AND s.material_id = w.id
WHERE w.issued_qty <> COALESCE(s.issued, 0)
   OR w.returned_qty <> COALESCE(s.returned, 0)
   OR w.sent_qty <> COALESCE(s.sent, 0)
"""

# 工單的 `completed_qty` = Σ 完工入庫單的 `fg_receipt` 異動
_MFG_COMPLETED = """
SELECT o.id, o.completed_qty, COALESCE(sum(m.qty), 0)
FROM mfg_work_order o
LEFT JOIN mfg_fg_receipt r ON r.workspace_id = o.workspace_id AND r.work_order_id = o.id
LEFT JOIN inv_move m ON m.workspace_id = r.workspace_id AND m.doc_kind = 'mfg_fg_receipt'
    AND m.doc_id = r.id AND m.move_kind = 'fg_receipt'
GROUP BY o.id, o.completed_qty
HAVING o.completed_qty <> COALESCE(sum(m.qty), 0)
"""


def mfg_mismatches(db: Session) -> list[tuple]:
    """製造計數器與異動不一致的列；一致時是空清單。"""
    rows = db.execute(text(_MFG_COUNTERS)).all() + db.execute(text(_MFG_COMPLETED)).all()
    return [tuple(r) for r in rows]


@pytest.fixture(autouse=True)
def _ledger_consistent(prod_engine: Engine) -> Iterator[None]:
    """測試結束時（`prod_engine` 清空資料表之前）`inv_balance` 必須與 `inv_move` 一致，
    工單用料的已領、已退、已發與工單的完工數量必須與製造異動一致。"""
    yield
    with Session(prod_engine) as db:
        assert consistency.check(db) == []
        assert mfg_mismatches(db) == []
