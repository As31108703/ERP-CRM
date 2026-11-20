"""結構化日誌去個資、`/api/ready` 與 `/api/metrics`（子專案 6 Task 17；Review Focus 5）。

日誌以 `core/logs.configure(settings, stream=…)` 攔截（preflight R-32）：攔到的是實際寫出的
JSON 行（經過遮蔽層），不是另外加一個看原始訊息的 sink。
"""

import io
import json
import logging
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, text

from src.config.settings import Settings
from src.core import clock, logs
from src.platform import metrics
from src.platform.redact import PII_MASK, scrub_pii
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, ORIGIN, PASSWORD, SITE

CANARY_EMAIL = "canary.user@example.com"
CANARY_PHONE = "0912-345-678"
CANARY_ID = "A123456789"
CANARY_TOKEN = "canary-token-123"
CANARY_HASH_KEY = "HK_CANARY_7654321"
CANARIES = (CANARY_EMAIL, CANARY_PHONE, "0912345678", CANARY_ID, CANARY_TOKEN, CANARY_HASH_KEY)
METRICS_TOKEN = "metrics-token-for-tests-0123456789"


class _Count(BaseModel):
    count: int


@pytest.fixture
def captured(erp_app: TestClient, tmp_path: Path) -> Iterator[tuple[io.StringIO, Path]]:
    """把日誌導到記憶體（stdout 那一份）與 `tmp_path/logs`（錯誤檔），測試後還原。"""
    settings: Settings = erp_app.app.state.settings
    log_dir = tmp_path / "logs"
    with_dir = settings.model_copy(
        update={"app": settings.app.model_copy(update={"log_dir": str(log_dir)})}
    )
    stream = io.StringIO()
    logs.configure(with_dir, stream=stream)
    try:
        yield stream, log_dir
    finally:
        logs.configure()


def _lines(stream: io.StringIO, log_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    raw = stream.getvalue().splitlines()
    files = sorted(log_dir.glob("errors-*.jsonl"))
    file_lines = [line for f in files for line in f.read_text(encoding="utf-8").splitlines()]
    return [json.loads(line) for line in raw], raw + file_lines


def test_logs_contain_no_canaries(
    erp_app: TestClient, prod_engine: Engine, captured: tuple[io.StringIO, Path]
) -> None:
    stream, log_dir = captured
    app = erp_app.app

    def boom() -> None:
        raise RuntimeError(f"寄給 {CANARY_EMAIL} 失敗，電話 {CANARY_PHONE}")

    def invalid() -> None:
        _Count.model_validate({"count": CANARY_EMAIL})

    app.add_api_route("/api/v1/_test/log-boom", boom, methods=["GET"])
    app.add_api_route("/api/v1/_test/log-invalid", invalid, methods=["GET"])

    owner = EinvUser(app, prod_engine, "owner@example.com")
    owner.ready_einvoice(live=False)
    # 個資放在查詢字串、body 與 Authorization 標頭
    headers = {**owner.headers(), "Authorization": f"Bearer {CANARY_TOKEN}"}
    body = {"name": "王小明", "email": CANARY_EMAIL, "phone": CANARY_PHONE, "id_no": CANARY_ID}
    owner.client.post(f"/api/v1/crm/customers?q={CANARY_EMAIL}", json=body, headers=headers)
    missing = uuid.uuid4()
    owner.client.patch(
        f"/api/v1/crm/customers/{missing}?q={CANARY_EMAIL}", json=body, headers=headers
    )
    # 加值中心金鑰（SP4 憑證保管庫 put）
    res = owner.put_keys("test", "MERCHANT1", CANARY_HASH_KEY, "IV_CANARY_000001")
    assert res.status_code == 200, res.text
    # 例外與 pydantic 驗證錯誤
    raw_client = TestClient(app, raise_server_exceptions=False)
    assert raw_client.get("/api/v1/_test/log-boom").status_code == 500
    assert raw_client.get("/api/v1/_test/log-invalid").status_code == 500
    # 標準函式庫的 logging 與 uvicorn 存取日誌（本機開發時開著）也經過同一層
    logging.getLogger("tests.std").warning("通知 %s 的電話 %s", CANARY_EMAIL, CANARY_PHONE)
    access = logging.getLogger("uvicorn.access")
    level = access.level
    access.setLevel(logging.INFO)
    try:
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "1.2.3.4:5",
            "GET",
            f"/api/v1/crm/records?q={CANARY_EMAIL}&token={CANARY_TOKEN}",
            "1.1",
            200,
        )
    finally:
        access.setLevel(level)

    records, raw_lines = _lines(stream, log_dir)
    assert records and all(r["message"] is not None for r in records)
    for line in raw_lines:
        for canary in CANARIES:
            assert canary not in line, f"日誌含有測試值 {canary!r}：{line[:200]}"
    requests = [r for r in records if r.get("event") == "request"]
    keys = {"method", "route", "status", "duration_ms", "company_id", "account_id", "request_id"}
    assert all(keys <= set(r) for r in requests)
    by_route = {(r["method"], r["route"]): r for r in requests}
    created = by_route[("POST", "/api/v1/crm/customers")]
    assert created["company_id"] == owner.company_id
    assert created["account_id"] == str(owner.account_id)
    patched = by_route[("PATCH", "/api/v1/crm/customers/{record_id}")]
    assert isinstance(patched["status"], int)
    # 不記網址、查詢字串、cookie 或標頭
    assert all("?" not in r["route"] for r in requests)
    joined = "\n".join(raw_lines)
    assert "erpcrm_auth" not in joined and owner.csrf not in joined
    # 例外：類型、遮蔽後的訊息、只有檔案與行號的堆疊
    failed = [r for r in records if r.get("message") == "request failed"]
    assert {r["exception"]["type"] for r in failed} == {"RuntimeError", "ValidationError"}
    boom_line = next(r for r in failed if r["exception"]["type"] == "RuntimeError")
    assert PII_MASK in boom_line["exception"]["message"]
    assert boom_line["route"] == "/api/v1/_test/log-boom" and boom_line["status"] == 500
    assert all(" " in frame and ":" in frame for frame in boom_line["exception"]["stack"])
    invalid_line = next(r for r in failed if r["exception"]["type"] == "ValidationError")
    assert invalid_line["exception"]["message"] == [{"loc": ["count"], "type": "int_parsing"}]
    std = next(r for r in records if r["logger"] == "tests.std")
    assert std["message"] == f"通知 {PII_MASK} 的電話 {PII_MASK}"
    access_line = next(r for r in records if r["logger"] == "uvicorn.access")
    assert "/api/v1/crm/records" in access_line["message"] and "q=" not in access_line["message"]
    # 錯誤檔只有 ERROR 以上
    files = list(log_dir.glob("errors-*.jsonl"))
    assert len(files) == 1
    errors = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert errors and all(e["level"] in ("ERROR", "CRITICAL") for e in errors)
    assert {e["exception"]["type"] for e in errors} >= {"RuntimeError", "ValidationError"}


def test_scrub_pii_rules() -> None:
    assert (
        scrub_pii("統編 12345675 電話 02-2345-6789 帳號 123456789012")
        == f"統編 12345675 電話 {PII_MASK} 帳號 {PII_MASK}"
    )
    # 檢查碼不對的 8 碼數字照樣遮蔽
    assert scrub_pii("編號 12345678") == f"編號 {PII_MASK}"
    cases = {
        f"寄給 {CANARY_EMAIL}": f"寄給 {PII_MASK}",
        "手機 0912-345-678、0912345678、+886912345678": f"手機 {PII_MASK}、{PII_MASK}、{PII_MASK}",
        "市話 (02)2345-6789 與 089-123456": f"市話 {PII_MASK} 與 {PII_MASK}",
        f"身分證 {CANARY_ID}": f"身分證 {PII_MASK}",
        f"Authorization: Bearer {CANARY_TOKEN}": f"Authorization: {PII_MASK} {PII_MASK}",
        "?key=abc&token=def&secret=ghi": f"?key={PII_MASK}&token={PII_MASK}&secret={PII_MASK}",
        "Key (email)=(a@b.co) already exists": f"Key (email)=({PII_MASK}) already exists",
    }
    for raw, expected in cases.items():
        assert scrub_pii(raw) == expected, raw
    # 識別碼（UUID、請求 id）不是個資，不能被數字規則弄壞
    ident = "12345678-1234-4234-8234-123456789012"
    request_id = "0123456789abcdef0123456789abcdef"
    assert scrub_pii(f"公司 {ident} 請求 {request_id}") == f"公司 {ident} 請求 {request_id}"


def _ready(client: TestClient) -> tuple[int, dict[str, Any], str]:
    res = client.get("/api/ready")
    return res.status_code, res.json(), res.text


def _beat(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO bg_worker_heartbeat (worker_id, beat_at) VALUES ('w1', :now)"),
            {"now": clock.utcnow()},
        )


def test_ready_ok_and_degraded(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    prod_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_prod_client()  # 自架版
    _beat(prod_engine)
    texts: list[str] = []
    status, body, raw = _ready(client)
    texts.append(raw)
    assert status == 200 and body["status"] == "ok", body
    codes = [c["code"] for c in body["checks"]]
    assert codes == [
        "database",
        "migrations",
        "license",
        "worker",
        "jobs_oldest_age",
        "consumer_lag",
        "consumer_failures",
    ]
    checks = {c["code"]: c for c in body["checks"]}
    assert checks["migrations"]["value"] == 0 and checks["license"]["value"] == "trial"
    assert all(set(c) == {"code", "status", "value"} for c in body["checks"])

    # 20 分鐘前就該執行、還在排隊的工作
    now = clock.utcnow()
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bg_job (kind, run_after, max_attempts, created_at) "
                "VALUES ('einvoice.issue', :at, 3, :at)"
            ),
            {"at": now - timedelta(minutes=20)},
        )
    status, body, raw = _ready(client)
    texts.append(raw)
    checks = {c["code"]: c for c in body["checks"]}
    assert status == 200 and body["status"] == "warn"
    assert checks["jobs_oldest_age"]["status"] == "warn"
    assert checks["jobs_oldest_age"]["value"] >= 20 * 60

    # 雲端版：沒有營運公司時 billing_operator 為 warn，沒有授權檢查
    cloud = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    _status, body, raw = _ready(cloud)
    texts.append(raw)
    checks = {c["code"]: c for c in body["checks"]}
    assert checks["billing_operator"] == {"code": "billing_operator", "status": "warn", "value": 0}
    assert "license" not in checks

    # 資料庫連不上：503，只有 database 一項
    unreachable = create_engine(
        "postgresql+psycopg://nobody:wrong-password@127.0.0.1:1/erpcrm_ready_missing",
        connect_args={"connect_timeout": 2},
    )
    monkeypatch.setattr(client.app.state, "engine", unreachable)
    status, body, raw = _ready(client)
    texts.append(raw)
    assert status == 503 and body == {
        "status": "fail",
        "checks": [{"code": "database", "status": "fail", "value": None}],
    }
    for raw in texts:
        lowered = raw.lower()
        assert "secret" not in lowered and "password" not in lowered
        assert prod_settings.database.name not in raw and "erpcrm_ready_missing" not in raw


def test_ready_and_metrics_not_in_simulation(client: TestClient) -> None:
    assert client.get("/api/ready").status_code == 404
    assert client.get("/api/metrics").status_code == 404


def _metric(text_body: str, prefix: str) -> float:
    for line in text_body.splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def test_metrics_token_and_labels(
    erp_app: TestClient, make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    # 沒有設定權杖：一律 404（與不存在的網址相同）
    res = erp_app.get("/api/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"})
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"

    app_client = make_prod_client(
        deployment="cloud", mail=CLOUD_MAIL, public_url=SITE, metrics_token=METRICS_TOKEN
    )
    owner = ErpUser(app_client.app, prod_engine, "owner@example.com")
    company_id = owner.ready()
    with prod_engine.connect() as conn:
        company_name = conn.execute(
            text("SELECT company_name FROM workspace WHERE id = :id"), {"id": company_id}
        ).scalar_one()
    customer = owner.create_customer("好客商行")
    owner.patch(f"/api/v1/crm/customers/{customer}", {"name": "好客商行二"}, record_version=1)
    # 開放 API（子應用）的路由樣板含掛載的前綴
    app_client.get("/api/open/v1/orders/ORDER-1")

    def scrape(headers: dict[str, str] | None = None) -> Any:
        return app_client.get("/api/metrics", headers=headers or {})

    assert scrape().status_code == 404
    assert scrape({"Authorization": "Bearer wrong-token"}).status_code == 404
    assert scrape({"Authorization": f"Basic {METRICS_TOKEN}"}).status_code == 404
    before = scrape({"Authorization": f"Bearer {METRICS_TOKEN}"})
    assert before.status_code == 200 and before.headers["content-type"].startswith("text/plain")
    login_failures = _metric(before.text, "erpcrm_login_failures_total ")
    bad = app_client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": PASSWORD + "x"},
        headers={"Origin": ORIGIN},
    )
    assert bad.status_code == 401

    res = scrape({"Authorization": f"bearer {METRICS_TOKEN}"})
    assert res.status_code == 200
    body = res.text
    assert 'route="/api/v1/crm/customers/{record_id}"' in body
    assert 'route="/api/open/v1/orders/{external_order_id}"' in body
    assert 'erpcrm_commands_total{action="customer.create",outcome="ok"}' in body
    assert _metric(body, "erpcrm_login_failures_total ") == login_failures + 1
    assert _metric(body, "erpcrm_companies ") >= 1
    for name in (
        "erpcrm_http_requests_total",
        "erpcrm_http_request_duration_seconds_bucket",
        "erpcrm_jobs_queued",
        "erpcrm_jobs_oldest_age_seconds",
        "erpcrm_consumer_failures_total",
        "erpcrm_einvoice_storage_overdue",
        "erpcrm_db_pool_checked_out",
    ):
        assert name in body, name
    # 標籤不含公司 id、名稱或紀錄 id
    for value in (company_id, company_name, customer, "ORDER-1"):
        assert value not in body


def test_error_rate_window() -> None:
    metrics.reset_for_tests()
    assert metrics.error_rate_5m() is None
    for status in (200, 404, 500):
        metrics.observe_request("/api/test", "GET", status, 0.01)
    assert metrics.error_rate_5m() == pytest.approx(1 / 3, abs=1e-4)
    metrics.reset_for_tests()
