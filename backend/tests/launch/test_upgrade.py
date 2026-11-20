"""自架版的安全升級（子專案 6 Task 16，細部設計 §5.4.3）：先備份、確認備份可讀，再套用
migration 並驗證；失敗時印出還原指令並拒絕啟動；授權的可升級期限；磁碟空間；不洩漏密碼；
自架版的 entrypoint 有未套用的 migration 時拒絕啟動。

升級測試各自建立 `<TEST_DATABASE_URL 的名稱>_upg`（`erpcrm_test_sp6_t16_upg`），以 psql 還原
`upgrade_fixtures/baseline-20261104000500-sample.sql`（子專案 6 之前的版本以舊程式產生，
`scripts/make_upgrade_fixture.py`），測試結束 DROP 這個資料庫。
"""

import base64
import os
import runpy
import shutil
import subprocess
import sys
from collections import namedtuple
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import Engine, create_engine, text
from sqlmodel import Session

from src import cli, version
from src.app import create_app
from src.config.settings import BackupConfig, Settings
from src.modules.license import keys
from src.modules.ops import pgtools, upgrade, verify
from src.platform import registry
from tests.conftest import TEST_DATABASE_URL, _database_config, _sqlalchemy_url

BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
FIXTURE = Path(__file__).parent / "upgrade_fixtures" / "baseline-20261104000500-sample.sql"
BASELINE_VERSION = 20261104000412
ISSUE = runpy.run_path(str(REPO / "scripts" / "license" / "issue_license.py"))


def _upg_url() -> str:
    parts = urlsplit(TEST_DATABASE_URL)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "_upg"))


def _admin(url: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path="/postgres"))


@dataclass
class Upg:
    settings: Settings
    engine: Engine
    backups: Path

    def version(self) -> int:
        with Session(self.engine) as db:
            return verify.current_version(db)

    def logs(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            exists = conn.execute(text("SELECT to_regclass('public.app_upgrade_log')")).scalar()
            if exists is None:
                return []
            rows = conn.execute(text("SELECT * FROM app_upgrade_log ORDER BY id"))
            return [dict(r._mapping) for r in rows]

    def dumps(self) -> list[Path]:
        return sorted(self.backups.glob("*.dump")) if self.backups.exists() else []

    def with_app(self, **updates: Any) -> Settings:
        return self.settings.model_copy(
            update={"app": self.settings.app.model_copy(update=updates)}
        )


@contextmanager
def _database(
    prod_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, restore: bool
) -> Iterator[Upg]:
    """建立 `…_upg` 資料庫（`restore` 時以 psql 還原基準夾具），結束時 DROP。"""
    url = _upg_url()
    name = urlsplit(url).path.lstrip("/")
    with psycopg.connect(_admin(url), autocommit=True) as conn:
        ident = sql.Identifier(name)
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(ident))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(ident))
    config = _database_config(url)
    if restore:
        env = pgtools.pg_env(prod_settings.model_copy(update={"database": config}))
        subprocess.run(
            ["psql", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(FIXTURE)],
            env=env,
            check=True,
            capture_output=True,
        )
    backups = tmp_path / "backups"
    settings = prod_settings.model_copy(
        update={
            "database": config,
            "app": prod_settings.app.model_copy(update={"backup": BackupConfig(dir=str(backups))}),
        }
    )
    # 開發機的環境變數不影響測試：發行版本固定、沒有發行日期
    monkeypatch.setattr(version, "RELEASE", "1.2.3")
    monkeypatch.setattr(version, "RELEASE_DATE", None)
    engine = create_engine(_sqlalchemy_url(url))
    try:
        yield Upg(settings, engine, backups)
    finally:
        engine.dispose()
        with psycopg.connect(_admin(url), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def upg(prod_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Upg]:
    """還原了基準夾具的資料庫（升級前，goose 版本 20261104000412）。"""
    with _database(prod_settings, tmp_path, monkeypatch, restore=True) as db:
        yield db


@pytest.fixture
def fresh(
    prod_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Upg]:
    """空的資料庫（第一次安裝）。"""
    with _database(prod_settings, tmp_path, monkeypatch, restore=False) as db:
        yield db


def _upgrade(
    settings: Settings, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, str]:
    code = cli.main(["upgrade", *extra], settings=settings)
    out = capsys.readouterr()
    return code, out.out + out.err


def test_upgrade_from_baseline_fixture(upg: Upg, capsys: pytest.CaptureFixture[str]) -> None:
    assert upg.version() == BASELINE_VERSION
    with Session(upg.engine) as db:
        before = verify.table_counts(db)
    assert before["inv_item"] > 0 and before["acc_voucher"] >= 2 and before["workspace"] == 1
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 0, out
    [dump] = upg.dumps()
    assert dump.name.startswith(f"erpcrm-{BASELINE_VERSION}-to-1.2.3-")
    assert pgtools.restore_list_ok(dump)
    [log] = upg.logs()
    assert log["status"] == "ok"
    assert (log["from_version"], log["release"], log["backup_file"]) == (
        BASELINE_VERSION,
        "1.2.3",
        str(dump),
    )
    latest = max(verify.migration_files())
    assert upg.version() == latest == log["to_version"]
    assert {c["code"] for c in log["checks"]} == set(verify.CODES)
    with Session(upg.engine) as db:
        results = verify.run_checks(db)
        counts = verify.table_counts(db)
    assert [r for r in results if not r.ok] == []
    # 夾具的範例資料都還在（migration 只會新增或回填，不會少）
    assert {t: n for t, n in before.items() if counts[t] < n} == {}
    # 升級後正式模式可以啟動
    with TestClient(create_app(upg.settings)) as client:
        assert client.get("/api/health").status_code == 200


def test_fresh_install(fresh: Upg, capsys: pytest.CaptureFixture[str]) -> None:
    """第一次安裝（空的資料庫）：沒有資料需要備份，直接建立結構並寫入模式標記。"""
    code, out = _upgrade(fresh.settings, capsys, "--yes")
    assert code == 0, out
    assert "新安裝" in out and "create-owner" in out
    assert fresh.dumps() == []
    [log] = fresh.logs()
    assert (log["status"], log["from_version"], log["backup_file"]) == ("ok", 0, None)
    assert fresh.version() == max(verify.migration_files())
    with fresh.engine.connect() as conn:
        assert conn.execute(text("SELECT mode FROM app_instance")).scalar() == "production"
    with TestClient(create_app(fresh.settings)) as client:
        assert client.get("/api/health").status_code == 200


def test_backup_unreadable_stops_before_migrate(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pgtools, "restore_list_ok", lambda _path: False)
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 1
    assert "無法讀取" in out and "資料庫沒有變更" in out
    assert upg.version() == BASELINE_VERSION
    assert [log for log in upg.logs() if log["status"] == "ok"] == []


def test_failed_checks_print_restore_and_block_start(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        verify, "run_checks", lambda _db: [verify.CheckResult(verify.VOUCHER, False, 1)]
    )
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 1
    [dump] = upg.dumps()
    assert "pg_restore" in out and str(dump) in out
    assert upgrade.MARK_RESTORED in out
    [log] = upg.logs()
    assert log["status"] == "failed"
    assert log["checks"] == [{"code": verify.VOUCHER, "ok": False, "count": 1}]

    with pytest.raises(RuntimeError) as exc, TestClient(create_app(upg.settings)):
        pass
    assert "上一次升級沒有完成" in str(exc.value)

    code, out = _upgrade(upg.settings, capsys, "--mark-restored")
    assert code == 0, out
    assert [log["status"] for log in upg.logs()] == ["restored"]
    with TestClient(create_app(upg.settings)) as client:
        assert client.get("/api/health").status_code == 200
    # 再標記一次不會出錯
    code, out = _upgrade(upg.settings, capsys, "--mark-restored")
    assert code == 0 and "沒有需要標記" in out


def _company_tax_id(engine: Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT tax_id FROM workspace WHERE tax_id IS NOT NULL")
        ).scalar_one()


def test_updates_until_refused(
    upg: Upg,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 臨時金鑰對（開發用映像的測試公鑰），授權檔放在 APP__LICENSE_FILE
    key = Ed25519PrivateKey.generate()
    marker = tmp_path / ".dev-image"
    marker.touch()
    empty = tmp_path / "public_keys"
    empty.mkdir()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(keys, "DEV_IMAGE_MARKER", marker)
    monkeypatch.setattr(keys, "PUBLIC_KEYS_DIR", empty)
    monkeypatch.setenv(keys.TEST_KEYS_ENV, f"upg-k1:{base64.b64encode(raw).decode()}")
    license_file = tmp_path / "erpcrm.license"
    license_file.write_text(
        ISSUE["issue"](
            key,
            key_id="upg-k1",
            licensee_name="甲公司",
            tax_id=_company_tax_id(upg.engine),
            plan="標準方案",
            seats=5,
            modules=sorted(registry.PRODUCTION_MODULES),
            expires=date(2028, 6, 30),
            updates_until=date(2027, 12, 31),
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(version, "RELEASE_DATE", date(2028, 1, 15))
    settings = upg.with_app(license_file=str(license_file))
    code, out = _upgrade(settings, capsys, "--yes")
    assert code == 2, out
    assert "您的授權包含 2027/12/31 以前發行的版本" in out
    assert upg.dumps() == []
    assert upg.version() == BASELINE_VERSION

    # 發行日期在期限內就照常升級
    monkeypatch.setattr(version, "RELEASE_DATE", date(2027, 12, 31))
    code, out = _upgrade(settings, capsys, "--yes")
    assert code == 0, out


def test_disk_space_check(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    with Session(upg.engine) as db:
        size = pgtools.database_size(db)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage(size * 10, 0, size * 2 - 1))
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 2, out
    assert "剩餘空間" in out
    assert upg.dumps() == []
    assert upg.version() == BASELINE_VERSION


def test_upgrade_requires_yes_without_terminal(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", open(os.devnull))  # noqa: SIM115
    code, out = _upgrade(upg.settings, capsys)
    assert code == 2 and "--yes" in out
    assert upg.dumps() == []


def test_no_secrets_in_output(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """密碼只經由環境變數 PGPASSWORD 交給 pg_dump、pg_restore 與 goose：不在命令列、輸出或升級
    紀錄。（測試資料庫的密碼與帳號名稱相同，所以比對的是含密碼的寫法，而不是密碼字串本身。）"""
    password = upg.settings.database.password
    real_run = subprocess.run
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def recording(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append((list(argv), kwargs.get("env")))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(pgtools.subprocess, "run", recording)
    # 檢查失敗的路徑：會印出還原指令
    monkeypatch.setattr(
        verify, "run_checks", lambda _db: [verify.CheckResult(verify.INVENTORY, False, 2)]
    )
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 1
    tools = {argv[0] for argv, _env in calls}
    assert {"pg_dump", "pg_restore", "goose"} <= tools
    leaks = (f"password={password}", f"password='{password}'", f":{password}@", "PGPASSWORD")
    for argv, env in calls:
        assert password not in argv
        assert not any(leak in arg for arg in argv for leak in leaks)
        if argv[0] != "pg_restore":
            assert env is not None and env["PGPASSWORD"] == password
    assert not any(leak in out for leak in leaks)
    [log] = upg.logs()
    stored = " ".join(str(log[k]) for k in ("message", "backup_file", "checks", "release"))
    assert not any(leak in stored for leak in leaks)


# --- 資料驗證 --------------------------------------------------------------------------


def test_run_checks_detect_missing_triggers_and_pending(prod_engine: Engine) -> None:
    """應有的 trigger 取自已套用的 migration（不另外維護清單）。DDL 在交易內，最後回復。"""
    with Session(prod_engine) as db:
        assert [r for r in verify.run_checks(db) if not r.ok] == []
        db.execute(text("DROP TRIGGER audit_log_no_truncate ON audit_log"))
        db.execute(text("DROP TRIGGER inv_move_guard ON inv_move"))
        db.execute(text("DROP TRIGGER acc_voucher_guard ON acc_voucher"))
        latest = max(verify.migration_files())
        db.execute(text("DELETE FROM goose_db_version WHERE version_id = :v"), {"v": latest})
        counts = {r.code: r.count for r in verify.run_checks(db)}
        db.rollback()
    assert counts == {
        verify.INVENTORY: 0,
        verify.VOUCHER: 0,
        verify.AUDIT_TRIGGER: 1,
        verify.APPEND_ONLY_TRIGGER: 2,
        verify.PENDING: 1,
    }


def test_expected_triggers_cover_known_guards() -> None:
    expected = verify.expected_triggers(set(verify.migration_files()))
    assert {
        ("audit_log_immutable", "audit_log"),
        ("platform_audit_log_immutable", "platform_audit_log"),
        ("inv_move_guard", "inv_move"),
        ("einvoice_no_truncate", "einvoice"),
    } <= expected
    # Down 區段的 DROP TRIGGER 不算
    assert all(name and table for name, table in expected)


def test_verify_command(
    prod_settings: Settings, prod_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["verify"], settings=prod_settings) == 0
    out = capsys.readouterr().out
    for code in verify.CODES:
        assert f"{code}：通過（0）" in out


# --- 自架版的 entrypoint ---------------------------------------------------------------

FAKE_GOOSE = """#!/bin/sh
echo "$@" >> "$GOOSE_LOG"
case "$*" in
  *status*)
    echo "    Applied At                  Migration" >&2
    if [ -n "$GOOSE_PENDING" ]; then
      echo "    Pending                  -- 20261104000510_upgrade_log.sql" >&2
    fi
    ;;
esac
exit 0
"""
FAKE_PYTHON = """#!/bin/sh
echo "fake python $*"
"""


def _entrypoint(tmp_path: Path, deployment: str, *command: str, pending: bool = True):
    work = tmp_path / "work"
    if not work.exists():
        (work / "scripts").mkdir(parents=True)
        (work / "migrations").mkdir()
        shutil.copy(BACKEND / "docker-entrypoint.sh", work / "docker-entrypoint.sh")
        shutil.copy(BACKEND / "scripts" / "migrate.sh", work / "scripts" / "migrate.sh")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in (("goose", FAKE_GOOSE), ("python", FAKE_PYTHON)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
    log = tmp_path / "goose.log"
    log.write_text("")
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "APP__DEPLOYMENT": deployment,
        "GOOSE_LOG": str(log),
        "DATABASE__HOST": "db",
        "DATABASE__PORT": "5432",
        "DATABASE__USER": "erpcrm",
        "DATABASE__PASSWORD": "not-used",
        "DATABASE__NAME": "erpcrm_self",
    }
    if pending:
        env["GOOSE_PENDING"] = "1"
    result = subprocess.run(
        ["sh", "docker-entrypoint.sh", *command],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr, log.read_text()


def test_entrypoint_refuses_pending_self_hosted(tmp_path: Path) -> None:
    code, out, goose_calls = _entrypoint(tmp_path, "self_hosted", "true")
    assert code == 1
    assert "python -m src.cli upgrade" in out
    assert "status" in goose_calls and " up" not in f" {goose_calls}"

    # 沒有未套用的 migration 時照常啟動，不自動套用
    code, out, goose_calls = _entrypoint(tmp_path, "self_hosted", "true", pending=False)
    assert code == 0, out
    assert "up" not in goose_calls.split()

    # 命令列工具（包括 upgrade 本身）不受限制
    code, out, goose_calls = _entrypoint(
        tmp_path, "self_hosted", "python", "-m", "src.cli", "upgrade"
    )
    assert code == 0, out
    assert "fake python -m src.cli upgrade" in out and goose_calls == ""

    # 雲端版維持 migrate.sh up
    code, out, goose_calls = _entrypoint(tmp_path, "cloud", "true")
    assert code == 0, out
    assert goose_calls.split()[-1] == "up"


# --- 版本 ------------------------------------------------------------------------------


def test_version_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = "from src import version; print(version.RELEASE, version.RELEASE_DATE)"

    def run(**env: str) -> str:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("ERPCRM_RELEASE")}
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=BACKEND,
            env=clean | env,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    assert run() == "dev None"
    assert run(ERPCRM_RELEASE="1.4.0", ERPCRM_RELEASE_DATE="2027-03-01") == "1.4.0 2027-03-01"
    assert run(ERPCRM_RELEASE_DATE="not-a-date") == "dev None"
