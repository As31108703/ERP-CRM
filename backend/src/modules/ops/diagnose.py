"""去識別化的診斷包（子專案 6 Task 18）：`python -m src.cli diagnose --out PATH` 與自架版的
「產生診斷包」（`router.py`）。

`build_bundle(db, settings, now) -> (zip 位元組, [{name, summary}])`，zip 內：
- `version.json`：發行版本、映像的版本環境變數（`ERPCRM_RELEASE`、`ERPCRM_RELEASE_DATE`）、Python
  與 PostgreSQL 版本、資料庫的 goose 版本與程式附帶的最新 migration 版本；
- `settings.json`：只有白名單 `DIAGNOSTIC_SAFE_SETTINGS` 的設定（`SecretStr` 就算被列入也不輸出）；
- `tables.json`：每張表的列數與資料庫大小（沒有任何資料內容）；
- `checks.json`：資料驗證（`verify.run_checks`）與就緒檢查（`/api/ready`）的代碼、狀態與數字；
- `upgrade_log.json`：升級紀錄（備份只留檔名，說明經 `scrub_pii`）；
- `license.json`：授權狀態、方案、期限與授權編號（自架版；不含簽章、授權原文與被授權人名稱）；
- `logs/errors-*.jsonl`：最近 7 天的錯誤日誌（寫入時已遮蔽，這裡逐行再經 `scrub_pii`）。

第二個回傳值是給畫面預覽的檔案清單與每個檔案的摘要。所有檔案內容最後再遮蔽一次設定中的密鑰值
（`redact.settings_secrets`），即使有密鑰誤入也不會帶出。不含任何資料列、環境變數值（白名單以外）、
金鑰或權杖。
"""

import io
import json
import os
import platform
import re
import stat
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePath
from typing import Any

from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlmodel import Session

from src import version
from src.config.settings import Settings
from src.core import clock
from src.modules.license import state as license_state
from src.modules.ops import pgtools, ready, verify
from src.platform import redact

DIAGNOSTIC_SAFE_SETTINGS = (
    "app.mode",
    "app.deployment",
    "app.public_demo",
    "app.rate_limit_per_minute",
    "app.record_limit",
    "mail.backend",
    "mail.port",
    "database.port",
    "app.backup.retention_days",
)
IMAGE_ENV = (version.RELEASE_ENV, version.RELEASE_DATE_ENV)
LOG_DAYS = 7
# 每個日誌檔最多帶最後這麼多位元組，全部日誌合計上限（診斷包不會因日誌暴增而過大）
LOG_FILE_MAX_BYTES = 2 * 1024 * 1024
LOG_TOTAL_MAX_BYTES = 8 * 1024 * 1024
UPGRADE_LOG_LIMIT = 20
_LOG_NAME_RE = re.compile(r"^errors-[a-z]+-(\d{4}-\d{2}-\d{2})\.jsonl$")
_HAS_UPGRADE_LOG = text("SELECT to_regclass('public.app_upgrade_log') IS NOT NULL")
_UPGRADE_LOG = text(
    "SELECT id, started_at, finished_at, from_version, to_version, release, backup_file, status, "
    "checks, message FROM app_upgrade_log ORDER BY id DESC LIMIT :n"
)
_MISSING = object()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def _dotted(settings: Settings, key: str) -> Any:
    value: Any = settings
    for part in key.split("."):
        value = getattr(value, part, _MISSING)
        if value is _MISSING:
            return _MISSING
    return value


def safe_settings(settings: Settings) -> dict[str, Any]:
    """白名單內、不是密鑰的設定值。"""
    out: dict[str, Any] = {}
    for key in DIAGNOSTIC_SAFE_SETTINGS:
        value = _dotted(settings, key)
        if value is _MISSING or isinstance(value, SecretStr | bytes):
            continue
        if value is not None and not isinstance(value, str | int | float | bool):
            continue
        out[key] = value
    return out


def _version(db: Session) -> dict[str, Any]:
    files = verify.migration_files()
    return {
        "release": version.RELEASE,
        "release_date": version.RELEASE_DATE.isoformat() if version.RELEASE_DATE else None,
        "image_env": {name: os.environ.get(name) for name in IMAGE_ENV},
        "python": platform.python_version(),
        "postgresql": db.execute(text("SHOW server_version")).scalar_one(),
        "goose_version": verify.current_version(db),
        "latest_migration": max(files) if files else None,
    }


def _tables(db: Session) -> dict[str, Any]:
    return {"database_size_bytes": pgtools.database_size(db), "tables": verify.table_counts(db)}


def _checks(db: Session, settings: Settings, now: datetime) -> dict[str, Any]:
    bind = db.get_bind()
    engine = bind if isinstance(bind, Engine) else bind.engine
    return {
        "verify": [r.as_dict() for r in verify.run_checks(db)],
        "ready": [c.out() for c in ready.run_checks(engine, settings, now)],
    }


def _upgrade_log(db: Session) -> list[dict[str, Any]]:
    if not db.execute(_HAS_UPGRADE_LOG).scalar_one():
        return []
    out = []
    for row in db.execute(_UPGRADE_LOG, {"n": UPGRADE_LOG_LIMIT}).mappings():
        item = dict(row)
        item["backup_file"] = PurePath(item["backup_file"]).name if item["backup_file"] else None
        item["message"] = redact.scrub_pii(item["message"]) if item["message"] else None
        for key in ("started_at", "finished_at"):
            item[key] = clock.iso(item[key]) if item[key] is not None else None
        out.append(item)
    return out


def _license(db: Session, settings: Settings, now: datetime) -> dict[str, Any]:
    if settings.app.deployment != "self_hosted":
        return {"deployment": settings.app.deployment, "state": None}
    status = license_state.evaluate(db, settings, now)
    payload = status.payload
    return {
        "deployment": settings.app.deployment,
        "state": status.state,
        "read_only": status.read_only,
        "days_left": status.days_left,
        "clock_skew": status.clock_skew,
        "license_id": payload.license_id if payload else None,
        "plan": payload.plan if payload else None,
        "seats": payload.seats if payload else None,
        "record_limit": payload.record_limit if payload else None,
        "modules": list(payload.modules) if payload else None,
        "issued_at": clock.iso(payload.issued_at) if payload else None,
        "expires_at": payload.expires_at.isoformat() if payload else None,
        "updates_until": payload.updates_until.isoformat() if payload else None,
    }


def _read_tail(path: Path, limit: int) -> bytes | None:
    """一般檔案（不跟隨符號連結）最後 `limit` 位元組；符號連結或不是一般檔案時 None。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > limit:
            fh.seek(info.st_size - limit)
            fh.readline()  # 丟掉被切開的第一行
        return fh.read(limit)


def _log_files(settings: Settings, now: datetime) -> list[tuple[str, str, int]]:
    """最近 7 天（UTC 日期）的錯誤日誌：[(zip 內的名稱, 逐行遮蔽後的內容, 行數)]。"""
    if not settings.app.log_dir:
        return []
    directory = Path(settings.app.log_dir)
    if not directory.is_dir():
        return []
    oldest = now.astimezone(UTC).date() - timedelta(days=LOG_DAYS - 1)
    candidates: list[tuple[date, str, Path]] = []
    for path in directory.iterdir():
        match = _LOG_NAME_RE.fullmatch(path.name)
        if not match:
            continue
        try:
            day = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if day >= oldest:
            candidates.append((day, path.name, path))
    out: list[tuple[str, str, int]] = []
    budget = LOG_TOTAL_MAX_BYTES
    # 新的在前，合計超過上限時捨棄較舊的
    for _day, name, path in sorted(candidates, reverse=True):
        if budget <= 0:
            break
        raw = _read_tail(path, min(LOG_FILE_MAX_BYTES, budget))
        if raw is None:
            continue
        budget -= len(raw)
        lines = [
            redact.scrub_pii(line)
            for line in raw.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        out.append((f"logs/{name}", "\n".join(lines) + ("\n" if lines else ""), len(lines)))
    return sorted(out)


def _section(db: Session, build: Callable[[], Any]) -> tuple[Any, str | None]:
    """一個檔案的內容；查詢出錯（例如升級失敗、資料庫結構不完整）時只記例外類型，其他檔案照常
    產生（每一段在自己的 savepoint，出錯不影響同一個交易的其他查詢）。"""
    try:
        with db.begin_nested():
            return build(), None
    except Exception as exc:
        return {"error": type(exc).__name__}, type(exc).__name__


def _failed(error: str) -> str:
    return f"讀取失敗（{error}），其他檔案照常產生"


def _checks_summary(checks: dict[str, Any]) -> str:
    passed = sum(1 for c in checks["verify"] if c["ok"])
    overall = ready.overall(
        [ready.Check(c["code"], c["status"], c["value"]) for c in checks["ready"]]
    )
    return f"資料驗證 {passed}/{len(checks['verify'])} 項通過；就緒檢查 {overall}"


def build_bundle(db: Session, settings: Settings, now: datetime) -> tuple[bytes, list[dict]]:
    """產生診斷包：(zip 位元組, 給畫面預覽的 [{name, summary}])。"""
    sections: list[tuple[str, Callable[[], Any], Callable[[Any], str]]] = [
        (
            "version.json",
            lambda: _version(db),
            lambda v: (
                f"版本 {v['release']}、Python {v['python']}、PostgreSQL {v['postgresql']}、"
                f"資料庫版本 {v['goose_version']}"
            ),
        ),
        (
            "settings.json",
            lambda: safe_settings(settings),
            lambda v: f"{len(v)} 項非機密設定（模式、部署方式、寄信方式等），不含密碼與金鑰",
        ),
        (
            "tables.json",
            lambda: _tables(db),
            lambda v: f"{len(v['tables'])} 張資料表的列數與資料庫大小，不含任何資料內容",
        ),
        ("checks.json", lambda: _checks(db, settings, now), _checks_summary),
        ("upgrade_log.json", lambda: _upgrade_log(db), lambda v: f"最近 {len(v)} 筆升級紀錄"),
        (
            "license.json",
            lambda: _license(db, settings, now),
            lambda v: f"授權狀態 {v['state']}" if v["state"] else "雲端版，沒有授權檔",
        ),
    ]
    files: list[tuple[str, str, str]] = []
    for name, build, summarize in sections:
        value, error = _section(db, build)
        files.append((name, _json(value), _failed(error) if error else summarize(value)))
    files += [
        (name, content, f"{count} 行錯誤日誌（已遮蔽個資）")
        for name, content, count in _log_files(settings, now)
    ]

    secrets = redact.settings_secrets(settings)
    stamp = now.astimezone(clock.TAIPEI).timetuple()[:6]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content, _summary in files:
            info = zipfile.ZipInfo(name, date_time=stamp)  # type: ignore[arg-type]
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, redact.redact(content, secrets))
    preview = [{"name": name, "summary": summary} for name, _content, summary in files]
    return buffer.getvalue(), preview


def bundle_name(now: datetime) -> str:
    return f"erpcrm-diagnostics-{now.astimezone(clock.TAIPEI).strftime('%Y%m%d-%H%M%S')}.zip"
