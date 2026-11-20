"""每日還原演練（子專案 6 Task 18）：`python -m src.cli backup drill [--keep]`、
`ops daemon --only drill`。

`run_drill(settings, now, *, database=None, keep=False)`：
1. 演練資料庫預設是「主資料庫名稱 + `_restore_drill`」（`drill_database`，例如
   `erpcrm_prod_restore_drill`）：同一台資料庫伺服器上的不同環境（模擬與正式、k8s 的各條 lane）
   各自有自己的演練資料庫，不會互相覆蓋。名稱只能是這個衍生的名稱，或測試用、以
   `erpcrm_test_sp6_` 開頭並以 `_drill` 結尾的名稱，而且不能是正在使用的資料庫；否則
   `ValueError`，什麼都不做。DROP 與 CREATE 之前都再檢查一次（`_drop`、`_recreate`）；
2. 鎖：在維護用資料庫（`postgres`）以演練資料庫名稱取 advisory lock（整台伺服器有效，同一個
   演練資料庫同時只有一個演練），並取備份目錄裡的 `.drill.lock` 檔案鎖；拿不到時記一筆失敗；
3. 清掉上一次被強制結束留下的解密暫存檔（`daily/.drill-*.dump`、`.part`）；
4. 取最新一份完成的每日備份與旁檔（寫入中的 `.part` 不算；加密的先解密到備份目錄裡的暫存檔，
   權限 0600，結束一定刪除）。解密依檔頭的金鑰指紋，從目前與舊的金鑰
   （`APP__BACKUP__PREVIOUS_KEYS`）找出對應的一把；
5. `DROP DATABASE IF EXISTS <演練資料庫> WITH (FORCE)`、`CREATE DATABASE`、`pg_restore`；
6. 在演練資料庫跑 `verify.run_checks` 與 `table_counts`，與旁檔比對（每張表都必須相等）；
7. 不論成功或失敗，最後都刪掉演練資料庫（`finally`，同樣經過守門）：還原出來的是明文的完整資料，
   不留在伺服器上。`keep=True`（`backup drill --keep`）才留著給
   `python -m src.cli verify --database restore_drill` 檢查，檢查完請再演練一次（不加 `--keep`）
   刪掉（這次沒有建立演練資料庫時，`--keep` 不算留著，照樣刪掉上一次留下的）；
8. 結果寫進**主資料庫**的 `ops_drill_log`（`ok`：檢查全部通過且列數全部相符；其餘 `failed`）。

連不上維護用資料庫（`postgres`）時不取鎖、不 DROP，照樣記一筆失敗（訊息只有例外類型），CLI 以
`drill_failed` 結束。

紀錄與輸出只有代碼、計數、表名與檔名，不含資料內容；外部工具的錯誤訊息去掉 `DETAIL` 等可能帶
資料的行，再經 `scrub_pii` 與密鑰遮蔽（`pgtools.safe_message`）。
"""

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import Connection, Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.db import make_engine
from src.modules.ops import backup, crypto, pgtools, verify

DRILL_SUFFIX = "_restore_drill"
# 預設的主資料庫（`DATABASE__NAME=erpcrm`）對應的演練資料庫
DRILL_DATABASE = "erpcrm" + DRILL_SUFFIX
TEST_PREFIX = "erpcrm_test_sp6_"
TEST_SUFFIX = "_drill"
MAINTENANCE_DATABASE = "postgres"
DRILL_LOCK = ".drill.lock"
OK = "ok"
FAILED = "failed"
_NAME_RE = re.compile(r"[a-z0-9_]{1,63}")
# 解密的暫存檔（被強制結束時留下的由下一次演練清掉）
_TEMP_RE = re.compile(r"^\.drill-[A-Za-z0-9_]+\.dump(\.part)?$")
_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))")

_INSERT = text(
    "INSERT INTO ops_drill_log (started_at, finished_at, backup_file, backup_encrypted, status, "
    "checks, count_diff, message) VALUES (:started, :finished, :backup, :encrypted, :status, "
    "CAST(:checks AS jsonb), CAST(:diff AS jsonb), :message) RETURNING id"
)


@dataclass
class DrillResult:
    status: str
    message: str
    started_at: datetime
    finished_at: datetime
    database: str = ""
    backup_file: str | None = None
    # 演練用的每日備份有沒有加密（找不到備份時 None）
    backup_encrypted: bool | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    count_diff: dict[str, list[int | None]] = field(default_factory=dict)
    # 這次演練建立了演練資料庫（`--keep` 只在建立之後才算留著）
    created: bool = False
    kept: bool = False
    # 連不上維護用資料庫（`postgres`）：沒有取鎖、也沒有碰任何資料庫
    unreachable: bool = False
    id: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == OK


def drill_database(settings: Settings) -> str:
    """這個環境的演練資料庫名稱：主資料庫名稱 + `_restore_drill`。"""
    return settings.database.name + DRILL_SUFFIX


DATABASE_RULE = "「主資料庫名稱_restore_drill」資料庫（只能有小寫英文、數字與底線，最長 63 字元）"


def check_database(name: str, settings: Settings) -> str:
    """演練資料庫名稱的守門：不符時拋 ValueError（訊息只有規則，不含輸入值）。"""
    rule = f"還原演練只能使用 {DATABASE_RULE}"
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(rule)
    if name != drill_database(settings) and not (
        name.startswith(TEST_PREFIX) and name.endswith(TEST_SUFFIX)
    ):
        raise ValueError(rule)
    if name in (settings.database.name, MAINTENANCE_DATABASE):
        raise ValueError("還原演練不能使用正在使用的資料庫")
    return name


def _drop(conn: Connection, name: str, settings: Settings) -> None:
    """刪掉演練資料庫；DROP 之前一定再檢查一次名稱。"""
    check_database(name, settings)
    conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _recreate(conn: Connection, name: str, settings: Settings) -> None:
    _drop(conn, name, settings)
    check_database(name, settings)
    conn.execute(text(f'CREATE DATABASE "{name}"'))


def drill_settings(settings: Settings, name: str) -> Settings:
    return settings.model_copy(
        update={"database": settings.database.model_copy(update={"name": name})}
    )


def sweep_temps(directory: Path) -> list[str]:
    """刪掉上一次被強制結束留下的解密暫存檔（只有 `.drill-*.dump` 與它的 `.part`）。"""
    return backup.sweep(directory, _TEMP_RE)


def _expected_counts(path: Path) -> dict[str, int]:
    body = json.loads(path.read_text(encoding="utf-8"))
    tables = body.get("tables") if isinstance(body, dict) else None
    if not isinstance(tables, dict) or not all(
        isinstance(k, str) and isinstance(v, int) for k, v in tables.items()
    ):
        raise ValueError("旁檔格式不符")
    return tables


def count_diff(expected: dict[str, int], actual: dict[str, int]) -> dict[str, list[int | None]]:
    """列數不符的表：{表名: [備份當下, 還原後]}（沒有那張表為 None）。"""
    return {
        table: [expected.get(table), actual.get(table)]
        for table in sorted(set(expected) | set(actual))
        if expected.get(table) != actual.get(table)
    }


def _summary(checks: list[verify.CheckResult], diff: dict[str, Any], tables: int) -> str:
    failed = [f"{c.code}（{c.count}）" for c in checks if not c.ok]
    parts: list[str] = []
    if failed:
        parts.append("一致性檢查不通過：" + "、".join(failed))
    if diff:
        parts.append(f"{len(diff)} 張表的列數與備份當下不同：" + "、".join(sorted(diff)))
    if not parts:
        return f"還原演練成功：一致性檢查全部通過，{tables} 張表的列數與備份當下相同"
    return "還原演練失敗：" + "；".join(parts)


def _restore_and_check(
    admin: Connection, settings: Settings, name: str, dump: Path, counts: Path, result: DrillResult
) -> None:
    try:
        expected = _expected_counts(counts)
    except (OSError, ValueError):
        result.message = f"還原演練失敗：讀不到備份的列數旁檔（{counts.name}）"
        return
    temp: Path | None = None
    try:
        source = dump
        if dump.name.endswith(backup.ENCRYPTED):
            keys = crypto.configured_keys(settings.app.backup)
            if not keys:
                result.message = "還原演練失敗：備份已加密，但沒有設定 APP__BACKUP__ENCRYPTION_KEY"
                return
            fd, raw = tempfile.mkstemp(prefix=".drill-", suffix=".dump", dir=dump.parent)
            os.close(fd)
            temp = Path(raw)
            try:
                crypto.decrypt_file(dump, temp, keys)
            except crypto.BackupCryptoError as exc:
                result.message = f"還原演練失敗：{exc}"
                return
            source = temp
        _recreate(admin, name, settings)
        result.created = True
        pgtools.restore(drill_settings(settings, name), source, name)
    except pgtools.ToolError as exc:
        result.message = "還原演練失敗：" + pgtools.safe_message(exc, settings)
        return
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)

    target = make_engine(drill_settings(settings, name))
    try:
        with Session(target) as db:
            checks = verify.run_checks(db)
            actual = verify.table_counts(db)
    finally:
        target.dispose()
    diff = count_diff(expected, actual)
    result.checks = [c.as_dict() for c in checks]
    result.count_diff = diff
    result.status = OK if all(c.ok for c in checks) and not diff else FAILED
    result.message = _summary(checks, diff, len(actual))


def _drill_locked(admin: Connection, settings: Settings, name: str, result: DrillResult) -> None:
    daily = Path(settings.app.backup.dir) / backup.DAILY
    if not daily.is_dir():
        result.message = "還原演練失敗：找不到每日備份（請先執行 backup run）"
        return
    with backup.dir_lock(daily, DRILL_LOCK, "還原演練失敗：另一個還原演練正在進行"):
        stale = sweep_temps(daily)
        if stale:
            logger.warning("清除上一次沒有完成的還原演練暫存檔 {} 個", len(stale))
        found = backup.latest_backup(daily)
        if found is None:
            result.message = "還原演練失敗：找不到每日備份（請先執行 backup run）"
            return
        dump, counts = found
        result.backup_file = str(dump)
        result.backup_encrypted = dump.name.endswith(backup.ENCRYPTED)
        _restore_and_check(admin, settings, name, dump, counts, result)


def _record(engine: Engine, result: DrillResult) -> None:
    with engine.begin() as conn:
        result.id = conn.execute(
            _INSERT,
            {
                "started": result.started_at,
                "finished": result.finished_at,
                "backup": result.backup_file,
                "encrypted": result.backup_encrypted,
                "status": result.status,
                "checks": json.dumps(result.checks),
                "diff": json.dumps(result.count_diff),
                "message": result.message,
            },
        ).scalar_one()


def _cleanup(admin: Connection, name: str, settings: Settings, result: DrillResult) -> None:
    try:
        _drop(admin, name, settings)
    except Exception as exc:
        # 刪不掉時演練算失敗：伺服器上還留著明文的完整資料，要有人處理
        result.status = FAILED
        result.message = (
            f"{result.message}；演練資料庫刪除失敗（{type(exc).__name__}），請手動刪除 {name}"
        )


def _locked_run(
    admin: Connection, settings: Settings, name: str, lock_key: str, keep: bool, result: DrillResult
) -> None:
    if not admin.execute(_LOCK, {"k": lock_key}).scalar():
        result.message = "還原演練失敗：另一個還原演練正在進行"
        return
    try:
        _drill_locked(admin, settings, name, result)
    except backup.BackupError as exc:
        result.status = FAILED
        result.message = str(exc)
    except Exception as exc:
        # 只記例外類型：連線錯誤的訊息含主機與資料庫名稱
        result.status = FAILED
        result.message = f"還原演練失敗（{type(exc).__name__}）"
    finally:
        try:
            if keep and result.created:
                result.kept = True
            else:
                # 還原出來的是明文的完整資料：不論成功或失敗都刪掉（經過守門）。`--keep` 但這次
                # 沒有建立演練資料庫時也一樣，不留下上一次的
                _cleanup(admin, name, settings, result)
        finally:
            admin.execute(_UNLOCK, {"k": lock_key})


def run_drill(
    settings: Settings, now: datetime, *, database: str | None = None, keep: bool = False
) -> DrillResult:
    """還原最新的每日備份到演練資料庫並檢查（結束時刪掉演練資料庫，`keep` 時留著）；結果寫進
    主資料庫的 `ops_drill_log`。"""
    name = check_database(database or drill_database(settings), settings)
    started = time.monotonic()
    result = DrillResult(status=FAILED, message="", started_at=now, finished_at=now, database=name)
    admin_engine = make_engine(drill_settings(settings, MAINTENANCE_DATABASE))
    engine = make_engine(settings)
    lock_key = f"erpcrm restore drill:{name}"
    try:
        try:
            admin_conn = admin_engine.connect()
        except Exception as exc:
            # 連不上維護用資料庫：沒有取鎖、沒有 DROP（fail closed）。只記例外類型：連線錯誤的
            # 訊息含主機、帳號與資料庫名稱
            admin_conn = None
            result.unreachable = True
            result.message = (
                f"還原演練失敗：連不上維護用資料庫 {MAINTENANCE_DATABASE}（{type(exc).__name__}）"
            )
        if admin_conn is not None:
            with admin_conn.execution_options(isolation_level="AUTOCOMMIT") as admin:
                _locked_run(admin, settings, name, lock_key, keep, result)
        result.finished_at = now + timedelta(seconds=time.monotonic() - started)
        _record(engine, result)
    finally:
        engine.dispose()
        admin_engine.dispose()
    logger.info("還原演練：{}（{}）", result.status, result.message)
    return result
