"""結構化日誌去個資、`/api/ready` 與 `/api/metrics`（子專案 6 Task 17；Review Focus 5）。

日誌以 `core/logs.configure(settings, stream=…)` 攔截（preflight R-32）：攔到的是實際寫出的
JSON 行（經過遮蔽層），不是另外加一個看原始訊息的 sink。
"""

import io
import json
import logging
import uuid
import warnings
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock, logs
from src.core.ids import token_hex
from src.modules.ops import ready
from src.platform import metrics
from src.platform.redact import PII_MASK, scrub_field, scrub_pii, sensitive_key
from tests.erp.einvoice.conftest import _einvoice_hooks, _simulated_provider  # noqa: F401
from tests.erp.einvoice.helpers import EinvUser
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, ORIGIN, PASSWORD, SITE

CANARY_EMAIL = "canary.user@example.com"
CANARY_PHONE = "0912-345-678"
CANARY_ID = "A123456789"
CANARY_TOKEN = "canary-token-123"
CANARY_HASH_KEY = "HK_CANARY_7654321"
CANARY_NAME = "王測試明"
CANARY_ADDRESS = "台北市信義區測試路99號"
CANARIES = (
    CANARY_EMAIL,
    CANARY_PHONE,
    "0912345678",
    CANARY_ID,
    CANARY_TOKEN,
    CANARY_HASH_KEY,
    CANARY_NAME,
    CANARY_ADDRESS,
)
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

    def violation() -> None:
        # 真的違反 NOT NULL：psycopg 的訊息帶 `DETAIL: Failing row contains (…)` 整列資料
        with prod_engine.begin() as conn:
            conn.execute(text("CREATE TEMP TABLE t17_people (id int, name text, addr text, n int)"))
            conn.execute(text("ALTER TABLE t17_people ALTER COLUMN n SET NOT NULL"))
            conn.execute(
                text("INSERT INTO t17_people VALUES (1, :name, :addr, NULL)"),
                {"name": CANARY_NAME, "addr": CANARY_ADDRESS},
            )

    app.add_api_route("/api/v1/_test/log-boom", boom, methods=["GET"])
    app.add_api_route("/api/v1/_test/log-invalid", invalid, methods=["GET"])
    app.add_api_route("/api/v1/_test/log-violation", violation, methods=["GET"])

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
    boom_res = raw_client.get("/api/v1/_test/log-boom")
    assert boom_res.status_code == 500
    assert raw_client.get("/api/v1/_test/log-invalid").status_code == 500
    assert raw_client.get("/api/v1/_test/log-violation").status_code == 500
    # 不是成員的公司：請求日誌不記標頭帶來的公司 id
    stranger = uuid.uuid4()
    owner.get("/api/v1/crm/records?collection=customers", company=stranger)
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
    assert {r["exception"]["type"] for r in failed} == {
        "RuntimeError",
        "ValidationError",
        "IntegrityError",
    }
    boom_line = next(r for r in failed if r["exception"]["type"] == "RuntimeError")
    assert PII_MASK in boom_line["exception"]["message"]
    assert boom_line["route"] == "/api/v1/_test/log-boom" and boom_line["status"] == 500
    # request_id 是標準寫法的 UUID，未預期錯誤的 500 也帶著它
    assert str(uuid.UUID(boom_line["request_id"])) == boom_line["request_id"]
    assert boom_res.headers["X-Request-Id"] == boom_line["request_id"]
    assert all(r["process"] == "api" and isinstance(r["pid"], int) for r in records)
    db_line = next(r for r in failed if r["exception"]["type"] == "IntegrityError")
    assert f"DETAIL: {PII_MASK}" in json.dumps(db_line["exception"], ensure_ascii=False)
    assert all(r["company_id"] is None for r in requests if r["route"] == "/api/v1/crm/records"), (
        "沒有確認成員資格的公司 id 不記"
    )
    assert str(stranger) not in joined
    assert all(" " in frame and ":" in frame for frame in boom_line["exception"]["stack"])
    invalid_line = next(r for r in failed if r["exception"]["type"] == "ValidationError")
    assert invalid_line["exception"]["message"] == [{"loc": ["count"], "type": "int_parsing"}]
    std = next(r for r in records if r["logger"] == "tests.std")
    assert std["message"] == f"通知 {PII_MASK} 的電話 {PII_MASK}"
    access_line = next(r for r in records if r["logger"] == "uvicorn.access")
    assert "/api/v1/crm/records" in access_line["message"] and "q=" not in access_line["message"]
    # 錯誤檔只有 ERROR 以上
    files = list(log_dir.glob("errors-*.jsonl"))
    assert [f.name for f in files] == [f"errors-api-{clock.utcnow().date().isoformat()}.jsonl"]
    errors = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert errors and all(e["level"] in ("ERROR", "CRITICAL") for e in errors)
    assert {e["exception"]["type"] for e in errors} >= {"RuntimeError", "ValidationError"}


def test_formatter_failure_fails_closed(
    captured: tuple[io.StringIO, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """格式化出錯時只寫一行固定訊息，loguru 不會把原始紀錄印到 stderr；NUL 字元無法偽造任何東西。"""
    stream, _log_dir = captured
    ident = "12345678-1234-4234-8234-123456789012"

    class Unprintable:
        def __str__(self) -> str:
            raise RuntimeError(f"不能印 {CANARY_EMAIL}")

    capsys.readouterr()
    logger.error(f"使用者 {CANARY_EMAIL} {CANARY_NAME} x\x007\x00 {ident}")
    logger.bind(thing=Unprintable()).error(f"寄給 {CANARY_EMAIL}")
    out = capsys.readouterr()
    assert CANARY_EMAIL not in out.err and "Record was" not in out.err
    first, second = (json.loads(line) for line in stream.getvalue().splitlines()[-2:])
    assert CANARY_EMAIL not in first["message"] and ident in first["message"]
    assert second == {
        "time": second["time"],
        "level": "ERROR",
        "logger": second["logger"],
        "process": "api",
        "pid": second["pid"],
        "message": logs.FORMAT_FAILED,
        "error_type": "RuntimeError",
    }


def test_stdlib_format_error_fails_closed(capsys: pytest.CaptureFixture[str]) -> None:
    """標準 logging 的參數與格式不符：不拋回呼叫端、不印 `--- Logging error ---`，只寫固定訊息。"""
    stream = io.StringIO()
    try:
        logs.configure(stream=stream)
        capsys.readouterr()
        # 直接交給轉接的 handler（pytest 自己的擷取 handler 遇到格式錯誤會拋出，與這裡無關）
        record = logging.LogRecord(
            "tests.bad_args", logging.WARNING, __file__, 1, "寄給 %s 電話 %s", (CANARY_EMAIL,), None
        )
        logs.InterceptHandler().handle(record)
        err = capsys.readouterr().err
    finally:
        logs.configure()
    assert err == ""
    line = json.loads(stream.getvalue().splitlines()[-1])
    assert line["logger"] == "tests.bad_args" and line["message"] == logs.FORMAT_FAILED
    assert line["error_type"] == "TypeError"
    assert CANARY_EMAIL not in stream.getvalue()


def test_error_file_write_failure_reported_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "_write_failure_reported", False)
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("", encoding="utf-8")
    sink = logs.DailyErrorFile(str(blocked), "api")
    before = metrics.LOG_WRITE_FAILURES._value.get()
    capsys.readouterr()
    for _ in range(2):
        sink(f'{{"message": "寄給 {CANARY_EMAIL}"}}\n')
    err = capsys.readouterr().err
    # 每個程序只提示一次、固定訊息、不含紀錄內容；每一行都計數
    assert err == logs.WRITE_FAILED
    assert CANARY_EMAIL not in err
    assert metrics.LOG_WRITE_FAILURES._value.get() == before + 2


def test_warnings_and_error_files(tmp_path: Path) -> None:
    stream = io.StringIO()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            logs.configure(stream=stream, process="worker")
            warnings.warn(f"設定 {CANARY_EMAIL} 已過時", DeprecationWarning, stacklevel=1)
    finally:
        logs.configure()
    line = json.loads(stream.getvalue().splitlines()[-1])
    assert line["logger"] == "py.warnings" and line["process"] == "worker"
    assert CANARY_EMAIL not in line["message"]
    # 錯誤檔每種程序各自一個，換日時刪掉超過 7 天的同種程序檔
    today = clock.utcnow().date()
    old_day = today - timedelta(days=10)
    keep_day = today - timedelta(days=3)
    for name in (
        f"errors-worker-{old_day.isoformat()}.jsonl",
        f"errors-worker-{keep_day.isoformat()}.jsonl",
        f"errors-api-{old_day.isoformat()}.jsonl",
    ):
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    sink = logs.DailyErrorFile(str(tmp_path), "worker")
    sink('{"x": 1}\n')
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == sorted(
        [
            f"errors-api-{old_day.isoformat()}.jsonl",
            f"errors-worker-{keep_day.isoformat()}.jsonl",
            sink.path_for(today).name,
        ]
    )


def test_scrub_pii_rules() -> None:
    assert (
        scrub_pii("統編 12345675 電話 02-2345-6789 帳號 123456789012")
        == f"統編 12345675 電話 {PII_MASK} 帳號 {PII_MASK}"
    )
    # 檢查碼不對的 8 碼數字照樣遮蔽
    assert scrub_pii("編號 12345678") == f"編號 {PII_MASK}"
    session, invite, support, csrf = (token_hex(32) for _ in range(4))
    route_token = token_hex(16)
    cases = {
        f"寄給 {CANARY_EMAIL}": f"寄給 {PII_MASK}",
        "寄給 canary.user%40example.com": f"寄給 {PII_MASK}",
        "手機 0912-345-678、0912345678、+886912345678": f"手機 {PII_MASK}、{PII_MASK}、{PII_MASK}",
        "手機 +886-9-1234-5678": f"手機 {PII_MASK}",
        "市話 (02)2345-6789 與 089-123456": f"市話 {PII_MASK} 與 {PII_MASK}",
        f"身分證 {CANARY_ID}": f"身分證 {PII_MASK}",
        "帳號 012-345-678901": f"帳號 {PII_MASK}",
        "卡號 4111 1111 1111 1111、4111-1111-1111-1111": f"卡號 {PII_MASK}、{PII_MASK}",
        "連線 postgresql://erp:pa55word@db/erp": f"連線 postgresql://erp:{PII_MASK}@db/erp",
        f"Authorization: Bearer {CANARY_TOKEN}": f"Authorization: {PII_MASK} {PII_MASK}",
        "?key=abc&token=def&secret=ghi": f"?key={PII_MASK}&token={PII_MASK}&secret={PII_MASK}",
        "Key (email)=(a@b.co) already exists": f"Key (email)=({PII_MASK}) already exists",
        # 資料庫錯誤的 DETAIL 行整行遮蔽（Failing row contains 整列資料）
        'null value in column "n"\nDETAIL:  Failing row contains (1, 王小明, 台北市).\n[SQL]': (
            f'null value in column "n"\nDETAIL: {PII_MASK}\n[SQL]'
        ),
        # 權杖：session、邀請、支援授權、csrf、路由碼、URL-safe 隨機字串
        f"session {session} invite {invite}": f"session {PII_MASK} invite {PII_MASK}",
        f"support {support} csrf {csrf}": f"support {PII_MASK} csrf {PII_MASK}",
        f"/api/hooks/ecpay/{route_token}": f"/api/hooks/ecpay/{PII_MASK}",
        "map Ab3dEf6hIj9kLm2nOp5qRs end": f"map {PII_MASK} end",
    }
    for raw, expected in cases.items():
        assert scrub_pii(raw) == expected, raw
    # 不遮蔽：UUID、發票號碼、金額、日期與日期開頭的單號、ISO 時間、分組的金額
    kept = (
        "公司 12345678-1234-4234-8234-123456789012",
        "發票 AB12345678",
        "金額 98765432.10",
        "日期 20270115 單號 20270115001",
        "出貨 SH-202701-0012 於 2026-11-20T10:00:00",
        "合計 1,234,567",
    )
    for text_value in kept:
        assert scrub_pii(text_value) == text_value, text_value
    # 無法用 NUL 佔位字元偽造或弄壞遮蔽
    assert scrub_pii("x\x000\x00 a@b.co") == f"x\x000\x00 {PII_MASK}"


def test_scrub_field_by_key_tokens() -> None:
    assert [sensitive_key(k) for k in ("filename", "hotel", "discard_count", "kind")] == [
        False,
        False,
        False,
        False,
    ]
    assert all(sensitive_key(k) for k in ("tax_id", "accountId", "x-api-key", "customerPhone"))
    # 敏感鍵名的值不論型別都遮蔽（標準寫法的 UUID 例外）
    assert scrub_field("phone", 912345678) == PII_MASK
    assert scrub_field("tax_id", 12345678) == PII_MASK
    ident = str(uuid.uuid4())
    assert scrub_field("account_id", ident) == ident
    assert scrub_field("discard_count", 3) == 3
    assert scrub_field("status", 200) == 200
    assert scrub_field("note", f"寄給 {CANARY_EMAIL}") == f"寄給 {PII_MASK}"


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
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0.0)
    client = make_prod_client()  # 自架版
    _beat(prod_engine)
    texts: list[str] = []
    # 從來沒有還原演練：restore_drill 為 warn（Task 18）
    status, body, raw = _ready(client)
    assert status == 200 and body["status"] == "warn", body
    assert body["checks"][-1] == {"code": "restore_drill", "status": "warn", "value": None}
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ops_drill_log (started_at, finished_at, status) "
                "VALUES (:now, :now, 'ok')"
            ),
            {"now": clock.utcnow()},
        )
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
        "restore_drill",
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

    # 等待重試（failed）與租期已過的執行中工作也算（可以被領取）
    with prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM bg_job"))
        conn.execute(
            text(
                "INSERT INTO bg_job (kind, run_after, max_attempts, created_at, status) "
                "VALUES ('channels.sync', :at, 3, :at, 'failed')"
            ),
            {"at": now - timedelta(minutes=30)},
        )
        conn.execute(
            text(
                "INSERT INTO bg_job (kind, run_after, max_attempts, created_at, status, "
                "locked_by, locked_until) "
                "VALUES ('billing.tick', :at, 3, :at, 'running', 'w1', :until)"
            ),
            {"at": now - timedelta(minutes=40), "until": now - timedelta(minutes=1)},
        )
        # 租期已過、重試次數也用完：工作程序不會再領取（下一輪標為 dead），不算
        conn.execute(
            text(
                "INSERT INTO bg_job (kind, run_after, max_attempts, attempts, created_at, status, "
                "locked_by, locked_until) "
                "VALUES ('billing.exhausted', :at, 3, 3, :at, 'running', 'w1', :until)"
            ),
            {"at": now - timedelta(minutes=50), "until": now - timedelta(minutes=1)},
        )
    with Session(prod_engine) as db:
        stats = {j["kind"]: j for j in metrics.job_stats(db, clock.utcnow())}
    assert stats["channels.sync"]["queued"] == 1
    assert stats["channels.sync"]["oldest_age_seconds"] >= 30 * 60
    assert stats["billing.tick"]["queued"] == 0
    assert stats["billing.tick"]["oldest_age_seconds"] >= 40 * 60
    assert stats["billing.exhausted"]["oldest_age_seconds"] == 0
    _status, body, _raw = _ready(client)
    assert {c["code"]: c for c in body["checks"]}["jobs_oldest_age"]["value"] >= 40 * 60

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


def test_ready_is_cached(make_prod_client: Callable[..., TestClient], prod_engine: Engine) -> None:
    client = make_prod_client()
    _beat(prod_engine)
    _status, first, _raw = _ready(client)
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bg_job (kind, run_after, max_attempts, created_at) "
                "VALUES ('einvoice.issue', :at, 3, :at)"
            ),
            {"at": clock.utcnow() - timedelta(minutes=20)},
        )
    # 快取期間內回同一份結果
    _status, second, _raw = _ready(client)
    assert second == first
    client.app.state.ready_cache = None
    _status, third, _raw = _ready(client)
    assert third["status"] == "warn"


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
    # GET 以外的方法：就算權杖正確也是與不存在的網址相同的 404（不是 405）
    for method in ("POST", "PUT", "DELETE", "HEAD", "OPTIONS"):
        res = app_client.request(
            method, "/api/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        )
        assert res.status_code == 404 and "allow" not in res.headers, method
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
