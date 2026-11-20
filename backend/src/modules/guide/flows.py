"""新手引導的步驟資料：第一段的設定步驟與第二段的三條流程。

每一步以 action 對應 history，以 kind（模擬模式是前端 `lib/records` 的紀錄種類；正式模式是
前端的路由名稱）決定前往哪一頁；module 由 action 機械推導（模擬版命令從各模組 router 的
`HANDLERS`，正式版命令從命令表 `commands.module_of`），不另外維護對照。
完成條件 `done(world, record)` 只看 history 的 result 所指紀錄的目前狀態（模擬模式是快照欄位的值，
正式模式是直接查詢資料表得到的單據狀態，見 `guide.production`），不比對顯示文字，也不要求特定的
名稱、金額或數量。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.modules.company import entity as company_entity
from src.modules.crm import router as crm_router
from src.modules.crm.service import CONFIRMED as QUOTE_CONFIRMED

# 載入正式版命令的宣告（PRODUCTION_FLOWS 的 module 由命令表推導）
from src.modules.erp import routers as _erp_routers  # noqa: F401
from src.modules.erp.accounting.opening.service import POSTED as OPENING_POSTED
from src.modules.erp.accounting.opening.service import SKIPPED as OPENING_SKIPPED
from src.modules.erp.common.docs import POSTED
from src.modules.erp.manufacturing.boms import ACTIVE as BOM_ACTIVE
from src.modules.erp.manufacturing.work_orders import CLOSED as WO_CLOSED
from src.modules.erp.manufacturing.work_orders import COMPLETED as WO_COMPLETED
from src.modules.erp.sales.orders import CLOSED as SALES_CLOSED
from src.modules.erp.sales.orders import SHIPPED as SALES_SHIPPED
from src.modules.inventory import router as inventory_router
from src.modules.manufacturing import router as manufacturing_router
from src.modules.manufacturing.service import COMPLETED, RESERVED, STARTED

# 載入搬遷模組的命令宣告（`migration.complete` 的模組由命令表推導；裁定 R-2）
from src.modules.migration import router as _migration_router  # noqa: F401
from src.modules.sales import router as sales_router
from src.modules.services import router as services_router
from src.modules.services.service import ACCEPTED, DELIVERABLE
from src.modules.wallets import router as wallets_router
from src.platform import commands

World = dict[str, Any]
Record = dict[str, Any]
Done = Callable[[World, Record], bool]
StateDone = Callable[[World], bool]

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
    """命令所屬模組；正式版命令以命令表的宣告為準。未知命令在載入步驟資料時即失敗。"""
    if commands.is_production_command(action):
        return commands.module_of(action)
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
    # 步驟附帶的範例檔下載網址（例如門市銷售匯入）；沒有時不輸出
    sample: str | None = None
    # 一次性的設定事實（例如「有銀行帳戶」「期初餘額已處理」）：有這個判定時只看目前的狀態，
    # 不看引導開始之後的 history，所以重新開始引導後不用為了引導再做一次（action 只用來推導模組）
    state_done: StateDone | None = None


@dataclass(frozen=True)
class GuideFlow:
    id: str
    title: str
    modules: tuple[str, ...]
    # 這條流程需要的第一段設定步驟 id
    setup: tuple[str, ...]
    steps: tuple[GuideStep, ...]


def _step(
    id: str,
    action: str,
    kind: str,
    title: str,
    body: str,
    done: Done,
    sample: str | None = None,
) -> GuideStep:
    return GuideStep(id, action, module_of(action), kind, title, body, done, sample)


def _state_step(
    id: str, action: str, kind: str, title: str, body: str, state_done: StateDone
) -> GuideStep:
    """完成與否只看目前狀態的設定步驟（`action` 決定所屬模組，也就是何時出現）。"""
    return GuideStep(
        id, action, module_of(action), kind, title, body, _by_state, state_done=state_done
    )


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


# --- 正式模式的完成條件 ----------------------------------------------------------------------
# 紀錄由 `guide.production` 直接查詢資料表：單據有 `status` 與 `active`（不是草稿也沒有作廢），
# 出貨單另有 `order_id`；world 是 `{"records": {id: 紀錄}}`，用來找出貨單所屬的訂單。


def _goods_item(_world: World, item: Record) -> bool:
    return item.get("item_type") not in (None, "service")


def _material_and_finished(world: World, item: Record) -> bool:
    """這一項是未封存的原料或製成品，而且引導開始後建立的商品中，未封存的原料與製成品都有。"""
    wanted = {"material", "finished"}
    if item.get("item_type") not in wanted or item.get("archived"):
        return False
    have = {
        r.get("item_type")
        for r in (world.get("records") or {}).values()
        if r.get("kind") == "item" and not r.get("archived")
    }
    return wanted <= have


def _bom_active(_world: World, bom: Record) -> bool:
    """BOM 目前是使用中（停用或還是草稿都不算）。"""
    return bom.get("kind") == "mfg_bom" and bom.get("status") == BOM_ACTIVE


def _by_state(_world: World, _record: Record) -> bool:
    """只看目前狀態的步驟（`state_done`）不以 history 的紀錄判定。"""
    return False


def _has_open_bank_account(world: World) -> bool:
    """公司目前有未封存的銀行帳戶（`world["acc_bank_open"]`，由 `guide.production` 查出）。"""
    return bool(world.get("acc_bank_open"))


def _opening_completed(world: World) -> bool:
    """已完成開帳（`world["opening_completed"]`，由 `guide.production` 查出，`mig_settings` 的
    目前狀態；重新開帳後就不算）。SP6 上線前就存在的公司回填為已完成。"""
    return bool(world.get("opening_completed"))


def _opening_settled(world: World) -> bool:
    """期初餘額已處理：開帳傳票已過帳（且沒有沖回），或選了「沒有期初餘額」。
    看的是現在的狀態（`world["acc_opening"]`，由 `guide.production` 查出），沖回後就不算。"""
    return world.get("acc_opening") in (OPENING_POSTED, OPENING_SKIPPED)


def _einvoice_step(key: str) -> StateDone:
    """電子發票設定精靈的某一步已完成（`world["einv_steps"]`，由 `guide.production` 以
    `settings_service.setup_progress` 查出，與精靈畫面的判定相同）。"""

    def done(world: World) -> bool:
        return bool((world.get("einv_steps") or {}).get(key))

    return done


def _has_channel_account(world: World) -> bool:
    """公司有未封存的通路帳號（`world["chn_account"]`，由 `guide.production` 查出）。"""
    return bool(world.get("chn_account"))


def _has_channel_order(world: World) -> bool:
    """公司有任何一張平台訂單（`world["has_channel_order"]`）：上傳報表確認匯入、平台 API
    抓單或官網以開放 API 送進來的都算（裁定 R-33）。"""
    return bool(world.get("has_channel_order"))


def _collection(name: str) -> Done:
    def done(_world: World, record: Record) -> bool:
        return record.get("collection") == name

    return done


def _doc_active(_world: World, doc: Record) -> bool:
    """單據已不是草稿、也沒有作廢（例如採購單「已確認以後」、報價單「已送出以後」）。"""
    return doc.get("active") is True


def _doc_posted(_world: World, doc: Record) -> bool:
    return doc.get("status") == POSTED


def _receipt_has_material(_world: World, receipt: Record) -> bool:
    """進貨單已過帳，而且至少一列是原料。"""
    return receipt.get("status") == POSTED and "material" in (receipt.get("item_types") or ())


def _fg_completes_work_order(world: World, fg: Record) -> bool:
    """完工入庫單已過帳，而且所屬工單已完工（`completed`）或已結案（`closed`）。"""
    if fg.get("status") != POSTED:
        return False
    order = (world.get("records") or {}).get(fg.get("work_order_id"))
    return order is not None and order.get("status") in (WO_COMPLETED, WO_CLOSED)


def _shipment_completes_order(world: World, shipment: Record) -> bool:
    """出貨單已過帳，而且所屬訂單已全部出貨（`shipped`）或已結案（`closed`）。"""
    if shipment.get("status") != POSTED:
        return False
    order = (world.get("records") or {}).get(shipment.get("order_id"))
    return order is not None and order.get("status") in (SALES_SHIPPED, SALES_CLOSED)


# --- 正式模式的第一段：開店設定（依此順序呈現） ---------------------------------------------
# 「建立公司」是第一步（已完成，見 evaluate.PRODUCTION_WORKSPACE_STEP）。判定依據是 history，
# 正式模式的版本是 seq。前三步一律出現；`item`、`supplier` 只在可用流程需要時出現
# （細部設計子專案 2 §5.15「依範本需要的才出現」）。kind 是前端的路由名稱。
# `bom` 屬於製造模組，只在啟用製造時出現；啟用製造的公司，`item` 改用
# PRODUCTION_SETUP_VARIANTS 的版本（要同時有原料與製成品）。
# `acc_bank`、`acc_opening` 屬於會計模組，只在啟用會計時出現，排在最後。兩步是一次性的設定事實，
# 完成與否只看公司目前的狀態（有未封存的銀行帳戶；開帳傳票已過帳或選了「沒有期初餘額」），
# 重新開始引導後仍算完成，不會為了引導去多建銀行帳戶或沖回已過帳的開帳傳票。

PRODUCTION_SETUP_STEPS: tuple[GuideStep, ...] = (
    _step(
        "company-profile",
        "company.update",
        "company-profile",
        "填寫公司資料",
        "到公司設定確認公司名稱與產業，之後的單據與報表都會用到。",
        _exists,
    ),
    # 搬遷（子專案 6）：平台功能，每家正式模式公司都有；完成條件只看目前的開帳狀態
    _state_step(
        "migration",
        "migration.complete",
        "erp-migration",
        "從舊系統搬資料（或略過）",
        "到「從舊系統搬資料」依序匯入舊系統的商品、客戶、期初庫存與帳款，核對後按「完成開帳」；"
        "沒有舊資料的話，直接核對並完成開帳。開帳月要完成開帳才能結算成本與月結。",
        _opening_completed,
    ),
    _step(
        "invite",
        "company.invite",
        "company-members",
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
    _step(
        "item",
        "item.create",
        "erp-items",
        "建立第一項商品",
        "到商品頁新增一項要賣的商品，填好條碼、稅別與售價；勞務不算。",
        _goods_item,
    ),
    _step(
        "supplier",
        "supplier.create",
        "erp-suppliers",
        "建立第一家供應商",
        "到供應商頁新增一家進貨的廠商，有統一編號就一起填上。",
        _collection("suppliers"),
    ),
    _step(
        "bom",
        "mfg_bom.activate",
        "erp-mfg-boms",
        "建立並啟用一個 BOM",
        "到 BOM 頁替製成品設定需要哪些原料、各要多少，儲存後按「啟用 BOM」。",
        _bom_active,
    ),
    # 會計（子專案 3）：只在啟用 accounting 時出現，接在進銷存的設定步驟之後
    _state_step(
        "acc_bank",
        "bank_account.create",
        "erp-acc-bank-accounts",
        "新增第一個銀行帳戶",
        "到銀行帳戶頁填好銀行代碼與帳號，之後的收付款與銀行對帳都會用到；系統會自動建好對應的科目。",
        _has_open_bank_account,
    ),
    _state_step(
        "acc_opening",
        "acc_opening.post",
        "erp-acc-opening",
        "完成期初餘額",
        "到期初餘額頁輸入開帳日的現金、銀行、還沒收的錢與還沒付的錢後過帳；"
        "從今天才開始記帳的話，選「從今天開始，沒有期初餘額」也可以。",
        _opening_settled,
    ),
)

# 啟用某個模組時取代同 id 設定步驟的版本（模組 → 步驟 id → 步驟）。
PRODUCTION_SETUP_VARIANTS: dict[str, dict[str, GuideStep]] = {
    "manufacturing": {
        "item": _step(
            "item",
            "item.create",
            "erp-items",
            "建立原料與成品",
            "到商品頁各新增一項原料與一項製成品（種類選「原物料」與「製成品」），"
            "之後的 BOM 與工單都會用到。",
            _material_and_finished,
        ),
    },
}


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


# --- 正式模式的第二段：業務流程（依此順序列為可用流程） -------------------------------------

STORE_SALE_SAMPLE = "/api/v1/retail/store-sales/sample.csv"

PRODUCTION_FLOWS: dict[str, GuideFlow] = {
    "retail-store": GuideFlow(
        id="retail-store",
        title="完成一次進貨與門市銷售",
        modules=("inventory", "purchasing", "retail"),
        setup=("item", "supplier"),
        steps=(
            _step(
                "po",
                "po.confirm",
                "erp-pur-orders",
                "開採購單並確認",
                "到採購單頁向供應商訂貨，選好商品、數量與進價後按「確認」。",
                _doc_active,
            ),
            _step(
                "receipt",
                "receipt.post",
                "erp-pur-receipts",
                "進貨",
                "貨到了，在採購單按「轉進貨」，核對數量後過帳，庫存就會增加。",
                _doc_posted,
            ),
            _step(
                "store-sale",
                "import.store_sale.confirm",
                "erp-rtl-store-sale-import",
                "匯入門市銷售",
                "把收銀機匯出的銷售檔上傳，預檢沒有問題就確認匯入。"
                "還沒有檔案時，先下載範例檔試傳。",
                _doc_posted,
                sample=STORE_SALE_SAMPLE,
            ),
        ),
    ),
    "customer-order": GuideFlow(
        id="customer-order",
        title="完成一張公司客戶訂單",
        modules=("inventory", "sales"),
        setup=("item", "customer"),
        steps=(
            _step(
                "quote",
                "sales_quote.send",
                "erp-sal-quotes",
                "送出報價單",
                "替客戶開一張報價單，填好商品、數量與單價後按「送出」。",
                _doc_active,
            ),
            _step(
                "order",
                "sales_order.confirm",
                "erp-sal-orders",
                "確認訂單",
                "客戶接受報價後轉成訂單，核對內容後按「確認」。",
                _doc_active,
            ),
            _step(
                "ship",
                "shipment.post",
                "erp-sal-shipments",
                "出貨",
                "在訂單按「轉出貨」並過帳；可以分次出貨，訂單全部出完才算完成。",
                _shipment_completes_order,
            ),
        ),
    ),
    "work-order": GuideFlow(
        id="work-order",
        title="完成一張工單",
        modules=("inventory", "purchasing", "manufacturing"),
        setup=("item", "supplier", "bom"),
        steps=(
            _step(
                "wo",
                "work_order.release",
                "erp-mfg-work-orders",
                "下達一張工單",
                "到工單頁替製成品開一張工單，填好數量後按「下達工單」。",
                _doc_active,
            ),
            _step(
                "material-receipt",
                "receipt.post",
                "erp-pur-receipts",
                "進貨原料",
                "向供應商進一批原料並過帳（可以由採購單轉進貨）；原料進來才能領料生產。",
                _receipt_has_material,
            ),
            _step(
                "fg",
                "fg_receipt.post",
                "erp-mfg-fg-receipts",
                "完工入庫",
                "在工單按「完工入庫」，填好數量與工時後確認；可以分次入庫，工單全部完工才算完成。",
                _fg_completes_work_order,
            ),
        ),
    ),
    # 電子發票（子專案 4）：沒有綠界合約也能先用其他功能，所以不加入第一段的設定步驟。五步都是
    # 一次性的設定事實，完成與否和設定精靈畫面的判定相同（`settings_service.setup_progress`），
    # 都連到設定精靈
    "einvoice-setup": GuideFlow(
        id="einvoice-setup",
        title="開通電子發票",
        modules=("einvoice",),
        setup=(),
        steps=(
            _state_step(
                "seller",
                "einvoice.setting.update",
                "erp-einv-setup",
                "填寫賣方資料",
                "到電子發票設定填好賣方名稱、地址、負責人與電話，發票上會印這些資料。",
                _einvoice_step("seller"),
            ),
            _state_step(
                "credentials",
                "einvoice.credential.update",
                "erp-einv-setup",
                "填入測試金鑰",
                "把綠界給的測試環境特店編號與金鑰填進設定，按「測試連線」確認連得上。",
                _einvoice_step("credentials"),
            ),
            _state_step(
                "tracks",
                "einvoice.track.sync",
                "erp-einv-setup",
                "同步字軌",
                "按「同步字軌」把這一期可以用的發票號碼抓回來，沒有字軌就開不出發票。",
                _einvoice_step("tracks"),
            ),
            _state_step(
                "trial",
                "einvoice.trial.issue",
                "erp-einv-setup",
                "試開發票再作廢",
                "各試開一張沒有統編與一張有統編的發票，確認沒問題後作廢；試開的發票不會列入營業稅。",
                _einvoice_step("trial"),
            ),
            _state_step(
                "live",
                "einvoice.setting.activate",
                "erp-einv-setup",
                "啟用電子發票",
                "填入正式環境的金鑰並測試連線，勾選確認後按「啟用電子發票」，之後出貨就會開立發票。",
                _einvoice_step("live"),
            ),
        ),
    ),
    # 通路（子專案 5）：沒有開店的平台也能先用其他功能，所以不加入第一段的設定步驟。兩步都只看
    # 目前狀態（沿用其他引導的寬鬆判定，不要求特定平台或特定的匯入方式）
    "channel-connect": GuideFlow(
        id="channel-connect",
        title="連接第一個銷售通路",
        modules=("channels",),
        setup=(),
        steps=(
            _state_step(
                "account",
                "channel_account.create",
                "erp-channel-connect",
                "新增通路帳號",
                "到通路頁按「新增通路」，選平台（蝦皮、momo、PChome 或自家官網）並填好賣場資料。",
                _has_channel_account,
            ),
            _state_step(
                "first-order",
                "channel_import.upload",
                "erp-channels",
                "收進第一張平台訂單",
                "把平台匯出的訂單報表拖進通路頁並確認匯入；官網以開放 API 送進來的訂單也算。",
                _has_channel_order,
            ),
        ),
    ),
}
