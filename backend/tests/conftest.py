"""測試基礎：建立獨立測試資料庫、跑 goose migration、每個測試後清空資料表。

模擬模式用 `TEST_DATABASE_URL`；正式模式用另一個資料庫 `TEST_PROD_DATABASE_URL`，
因為一個資料庫只能有一種模式標記（見 `src/platform/instance.py`）。
"""

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text

from src.app import create_app
from src.config.settings import AppConfig, DatabaseConfig, MailConfig, Settings
from src.core.problem import Problem
from src.modules.auth import mailer
from src.platform import http as outbound_http
from src.platform.context import CommandContext, HistoryRow
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    get_pipeline,
    raw_body,
    touch_session,
)
from tests.helpers import ApiClient

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://erpcrm:erpcrm@localhost:5436/erpcrm_test"
)
TEST_PROD_DATABASE_URL = os.environ.get(
    "TEST_PROD_DATABASE_URL", "postgresql://erpcrm:erpcrm@localhost:5436/erpcrm_test_prod"
)
BACKEND_DIR = Path(__file__).resolve().parent.parent


def _db_identity(url: str) -> tuple[str, int, str]:
    parts = urlsplit(url)
    return (parts.hostname or "localhost", parts.port or 5432, parts.path.lstrip("/"))


# 兩種模式的測試資料庫都會被 DROP 重建，而且一個資料庫只能有一種模式標記，絕不能是同一個。
# 訊息只列主機、埠號與資料庫名稱，不印出含密碼的連線字串
if _db_identity(TEST_DATABASE_URL) == _db_identity(TEST_PROD_DATABASE_URL):
    _host, _port, _name = _db_identity(TEST_DATABASE_URL)
    raise RuntimeError(
        "TEST_DATABASE_URL 與 TEST_PROD_DATABASE_URL 指向同一個資料庫"
        f"（{_host}:{_port}/{_name}），請改用不同的資料庫名稱"
    )

# 正式模式測試的金鑰：長度剛好符合下限
TEST_SECRET_KEY = "test-secret-key-for-production-0"


def _sqlalchemy_url(url: str) -> str:
    return url.replace("postgresql://", "postgresql+psycopg://", 1)


def _database_config(url: str) -> DatabaseConfig:
    parts = urlsplit(url)
    return DatabaseConfig(
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        name=parts.path.lstrip("/"),
    )


def _recreate_database(url: str) -> Engine:
    """重建這個測試專用資料庫並跑 goose migration。只用於 conftest 管理的測試資料庫。"""
    parts = urlsplit(url)
    admin_url = urlunsplit(parts._replace(path="/postgres"))
    with psycopg.connect(admin_url, autocommit=True) as conn:
        ident = sql.Identifier(parts.path.lstrip("/"))
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(ident))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        # 防卡死：等鎖超過 30 秒、單一語句超過 120 秒就報錯（例如同一個程序的兩條連線互等，
        # Postgres 偵測不到這種死結），測試會在幾十秒內失敗，而不是無限期掛著
        for setting, value in (("lock_timeout", "30s"), ("statement_timeout", "120s")):
            conn.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                    ident, sql.Identifier(setting), sql.Literal(value)
                )
            )

    subprocess.run(
        ["goose", "-dir", "migrations", "postgres", url, "up"],
        cwd=BACKEND_DIR,
        check=True,
        capture_output=True,
    )
    return create_engine(_sqlalchemy_url(url))


def _truncate_all(engine: Engine) -> None:
    with engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'goose_db_version'"
            )
        ).scalars()
        names = ", ".join(f'"public"."{t}"' for t in tables)
        if names:
            # 稽核紀錄以 trigger 拒絕 TRUNCATE；測試清空資料時在這個交易內略過 trigger
            # （只影響這個交易，需要 superuser，測試資料庫的帳號就是）
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(text(f"TRUNCATE {names} CASCADE"))


class DenyTransport(httpx.BaseTransport):
    """測試預設的外送傳輸層：拒絕一切連線（不做 DNS 查詢），並記下被呼叫幾次。"""

    def __init__(self) -> None:
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        raise httpx.ConnectError("測試環境禁止對外連線", request=request)


# 整個測試程序的預設：conftest 載入時就裝上，session／module 層的 fixture、收集階段的匯入與
# 測試結束後還在跑的執行緒也都連不出去（測試程序裡傳輸層永遠不是 None＝真實連線）。
# 手動執行的 ecpay_stage 測試要自己以 `set_transport_for_tests(httpx.HTTPTransport())` 開放
PROCESS_DENY_TRANSPORT = DenyTransport()
outbound_http.set_transport_for_tests(PROCESS_DENY_TRANSPORT)


@pytest.fixture(autouse=True)
def deny_transport() -> Iterator[DenyTransport]:
    """每個測試另裝一個新的拒絕連線傳輸層（計數從 0 開始）；需要假回應的測試自己換成
    `httpx.MockTransport`。測試結束後還原為整個程序的拒絕連線傳輸層。"""
    transport = DenyTransport()
    outbound_http.set_transport_for_tests(transport)
    yield transport
    outbound_http.set_transport_for_tests(PROCESS_DENY_TRANSPORT)


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    return Settings(
        app=AppConfig(allowed_origins=[]),
        database=_database_config(TEST_DATABASE_URL),
    )


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    engine = _recreate_database(TEST_DATABASE_URL)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _truncate_tables(db_engine: Engine) -> Iterator[None]:
    yield
    _truncate_all(db_engine)


@pytest.fixture(scope="session")
def prod_settings() -> Settings:
    """正式模式的測試設定：自架版（不必設定寄信）、寄信關閉、測試用金鑰。

    只提供設定值，不會建立正式測試資料庫，也不會在測試後清空。需要連資料庫的測試
    必須透過 `make_prod_client` 或 `prod_engine`，資料庫才會建立並在每個測試後清空。"""
    return Settings(
        app=AppConfig(
            mode="production",
            deployment="self_hosted",
            secret_key=SecretStr(TEST_SECRET_KEY),
            allowed_origins=[],
        ),
        mail=MailConfig(backend="disabled"),
        database=_database_config(TEST_PROD_DATABASE_URL),
    )


@pytest.fixture(scope="session")
def _prod_db_engine() -> Iterator[Engine]:
    # 只有用到正式模式的測試才會建立這個資料庫
    engine = _recreate_database(TEST_PROD_DATABASE_URL)
    yield engine
    engine.dispose()


@pytest.fixture
def prod_engine(_prod_db_engine: Engine) -> Iterator[Engine]:
    """正式模式測試資料庫；每個測試結束後清空（含模式標記）。"""
    yield _prod_db_engine
    _truncate_all(_prod_db_engine)


def _echo(_ctx: CommandContext, payload: dict) -> str | None:
    return "ok"


def _boom(ctx: CommandContext, _payload: dict) -> str | None:
    # 先寫入一筆 history 再失敗，用來確認整筆回滾
    assert ctx.workspace is not None
    ctx.db.add(HistoryRow(workspace_id=ctx.workspace.id, action="test.boom", version=999))
    ctx.db.flush()
    raise Problem(422, "test_boom", "測試用失敗")


def _slow(_ctx: CommandContext, _payload: dict) -> str | None:
    # 拉長持鎖時間，讓並行測試的兩個請求確實重疊
    time.sleep(0.3)
    return "slow"


def make_test_router() -> APIRouter:
    """只在測試時掛上的 `/api/v1/_test/*` 路由。"""
    router = APIRouter(prefix="/api/v1/_test")
    Pipeline = Depends(get_pipeline)
    Raw = Depends(raw_body)

    @router.get("/csrf")
    def csrf(ctx: CommandContext = Depends(touch_session)) -> dict[str, object]:
        return {"csrf": ctx.session_row.csrf, "version": ctx.session_row.version}

    @router.post("/echo")
    def echo(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(
            request, raw, action="test.echo", handler=_echo, needs_workspace=False
        )

    @router.post("/command")
    def command(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action="test.command", handler=_echo)

    @router.post("/boom")
    def boom(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action="test.boom", handler=_boom)

    @router.post("/slow")
    def slow(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action="test.slow", handler=_slow)

    @router.post("/prune")
    def prune(
        request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(
            request,
            raw,
            action="test.prune",
            handler=_echo,
            needs_workspace=False,
            prunes_receipts=True,
            bypass_receipt_cap=True,
        )

    @router.post("/module/{name}")
    def module(
        name: str, request: Request, raw: bytes = Raw, pipeline: CommandPipeline = Pipeline
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action=f"{name}.test", handler=_echo, module=name)

    return router


def build_test_app(settings: Settings) -> FastAPI:
    app = create_app(settings)
    app.include_router(make_test_router())
    return app


@pytest.fixture
def make_client(test_settings: Settings, db_engine: Engine) -> Iterator[Callable[..., TestClient]]:
    """以覆寫過的 app 設定建立 TestClient，例如 `make_client(public_demo=True)`。"""
    opened: list[TestClient] = []

    def factory(**app_overrides: object) -> TestClient:
        settings = test_settings.model_copy(
            update={"app": test_settings.app.model_copy(update=app_overrides)}
        )
        c = TestClient(build_test_app(settings), base_url="http://testserver")
        c.__enter__()
        opened.append(c)
        return c

    yield factory
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def client(test_settings: Settings, db_engine: Engine) -> Iterator[TestClient]:
    with TestClient(build_test_app(test_settings), base_url="http://testserver") as c:
        yield c


@pytest.fixture
def api(client: TestClient) -> ApiClient:
    return ApiClient(client)


@pytest.fixture
def make_prod_client(
    prod_settings: Settings, prod_engine: Engine
) -> Iterator[Callable[..., TestClient]]:
    """正式模式的 TestClient，使用 `prod_engine` 的資料庫，例如 `make_prod_client()`。

    app 設定可覆寫，例如 `make_prod_client(deployment="cloud", mail=MailConfig(...))`；
    覆寫後的 app 設定會重新驗證，雲端版必須同時提供 `mail`。"""
    opened: list[TestClient] = []

    def factory(*, mail: MailConfig | None = None, **app_overrides: object) -> TestClient:
        app_config = AppConfig.model_validate(prod_settings.app.model_dump() | app_overrides)
        settings = prod_settings.model_copy(
            update={"app": app_config, "mail": mail or prod_settings.mail}
        )
        c = TestClient(build_test_app(settings), base_url="http://testserver")
        c.__enter__()
        opened.append(c)
        return c

    yield factory
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """攔截寄出的信件：每封記成 `{"to", "subject", "body"}`，不真的寄出。

    取代的是 `mailer.send`，呼叫端要以 `mailer.send(...)` 取用才會被攔截。"""
    sent: list[dict[str, str]] = []

    def fake_send(_settings: Settings, to: str, subject: str, body: str) -> None:
        sent.append({"to": to, "subject": subject, "body": body})

    monkeypatch.setattr(mailer, "send", fake_send)
    return sent
