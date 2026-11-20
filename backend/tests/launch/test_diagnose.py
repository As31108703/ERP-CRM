"""去識別化的診斷包（子專案 6 Task 18，Review Focus 5）：診斷包裡找不到任何個資測試值與密鑰；
自架版老闆先預覽再產生、下載，稽核記「產生診斷包」；會計 403；雲端版 404。
"""

import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlmodel import Session

from src import cli
from src.config.settings import BackupConfig, MailConfig
from src.core import clock
from src.modules.ops import diagnose
from src.modules.ops import router as ops_router
from tests.erp.helpers import ErpUser, add_member
from tests.prod_helpers import CLOUD_MAIL, CUSTOMERS, SITE, error

DIAGNOSTICS = "/api/v1/ops/diagnostics"
AUDIT = "/api/v1/company/audit"

EMAIL = "canary.user@example.com"
PHONE = "0912345678"
ADDRESS = "臺北市測試路 1 號"
BEARER = "x-canary"
SECRET_KEY = "secret-key-canary-0123456789abcdef-SK"
MAIL_PASSWORD = "mail-password-canary-0123456789-MP"
METRICS_TOKEN = "metrics-token-canary-0123456789-MT"
BACKUP_KEY = "backup-key-canary-0123456789abcdef-BK"
CANARIES = (EMAIL, PHONE, ADDRESS, BEARER, SECRET_KEY, MAIL_PASSWORD, METRICS_TOKEN, BACKUP_KEY)


def _unzip(content: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        return {name: zf.read(name).decode("utf-8") for name in zf.namelist()}


def _error_line(message: str) -> str:
    return json.dumps({"level": "ERROR", "message": message}, ensure_ascii=False) + "\n"


def test_diagnostic_bundle_has_no_canaries(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    client = make_prod_client(
        secret_key=SecretStr(SECRET_KEY),
        metrics_token=SecretStr(METRICS_TOKEN),
        log_dir=str(logs),
        backup=BackupConfig(dir=str(tmp_path / "backups"), encryption_key=SecretStr(BACKUP_KEY)),
        mail=MailConfig(backend="disabled", password=SecretStr(MAIL_PASSWORD)),
    )
    settings = client.app.state.settings
    owner = ErpUser(client.app, prod_engine, "owner@example.com")
    owner.ready()
    res = owner.post(
        CUSTOMERS, {"name": "測試客戶", "email": EMAIL, "phone": PHONE, "notes": ADDRESS}
    )
    assert res.status_code == 200, res.text

    # 錯誤日誌：今天的檔有 email 與 Bearer 權杖（模擬遮蔽之前的內容）；8 天前的檔整個不帶；
    # 指向別處的符號連結不跟隨
    today = clock.utcnow().astimezone(UTC).date()
    (logs / f"errors-api-{today}.jsonl").write_text(
        _error_line(f"寄信給 {EMAIL} 失敗，Authorization: Bearer {BEARER}")
        + _error_line(f"電話 {PHONE}")
    )
    old_day = today - timedelta(days=8)
    (logs / f"errors-worker-{old_day}.jsonl").write_text(_error_line("很舊的錯誤 OLD-LINE"))
    outside = tmp_path / "outside.jsonl"
    outside.write_text(_error_line(f"符號連結 {EMAIL} LINKED"))
    yesterday = today - timedelta(days=1)
    (logs / f"errors-worker-{yesterday}.jsonl").symlink_to(outside)

    with Session(prod_engine) as db:
        content, preview = diagnose.build_bundle(db, settings, clock.utcnow())
    files = _unzip(content)
    log_name = f"logs/errors-api-{today}.jsonl"
    assert set(files) == {
        "version.json",
        "settings.json",
        "tables.json",
        "checks.json",
        "upgrade_log.json",
        "license.json",
        log_name,
    }
    assert [p["name"] for p in preview] == [
        "version.json",
        "settings.json",
        "tables.json",
        "checks.json",
        "upgrade_log.json",
        "license.json",
        log_name,
    ]
    assert all(p["summary"] for p in preview)
    everything = "\n".join(files.values()) + json.dumps(preview, ensure_ascii=False)
    for canary in CANARIES:
        assert canary not in everything, canary
    assert "OLD-LINE" not in everything and "LINKED" not in everything
    # 日誌行還在（遮蔽後），可以看出錯誤的種類
    assert "寄信給" in files[log_name] and "［已遮蔽］" in files[log_name]

    safe = json.loads(files["settings.json"])
    assert set(safe) == set(diagnose.DIAGNOSTIC_SAFE_SETTINGS)
    assert safe["app.mode"] == "production" and safe["app.backup.retention_days"] == 35
    tables = json.loads(files["tables.json"])
    assert tables["tables"]["crm_record"] == 1 and tables["database_size_bytes"] > 0
    checks = json.loads(files["checks.json"])
    assert {c["code"] for c in checks["ready"]} >= {"database", "license", "restore_drill"}
    assert all(set(c) == {"code", "ok", "count"} for c in checks["verify"])
    version_info = json.loads(files["version.json"])
    assert set(version_info["image_env"]) == {"ERPCRM_RELEASE", "ERPCRM_RELEASE_DATE"}
    assert version_info["goose_version"] == version_info["latest_migration"]
    license_info = json.loads(files["license.json"])
    assert license_info["state"] == "trial" and "licensee_name" not in license_info

    # 白名單誤列了密鑰欄位也不輸出
    monkeypatch.setattr(
        diagnose,
        "DIAGNOSTIC_SAFE_SETTINGS",
        (
            *diagnose.DIAGNOSTIC_SAFE_SETTINGS,
            "app.secret_key",
            "mail.password",
            "app.metrics_token",
            "app.backup.encryption_key",
            "app.backup",
        ),
    )
    with Session(prod_engine) as db:
        content, _preview = diagnose.build_bundle(db, settings, clock.utcnow())
    leaked = _unzip(content)
    assert set(json.loads(leaked["settings.json"])) == set(safe)
    for canary in CANARIES:
        assert canary not in "\n".join(leaked.values()), canary
    monkeypatch.undo()

    # 命令列：寫成只有擁有者能讀的檔，內容同樣不含測試值
    out = tmp_path / "diag.zip"
    code = cli.main(["diagnose", "--out", str(out)], settings=settings)
    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert out.stat().st_mode & 0o777 == 0o600
    from_cli = _unzip(out.read_bytes())
    assert set(from_cli) == set(files)
    for canary in CANARIES:
        assert canary not in "\n".join(from_cli.values()), canary
        assert canary not in printed.out + printed.err, canary
    assert cli.main(["diagnose", "--out", str(out)], settings=settings) == 1
    capsys.readouterr()


def test_preview_then_download_audited(
    make_prod_client: Callable[..., TestClient], prod_engine: Engine
) -> None:
    ops_router.clear_for_tests()
    client = make_prod_client()  # 自架版
    owner = ErpUser(client.app, prod_engine, "owner@example.com")
    company = owner.ready()

    preview = owner.get(f"{DIAGNOSTICS}/preview")
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert "不含客戶" in body["explain"]
    names = [f["name"] for f in body["files"]]
    assert names[:6] == [
        "version.json",
        "settings.json",
        "tables.json",
        "checks.json",
        "upgrade_log.json",
        "license.json",
    ]

    res = owner.post(DIAGNOSTICS, {})
    assert res.status_code == 200, res.text
    token = res.json()["reveal"]["token"]
    assert token and res.json()["result"] is None
    download = owner.get(f"{DIAGNOSTICS}/{token}")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"
    assert download.headers["cache-control"] == "no-store"
    assert "erpcrm-diagnostics-" in download.headers["content-disposition"]
    assert set(_unzip(download.content)) >= set(names[:6])
    assert error(owner.post(DIAGNOSTICS, {"x": 1})) == (422, "payload_invalid")

    # 稽核：「產生診斷包」，只記檔案數與大小，不記下載代碼
    items = owner.ok(owner.get(f"{AUDIT}?event=diagnostics.generate"))["items"]
    assert len(items) == 1
    assert items[0]["event_label"] == "產生診斷包"
    assert items[0]["target_label"] == "診斷包"
    assert set(items[0]["changes"]) == {"files", "size_bytes"}
    assert token not in json.dumps(items, ensure_ascii=False)

    # 會計沒有權限；同公司的另一位老闆也不能下載別人產生的診斷包
    accountant = ErpUser(client.app, prod_engine, "acc@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    assert error(accountant.get(f"{DIAGNOSTICS}/preview")) == (403, "permission_denied")
    assert error(accountant.post(DIAGNOSTICS, {})) == (403, "permission_denied")
    assert error(accountant.get(f"{DIAGNOSTICS}/{token}")) == (403, "permission_denied")
    other = ErpUser(client.app, prod_engine, "owner2@example.com")
    add_member(prod_engine, other, company, "owner")
    assert error(other.get(f"{DIAGNOSTICS}/{token}")) == (404, "diagnostics_missing")
    assert error(owner.get(f"{DIAGNOSTICS}/not-a-token")) == (404, "diagnostics_missing")

    # 超過 10 分鐘就不能下載
    stored = ops_router._STORE[token]
    ops_router._STORE[token] = stored.__class__(
        stored.content,
        stored.filename,
        stored.company_id,
        stored.account_id,
        clock.utcnow() - timedelta(seconds=1),
    )
    assert error(owner.get(f"{DIAGNOSTICS}/{token}")) == (404, "diagnostics_missing")
    assert token not in ops_router._STORE

    # 雲端版沒有診斷包的路徑
    cloud = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    assert cloud.get(f"{DIAGNOSTICS}/preview").status_code == 404
    assert cloud.post(DIAGNOSTICS, json={}).status_code == 404
    ops_router.clear_for_tests()


def test_bundle_survives_a_failing_section(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """升級失敗、結構不完整時也要能產生診斷包：出錯的檔案只記例外類型，後面的照常產生。"""
    client = make_prod_client()
    settings = client.app.state.settings

    def broken(db: Session) -> list:
        db.execute(text("SELECT * FROM no_such_table_for_diagnostics"))
        return []

    monkeypatch.setattr(diagnose, "_upgrade_log", broken)
    with Session(prod_engine) as db:
        content, preview = diagnose.build_bundle(db, settings, clock.utcnow())
    files = _unzip(content)
    assert json.loads(files["upgrade_log.json"]) == {"error": "ProgrammingError"}
    assert "no_such_table" not in json.dumps(preview, ensure_ascii=False)
    summaries = {p["name"]: p["summary"] for p in preview}
    assert summaries["upgrade_log.json"].startswith("讀取失敗（ProgrammingError）")
    assert json.loads(files["license.json"])["state"] == "trial"
