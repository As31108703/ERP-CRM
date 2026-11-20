"""每日備份與保留（子專案 6 Task 18）：`python -m src.cli backup run`、`ops daemon --only backup`。

`run_backup(settings, now)`：
1. 以 `REPEATABLE READ` 交易取得 `pg_export_snapshot()`，在同一個快照計算每張表的列數，寫到旁檔
   `daily/erpcrm-{YYYYmmdd-HHMMSS}.counts.json`（台北時間；還原演練用來比對）；
2. `pg_dump -Fc --snapshot` 以同一個快照備份到 `daily/erpcrm-{YYYYmmdd-HHMMSS}.dump`；
3. 設定了 `APP__BACKUP__ENCRYPTION_KEY` 時加密成 `.dump.enc`（`crypto`），刪除明文；正式模式沒有
   設定金鑰時每次都記一筆 warning；
4. 每月 1 號（台北日期）的備份另外複製到 `monthly/`；
5. 清除超過 `retention_days` 天的每日備份、超過 `monthly_keep` 份的每月備份（只動這裡命名規則的
   檔案，備份與旁檔一起刪；剛做好的這一份一定保留）。

寫入中的檔案一律是 `.part`，寫完 fsync 才改名，旁檔最後才改名：還原演練只認得改好名、備份檔與
旁檔都在的那一份，不會拿到寫到一半的備份。被強制結束（SIGKILL、斷電）留下的 `.part` 由下一次
備份開始時清掉（只清這裡命名規則的 `.part`）。同一個備份目錄同時只有一個備份在跑（目錄裡的
`.backup.lock` 檔案鎖）。

檔案權限 0600、目錄 0700（備份含公司資料）。連線參數走環境變數（`pgtools`），密碼不出現在命令列。
任何一步失敗都拋例外，並刪掉這一次寫了一半的檔案（不會留下明文）。
"""

import fcntl
import json
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.config.settings import Settings
from src.core.clock import TAIPEI
from src.core.db import make_engine
from src.modules.ops import crypto, pgtools, verify

DAILY = "daily"
MONTHLY = "monthly"
PREFIX = "erpcrm-"
DUMP = ".dump"
ENCRYPTED = ".dump.enc"
COUNTS = ".counts.json"
STAMP_FORMAT = "%Y%m%d-%H%M%S"
PART = ".part"
BACKUP_LOCK = ".backup.lock"
# 這裡管理的檔名：erpcrm-{戳記}.dump｜.dump.enc｜.counts.json（其他檔案一律不碰）
_NAME_RE = re.compile(r"^erpcrm-(\d{8}-\d{6})(\.dump|\.dump\.enc|\.counts\.json)$")
# 寫入中的暫存檔（被強制結束時留下的由下一次備份清掉）
_PART_RE = re.compile(r"^erpcrm-\d{8}-\d{6}(\.dump|\.dump\.enc|\.counts\.json)\.part$")
UNENCRYPTED_WARNING = (
    "每日備份沒有加密（APP__BACKUP__ENCRYPTION_KEY 未設定），備份檔是明文的公司資料；"
    "正式環境請設定加密金鑰"
)


class BackupError(Exception):
    """備份失敗（訊息不含密碼或資料內容）。"""


@contextmanager
def dir_lock(directory: Path, name: str, busy: str) -> Iterator[None]:
    """目錄裡的檔案鎖（不等待）：已經有人拿著時拋 BackupError(`busy`)。程序結束時自動釋放。"""
    fd = os.open(directory / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError(busy) from None
        yield
    finally:
        os.close(fd)


def sweep(directory: Path, pattern: re.Pattern[str]) -> list[str]:
    """刪掉目錄裡符合 `pattern` 的一般檔案（上一次被強制結束留下的暫存檔），回傳刪掉的檔名。"""
    removed: list[str] = []
    if not directory.is_dir():
        return removed
    for path in directory.iterdir():
        if pattern.fullmatch(path.name) and path.is_file() and not path.is_symlink():
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def sweep_parts(directory: Path) -> list[str]:
    return sweep(directory, _PART_RE)


def stamp_of(now: datetime) -> str:
    return now.astimezone(TAIPEI).strftime(STAMP_FORMAT)


def parse_stamp(stamp: str) -> datetime:
    return datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=TAIPEI)


def counts_file(directory: Path, stamp: str) -> Path:
    return directory / f"{PREFIX}{stamp}{COUNTS}"


def managed(directory: Path) -> dict[str, list[Path]]:
    """目錄裡這裡管理的檔案，依戳記分組（不存在的目錄是空的）。"""
    out: dict[str, list[Path]] = {}
    if not directory.is_dir():
        return out
    for path in directory.iterdir():
        match = _NAME_RE.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            out.setdefault(match.group(1), []).append(path)
    return out


def latest_backup(directory: Path) -> tuple[Path, Path] | None:
    """最新一份每日備份（備份檔, 旁檔）；備份檔或旁檔缺一的戳記略過。"""
    for stamp, paths in sorted(managed(directory).items(), reverse=True):
        names = {p.name: p for p in paths}
        counts = names.get(f"{PREFIX}{stamp}{COUNTS}")
        dump = names.get(f"{PREFIX}{stamp}{ENCRYPTED}") or names.get(f"{PREFIX}{stamp}{DUMP}")
        if dump is not None and counts is not None:
            return dump, counts
    return None


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())


def _part(path: Path) -> Path:
    return path.with_name(path.name + PART)


def _snapshot_dump(
    engine: Engine, settings: Settings, dump: Path, counts: Path, now: datetime
) -> None:
    """同一個快照：列數寫旁檔、`pg_dump --snapshot` 備份（匯出快照的交易要開著直到備份完成）。
    兩個都寫到 `.part`，由呼叫端改名。"""
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        with conn.begin():
            snapshot = conn.execute(text("SELECT pg_export_snapshot()")).scalar_one()
            with Session(bind=conn) as db:
                tables = verify.table_counts(db)
            body = {"taken_at": now.astimezone(TAIPEI).isoformat(), "tables": tables}
            _write_private(counts, json.dumps(body, ensure_ascii=False, sort_keys=True))
            pgtools.dump(settings, dump, snapshot=snapshot)
            os.chmod(dump, 0o600)
            _fsync(dump)


def _copy_monthly(root: Path, final: Path, counts: Path) -> Path:
    monthly = _private_dir(root / MONTHLY)
    sweep_parts(monthly)
    # 備份檔先、旁檔最後：每月目錄裡同樣只有完整的一份
    for path in (final, counts):
        target = monthly / path.name
        part = _part(target)
        shutil.copyfile(path, part)
        os.chmod(part, 0o600)
        _fsync(part)
        part.replace(target)
    crypto.fsync_dir(monthly)
    return monthly


def _prune_daily(directory: Path, keep: str, now: datetime, days: int) -> int:
    cutoff = now.astimezone(TAIPEI) - timedelta(days=days)
    removed = 0
    for stamp, paths in managed(directory).items():
        if stamp != keep and parse_stamp(stamp) < cutoff:
            for path in paths:
                path.unlink(missing_ok=True)
            removed += 1
    return removed


def _prune_monthly(directory: Path, keep: str, count: int) -> int:
    groups = managed(directory)
    stamps = sorted(groups, reverse=True)
    kept = set(stamps[:count]) | {keep}
    removed = 0
    for stamp in stamps:
        if stamp not in kept:
            for path in groups[stamp]:
                path.unlink(missing_ok=True)
            removed += 1
    return removed


def run_backup(settings: Settings, now: datetime) -> Path:
    """做一份每日備份，回傳備份檔（加密時是 `.dump.enc`）的路徑。"""
    config = settings.app.backup
    root = Path(config.dir)
    daily = _private_dir(root / DAILY)
    with dir_lock(daily, BACKUP_LOCK, "另一個備份正在進行，請稍後再執行"):
        stale = sweep_parts(daily)
        if stale:
            logger.warning("清除上一次沒有完成的備份暫存檔 {} 個", len(stale))
        return _run_locked(settings, root, daily, now)


def _run_locked(settings: Settings, root: Path, daily: Path, now: datetime) -> Path:
    stamp = stamp_of(now)
    plain = daily / f"{PREFIX}{stamp}{DUMP}"
    encrypted = daily / f"{PREFIX}{stamp}{ENCRYPTED}"
    counts = counts_file(daily, stamp)
    if plain.exists() or encrypted.exists():
        raise BackupError(f"同一秒已經有一份備份（{plain.name}），請稍後再執行")
    key = settings.app.backup.encryption_key
    if key is None and settings.app.mode == "production":
        logger.warning(UNENCRYPTED_WARNING)
    dump_part, counts_part = _part(plain), _part(counts)
    final = encrypted if key is not None else plain
    engine = make_engine(settings)
    try:
        _snapshot_dump(engine, settings, dump_part, counts_part, now)
        if key is not None:
            # 加密檔寫完並 fsync 之後才刪明文
            crypto.encrypt_file(dump_part, encrypted, key)
            dump_part.unlink()
        else:
            dump_part.replace(plain)
        # 旁檔最後改名：還原演練只認得旁檔也在的那一份
        counts_part.replace(counts)
        crypto.fsync_dir(daily)
    except BaseException:
        for path in (dump_part, counts_part, _part(encrypted), encrypted, plain, counts):
            path.unlink(missing_ok=True)
        raise
    finally:
        engine.dispose()

    if now.astimezone(TAIPEI).day == 1:
        monthly = _copy_monthly(root, final, counts)
        _prune_monthly(monthly, stamp, settings.app.backup.monthly_keep)
    removed = _prune_daily(daily, stamp, now, settings.app.backup.retention_days)
    logger.info("每日備份完成：{}（清除 {} 份過期備份）", final.name, removed)
    return final
