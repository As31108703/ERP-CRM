import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from loguru import logger
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from src import bootstrap
from src.config.settings import (
    Settings,
    check_integrations,
    check_production_settings,
    check_simulation_env,
    integration_warnings,
)
from src.core import clock, logs
from src.core.db import make_engine
from src.middleware.errors import register_error_handlers
from src.middleware.export_audit import ExportAuditMiddleware
from src.middleware.headers import SecurityHeadersMiddleware
from src.middleware.request_log import RequestLogMiddleware
from src.middleware.session import SessionCookieMiddleware
from src.modules.administration.router import router as administration_router
from src.modules.auth.router import router as auth_router
from src.modules.backup.launch_kit import check_auto_setup_defaults
from src.modules.backup.router import router as backup_router
from src.modules.billing import subscription as billing_subscription
from src.modules.billing.router import router as billing_router
from src.modules.catalog.router import router as catalog_router
from src.modules.company.audit_router import router as audit_router
from src.modules.company.router import router as company_router
from src.modules.company_export.router import router as company_export_router

# 匯入時登記 crm 紀錄在稽核紀錄中的個資欄位
from src.modules.crm import personal as _crm_audit_fields  # noqa: F401
from src.modules.crm.router import router as crm_router
from src.modules.developer.open_api.app import PREFIX as OPEN_API_PREFIX
from src.modules.developer.open_api.app import create_open_api
from src.modules.developer.router import router as developer_router
from src.modules.erp.routers import ROUTERS as ERP_ROUTERS
from src.modules.firm.router import router as firm_router
from src.modules.guide.router import router as guide_router
from src.modules.inventory.router import router as inventory_router
from src.modules.learning.router import router as learning_router
from src.modules.legal.router import router as legal_router
from src.modules.license import state as license_state
from src.modules.license.router import router as license_router
from src.modules.logistics.map_sessions import map_router as cvs_map_router
from src.modules.manufacturing.router import router as manufacturing_router
from src.modules.migration.router import router as migration_router
from src.modules.ops import ready as ops_ready
from src.modules.ops import upgrade as ops_upgrade
from src.modules.ops.router import router as ops_router
from src.modules.platform_admin import guard as platform_guard
from src.modules.platform_admin.router import router as platform_admin_router
from src.modules.privacy.router import router as privacy_router
from src.modules.projects.router import router as projects_router
from src.modules.reports.router import router as reports_router
from src.modules.sales.router import router as sales_router
from src.modules.services.router import router as services_router
from src.modules.support import identity as support_identity
from src.modules.support.router import router as support_router
from src.modules.wallets.router import router as wallets_router
from src.modules.workbench.router import router as workbench_router
from src.modules.workspace.retention import start_scheduler
from src.modules.workspace.router import router as workspace_router
from src.platform import commands, jobs, limits, metrics
from src.platform.instance import check_instance
from src.platform.integrations import inbound
from src.platform.limits_router import router as limits_router

APP_NAME = "erpcrm"
APP_VERSION = "0.1.0"

health_router = APIRouter()


@health_router.get("/api/health")
def health(request: Request) -> dict[str, object]:
    body: dict[str, object] = {
        "name": APP_NAME,
        "version": APP_VERSION,
        "simulation": True,
        "real_finance": False,
        "currency": "SIM",
    }
    # 只有正式模式才改成新臺幣並加上 mode／deployment；前端把沒有這兩個欄位的回應視為模擬模式
    app_config = request.app.state.settings.app
    if app_config.mode == "production":
        body["simulation"] = False
        body["currency"] = "TWD"
        body["mode"] = app_config.mode
        body["deployment"] = app_config.deployment
        # 背景工作程序最近 5 分鐘內有心跳（子專案 2 §5.18）；資料庫連不上時視為 False
        body["worker_ok"] = _worker_ok(request.app.state.engine)
    return body


def _worker_ok(engine: Engine) -> bool:
    try:
        with Session(engine) as db:
            return jobs.worker_ok(db, clock.utcnow())
    except SQLAlchemyError:
        return False


# 新模組的 router 加在這個清單即可，create_app 會依序掛上
ROUTERS: list[APIRouter] = [
    health_router,
    catalog_router,
    workspace_router,
    # 匯入 router 時一併登錄模組（快照、一致性檢查、seed）。登錄先後不影響執行順序：
    # 快照、一致性檢查與還原依 registry.SPEC_ORDER，seed 依 register_seeder 的 order
    wallets_router,
    inventory_router,
    sales_router,
    crm_router,
    services_router,
    manufacturing_router,
    projects_router,
    administration_router,
    reports_router,
    workbench_router,
    backup_router,
    learning_router,
    guide_router,
    # 開發者頁（子專案 5）：正式模式是 developer 模組，模擬模式是沙盒的平台功能（裁定 R-17）
    developer_router,
]


def create_app(settings: Settings | None = None) -> FastAPI:
    # 所有模組的登記（命令表、模組登錄、掛鉤）；其他入口（命令列、背景工作程序）也呼叫它
    bootstrap.load()
    settings = settings or Settings()
    # 日誌：stdout 的 JSON 行（去個資、不印變數值），設定了 APP__LOG_DIR 時另寫錯誤檔
    logs.configure(settings)
    # Settings 的 validator 已檢查過，但 model_copy(update=...) 會略過 validator，這裡再檢查一次
    check_production_settings(settings.app, settings.mail)
    # 雲端版不能讓 webhook 送到內部網路（APP__WEBHOOK_ALLOW_PRIVATE）
    check_integrations(settings.app, settings.integrations)
    for warning in integration_warnings(settings):
        logger.warning(warning)
    # 平台管理後台預設關閉：雲端正式模式沒有網域或 IP 白名單時平台路由一律 404（只列變數名稱）
    if platform_guard.unrestricted(settings):
        logger.error(platform_guard.UNRESTRICTED_MESSAGE)
    # 模擬模式不能帶電子發票／綠界相關的環境變數（訊息只列變數名稱）
    check_simulation_env(settings.app.mode, os.environ, loaded=settings.model_fields_set)
    # 自動建立工作區的預設值不合法時直接啟動失敗，不要等到每個新 session 才出錯
    check_auto_setup_defaults(settings.app)
    # 命令表（各 router 匯入時宣告）：缺少權限、正式模式有刪除命令時拒絕啟動
    commands.validate_all(settings)
    # 依方案的掛鉤（API 金鑰數上限）以這次的設定登記（子專案 6）
    limits.install(settings)
    # 引擎採延遲連線，建立 app 時不會連資料庫
    engine = make_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 資料庫的模式標記與 APP__MODE 不符時拒絕啟動；
        # 正式模式：上一次升級失敗（`app_upgrade_log` 最後一筆是 failed）時拒絕啟動
        try:
            check_instance(engine, settings)
            ops_upgrade.check_startup(engine, settings)
        except Exception:
            engine.dispose()
            raise
        # 自架版的授權：第一次啟動記下試用起點，並更新看過的最晚時間（每日排程另外執行）
        license_state.run_daily(engine, settings, clock.utcnow())
        # 兩種模式都清除從未寫入的 session；72 小時保留只在公開展示模式
        app.state.scheduler = start_scheduler(
            engine,
            public_demo=settings.app.public_demo,
            production=settings.app.mode == "production",
        )
        try:
            yield
        finally:
            if app.state.scheduler is not None:
                app.state.scheduler.shutdown(wait=False)
            engine.dispose()

    app = FastAPI(title="星軌 ERP-CRM", version=APP_VERSION, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.scheduler = None
    # 平台管理後台的入口檢查在路由比對之前（最內層，回應照樣帶安全標頭）
    app.add_middleware(platform_guard.PlatformGuardMiddleware)
    # 平台支援人員（帶 `X-Support-Grant`）：寫入一律 403、檔案回應改回 403（正式模式）
    if settings.app.mode == "production":
        app.add_middleware(support_identity.SupportGuardMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(SessionCookieMiddleware)
    # 匯出稽核（子專案 6 Task 20）：正式模式的 CSV／XLSX 下載寫一筆 `data.exported`
    if settings.app.mode == "production":
        app.add_middleware(ExportAuditMiddleware)
    # 每個請求一行日誌與監控計數（最外層：平台入口的 404、安全標頭與例外都算在內）
    app.add_middleware(RequestLogMiddleware)
    register_error_handlers(app)
    production = settings.app.mode == "production"
    # 正式版進銷存與製造（子專案 2）；模組登錄與命令宣告在匯入時完成，兩種模式都相同。
    # 正式模式先掛：與模擬版同路徑的路由（例如 `POST /api/v1/manufacturing/boms`）由正式版處理，
    # 模擬版其餘的路由照舊回 404 not_available_in_production
    if production:
        for router in ERP_ROUTERS:
            app.include_router(router)
    for router in ROUTERS:
        app.include_router(router)
    # 帳號、登入與公司只存在於正式模式；模擬模式沒有這些路由（404）
    if production:
        # 就緒檢查與監控指標（子專案 6 Task 17）：只在正式模式；監控指標沒有權杖時 404
        app.include_router(ops_ready.router)
        app.include_router(metrics.router)
        app.include_router(auth_router)
        app.include_router(company_router)
        app.include_router(audit_router)
        # 記帳事務所只在雲端版提供；自架版的路由一律 404 not_available_in_production
        app.include_router(firm_router)
        # 進站通知（物流貨態、平台推播）：外部服務呼叫，不經 Origin／CSRF，只在正式模式提供
        app.include_router(inbound.router)
        # 綠界電子地圖的選店網址（一次性權杖，不需要登入；`/api/hooks/cvs-map/…`）
        app.include_router(cvs_map_router)
        # 從舊系統搬資料（子專案 6 §5.3）：平台功能，只在正式模式提供
        app.include_router(migration_router)
        # 完整資料匯出包（子專案 6 §5.5.6）：平台功能，兩種部署都有，只有 owner
        app.include_router(company_export_router)
        # 公司目前的限制（唯讀橫幅、用量提醒）：兩種部署都有（子專案 6，preflight R-42）
        app.include_router(limits_router)
        # 個資保護（子專案 6 Task 20）：個資請求、查找、匯出、停止利用並遮蔽、顯示完整個資
        app.include_router(privacy_router)
        # 方案與帳單（子專案 6 §5.5）：只在雲端版且設定了營運公司（preflight R-6）；
        # 其他情況的 `/api/v1/billing` 一律 404
        if billing_subscription.billing_active(settings):
            app.include_router(billing_router)
        # 系統授權（子專案 6 §5.4）：只在自架版；雲端版的 `/api/v1/license` 一律 404
        if settings.app.deployment == "self_hosted":
            app.include_router(license_router)
            # 診斷包（子專案 6 Task 18）：同樣只在自架版，只有 owner
            app.include_router(ops_router)
        # 平台管理後台（子專案 6 §5.5.7）：只在雲端版；網域與 IP 白名單由 `platform_guard` 檢查，
        # 自架版與模擬模式的 `/api/v1/platform/` 一律 404
        if settings.app.deployment == "cloud":
            app.include_router(platform_admin_router)
            # 支援授權與平台支援人員的唯讀身分（子專案 6 Task 12）：只在雲端版
            app.include_router(support_router)
            # 條款的公開頁與同意（子專案 6 Task 21）：只在雲端版；自架版以授權檔附帶的文件處理
            app.include_router(legal_router)
    # 開放 API（子專案 5，API 金鑰身分）：自己的子應用，兩種模式都掛（模擬模式是沙盒）；
    # 子應用有自己的 state 與錯誤處理器（裁定 R-22），安全標頭 middleware 照樣套用
    app.mount(OPEN_API_PREFIX, create_open_api(settings, engine))
    return app
