"""每日備份、加密與保留、還原演練、`verify --database`、常駐排程（子專案 6 Task 18）。

備份的是正式模式測試資料庫（`TEST_PROD_DATABASE_URL`）；還原演練用由它衍生的
`<名稱>_restore_drill`（`erpcrm_test_sp6_t18_prod_restore_drill`），測試結束 DROP 這個資料庫，
不碰其他資料庫。
"""

import json
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, text
from sqlmodel import Session

from src import cli
from src.config.settings import BackupConfig, Settings
from src.core import clock
from src.core.clock import TAIPEI
from src.modules.ops import backup, crypto, daemon, drill, pgtools, ready, verify
from src.modules.platform_admin import health
from tests.conftest import TEST_PROD_DATABASE_URL
from tests.erp.helpers import ErpUser
from tests.prod_helpers import CLOUD_MAIL, SITE

KEY = "backup-key-for-tests-0123456789abcdef"


def _drill_name() -> str:
    return urlsplit(TEST_PROD_DATABASE_URL).path.lstrip("/") + "_restore_drill"


def _admin_url() -> str:
    return urlunsplit(urlsplit(TEST_PROD_DATABASE_URL)._replace(path="/postgres"))


def _drop_drill_db() -> None:
    name = _drill_name()
    assert name.endswith("_restore_drill")
    with psycopg.connect(_admin_url(), autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def _drill_db_exists() -> bool:
    with psycopg.connect(_admin_url(), autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (_drill_name(),)
        ).fetchone()
    return row is not None


@dataclass
class Ops:
    settings: Settings
    engine: Engine
    root: Path
    client: TestClient
    owner: ErpUser

    def with_backup(self, **updates: Any) -> Settings:
        config = self.settings.app.backup.model_copy(update=updates)
        return self.settings.model_copy(
            update={"app": self.settings.app.model_copy(update={"backup": config})}
        )

    def drills(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT * FROM ops_drill_log ORDER BY id"))
            return [dict(r._mapping) for r in rows]

    def ready_checks(self) -> dict[str, dict[str, Any]]:
        res = self.client.get("/api/ready")
        return {c["code"]: c for c in res.json()["checks"]}


@pytest.fixture
def ops(
    make_prod_client: Callable[..., TestClient],
    prod_engine: Engine,
    prod_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Ops]:
    """正式模式測試資料庫（已有一家公司與一位客戶）、暫存的備份目錄；結束時刪掉演練資料庫。"""
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0.0)
    root = tmp_path / "backups"
    settings = prod_settings.model_copy(
        update={
            "app": prod_settings.app.model_copy(
                update={"backup": BackupConfig(dir=str(root), encryption_key=SecretStr(KEY))}
            )
        }
    )
    client = make_prod_client()
    owner = ErpUser(client.app, prod_engine, "owner@example.com")
    owner.ready()
    owner.create_customer("好客商行")
    _drop_drill_db()
    try:
        assert drill.drill_database(settings) == _drill_name()
        yield Ops(settings, prod_engine, root, client, owner)
    finally:
        _drop_drill_db()


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()} if directory.exists() else set()


def _stamp(at: datetime) -> str:
    return at.astimezone(TAIPEI).strftime("%Y%m%d-%H%M%S")


def test_backup_encrypt_and_retention(
    ops: Ops, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = ops.with_backup(monthly_keep=2)
    now = datetime(2026, 12, 1, 2, 30, tzinfo=TAIPEI)
    old = now - timedelta(days=40)
    daily = ops.root / "daily"
    monthly = ops.root / "monthly"
    # 這裡不管理的檔案不會被刪；較舊的每月備份超過保留份數時刪掉
    monthly.mkdir(parents=True)
    for day in ("20261001-023000", "20261101-023000"):
        (monthly / f"erpcrm-{day}.dump.enc").write_bytes(b"x")
        (monthly / f"erpcrm-{day}.counts.json").write_text("{}")
    daily.mkdir()
    (daily / "notes.txt").write_text("keep")

    calls: list[tuple[list[str], dict[str, str]]] = []
    real_run = subprocess.run

    def spy(argv: list[str], **kw: Any) -> Any:
        calls.append((list(argv), dict(kw.get("env") or {})))
        return real_run(argv, **kw)

    monkeypatch.setattr(pgtools.subprocess, "run", spy)
    first = backup.run_backup(settings, old)
    assert first.name == f"erpcrm-{_stamp(old)}.dump.enc"
    latest = backup.run_backup(settings, now)
    assert latest.name == f"erpcrm-{_stamp(now)}.dump.enc"

    # 只留加密檔與旁檔；40 天前的那份被清除；沒有任何明文備份
    assert _names(daily) == {
        latest.name,
        f"erpcrm-{_stamp(now)}.counts.json",
        "notes.txt",
        backup.BACKUP_LOCK,
    }
    assert list(ops.root.rglob("*.dump")) == []
    assert list(ops.root.rglob("*.part")) == []
    # 每月 1 號的備份另外複製到 monthly/，只保留最新 2 份
    assert _names(monthly) == {
        latest.name,
        f"erpcrm-{_stamp(now)}.counts.json",
        "erpcrm-20261101-023000.dump.enc",
        "erpcrm-20261101-023000.counts.json",
    }
    for path in (latest, monthly / latest.name, daily / f"erpcrm-{_stamp(now)}.counts.json"):
        assert path.stat().st_mode & 0o777 == 0o600
    assert daily.stat().st_mode & 0o777 == 0o700

    # 旁檔：同一個快照的列數
    counts = json.loads((daily / f"erpcrm-{_stamp(now)}.counts.json").read_text())
    assert counts["tables"]["workspace"] == 1 and counts["tables"]["crm_record"] == 1

    # 解密後 pg_restore 讀得出來；金鑰不符時失敗（訊息只列指紋，不含金鑰），不留下檔案
    plain = tmp_path / "plain.dump"
    crypto.decrypt_file(latest, plain, KEY)
    assert pgtools.restore_list_ok(plain)
    other = KEY[::-1]
    with pytest.raises(crypto.BackupCryptoError) as caught:
        crypto.decrypt_file(latest, tmp_path / "wrong.dump", other)
    message = str(caught.value)
    assert crypto.fingerprint(KEY) in message and crypto.fingerprint(other) in message
    assert KEY not in message and other not in message
    assert not (tmp_path / "wrong.dump").exists()
    # 換過金鑰：舊的放在後面也找得到
    crypto.decrypt_file(latest, tmp_path / "rotated.dump", [other, KEY])
    assert pgtools.restore_list_ok(tmp_path / "rotated.dump")

    # 密碼只走環境變數，不在命令列
    dumps = [(argv, env) for argv, env in calls if argv[0] == "pg_dump"]
    assert len(dumps) == 2
    for argv, env in dumps:
        assert any(a.startswith("--snapshot=") for a in argv)
        assert env["PGPASSWORD"] == settings.database.password
        assert not any("password" in a.casefold() or "://" in a for a in argv)

    # 沒有加密金鑰時留明文 .dump
    plain_settings = ops.with_backup(encryption_key=None)
    unencrypted = backup.run_backup(plain_settings, now + timedelta(hours=1))
    assert unencrypted.suffix == ".dump" and pgtools.restore_list_ok(unencrypted)


def test_crypto_format_detects_tampering(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(os.urandom(crypto.CHUNK * 2 + 10))
    enc = tmp_path / "src.enc"
    crypto.encrypt_file(src, enc, KEY)
    data = enc.read_bytes()
    assert data.startswith(crypto.MAGIC)
    out = tmp_path / "out.bin"
    crypto.decrypt_file(enc, out, SecretStr(KEY))
    assert out.read_bytes() == src.read_bytes()
    block = crypto.NONCE_BYTES + 4 + crypto.CHUNK + crypto.TAG_BYTES
    first = len(crypto.MAGIC) + crypto.FINGERPRINT_BYTES
    second = first + block
    third = second + block
    tampered = {
        # 截在完整的一塊之後（少了最後一塊）
        "truncated": data[:third],
        "extra": data + b"\x00",
        # 第一、二塊互換
        "swapped": data[:first] + data[second:third] + data[first:second] + data[third:],
        "flipped": data[:-1] + bytes([data[-1] ^ 1]),
        "not_backup": b"PGDMP" + data[5:],
    }
    for name, body in tampered.items():
        bad = tmp_path / f"{name}.enc"
        bad.write_bytes(body)
        with pytest.raises(crypto.BackupCryptoError):
            crypto.decrypt_file(bad, tmp_path / f"{name}.out", KEY)
        assert not (tmp_path / f"{name}.out").exists(), name
    # 空檔案也能加解密
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    crypto.encrypt_file(empty, tmp_path / "empty.enc", KEY)
    crypto.decrypt_file(tmp_path / "empty.enc", tmp_path / "empty.out", KEY)
    assert (tmp_path / "empty.out").read_bytes() == b""


def test_backup_settings_never_echo_values() -> None:
    assert BackupConfig(encryption_key=SecretStr("   ")).encryption_key is None
    assert BackupConfig().retention_days == 35 and BackupConfig().monthly_keep == 12
    short = "short-secret-sentinel-77"
    with pytest.raises(ValidationError) as caught:
        BackupConfig(encryption_key=short)  # type: ignore[arg-type]
    assert short not in str(caught.value) and "APP__BACKUP__ENCRYPTION_KEY" in str(caught.value)
    with pytest.raises(ValidationError):
        BackupConfig(retention_days=0)
    assert KEY not in repr(BackupConfig(encryption_key=SecretStr(KEY)))
    # 舊的金鑰：空白略過；太短拒絕，訊息不含值
    config = BackupConfig(previous_keys=[SecretStr(KEY), SecretStr(" ")])  # type: ignore[list-item]
    assert [k.get_secret_value() for k in config.previous_keys] == [KEY]
    with pytest.raises(ValidationError) as caught:
        BackupConfig(previous_keys=[short])  # type: ignore[list-item]
    assert short not in str(caught.value) and "APP__BACKUP__PREVIOUS_KEYS" in str(caught.value)


def test_drill_restores_and_logs(ops: Ops) -> None:
    now = clock.utcnow()
    made = backup.run_backup(ops.settings, now)
    result = drill.run_drill(ops.settings, now, database=_drill_name())
    assert result.status == "ok", result.message
    assert result.count_diff == {} and result.backup_file == str(made)
    assert {c["code"] for c in result.checks} == set(verify.CODES)
    [row] = ops.drills()
    assert (row["status"], row["count_diff"], row["backup_file"]) == ("ok", {}, str(made))
    assert row["checks"] == result.checks and row["finished_at"] >= row["started_at"]
    assert "還原演練成功" in row["message"]
    # 解密的暫存檔已刪除；演練資料庫在結束時刪掉（不留明文副本）
    assert sorted(p.name for p in (ops.root / "daily").iterdir()) == sorted(
        [made.name, f"erpcrm-{_stamp(now)}.counts.json", backup.BACKUP_LOCK, drill.DRILL_LOCK]
    )
    assert not _drill_db_exists() and not result.kept

    # /api/ready 的 restore_drill 為 ok；平台健康回傳最近一次演練（後端給的白話標籤）
    checks = ops.ready_checks()
    assert checks["restore_drill"]["status"] == "ok"
    assert 0 <= checks["restore_drill"]["value"] < 600
    with Session(ops.engine) as db:
        out = health.health(db, clock.utcnow())["restore_drill"]
    assert (out["status"], out["status_label"], out["warnings"]) == ("ok", "成功", [])
    items = {i["label"]: i["value"] for i in out["items"]}
    assert list(items) == [
        "演練時間",
        "最近一次成功",
        "備份檔",
        "備份加密",
        "一致性檢查",
        "列數比對",
    ]
    assert items["備份加密"] == "已加密"
    assert items["備份檔"] == made.name and str(ops.root) not in json.dumps(out)
    assert items["一致性檢查"] == f"{len(verify.CODES)} 項全部通過"
    assert items["列數比對"] == "全部相符"

    # 再演練一次（預設的名稱就是衍生的名稱）；--keep 時留著演練資料庫
    again = drill.run_drill(ops.settings, clock.utcnow(), keep=True)
    assert again.status == "ok" and again.kept and len(ops.drills()) == 2
    assert again.database == _drill_name() and _drill_db_exists()
    # 不加 keep 的下一次演練先刪除重建，結束時刪掉
    third = drill.run_drill(ops.settings, clock.utcnow())
    assert third.status == "ok" and not _drill_db_exists()


def test_drill_keep_only_when_created_and_encrypted_column(ops: Ops) -> None:
    """N-3：這次沒有建立演練資料庫時（找不到備份）`--keep` 不算留著；N-2：每一筆紀錄寫下演練
    用的每日備份有沒有加密（找不到備份時是 NULL）。"""
    missing = drill.run_drill(ops.settings, clock.utcnow(), keep=True)
    assert missing.status == "failed" and not missing.created and not missing.kept
    assert not _drill_db_exists()
    plain = ops.with_backup(encryption_key=None)
    backup.run_backup(plain, clock.utcnow())
    assert drill.run_drill(plain, clock.utcnow()).status == "ok"
    backup.run_backup(ops.settings, clock.utcnow() + timedelta(seconds=1))
    assert drill.run_drill(ops.settings, clock.utcnow()).status == "ok"
    assert [r["backup_encrypted"] for r in ops.drills()] == [None, False, True]


def test_drill_records_unreachable_maintenance_db(
    ops: Ops, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """N-1：連不上維護用資料庫時照樣記一筆失敗（只有例外類型，沒有主機與帳號），CLI 不印
    traceback，以 drill_failed 結束。"""
    backup.run_backup(ops.settings, clock.utcnow())
    real = drill.make_engine

    def unreachable(settings: Settings) -> Engine:
        if settings.database.name == drill.MAINTENANCE_DATABASE:
            database = settings.database.model_copy(update={"host": "127.0.0.1", "port": 9})
            settings = settings.model_copy(update={"database": database})
        return real(settings)

    monkeypatch.setattr(drill, "make_engine", unreachable)
    result = drill.run_drill(ops.settings, clock.utcnow())
    assert result.status == "failed" and result.unreachable
    [row] = ops.drills()
    assert row["status"] == "failed" and "OperationalError" in row["message"]
    assert "連不上維護用資料庫" in row["message"]
    for leaked in ("127.0.0.1", ops.settings.database.user, ops.settings.database.host):
        assert leaked not in row["message"], leaked
    code, out = _cli(ops.settings, capsys, "backup", "drill")
    assert code == 1 and "drill_failed" in out and "Traceback" not in out
    assert "OperationalError" in out and "127.0.0.1" not in out and len(ops.drills()) == 2


def test_drill_refuses_other_databases(ops: Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []
    engines: list[Any] = []
    monkeypatch.setattr(drill, "make_engine", lambda s: engines.append(s) or None)
    live = ops.settings.database.name
    refused = (
        "erpcrm",
        "erpcrm_prod",
        live,
        "postgres",
        drill.TEST_PREFIX + "t18",
        drill.TEST_PREFIX + 'x"; DROP DATABASE erpcrm; --_drill',
        "Erpcrm_restore_drill",
        # 別的環境（主資料庫 erpcrm）的演練資料庫
        "erpcrm_restore_drill",
    )
    for name in refused:
        with pytest.raises(ValueError):
            drill.run_drill(ops.settings, clock.utcnow(), database=name)
    # 演練資料庫的名稱剛好是正在使用的資料庫時也拒絕（即使符合測試名稱的規則）
    live_like = drill.TEST_PREFIX + "x_drill"
    same = drill.drill_settings(ops.settings, live_like)
    with pytest.raises(ValueError):
        drill.run_drill(same, clock.utcnow(), database=live_like)
    # 主資料庫名稱衍生出來不合規則（大寫）時也拒絕
    with pytest.raises(ValueError):
        drill.run_drill(drill.drill_settings(ops.settings, "ERPCRM"), clock.utcnow())
    assert engines == []

    # DROP 本身也有守門：名稱不符時不執行任何語句
    class FakeConn:
        def execute(self, statement: Any, *_args: Any) -> None:
            statements.append(str(statement))

    for name in ("erpcrm", "erpcrm_prod", live):
        with pytest.raises(ValueError):
            drill._drop(FakeConn(), name, ops.settings)  # type: ignore[arg-type]
    assert statements == []
    drill._drop(FakeConn(), _drill_name(), ops.settings)  # type: ignore[arg-type]
    assert statements == [f'DROP DATABASE IF EXISTS "{_drill_name()}" WITH (FORCE)']
    assert ops.drills() == []


def test_drill_detects_corruption(ops: Ops) -> None:
    now = clock.utcnow()
    # 還沒有備份：失敗並記錄
    missing = drill.run_drill(ops.settings, now, database=_drill_name())
    assert missing.status == "failed" and "找不到每日備份" in missing.message
    assert ops.ready_checks()["restore_drill"] == {
        "code": "restore_drill",
        "status": "warn",
        "value": None,
    }

    made = backup.run_backup(ops.settings, now)
    sidecar = ops.root / "daily" / f"erpcrm-{_stamp(now)}.counts.json"
    body = json.loads(sidecar.read_text())
    body["tables"]["workspace"] = 5
    sidecar.write_text(json.dumps(body))
    result = drill.run_drill(ops.settings, now, database=_drill_name())
    assert result.status == "failed"
    assert result.count_diff == {"workspace": [5, 1]}
    assert "workspace" in result.message
    last = ops.drills()[-1]
    assert (last["status"], last["count_diff"]) == ("failed", {"workspace": [5, 1]})
    with Session(ops.engine) as db:
        out = health.health(db, clock.utcnow())["restore_drill"]
    assert (out["status"], out["status_label"]) == ("failed", "失敗")
    assert out["warnings"] == [health.DRILL_STALE_WARNING]
    assert {i["label"]: i["value"] for i in out["items"]}["列數比對"] == (
        "1 張表與備份當下不同：workspace"
    )

    # 加密的備份但沒有金鑰：失敗
    no_key = ops.with_backup(encryption_key=None)
    keyless = drill.run_drill(no_key, now, database=_drill_name())
    assert keyless.status == "failed" and "APP__BACKUP__ENCRYPTION_KEY" in keyless.message
    assert made.exists()

    # 48 小時內沒有成功的演練：warn（值是最近一次成功至今的秒數）
    with ops.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ops_drill_log (started_at, finished_at, status) "
                "VALUES (:at, :at, 'ok')"
            ),
            {"at": now - timedelta(hours=49)},
        )
    check = ops.ready_checks()["restore_drill"]
    assert check["status"] == "warn" and check["value"] >= 49 * 3600
    with ops.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ops_drill_log (started_at, finished_at, status) "
                "VALUES (:at, :at, 'ok')"
            ),
            {"at": now - timedelta(hours=47)},
        )
    assert ops.ready_checks()["restore_drill"]["status"] == "ok"


def _cli(settings: Settings, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    # 備份與演練命令會裝 SIGTERM 處理器：測試後還原，不影響 pytest 本身
    saved = signal.getsignal(signal.SIGTERM)
    try:
        code = cli.main(list(argv), settings=settings)
    finally:
        signal.signal(signal.SIGTERM, saved)
    out = capsys.readouterr()
    return code, out.out + out.err


def test_verify_cli_exit_codes(
    ops: Ops,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    code, out = _cli(ops.settings, capsys, "verify")
    assert code == 0, out
    assert f"{verify.VOUCHER}：通過（0）" in out

    failing = [verify.CheckResult(verify.VOUCHER, False, 2)]
    with monkeypatch.context() as m:
        m.setattr(verify, "run_checks", lambda db: failing)
        code, out = _cli(ops.settings, capsys, "verify")
    assert code == 1 and f"{verify.VOUCHER}：不通過（2）" in out

    # 演練資料庫還不存在：說明要先以 --keep 演練，不印連線錯誤
    code, out = _cli(ops.settings, capsys, "verify", "--database", "restore_drill")
    assert code == 1 and "backup drill --keep" in out
    assert "connection" not in out.casefold() and ops.settings.database.host not in out

    # 備份、演練、檢查演練資料庫
    code, out = _cli(ops.settings, capsys, "backup", "run")
    assert code == 0, out
    assert "已備份" in out and out.strip().endswith(".dump.enc")
    code, out = _cli(ops.settings, capsys, "backup", "drill")
    assert code == 0, out
    assert "還原演練成功" in out and not _drill_db_exists()
    code, out = _cli(ops.settings, capsys, "backup", "drill", "--keep")
    assert code == 0, out
    assert "明文" in out and _drill_name() in out and _drill_db_exists()
    code, out = _cli(ops.settings, capsys, "verify", "--database", "restore_drill")
    assert code == 0, out
    assert _drill_name() in out and f"{verify.PENDING}：通過（0）" in out
    with pytest.raises(SystemExit):
        cli.main(["verify", "--database", "erpcrm_prod"], settings=ops.settings)
    capsys.readouterr()

    # 解密命令：輸出檔已存在時拒絕；沒有金鑰時拒絕
    [enc] = (ops.root / "daily").glob("*.dump.enc")
    target = tmp_path / "restored.dump"
    code, out = _cli(ops.settings, capsys, "backup", "decrypt", str(enc), "--out", str(target))
    assert code == 0, out
    assert pgtools.restore_list_ok(target) and target.stat().st_mode & 0o777 == 0o600
    code, out = _cli(ops.settings, capsys, "backup", "decrypt", str(enc), "--out", str(target))
    assert code == 1 and "已存在" in out
    no_key = ops.with_backup(encryption_key=None)
    code, out = _cli(no_key, capsys, "backup", "decrypt", str(enc), "--out", str(tmp_path / "x"))
    assert code == 1 and "APP__BACKUP__ENCRYPTION_KEY" in out
    assert KEY not in out

    # 旁檔被改過：演練失敗，結束碼 1，印出不符的表
    [sidecar] = (ops.root / "daily").glob("*.counts.json")
    body = json.loads(sidecar.read_text())
    body["tables"]["crm_record"] = 9
    sidecar.write_text(json.dumps(body))
    code, out = _cli(ops.settings, capsys, "backup", "drill")
    assert code == 1 and "crm_record：備份當下 9，還原後 1" in out


def test_daemon_schedule(ops: Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    # 台北 02:30 之前 → 當天 02:30；之後 → 隔天
    before = datetime(2026, 11, 20, 1, 0, tzinfo=TAIPEI)
    assert daemon.next_run(before, time(2, 30)) == datetime(2026, 11, 19, 18, 30, tzinfo=UTC)
    after = datetime(2026, 11, 20, 2, 30, tzinfo=TAIPEI)
    assert daemon.next_run(after, time(2, 30)) == datetime(2026, 11, 20, 18, 30, tzinfo=UTC)
    assert daemon.next_run(after, time(4, 0)) == datetime(2026, 11, 19, 20, 0, tzinfo=UTC)

    # 時間到才執行；一次失敗不會讓程序結束
    ran: list[tuple[str, datetime]] = []
    # 每讀一次時鐘就過一小時
    current = {"now": before - timedelta(hours=1)}

    def fake_now() -> datetime:
        current["now"] += timedelta(hours=1)
        return current["now"]

    def fail(_settings: Settings, at: datetime) -> Path:
        ran.append(("backup", at))
        raise RuntimeError("disk full")

    monkeypatch.setattr(backup, "run_backup", fail)
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _timeout: False)
    count = daemon.run(ops.settings, "backup", stop=stop, max_runs=2, now=fake_now)
    assert count == 2
    assert [job for job, _at in ran] == ["backup", "backup"]
    first, second = (at for _job, at in ran)
    assert first >= datetime(2026, 11, 20, 2, 30, tzinfo=TAIPEI)
    assert second >= datetime(2026, 11, 21, 2, 30, tzinfo=TAIPEI)
    assert daemon.run_job(ops.settings, "backup", before) is False


def test_crash_leftovers_and_in_progress_backups(
    ops: Ops, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """被強制結束留下的暫存檔由下一次清掉；寫入中的備份（`.part`、旁檔還沒改名）不會被演練拿到。"""
    now = clock.utcnow()
    done = backup.run_backup(ops.settings, now - timedelta(hours=1))
    daily = ops.root / "daily"
    newer = _stamp(now)
    # 較新的一份還在寫：備份與旁檔都是 .part，或備份好了但旁檔還沒改名
    (daily / f"erpcrm-{newer}.dump.part").write_bytes(b"partial")
    (daily / f"erpcrm-{newer}.counts.json.part").write_text("{}")
    (daily / f"erpcrm-{newer}.dump.enc").write_bytes(b"orphan without sidecar")
    assert backup.latest_backup(daily) == (
        done,
        daily / f"erpcrm-{_stamp(now - timedelta(hours=1))}.counts.json",
    )
    # 演練被強制結束留下的明文暫存檔；不是這裡命名規則的檔案不碰
    (daily / ".drill-abc123.dump").write_bytes(b"plaintext")
    (daily / ".drill-def456.dump.part").write_bytes(b"plaintext")
    (daily / "keep.part").write_text("not ours")

    result = drill.run_drill(ops.settings, now)
    assert result.status == "ok", result.message
    assert result.backup_file == str(done)
    names = _names(daily)
    assert ".drill-abc123.dump" not in names and ".drill-def456.dump.part" not in names
    # 演練不清備份的 .part（可能是正在跑的備份）；下一次備份才清
    assert f"erpcrm-{newer}.dump.part" in names
    backup.run_backup(ops.settings, now + timedelta(minutes=1))
    names = _names(daily)
    assert not {f"erpcrm-{newer}.dump.part", f"erpcrm-{newer}.counts.json.part"} & names
    assert "keep.part" in names

    # 備份做到一半被 SIGTERM（SystemExit）：明文與旁檔的暫存檔都刪掉
    def killed(settings: Settings, path: Path, *, snapshot: str | None = None) -> None:
        path.write_bytes(b"half a dump")
        raise SystemExit(143)

    monkeypatch.setattr(pgtools, "dump", killed)
    before = _names(daily)
    with pytest.raises(SystemExit):
        backup.run_backup(ops.settings, now + timedelta(minutes=2))
    assert _names(daily) == before

    # 同一個目錄同時只有一個備份
    with backup.dir_lock(daily, backup.BACKUP_LOCK, "busy"):
        with pytest.raises(backup.BackupError, match="另一個備份"):
            backup.run_backup(ops.settings, now + timedelta(minutes=3))


def test_sigterm_raises_system_exit() -> None:
    saved = signal.getsignal(signal.SIGTERM)
    try:
        daemon.install_sigterm()
        with pytest.raises(SystemExit) as caught:
            os.kill(os.getpid(), signal.SIGTERM)
            # 訊號在下一個位元組碼執行時處理
            for _ in range(1000):
                pass
        assert caught.value.code == 128 + signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, saved)


def test_tool_errors_drop_data_lines() -> None:
    error = pgtools.ToolError(
        "pg_restore",
        'pg_restore: error: could not execute query: ERROR:  duplicate key "x_pkey"\n'
        "DETAIL:  Key (email)=(canary.user@example.com) already exists.\n"
        "pg_restore: detail: Failing row contains (王小明, 臺北市測試路 1 號).\n"
        "CONTEXT:  COPY customer, line 3: 王小明\n"
        "Command was: COPY public.customer (id, name) FROM stdin;",
    )
    message = pgtools.safe_message(error, Settings())
    assert message.startswith("pg_restore 執行失敗：") and "duplicate key" in message
    for leaked in ("canary.user", "王小明", "臺北市", "Failing row", "COPY"):
        assert leaked not in message, leaked
    # N-4：`ERROR:` 行引號裡的值（COPY 的型別錯誤會帶出一個欄位值）也遮蔽
    typed = pgtools.ToolError(
        "pg_restore",
        'pg_restore: error: COPY failed for table "customer": '
        'ERROR:  invalid input syntax for type integer: "王小明"\n'
        "ERROR:  value too long for type character varying(8): 'A123456789'",
    )
    message = pgtools.safe_message(typed, Settings())
    assert "invalid input syntax for type integer" in message and "value too long" in message
    for leaked in ("王小明", "A123456789"):
        assert leaked not in message, leaked
    # 任何一行都遮蔽：WARNING／FATAL、值裡有換行、值裡有引號（引號不成對時遮到行尾）
    odd = pgtools.ToolError(
        "pg_restore",
        'pg_restore: warning: skipped value "陳大文\n臺中市測試路 2 號"\n'
        'FATAL:  bad value "林"小美" here\n'
        "ERROR:  unterminated 'B987654321",
    )
    message = pgtools.safe_message(odd, Settings())
    for leaked in ("陳大文", "臺中市", "小美", "B987654321"):
        assert leaked not in message, leaked


def test_ready_and_health_warn_on_unencrypted_backups(
    ops: Ops, make_prod_client: Callable[..., TestClient]
) -> None:
    # 從來沒有演練：平台健康也有提醒（不再是 None）
    with Session(ops.engine) as db:
        out = health.health(db, clock.utcnow())["restore_drill"]
    assert (out["status"], out["status_label"], out["items"]) == ("none", "沒有演練紀錄", [])
    assert out["warnings"] == [health.DRILL_STALE_WARNING]

    plain = ops.with_backup(encryption_key=None)
    backup.run_backup(plain, clock.utcnow())
    assert drill.run_drill(plain, clock.utcnow()).status == "ok"
    with Session(ops.engine) as db:
        out = health.health(db, clock.utcnow())["restore_drill"]
    assert out["warnings"] == [health.UNENCRYPTED_WARNING]
    assert {i["label"]: i["value"] for i in out["items"]}["備份加密"] == "沒有加密"

    # 雲端版的 /api/ready：備份沒有加密為 warn；自架版沒有這一項
    cloud = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    checks = {c["code"]: c for c in cloud.get("/api/ready").json()["checks"]}
    assert checks["backup_encrypted"] == {"code": "backup_encrypted", "status": "warn", "value": 0}
    assert checks["restore_drill"]["status"] == "ok"
    assert "backup_encrypted" not in ops.ready_checks()

    backup.run_backup(ops.settings, clock.utcnow() + timedelta(seconds=1))
    assert drill.run_drill(ops.settings, clock.utcnow()).status == "ok"
    checks = {c["code"]: c for c in cloud.get("/api/ready").json()["checks"]}
    assert checks["backup_encrypted"]["status"] == "ok" and checks["backup_encrypted"]["value"] == 1


def test_diagnostics_token_masked_in_access_logs() -> None:
    from src.core import logs
    from tests.launch.test_support import NGINX, _nginx_map

    token = "AbC" * 14
    request_uri = _nginx_map(NGINX.read_text(encoding="utf-8"), "log_request_uri")
    assert request_uri(f"/api/v1/ops/diagnostics/{token}") == "/api/v1/ops/diagnostics/***"
    assert request_uri(f"/api/v1/ops/diagnostics/{token}?x=1") == "/api/v1/ops/diagnostics/***?x=1"
    assert request_uri("/api/v1/ops/diagnostics/preview") == "/api/v1/ops/diagnostics/preview"
    assert request_uri("/api/v1/ops/diagnostics/previewX") == "/api/v1/ops/diagnostics/***"
    assert logs.access_path(f"/api/v1/ops/diagnostics/{token}") == "/api/v1/ops/diagnostics/***"
    assert logs.access_path("/api/v1/ops/diagnostics/preview") == "/api/v1/ops/diagnostics/preview"
