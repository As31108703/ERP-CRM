"""PostgreSQL 用戶端工具（`pg_dump`、`pg_restore`）與 goose 的包裝。

連線參數一律以 libpq 的環境變數（`PGHOST`、`PGPORT`、`PGUSER`、`PGPASSWORD`、`PGDATABASE`）
交給子行程：密碼不出現在命令列（行程列表看得到）也不出現在日誌。goose 的連線字串同樣不帶密碼，
由驅動程式（pgx）從 `PGPASSWORD` 讀取。

映像安裝 PGDG 的 `postgresql-client-16`（preflight R-33）：`pg_dump` 15 無法備份 16 的伺服器。
"""

import os
import re
import subprocess
from pathlib import Path

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.platform import redact

# `pg_restore --list` 讀得出來、而且至少這麼大，才算是可用的備份檔
MIN_DUMP_BYTES = 1024
# 錯誤訊息只留最後幾行（工具的錯誤輸出不含密碼，但可能很長）
_TAIL_LINES = 5


class ToolError(Exception):
    """外部工具失敗；`detail` 是工具錯誤輸出的最後幾行（不含密碼）。"""

    def __init__(self, tool: str, detail: str) -> None:
        super().__init__(f"{tool} 執行失敗")
        self.tool = tool
        self.detail = detail


# 工具錯誤輸出裡可能帶資料列內容的行（`DETAIL: Failing row contains (…)`、`Key (…)=(…)` 等）
_DATA_LINE_PREFIXES = ("DETAIL:", "CONTEXT:", "HINT:", "QUERY:", "LINE ", "COMMAND WAS:")


def _data_line(line: str) -> bool:
    # 工具會在行首加上自己的名稱（`pg_restore: detail: …`）
    bare = re.sub(r"^(pg_restore|pg_dump|psql):\s*", "", line.strip(), flags=re.IGNORECASE)
    return bare.upper().startswith(_DATA_LINE_PREFIXES)


# 引號裡的值（`invalid input syntax for type integer: "王小明"`）：任何一行都遮蔽。
# 值裡可能有換行或引號，所以一行裡某種引號是奇數個時，從第一個引號遮到行尾，
# 並把下一行到對應引號為止也遮掉（寧可多遮）
_MASKED = '"…"'
_HOLE = "\x00"


def _mask_quote(lines: list[str], quote: str) -> list[str]:
    pair = re.compile(f"{quote}[^{quote}]*{quote}")
    out: list[str] = []
    still_open = False
    for line in lines:
        if still_open:
            end = line.find(quote)
            if end < 0:
                out.append(_HOLE)
                continue
            line = _HOLE + line[end + 1 :]
            still_open = False
        if line.count(quote) % 2:
            line = pair.sub(_HOLE, line[: line.index(quote)]) + _HOLE
            still_open = True
        else:
            line = pair.sub(_HOLE, line)
        out.append(line)
    return out


def _mask_quoted(detail: str) -> list[str]:
    """遮蔽引號內容（COPY 的型別錯誤、警告都可能帶出欄位值），回傳逐行結果。"""
    lines = detail.replace(_HOLE, "").splitlines()
    lines = _mask_quote(_mask_quote(lines, '"'), "'")
    return [line.replace(_HOLE, _MASKED) for line in lines]


def safe_message(exc: "ToolError", settings: Settings) -> str:
    """給紀錄與畫面的工具錯誤：遮蔽引號裡的值、去掉可能帶資料內容的行，再經
    `scrub_pii` 與密鑰遮蔽。"""
    lines = [line for line in _mask_quoted(exc.detail) if not _data_line(line)]
    text_value = f"{exc.tool} 執行失敗：" + " / ".join(
        line.strip() for line in lines if line.strip()
    )
    return redact.scrub_pii(redact.redact(text_value, redact.settings_secrets(settings)))


def pg_env(settings: Settings, database: str | None = None) -> dict[str, str]:
    """子行程的環境變數：目前的環境加上 libpq 的連線參數。"""
    db = settings.database
    env = dict(os.environ)
    env.update(
        {
            "PGHOST": db.host,
            "PGPORT": str(db.port),
            "PGUSER": db.user,
            "PGPASSWORD": db.password,
            "PGDATABASE": database or db.name,
        }
    )
    # 連不上資料庫時 10 秒內失敗，不會一直卡住（可以用環境變數覆寫）
    env.setdefault("PGCONNECT_TIMEOUT", "10")
    return env


def _quote(value: str) -> str:
    """libpq key=value 的值：單引號包起來，值裡的反斜線與單引號以反斜線跳脫。"""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def goose_dsn(settings: Settings) -> str:
    """給 goose 的連線字串，不含密碼（密碼由 `PGPASSWORD` 提供）。"""
    db = settings.database
    return (
        f"host={_quote(db.host)} port={_quote(str(db.port))} "
        f"user={_quote(db.user)} dbname={_quote(db.name)}"
    )


def _tail(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    lines = [line for line in (output or "").splitlines() if line.strip()]
    return "\n".join(lines[-_TAIL_LINES:])


def _run(tool: str, argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise ToolError(tool, f"找不到或無法執行 {tool}（{exc.strerror}）") from None
    if result.returncode != 0:
        raise ToolError(tool, _tail(result.stderr) or _tail(result.stdout))
    return result


def dump(settings: Settings, path: Path, *, snapshot: str | None = None) -> None:
    """`pg_dump -Fc` 整個資料庫到 `path`；失敗時刪掉寫了一半的檔案並拋 ToolError。"""
    argv = ["pg_dump", "--format=custom", "--file", str(path)]
    if snapshot:
        argv.append(f"--snapshot={snapshot}")
    try:
        _run("pg_dump", argv, pg_env(settings))
    except ToolError:
        path.unlink(missing_ok=True)
        raise


def restore_list_ok(path: Path) -> bool:
    """備份檔讀得出目錄（`pg_restore --list` 結束碼 0）而且至少 1 KiB。"""
    try:
        if path.stat().st_size < MIN_DUMP_BYTES:
            return False
    except OSError:
        return False
    try:
        result = subprocess.run(
            ["pg_restore", "--list", str(path)], capture_output=True, text=True, check=False
        )
    except OSError:
        return False
    return result.returncode == 0


def restore(settings: Settings, path: Path, database: str) -> None:
    """把備份還原到 `database`（`pg_restore --clean --if-exists --no-owner`）。
    那個資料庫要先存在。"""
    argv = [
        "pg_restore",
        "--clean",
        "--if-exists",
        "--no-owner",
        "--exit-on-error",
        "--dbname",
        database,
        str(path),
    ]
    _run("pg_restore", argv, pg_env(settings, database))


def database_size(db: Session) -> int:
    """目前資料庫的大小（位元組）。"""
    return int(db.execute(text("SELECT pg_database_size(current_database())")).scalar_one())


def goose(settings: Settings, migrations_dir: Path, *command: str) -> str:
    """執行 goose（允許補套較舊、還沒套用的 migration：`-allow-missing`），回傳輸出。"""
    argv = [
        "goose",
        "-dir",
        str(migrations_dir),
        "-allow-missing",
        "postgres",
        goose_dsn(settings),
        *command,
    ]
    result = _run("goose", argv, pg_env(settings))
    return (result.stdout or "") + (result.stderr or "")
