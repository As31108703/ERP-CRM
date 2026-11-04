"""新手引導的步驟資料：第一段的設定步驟與第二段的三條流程。

每一步以 action 對應 history，以 kind（前端 `lib/records` 的紀錄種類）決定前往哪一頁；
module 由 action 從各模組 router 的 `HANDLERS` 機械推導，不另外維護對照。
完成條件 `done(world, record)` 只看 history 的 result 所指紀錄的目前狀態（各模組快照欄位的值），
不比對顯示文字，也不要求特定的名稱、金額或數量。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.modules.company import entity as company_entity
from src.modules.crm import router as crm_router
from src.modules.crm.service import CONFIRMED as QUOTE_CONFIRMED
from src.modules.inventory import router as inventory_router
from src.modules.manufacturing import router as manufacturing_router
from src.modules.manufacturing.service import COMPLETED, RESERVED, STARTED
from src.modules.sales import router as sales_router
from src.modules.services import router as services_router
from src.modules.services.service import ACCEPTED, DELIVERABLE
from src.modules.wallets import router as wallets_router

World = dict[str, Any]
Record = dict[str, Any]
Done = Callable[[World, Record], bool]

# 各模組 router 匯出的命令表；action → 模組由這些表機械展開
_ROUTERS = (
    crm_router,
    wallets_router,
    inventory_router,
    sales_router,
    services_router,
    manufacturing_router,
)
_MODULE_OF: dict[str, str] = {
    **{action: r.MODULE for r in _ROUTERS for action in r.HANDLERS},
    # 公司模組（正式模式）的命令宣告
    **{cmd.action: company_entity.MODULE for cmd in company_entity.COMMANDS},
}


def module_of(action: str) -> str:
    """命令所屬模組；未知命令在載入步驟資料時即失敗。"""
    return _MODULE_OF[action]


@dataclass(frozen=True)
class GuideStep:
    id: str
    action: str
    module: str
    kind: str
    title: str
    body: str
    done: Done


@dataclass(frozen=True)
class GuideFlow:
    id: str
    title: str
    modules: tuple[str, ...]
    # 這條流程需要的第一段設定步驟 id
    setup: tuple[str, ...]
    steps: tuple[GuideStep, ...]


def _step(id: str, action: str, kind: str, title: str, body: str, done: Done) -> GuideStep:
    return GuideStep(id, action, module_of(action), kind, title, body, done)


# --- 完成條件 ---------------------------------------------------------------------------------


def _exists(_world: World, _record: Record) -> bool:
    return True


def _row(world: World, collection: str, record_id: Any) -> Record | None:
    return next((r for r in world.get(collection) or [] if r.get("id") == record_id), None)


def _funded(kind: str) -> Done:
    """補幣流水的入帳錢包是指定種類（商家或買家）。"""

    def done(world: World, ledger: Record) -> bool:
        return any(
            (_row(world, "wallets", e.get("wallet_id")) or {}).get("kind") == kind
            for e in ledger.get("entries") or []
            if isinstance(e.get("amount_minor"), int) and e["amount_minor"] > 0
        )

    return done


def _buyer_wallet(_world: World, wallet: Record) -> bool:
    return wallet.get("kind") == "buyer"


def _order_paid(_world: World, order: Record) -> bool:
    return order.get("total_minor", 0) > 0 and order.get("paid_minor") == order.get("total_minor")


def _order_shipped(_world: World, order: Record) -> bool:
    lines = order.get("lines") or []
    return bool(lines) and all(
        line.get("shipped_quantity", 0) >= line.get("quantity", 0) > 0 for line in lines
    )


def _quote_issued(_world: World, quote: Record) -> bool:
    return quote.get("issued_at") is not None


def _quote_confirmed(_world: World, quote: Record) -> bool:
    return quote.get("status") == QUOTE_CONFIRMED


def _service_confirmed(_world: World, service: Record) -> bool:
    # 確認之後才能交付、驗收，狀態會繼續往後推進
    return service.get("status") in DELIVERABLE


def _service_delivered(_world: World, service: Record) -> bool:
    return service.get("latest_delivery_id") is not None


def _service_accepted(_world: World, service: Record) -> bool:
    return service.get("status") == ACCEPTED


def _service_paid(_world: World, service: Record) -> bool:
    # 服務可以分期付款，付清才算完成
    amount = service.get("amount_minor", 0)
    return 0 < amount <= service.get("paid_minor", 0)


def _work_order_reached(*statuses: str) -> Done:
    def done(_world: World, work_order: Record) -> bool:
        return work_order.get("status") in statuses

    return done


# --- 第一段：設定步驟（依此順序呈現） ------------------------------------------------------------

SETUP_STEPS: tuple[GuideStep, ...] = (
    _step(
        "customer",
        "customer.create",
        "customer",
        "建立客戶",
        "到客戶管理新增一位客戶，名稱自己取，之後的案件與報價都會掛在客戶底下。",
        _exists,
    ),
    _step(
        "fund-business",
        "wallet.fund",
        "wallet",
        "補充營運測試幣",
        "到錢包頁替商家錢包補充測試幣，進貨或採購材料時會從這裡付款。",
        _funded("business"),
    ),
    _step(
        "receive",
        "inventory.receive",
        "product",
        "進貨",
        "到庫存頁挑一項商品進貨，數量自己決定；進貨後才有庫存可以賣或製作。",
        _exists,
    ),
    _step(
        "buyer",
        "wallet.create",
        "wallet",
        "建立買家錢包",
        "到錢包頁新增一個買家錢包，代表向你購買的客人。",
        _buyer_wallet,
    ),
    _step(
        "fund-buyer",
        "wallet.fund",
        "wallet",
        "補充買家測試幣",
        "替買家錢包補充測試幣，之後付款時會用到。",
        _funded("buyer"),
    ),
    _step(
        "case",
        "case.create",
        "case",
        "建立案件",
        "在客戶管理替客戶開一件案件，記下這次要處理的事。",
        _exists,
    ),
    _step(
        "bom",
        "bom.create",
        "bom",
        "建立 BOM",
        "到製造頁設定成品需要哪些材料、各要幾件。",
        _exists,
    ),
)


# --- 正式模式的第一段：開店設定（依此順序呈現） ---------------------------------------------
# 「建立公司」是第一步（已完成，見 evaluate.PRODUCTION_WORKSPACE_STEP）；正式模式目前沒有可跑的
# 業務流程，這三步完成就解鎖（細部設計 §9 第 5 點）。判定依據是 history，正式模式的版本是 seq

PRODUCTION_SETUP_STEPS: tuple[GuideStep, ...] = (
    _step(
        "company-profile",
        "company.update",
        "company",
        "填寫公司資料",
        "到公司設定確認公司名稱與產業，之後的單據與報表都會用到。",
        _exists,
    ),
    _step(
        "invite",
        "company.invite",
        "member",
        "邀請一位同仁",
        "輸入同仁的 email 並選好角色，寄出邀請就算完成；對方接受後就能一起使用。",
        _exists,
    ),
    _step(
        "customer",
        "customer.create",
        "customer",
        "建立第一位客戶",
        "到客戶管理新增一位客戶，之後的往來紀錄都會掛在客戶底下。",
        _exists,
    ),
)


# --- 第二段：業務流程（依此順序列為可用流程） -------------------------------------------------

FLOWS: dict[str, GuideFlow] = {
    "sales": GuideFlow(
        id="sales",
        title="完成一筆銷售",
        modules=("inventory", "wallets", "sales"),
        setup=("fund-business", "receive", "buyer", "fund-buyer"),
        steps=(
            _step(
                "order",
                "order.create",
                "order",
                "建立訂單",
                "到銷售頁替買家建立一張訂單，選好商品與數量。",
                _exists,
            ),
            _step(
                "pay",
                "order.pay",
                "order",
                "收款",
                "讓買家付清這張訂單的金額；付清之後才能出貨。",
                _order_paid,
            ),
            _step(
                "ship",
                "order.ship",
                "order",
                "出貨",
                "把訂單上的商品全部出貨，完成這筆交易。",
                _order_shipped,
            ),
        ),
    ),
    "service": GuideFlow(
        id="service",
        title="完成一件服務案",
        modules=("crm", "services", "wallets"),
        setup=("customer", "case", "buyer", "fund-buyer"),
        steps=(
            _step(
                "quote",
                "quote.create",
                "quote",
                "建立報價",
                "替案件建立一份報價，金額與有效期限自己決定。",
                _exists,
            ),
            _step(
                "issue",
                "quote.issue",
                "quote",
                "發出報價",
                "把報價發給客戶；發出後內容就不能再修改。",
                _quote_issued,
            ),
            _step(
                "confirm-quote",
                "quote.confirm",
                "quote",
                "確認報價",
                "模擬客戶同意這份報價。",
                _quote_confirmed,
            ),
            _step(
                "service",
                "service.create",
                "service",
                "建立服務",
                "依案件建立一筆服務，準備開始工作。",
                _exists,
            ),
            _step(
                "confirm-service",
                "service.confirm",
                "service",
                "確認服務",
                "確認服務內容，之後才能交付。",
                _service_confirmed,
            ),
            _step(
                "deliver",
                "service.deliver",
                "service",
                "提交交付",
                "提交一份交付物給客戶檢查。",
                _service_delivered,
            ),
            _step(
                "accept",
                "service.accept",
                "service",
                "驗收",
                "模擬客戶驗收最新的交付。",
                _service_accepted,
            ),
            _step(
                "pay",
                "service.pay",
                "service",
                "收款",
                "驗收後由買家付款，完成這件服務案。",
                _service_paid,
            ),
        ),
    ),
    "manufacturing": GuideFlow(
        id="manufacturing",
        title="完成一張工單",
        modules=("manufacturing", "inventory"),
        setup=("fund-business", "receive", "bom"),
        steps=(
            _step(
                "work-order",
                "workOrder.create",
                "workOrder",
                "建立工單",
                "依 BOM 建立一張工單，數量自己決定。",
                _exists,
            ),
            _step(
                "reserve",
                "workOrder.reserve",
                "workOrder",
                "備料",
                "替工單預留需要的材料。",
                _work_order_reached(RESERVED, STARTED, COMPLETED),
            ),
            _step(
                "start",
                "workOrder.start",
                "workOrder",
                "開工",
                "備料完成後開始製作。",
                _work_order_reached(STARTED, COMPLETED),
            ),
            _step(
                "complete",
                "workOrder.complete",
                "workOrder",
                "完工入庫",
                "完成製作，成品入庫，完成這張工單。",
                _work_order_reached(COMPLETED),
            ),
        ),
    ),
}
