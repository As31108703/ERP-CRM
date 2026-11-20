"""正式版進銷存測試的共用 fixture：雲端版的正式模式 app（可以建立多家公司）。

每個測試結束、清空資料表之前，執行庫存餘額與異動的一致性檢查（`_ledger_consistent`），
以及製造計數器與異動的對帳（`_MFG_COUNTERS`、`_MFG_COMPLETED`）。

全域登記處（發票請求處理器、門市發票處理器、401 銷項資料來源、記帳士待辦計數）在每個測試
前後快照與還原（`_hook_registries`，裁定 R-16）：有些測試清掉登記處後沒有還原，不能讓結果
依測試順序而定。`without_einvoice_hooks` 讓斷言「沒有處理器時停在 pending」的既有測試在
電子發票模組登記處理器之後照舊成立。

`_migration_backfilled`（autouse）：這裡的測試建立的公司一開始就是「已完成開帳」，與子專案 6
上線前已存在、由 migration 回填的公司相同（計畫裁定 12）。子專案 2–5 的測試不涉及搬遷精靈，
不必為了開帳月的月結前置條件（`migration.opening_completed`）先完成開帳；搬遷本身的測試在
`tests/launch`，公司照常從 `not_started` 開始。"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.modules.company import hooks as company_hooks
from src.modules.erp import invoice_hooks, store_invoice_hooks
from src.modules.erp.accounting.vat import output_sources
from src.modules.erp.accounting.workspace import pending_summary
from src.modules.erp.inventory import consistency
from src.modules.license import state as license_state
from src.modules.migration import state as migration_state
from src.platform import limits
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, SITE


@pytest.fixture
def erp_app(make_prod_client: Callable[..., TestClient]) -> TestClient:
    return make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)


@pytest.fixture(autouse=True)
def _hook_registries() -> Iterator[None]:
    """每個測試前後快照並還原全域登記處（裁定 R-16）。"""
    saved = (
        list(invoice_hooks._HANDLER),
        list(store_invoice_hooks._HANDLER),
        list(output_sources._SOURCE),
        dict(pending_summary._EXTRAS),
    )
    yield
    invoice_hooks._HANDLER[:] = saved[0]
    store_invoice_hooks._HANDLER[:] = saved[1]
    output_sources._SOURCE[:] = saved[2]
    pending_summary._EXTRAS.clear()
    pending_summary._EXTRAS.update(saved[3])


def _backfilled_settings(db: Session, company: object, _now: object) -> None:
    db.add(
        migration_state.MigSettingsRow(
            company_id=company.id,  # type: ignore[attr-defined]
            opening_status=migration_state.COMPLETED,
        )
    )


@pytest.fixture(autouse=True)
def _no_license_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """自架版不套授權的限制（試用 14 天）。子專案 2–5 的測試會把時鐘往後撥超過 14 天（例如定期
    傳票的下一期），不能因試用到期而變成唯讀；授權本身的測試在 `tests/launch`。建立 app 時
    會重新登記來源，所以連 `state.limits_for` 一起換掉。"""
    monkeypatch.setattr(license_state, "limits_for", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        limits, "_SOURCES", {k: v for k, v in limits._SOURCES.items() if k != "self_hosted"}
    )


@pytest.fixture(autouse=True)
def _migration_backfilled(monkeypatch: pytest.MonkeyPatch) -> None:
    """新公司的開帳狀態寫成已完成（同回填的既有公司，見模組說明）。"""
    monkeypatch.setitem(
        company_hooks._HOOKS, migration_state.HOOK_NAME, (_backfilled_settings, None)
    )


@pytest.fixture
def without_einvoice_hooks() -> Iterator[None]:
    """暫時拿掉電子發票的處理器與「發票異常」待辦計數（結束後由 `_hook_registries` 還原）。"""
    invoice_hooks.clear()
    store_invoice_hooks.clear()
    pending_summary.unregister("einvoice_attention")
    yield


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
