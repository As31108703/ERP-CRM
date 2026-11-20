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
import secrets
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
    code, upgrade_out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 1
    [dump] = upg.dumps()
    assert "pg_restore" in upgrade_out and str(dump) in upgrade_out
    assert upgrade.MARK_RESTORED in upgrade_out
    [log] = upg.logs()
    assert log["status"] == "failed"
    assert log["checks"] == [{"code": verify.VOUCHER, "ok": False, "count": 1}]

    with pytest.raises(RuntimeError) as exc, TestClient(create_app(upg.settings)):
        pass
    assert "上一次升級沒有完成" in str(exc.value)

    # 還沒有還原就標記：資料庫仍是升級後的版本，拒絕（不讓系統在驗證沒通過的狀態上啟動）
    code, out = _upgrade(upg.settings, capsys, "--mark-restored")
    assert code == 1 and "還沒有用備份還原" in out
    assert [log["status"] for log in upg.logs()] == ["failed"]

    # 照印出的指令真的還原（指令以 shell 規則加上引號；密碼只從 PGPASSWORD 來）
    [command] = [
        line.strip() for line in upgrade_out.splitlines() if line.strip().startswith("pg_restore")
    ]
    assert "--exit-on-error" in command and "--create" in command
    upg.engine.dispose()
    subprocess.run(
        ["sh", "-c", command], env=pgtools.pg_env(upg.settings), check=True, capture_output=True
    )
    assert upg.version() == BASELINE_VERSION
    assert upg.logs() == []
    with upg.engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('public.license_state')")).scalar() is None
    # 還原後失敗紀錄跟著消失：標記是空操作；換回新版本後可以再升級一次
    code, out = _upgrade(upg.settings, capsys, "--mark-restored")
    assert code == 0 and "沒有需要標記" in out
    monkeypatch.undo()
    monkeypatch.setattr(version, "RELEASE", "1.2.3")
    monkeypatch.setattr(version, "RELEASE_DATE", None)
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 0, out
    with TestClient(create_app(upg.settings)) as client:
        assert client.get("/api/health").status_code == 200


def test_restore_command_quotes_values(upg: Upg) -> None:
    settings = upg.with_app()
    backup = Path("/srv/my backups/erpcrm-1-to-2.dump")
    command = upgrade.restore_command(settings, backup)
    assert "'/srv/my backups/erpcrm-1-to-2.dump'" in command
    assert command.startswith("pg_restore --clean --if-exists --create --exit-on-error ")


def test_fresh_install_failure_can_be_marked(
    fresh: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """新安裝失敗（沒有備份）：不印還原指令，確認後可以標記並啟動。"""
    monkeypatch.setattr(
        verify, "run_checks", lambda _db: [verify.CheckResult(verify.VOUCHER, False, 1)]
    )
    code, out = _upgrade(fresh.settings, capsys, "--yes")
    assert code == 1
    assert "pg_restore" not in out and "新安裝" in out
    with pytest.raises(RuntimeError), TestClient(create_app(fresh.settings)):
        pass
    code, out = _upgrade(fresh.settings, capsys, "--mark-restored")
    assert code == 0, out
    assert [log["status"] for log in fresh.logs()] == ["restored"]
    with TestClient(create_app(fresh.settings)) as client:
        assert client.get("/api/health").status_code == 200


def test_fresh_path_requires_empty_schema(fresh: Upg, capsys: pytest.CaptureFixture[str]) -> None:
    """沒有版本紀錄卻有資料表（連錯資料庫、還原沒完成）：不當成新安裝，拒絕。"""
    with fresh.engine.begin() as conn:
        conn.execute(text("CREATE TABLE other_app (id int)"))
    code, out = _upgrade(fresh.settings, capsys, "--yes")
    assert code == 2, out
    assert "沒有任何資料庫版本紀錄" in out
    with fresh.engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('public.app_instance')")).scalar() is None


def _broken_migrations(tmp_path: Path, version_id: int) -> Path:
    """複製 migration 目錄，加上一個會失敗的 migration。"""
    copy = tmp_path / "migrations"
    shutil.copytree(verify.MIGRATIONS_DIR, copy)
    (copy / f"{version_id}_broken.sql").write_text(
        "-- +goose Up\nSELECT * FROM table_that_does_not_exist;\n", encoding="utf-8"
    )
    return copy


def test_goose_failure_before_log_table(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """migration 在建立升級紀錄表之前就失敗：沒有紀錄，但明白告訴維運人員，並印出還原指令。"""
    monkeypatch.setattr(verify, "MIGRATIONS_DIR", _broken_migrations(tmp_path, 20261104000413))
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 1
    assert "資料庫更新失敗" in out and "table_that_does_not_exist" in out
    assert "這次失敗沒有留下紀錄" in out
    assert "pg_restore" in out and str(upg.dumps()[0]) in out
    assert upg.logs() == []


def test_invalid_release_date_refused(
    upg: Upg, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(version, "RELEASE_DATE_INVALID", True)
    code, out = _upgrade(upg.settings, capsys, "--yes")
    assert code == 2 and "發行日期設定不正確" in out
    assert upg.dumps() == []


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


@pytest.fixture
def secret_role(upg: Upg) -> Iterator[Upg]:
    """測試伺服器上暫時的登入角色，密碼是隨機的哨兵值（與帳號、資料庫名稱、檔名都不同），
    `upg` 改用它連線。結束時先 DROP `…_upg` 再 DROP 這個角色。"""
    name = f"t16_secret_{secrets.token_hex(6)}"
    password = f"Pw-{secrets.token_hex(16)}"
    url = _upg_url()
    with psycopg.connect(_admin(url), autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN SUPERUSER PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            )
        )
    upg.settings = upg.settings.model_copy(
        update={
            "database": upg.settings.database.model_copy(
                update={"user": name, "password": password}
            )
        }
    )
    try:
        yield upg
    finally:
        upg.engine.dispose()
        with psycopg.connect(_admin(url), autocommit=True) as conn:
            db_name = urlsplit(url).path.lstrip("/")
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )
            conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(name)))


@pytest.mark.parametrize("path", ["verify", "goose", "pg_dump"])
def test_no_secrets_in_output(
    secret_role: Upg,
    path: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """密碼（隨機的哨兵值）只經由環境變數 PGPASSWORD 交給 pg_dump、pg_restore 與 goose：不在
    命令列、輸出、錯誤訊息、升級紀錄或備份檔名裡。三條失敗路徑：驗證不通過、migration 失敗
    （goose 的錯誤訊息）、備份失敗（pg_dump 的錯誤訊息）。"""
    upg = secret_role
    password = upg.settings.database.password
    real_run = subprocess.run
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def recording(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append((list(argv), kwargs.get("env")))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(pgtools.subprocess, "run", recording)
    if path == "verify":
        monkeypatch.setattr(
            verify, "run_checks", lambda _db: [verify.CheckResult(verify.INVENTORY, False, 2)]
        )
    elif path == "goose":
        monkeypatch.setattr(verify, "MIGRATIONS_DIR", _broken_migrations(tmp_path, 20991231000000))
    else:
        upg.backups.mkdir()
        upg.backups.chmod(0o500)
    try:
        code, out = _upgrade(upg.settings, capsys, "--yes")
    finally:
        if upg.backups.exists():
            upg.backups.chmod(0o700)
    assert code == 1, out
    assert calls
    for argv, env in calls:
        assert not any(password in arg for arg in argv)
        if argv[0] != "pg_restore":
            assert env is not None and env["PGPASSWORD"] == password
    assert password not in out
    assert not any(password in p.name for p in upg.dumps())
    for log in upg.logs():
        assert password not in " ".join(str(v) for v in log.values())
    if path == "goose":
        assert "table_that_does_not_exist" in out
        [log] = upg.logs()
        assert log["status"] == "failed" and "table_that_does_not_exist" in log["message"]
    if path == "pg_dump":
        assert "備份失敗" in out and upg.logs() == []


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
if [ -n "$GOOSE_FAIL" ]; then
  echo "failed to connect to host=db user=erpcrm: connection refused" >&2
  exit 1
fi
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


def _entrypoint(
    tmp_path: Path, deployment: str, *command: str, pending: bool = True, fail: bool = False
):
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
    if fail:
        env["GOOSE_FAIL"] = "1"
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

    # 只有升級命令本身、唯讀的資料驗證、診斷包與備份解密（Task 18）不受限制
    for sub in (("upgrade",), ("verify",), ("diagnose",), ("backup", "decrypt")):
        code, out, goose_calls = _entrypoint(
            tmp_path, "self_hosted", "python", "-m", "src.cli", *sub
        )
        assert code == 0, out
        assert f"fake python -m src.cli {' '.join(sub)}" in out and goose_calls == ""
    # 其他命令（含備份與還原演練）要等資料庫更新完成
    for sub in (("create-owner",), ("jobs",), ("backup", "run"), ("backup", "drill"), ("ops",)):
        code, out, _calls = _entrypoint(tmp_path, "self_hosted", "python", "-m", "src.cli", *sub)
        assert code == 1 and "fake python" not in out
        assert "python -m src.cli upgrade" in out

    # goose status 失敗（連不上資料庫）：印出 goose 的訊息，不啟動
    code, out, _calls = _entrypoint(tmp_path, "self_hosted", "true", fail=True)
    assert code == 1
    assert "connection refused" in out and "無法讀取資料庫更新狀態" in out

    # 雲端版維持 migrate.sh up
    code, out, goose_calls = _entrypoint(tmp_path, "cloud", "true")
    assert code == 0, out
    assert goose_calls.split()[-1] == "up"


# --- 版本 ------------------------------------------------------------------------------


def test_version_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = (
        "from src import version; print(version.RELEASE, version.RELEASE_DATE, "
        "*(['True'] if version.RELEASE_DATE_INVALID else []))"
    )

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
    assert run(ERPCRM_RELEASE_DATE="not-a-date") == "dev None True"
