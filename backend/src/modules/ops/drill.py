"""每日還原演練（子專案 6 Task 18）：`python -m src.cli backup drill`、`ops daemon --only drill`。

`run_drill(settings, now, *, database=DRILL_DATABASE)`：
1. 演練資料庫只能是 `DRILL_DATABASE`，或測試用、以 `erpcrm_test_sp6_` 開頭並以 `_drill` 結尾的名稱，
   而且不能是設定裡正在使用的資料庫（`DATABASE__NAME`）；否則 `ValueError`，什麼都不做。
   真正 DROP 之前再檢查一次（`_drop`）；
2. 取最新一份每日備份與旁檔（加密的先解密到備份目錄裡的暫存檔，權限 0600，結束一定刪除）；
3. `DROP DATABASE IF EXISTS <演練資料庫> WITH (FORCE)`、`CREATE DATABASE`、`pg_restore`；
4. 在演練資料庫跑 `verify.run_checks` 與 `table_counts`，與旁檔比對（每張表都必須相等）；
5. 結果寫進**主資料庫**的 `ops_drill_log`（`ok`：檢查全部通過且列數全部相符；其餘 `failed`）。

演練資料庫留到下一次演練（`python -m src.cli verify --database restore_drill` 可以再檢查）；
每次演練都先刪掉重建，所以裡面一定是最新備份的內容。同時只會有一個演練在跑（主資料庫的
advisory lock）。

紀錄與輸出只有代碼、計數、表名與檔名，不含資料內容；外部工具的錯誤訊息先經 `scrub_pii` 與
密鑰遮蔽。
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
from src.platform import redact

DRILL_DATABASE = "erpcrm_restore_drill"
TEST_PREFIX = "erpcrm_test_sp6_"
TEST_SUFFIX = "_drill"
OK = "ok"
FAILED = "failed"
# 主資料庫的 advisory lock：同時只有一個演練
_LOCK_KEY = 0x45525044_52494C4C  # "ERPDRILL"
_NAME_RE = re.compile(r"[a-z0-9_]{1,63}")

_INSERT = text(
    "INSERT INTO ops_drill_log (started_at, finished_at, backup_file, status, checks, "
    "count_diff, message) VALUES (:started, :finished, :backup, :status, "
    "CAST(:checks AS jsonb), CAST(:diff AS jsonb), :message) RETURNING id"
)


@dataclass
class DrillResult:
    status: str
    message: str
    started_at: datetime
    finished_at: datetime
    backup_file: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    count_diff: dict[str, list[int | None]] = field(default_factory=dict)
    id: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == OK


def check_database(name: str, settings: Settings) -> str:
    """演練資料庫名稱的守門：不符時拋 ValueError（訊息不含輸入值以外的任何設定）。"""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(f"還原演練只能使用 {DRILL_DATABASE} 資料庫")
    if name != DRILL_DATABASE and not (name.startswith(TEST_PREFIX) and name.endswith(TEST_SUFFIX)):
        raise ValueError(f"還原演練只能使用 {DRILL_DATABASE} 資料庫")
    if name == settings.database.name:
        raise ValueError("還原演練不能使用正在使用的資料庫")
    return name


def _drop(conn: Connection, name: str, settings: Settings) -> None:
    """刪掉演練資料庫；DROP 之前一定再檢查一次名稱。"""
    check_database(name, settings)
    conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _recreate(engine: Engine, name: str, settings: Settings) -> None:
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        _drop(conn, name, settings)
        check_database(name, settings)
        conn.execute(text(f'CREATE DATABASE "{name}"'))


def drill_settings(settings: Settings, name: str) -> Settings:
    return settings.model_copy(
        update={"database": settings.database.model_copy(update={"name": name})}
    )


def _safe(text_value: str, settings: Settings) -> str:
    return redact.scrub_pii(redact.redact(text_value, redact.settings_secrets(settings)))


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
    engine: Engine, settings: Settings, name: str, dump: Path, counts: Path, result: DrillResult
) -> None:
    config = settings.app.backup
    try:
        expected = _expected_counts(counts)
    except (OSError, ValueError):
        result.message = f"還原演練失敗：讀不到備份的列數旁檔（{counts.name}）"
        return
    temp: Path | None = None
    try:
        source = dump
        if dump.name.endswith(backup.ENCRYPTED):
            if config.encryption_key is None:
                result.message = "還原演練失敗：備份已加密，但沒有設定 APP__BACKUP__ENCRYPTION_KEY"
                return
            fd, raw = tempfile.mkstemp(prefix=".drill-", suffix=".dump", dir=dump.parent)
            os.close(fd)
            temp = Path(raw)
            try:
                crypto.decrypt_file(dump, temp, config.encryption_key)
            except crypto.BackupCryptoError as exc:
                result.message = f"還原演練失敗：{exc}"
                return
            source = temp
        _recreate(engine, name, settings)
        pgtools.restore(drill_settings(settings, name), source, name)
    except pgtools.ToolError as exc:
        result.message = _safe(f"還原演練失敗：{exc.tool} 執行失敗：{exc.detail}", settings)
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


def _record(engine: Engine, result: DrillResult) -> None:
    with engine.begin() as conn:
        result.id = conn.execute(
            _INSERT,
            {
                "started": result.started_at,
                "finished": result.finished_at,
                "backup": result.backup_file,
                "status": result.status,
                "checks": json.dumps(result.checks),
                "diff": json.dumps(result.count_diff),
                "message": result.message,
            },
        ).scalar_one()


def run_drill(settings: Settings, now: datetime, *, database: str = DRILL_DATABASE) -> DrillResult:
    """還原最新的每日備份到演練資料庫並檢查；結果寫進主資料庫的 `ops_drill_log`。"""
    name = check_database(database, settings)
    started = time.monotonic()
    result = DrillResult(status=FAILED, message="", started_at=now, finished_at=now)
    engine = make_engine(settings)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
            if not lock.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_KEY}).scalar():
                result.message = "還原演練失敗：另一個還原演練正在進行"
            else:
                try:
                    found = backup.latest_backup(Path(settings.app.backup.dir) / backup.DAILY)
                    if found is None:
                        result.message = "還原演練失敗：找不到每日備份（請先執行 backup run）"
                    else:
                        dump, counts = found
                        result.backup_file = str(dump)
                        _restore_and_check(engine, settings, name, dump, counts, result)
                except Exception as exc:
                    # 只記例外類型：連線錯誤的訊息含主機與資料庫名稱
                    result.status = FAILED
                    result.message = f"還原演練失敗（{type(exc).__name__}）"
                finally:
                    lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})
        result.finished_at = now + timedelta(seconds=time.monotonic() - started)
        _record(engine, result)
    finally:
        engine.dispose()
    logger.info("還原演練：{}（{}）", result.status, result.message)
    return result
