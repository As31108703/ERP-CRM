"""自架版的安全升級（細部設計 §5.4.3）：`python -m src.cli upgrade [--yes]`。

依序：
1. 前置檢查：資料庫的模式標記與 `APP__MODE` 相符、目前的 goose 版本、這一版的發行日期
   （`version.RELEASE_DATE`）不晚於授權的可升級期限（`updates_until`，自架版）、備份目錄的
   剩餘空間至少是資料庫大小的 2 倍。不通過時結束碼 2，什麼都不做；
2. `pg_dump -Fc` 備份到 `APP__BACKUP__DIR`，檔名
   `erpcrm-{from_version}-to-{RELEASE}-{YYYYmmddHHMMSS}.dump`（台北時間）；
3. `pg_restore --list` 確認備份讀得出來，讀不出來就停止（結束碼 1，資料庫沒有變更）；
4. `goose up`（`-allow-missing`：編號較小、較晚合併的 migration 也補套）；
5. `verify.run_checks`，任何一項不通過都算失敗；
6. 寫一筆 `app_upgrade_log`（這張表由 migration 建立，第 4 步之前失敗時沒有紀錄可寫，那時
   資料庫也沒有變更）。

失敗（第 4、5 步）時印出用備份還原的指令（含備份檔的實際路徑）與「還原後執行
python -m src.cli upgrade --mark-restored」，結束碼 1；最後一筆紀錄是 `failed` 時正式模式拒絕
啟動（`check_startup`），`--mark-restored` 把它改成 `restored`。

輸出與紀錄不含資料庫密碼：子行程的連線參數走環境變數（`pgtools`）。
"""

import json
import re
import shlex
import shutil
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from src import version
from src.config.settings import Settings
from src.core import clock
from src.core.clock import TAIPEI
from src.core.db import make_engine
from src.modules.license import state as license_state
from src.modules.ops import pgtools, verify
from src.platform.instance import check_instance

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2

# 正式模式啟動時，最後一筆升級紀錄是 failed 就拒絕啟動
STARTUP_REFUSED = "上一次升級沒有完成，請照升級時印出的指令用備份還原，或聯絡支援並附上診斷包"
MARK_RESTORED = "python -m src.cli upgrade --mark-restored"
SELF_HOSTED_COMPOSE = "docker compose -f docker-compose.selfhosted.yaml"

# 檔名只留安全字元（發行版本來自建置參數）
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

_HAS_LOG = text("SELECT to_regclass('public.app_upgrade_log') IS NOT NULL")
_HAS_LICENSE = text("SELECT to_regclass('public.license_state') IS NOT NULL")
_LAST_STATUS = text("SELECT status FROM app_upgrade_log ORDER BY id DESC LIMIT 1")
_INSERT_LOG = text(
    "INSERT INTO app_upgrade_log (started_at, finished_at, from_version, to_version, release, "
    "backup_file, status, checks, message) VALUES (:started, :finished, :from_v, :to_v, "
    ":release, :backup, :status, CAST(:checks AS jsonb), :message)"
)
_LAST_ROW = text(
    "SELECT id, status, from_version, backup_file FROM app_upgrade_log ORDER BY id DESC LIMIT 1"
)
_MARK = text("UPDATE app_upgrade_log SET status = 'restored' WHERE id = :id AND status = 'failed'")
# public schema 裡 goose 版本表以外的表數（判斷是不是全新的空資料庫）
_OTHER_TABLES = text(
    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'goose_db_version'"
)
_COMPANY_TAX_ID = text(
    "SELECT tax_id FROM workspace WHERE tax_id IS NOT NULL AND archived_at IS NULL "
    "ORDER BY created_at LIMIT 1"
)

Out = Callable[[str], None]


class Refused(Exception):
    """前置檢查不通過（結束碼 2）。"""


def backup_name(from_version: int, release: str, at: datetime) -> str:
    stamp = at.astimezone(TAIPEI).strftime("%Y%m%d%H%M%S")
    return f"erpcrm-{from_version}-to-{_UNSAFE.sub('_', release)}-{stamp}.dump"


def _has_log(db: Session) -> bool:
    return bool(db.execute(_HAS_LOG).scalar_one())


def last_status(engine: Engine) -> str | None:
    """最後一筆升級紀錄的狀態；還沒有這張表或沒有紀錄時 None。"""
    with Session(engine) as db:
        if not _has_log(db):
            return None
        return db.execute(_LAST_STATUS).scalar()


def check_startup(engine: Engine, settings: Settings) -> None:
    """正式模式啟動時：最後一筆升級紀錄是 failed 就拒絕啟動（API 與背景工作程序）。"""
    if settings.app.mode != "production":
        return
    if last_status(engine) == "failed":
        raise RuntimeError(STARTUP_REFUSED)


def updates_until(db: Session, settings: Settings, now: datetime) -> date | None:
    """自架版授權的可升級期限；沒有有效授權（試用、沒有授權檔）或雲端版時 None。

    從 Task 15 之前的版本升級時還沒有 `license_state` 表，只看 `APP__LICENSE_FILE`。"""
    if settings.app.deployment != "self_hosted":
        return None
    if db.execute(_HAS_LICENSE).scalar_one():
        status = license_state.evaluate(db, settings, now)
    else:
        row = license_state.StateRow(company_tax_id=db.execute(_COMPANY_TAX_ID).scalar())
        status = license_state.status_of(settings, row, now)
    return status.payload.updates_until if status.payload is not None else None


def _precheck(
    engine: Engine, settings: Settings, now: datetime, out: Out
) -> tuple[int, Path | None]:
    """前置檢查；回傳 (目前的 goose 版本, 備份檔路徑)。不通過時拋 Refused。

    全新的資料庫（還沒有套用任何 migration，而且 public schema 除了 goose 的版本表以外沒有任何表，
    第一次安裝）沒有資料需要備份：備份檔路徑是 None，模式標記在套用 migration 之後才寫入。
    沒有版本紀錄卻已經有表（連錯資料庫、還原沒有完成）時拒絕，不會在上面建立結構。"""
    if version.RELEASE_DATE_INVALID:
        raise Refused(
            f"這個映像的發行日期設定不正確（{version.RELEASE_DATE_ENV}），無法比對授權的可升級期限；"
            "請聯絡我們取得正確的版本"
        )
    with Session(engine) as db:
        if verify.current_version(db) == 0:
            if int(db.execute(_OTHER_TABLES).scalar_one()) > 0:
                raise Refused(
                    "資料庫裡已經有資料表，卻沒有任何資料庫版本紀錄：可能連到了別的資料庫"
                    "（DATABASE__NAME），或還原沒有完成。為了安全，不會在這個資料庫上建立結構"
                )
            out(f"新安裝：建立資料庫結構（發行版本 {version.RELEASE}），沒有資料需要備份")
            return 0, None
    try:
        check_instance(engine, settings)
    except RuntimeError as exc:
        raise Refused(str(exc)) from None
    with Session(engine) as db:
        from_version = verify.current_version(db)
        size = pgtools.database_size(db)
        until = updates_until(db, settings, now)
    out(f"目前的資料庫版本：{from_version}；要升級到的發行版本：{version.RELEASE}")
    release_date = version.RELEASE_DATE
    if release_date is not None and until is not None and release_date > until:
        raise Refused(
            f"你的授權包含 {clock.slash_date(until)} 以前發行的版本，這一版發行於 "
            f"{clock.slash_date(release_date)}。請聯絡我們更新授權後再升級，或繼續使用目前的版本"
        )
    backup_dir = Path(settings.app.backup.dir)
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(backup_dir).free
    except OSError:
        raise Refused(f"無法使用備份目錄 {backup_dir}（APP__BACKUP__DIR）") from None
    if free < size * 2:
        raise Refused(
            f"備份目錄 {backup_dir} 的剩餘空間 {_mib(free)} MiB 不足，至少需要資料庫大小的 2 倍"
            f"（{_mib(size * 2)} MiB）"
        )
    return from_version, backup_dir / backup_name(from_version, version.RELEASE, now)


def _mib(size: int) -> int:
    return -(-size // (1024 * 1024))


def restore_instructions(settings: Settings, backup: Path) -> list[str]:
    """用備份還原的指令（含備份檔的實際路徑；不含密碼）。

    `--create` 讓 pg_restore 先刪除再重建整個資料庫：升級時新增的表不在備份裡，只用 `--clean`
    還原會留下它們，下一次升級套用同一批 migration 時會因為表已存在而失敗。`--exit-on-error`：
    還有連線而刪不掉資料庫時立刻停止，不會在升級後的資料庫上做一半的還原。每個值都以 shell
    的規則加上引號（路徑有空白也能直接複製執行）。"""
    db = settings.database
    lines = [
        f"請先停止後端與背景工作程序，再用升級前的備份還原資料庫 {db.name}（備份檔：{backup}）：",
        "  " + restore_command(settings, backup),
    ]
    if settings.app.deployment == "self_hosted":
        inner = shlex.join(
            [*_RESTORE_FLAGS, "-U", db.user, "-d", "postgres", f"/backups/{backup.name}"]
        )
        lines.append(
            f"  使用 docker-compose.selfhosted.yaml 時：{SELF_HOSTED_COMPOSE} stop backend-self "
            f"worker-self，再執行 {SELF_HOSTED_COMPOSE} exec db-self {inner}"
        )
    lines.append(f"還原後執行 {MARK_RESTORED}")
    return lines


_RESTORE_FLAGS = ("pg_restore", "--clean", "--if-exists", "--create", "--exit-on-error")


def restore_command(settings: Settings, backup: Path) -> str:
    """還原升級前備份的指令（不含密碼；連線到 postgres 維護資料庫，由 --create 重建原資料庫）。"""
    db = settings.database
    return shlex.join(
        [
            *_RESTORE_FLAGS,
            "-h",
            db.host,
            "-p",
            str(db.port),
            "-U",
            db.user,
            "-d",
            "postgres",
            str(backup),
        ]
    )


def _write_log(
    engine: Engine,
    *,
    started: datetime,
    from_version: int,
    backup: Path | None,
    status: str,
    checks: list[verify.CheckResult],
    message: str,
) -> bool:
    """寫一筆升級紀錄；表還不存在（migration 沒有套用到 Task 16）時回 False。"""
    with Session(engine) as db:
        if not _has_log(db):
            return False
        db.execute(
            _INSERT_LOG,
            {
                "started": started,
                "finished": clock.utcnow(),
                "from_v": from_version,
                "to_v": verify.current_version(db),
                "release": version.RELEASE,
                "backup": str(backup) if backup is not None else None,
                "status": status,
                "checks": json.dumps([c.as_dict() for c in checks]),
                "message": message,
            },
        )
        db.commit()
    return True


def run(settings: Settings, *, out: Out = print) -> int:
    """執行升級；回傳結束碼（成功 0、前置檢查拒絕 2、失敗 1）。"""
    engine = make_engine(settings)
    try:
        return _run(engine, settings, out)
    finally:
        engine.dispose()


def _run(engine: Engine, settings: Settings, out: Out) -> int:
    started = clock.utcnow()
    try:
        from_version, backup = _precheck(engine, settings, started, out)
    except Refused as exc:
        out(f"拒絕升級：{exc}")
        return EXIT_REFUSED
    except SQLAlchemyError:
        out("拒絕升級：無法連線到資料庫或讀取版本，請確認資料庫已啟動且設定正確")
        return EXIT_REFUSED

    if backup is not None:
        out(f"備份資料庫到 {backup} …")
        try:
            pgtools.dump(settings, backup)
        except pgtools.ToolError as exc:
            out(f"備份失敗，已停止升級，資料庫沒有變更：{exc.detail}")
            return EXIT_FAILED
        if not pgtools.restore_list_ok(backup):
            out(
                f"備份檔 {backup} 無法讀取，已停止升級，資料庫沒有變更。"
                "請確認磁碟空間與備份目錄後再試"
            )
            return EXIT_FAILED
        out("備份完成，已確認備份檔可以讀取")

    out("套用資料庫更新 …")
    checks: list[verify.CheckResult] = []
    try:
        pgtools.goose(settings, verify.MIGRATIONS_DIR, "up")
    except pgtools.ToolError as exc:
        reason = f"資料庫更新失敗：{exc.detail}"
    else:
        # 新安裝在這時才寫入模式標記（已有資料的資料庫在前置檢查已比對過）
        check_instance(engine, settings)
        with Session(engine) as db:
            checks = verify.run_checks(db)
        failed = [c for c in checks if not c.ok]
        reason = (
            "升級後的資料驗證沒有通過：" + "、".join(f"{c.code}（{c.count}）" for c in failed)
            if failed
            else ""
        )

    if not reason:
        _write_log(
            engine,
            started=started,
            from_version=from_version,
            backup=backup,
            status="ok",
            checks=checks,
            message="升級完成",
        )
        for check in checks:
            out(f"  {check.code}：通過")
        if backup is None:
            out("資料庫結構已建立。接著請建立老闆帳號與公司（python -m src.cli create-owner）")
        else:
            out(f"升級完成。升級前的備份保留在 {backup}")
        return EXIT_OK

    try:
        logged = _write_log(
            engine,
            started=started,
            from_version=from_version,
            backup=backup,
            status="failed",
            checks=checks,
            message=reason,
        )
    except SQLAlchemyError:
        logged = False
    if not logged:
        out(
            "（升級紀錄表還沒有建立或無法寫入，這次失敗沒有留下紀錄；資料庫還有尚未套用的更新，"
            "系統在完成升級或還原之前不會啟動）"
        )
    out(f"升級失敗。{reason}")
    if backup is None:
        out(
            "這是新安裝的資料庫，裡面還沒有資料：請聯絡支援並附上這段訊息；"
            f"確認可以繼續使用後執行 {MARK_RESTORED}"
        )
    else:
        for line in restore_instructions(settings, backup):
            out(line)
    return EXIT_FAILED


def mark_restored(settings: Settings, *, out: Out = print) -> int:
    """維運人員用備份還原後：把最後一筆 failed 的升級紀錄改成 restored。

    有備份的升級失敗後，真正的還原會把資料庫版本帶回那筆紀錄的 `from_version`（或更早）。目前
    版本仍比它新時表示還原沒有發生（例如還有連線而刪不掉資料庫），拒絕標記（結束碼 1），
    不讓系統在驗證沒有通過的狀態上啟動。新安裝失敗（沒有備份）時照常標記。"""
    engine = make_engine(settings)
    try:
        check_instance(engine, settings)
        with Session(engine) as db:
            row = db.execute(_LAST_ROW).one_or_none() if _has_log(db) else None
            if row is None or row.status != "failed":
                out("沒有需要標記的升級紀錄（最後一次升級不是失敗狀態），可以直接啟動")
                return EXIT_OK
            current = verify.current_version(db)
            if row.backup_file is not None and current > row.from_version:
                out(
                    f"資料庫仍是升級後的版本（{current}，升級前是 {row.from_version}），"
                    "看起來還沒有用備份還原。請先停止後端與背景工作程序，照升級時印出的指令還原後再標記"
                )
                return EXIT_FAILED
            db.execute(_MARK, {"id": row.id})
            db.commit()
    finally:
        engine.dispose()
    out("已標記為「已用備份還原」，可以重新啟動系統")
    return EXIT_OK
