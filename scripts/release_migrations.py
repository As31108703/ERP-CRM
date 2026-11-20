"""已發行的 migration 不可修改（子專案 6 Task 16）。

用法（在 repo 根目錄）：
    python scripts/release_migrations.py check  [--dir backend/migrations]
    python scripts/release_migrations.py freeze [--dir backend/migrations] [--until VERSION]

- `check`：
  1. `RELEASED.sha256`（與 migration 同目錄，格式同 `sha256sum`：「雜湊  檔名」）列出的每個檔案
     都必須還在，內容的 SHA-256 不得改變；
  2. 每個 `v*` git tag 裡出現過的 migration 檔（`backend/migrations/*.sql`）也必須還在，內容與
     tag 裡的完全相同（不在 git repo 裡或沒有 tag 時略過這一項）。
  任何一項不符合時印出檔名並以結束碼 1 離開；全部通過時印出 OK。
- `freeze`：發行時執行，把目前的 migration（`--until` 時只到那個版本）加進清單；已列入的檔案
  內容若已改變則拒絕（結束碼 1），不會覆寫原本的雜湊。

已套用到客戶資料庫的 migration 一旦改動，客戶的結構就和新安裝的不一樣，之後的升級可能失敗或
悄悄跳過；要修正請新增一個 migration。尚未發行的（例如開發中子專案的）可以照常修改，發行時再
`freeze`。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DIR = REPO / "backend" / "migrations"
MANIFEST = "RELEASED.sha256"
# git tag 裡 migration 檔的位置（相對 repo 根目錄）
TAG_PREFIX = "backend/migrations/"
_MIGRATION_RE = re.compile(r"^(\d+)_.+\.sql$")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_manifest(directory: Path) -> dict[str, str]:
    """檔名 → 雜湊；清單不存在時是空的。"""
    path = directory / MANIFEST
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split(maxsplit=1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise SystemExit(f"{MANIFEST} 第 {number} 行格式不對（應為「雜湊  檔名」）")
        out[parts[1].strip().lstrip("*")] = parts[0]
    return out


def write_manifest(directory: Path, entries: dict[str, str]) -> None:
    lines = [f"{digest}  {name}\n" for name, digest in sorted(entries.items())]
    (directory / MANIFEST).write_text("".join(lines), encoding="utf-8")


def migrations(directory: Path) -> dict[str, int]:
    """檔名 → 版本號。"""
    out: dict[str, int] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_RE.match(path.name)
        if match:
            out[path.name] = int(match.group(1))
    return out


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=False)


def tagged_files() -> dict[str, dict[str, bytes]]:
    """每個 `v*` tag → {migration 檔名: 內容}；不是 git repo 或沒有 git 時是空的。"""
    try:
        listed = _git("tag", "--list", "v*")
    except OSError:
        return {}
    if listed.returncode != 0:
        return {}
    out: dict[str, dict[str, bytes]] = {}
    for tag in listed.stdout.decode().split():
        tree = _git("ls-tree", "--name-only", f"{tag}:{TAG_PREFIX}")
        if tree.returncode != 0:
            continue
        files: dict[str, bytes] = {}
        for name in tree.stdout.decode().split():
            if _MIGRATION_RE.match(name):
                blob = _git("show", f"{tag}:{TAG_PREFIX}{name}")
                if blob.returncode == 0:
                    files[name] = blob.stdout
        out[tag] = files
    return out


def problems(directory: Path) -> list[str]:
    """不符合的項目（每項含檔名）；全部通過時是空的。"""
    found: list[str] = []
    for name, digest in sorted(read_manifest(directory).items()):
        path = directory / name
        if not path.exists():
            found.append(f"{name}：已發行的 migration 被刪除")
        elif sha256(path.read_bytes()) != digest:
            found.append(f"{name}：已發行的 migration 內容被修改")
    for tag, files in sorted(tagged_files().items()):
        for name, content in sorted(files.items()):
            path = directory / name
            if not path.exists():
                found.append(f"{name}：發行版 {tag} 裡的 migration 被刪除")
            elif path.read_bytes() != content:
                found.append(f"{name}：與發行版 {tag} 裡的內容不同")
    return found


def check(directory: Path) -> int:
    found = problems(directory)
    for line in found:
        print(line)
    if found:
        print("已發行的 migration 不能修改或刪除；要修正請新增一個 migration。")
        return 1
    print("OK")
    return 0


def freeze(directory: Path, until: int | None) -> int:
    found = problems(directory)
    if found:
        for line in found:
            print(line)
        print("清單裡的檔案已經被改動，沒有更新清單")
        return 1
    entries = read_manifest(directory)
    added = 0
    for name, number in migrations(directory).items():
        if name in entries or (until is not None and number > until):
            continue
        entries[name] = sha256((directory / name).read_bytes())
        added += 1
    write_manifest(directory, entries)
    print(f"已加入 {added} 個 migration，清單共 {len(entries)} 個")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="已發行的 migration 不可修改")
    parser.add_argument("command", choices=("check", "freeze"))
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="migration 目錄")
    parser.add_argument("--until", type=int, default=None, help="freeze 只加到這個版本號")
    args = parser.parse_args(argv)
    if args.command == "check":
        return check(args.dir)
    return freeze(args.dir, args.until)


if __name__ == "__main__":
    sys.exit(main())
