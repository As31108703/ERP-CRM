"""已發行的 migration 不可修改（子專案 6 Task 16，`scripts/release_migrations.py`）。

`backend/migrations/RELEASED.sha256` 目前列到 20261104000412（子專案 6 之前已發行的版本，
preflight R-37）；子專案 6 的 migration 在發行時 `freeze`。
"""

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "release_migrations.py"
MIGRATIONS = REPO / "backend" / "migrations"
# `RELEASED.sha256` 本身的雜湊：只在發行時（`freeze` 之後）刻意更新。改了已發行的 migration
# 又同時改清單（或刪掉清單的一行），`check` 會通過，但這裡會失敗
RELEASED_MANIFEST_SHA256 = "1e4997e2b985bc95faad8d7e2617e6edb9baa61590549df65afbeaa4447a8d1e"
# 子專案 6 之前最後一次發行的 dev（preflight R-37）
RELEASED_COMMIT = "c825481"


def _run(*args: str, cwd: Path | None = None) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False, cwd=cwd
    )
    return result.returncode, result.stdout + result.stderr


def _listed() -> list[str]:
    lines = (MIGRATIONS / "RELEASED.sha256").read_text(encoding="utf-8").splitlines()
    return [line.split(maxsplit=1)[1] for line in lines if line.strip()]


def test_released_manifest_matches(tmp_path: Path) -> None:
    code, out = _run("check")
    assert code == 0, out
    listed = _listed()
    # 子專案 6 之前已發行的都在清單裡，子專案 6 的還沒有
    assert "20261104000412_channel_fairness.sql" in listed
    assert not any(name >= "20261104000501" for name in listed)

    # 改動一個已列入的檔案
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, copy)
    target = copy / listed[3]
    target.write_text(target.read_text(encoding="utf-8") + "\n-- 改動\n", encoding="utf-8")
    code, out = _run("check", "--dir", str(copy))
    assert code == 1
    assert listed[3] in out and "內容被修改" in out

    # 刪除一個已列入的檔案
    shutil.copy(MIGRATIONS / listed[3], target)
    (copy / listed[5]).unlink()
    code, out = _run("check", "--dir", str(copy))
    assert code == 1
    assert listed[5] in out and "被刪除" in out

    # 尚未發行的可以修改
    shutil.copy(MIGRATIONS / listed[5], copy / listed[5])
    unreleased = sorted(p.name for p in copy.glob("2026110400051*.sql"))[0]
    (copy / unreleased).write_text("-- 開發中\n", encoding="utf-8")
    code, out = _run("check", "--dir", str(copy))
    assert code == 0, out


def test_freeze_adds_new_and_refuses_changed(tmp_path: Path) -> None:
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, copy)
    before = (copy / "RELEASED.sha256").read_text(encoding="utf-8")
    code, out = _run("freeze", "--dir", str(copy), "--until", "20261104000501")
    assert code == 0, out
    after = (copy / "RELEASED.sha256").read_text(encoding="utf-8")
    added = set(after.splitlines()) - set(before.splitlines())
    assert [line.split()[1] for line in added] == ["20261104000501_limits.sql"]
    # 已列入的檔案被改過時不更新清單
    target = copy / "20261104000501_limits.sql"
    target.write_text("-- 改動\n", encoding="utf-8")
    code, out = _run("freeze", "--dir", str(copy))
    assert code == 1 and "20261104000501_limits.sql" in out
    assert (copy / "RELEASED.sha256").read_text(encoding="utf-8") == after


def test_manifest_itself_is_pinned() -> None:
    digest = hashlib.sha256((MIGRATIONS / "RELEASED.sha256").read_bytes()).hexdigest()
    assert digest == RELEASED_MANIFEST_SHA256, (
        "RELEASED.sha256 被改動了：已發行的 migration 不能修改；發行時 freeze 之後才刻意更新這個值"
    )


def test_manifest_matches_released_commit() -> None:
    """清單的每一行都等於 c825481 裡那個檔案的雜湊（沒有那個 commit 的淺層 clone 時略過）。"""
    if subprocess.run(
        ["git", "-C", str(REPO), "cat-file", "-e", f"{RELEASED_COMMIT}^{{commit}}"],
        capture_output=True,
        check=False,
    ).returncode:
        pytest.skip(f"沒有 {RELEASED_COMMIT}")
    for line in (MIGRATIONS / "RELEASED.sha256").read_text(encoding="utf-8").splitlines():
        digest, name = line.split(maxsplit=1)
        blob = subprocess.run(
            ["git", "-C", str(REPO), "show", f"{RELEASED_COMMIT}:backend/migrations/{name}"],
            capture_output=True,
            check=True,
        ).stdout
        assert hashlib.sha256(blob).hexdigest() == digest, name


def test_tagged_release_files_checked(tmp_path: Path) -> None:
    """`v*` tag 裡的 migration 不能修改或刪除（在暫存的 git repo 裡建立 tag）。"""
    repo = tmp_path / "repo"
    migrations = repo / "backend" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "20990101000001_a.sql").write_text("-- a\n", encoding="utf-8")
    (migrations / "20990101000002_b.sql").write_text("-- b\n", encoding="utf-8")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "release")
    git("tag", "v0.0.1")
    code, out = _run("check", "--dir", str(migrations), "--repo", str(repo))
    assert code == 0, out
    (migrations / "20990101000001_a.sql").write_text("-- changed\n", encoding="utf-8")
    (migrations / "20990101000002_b.sql").unlink()
    code, out = _run("check", "--dir", str(migrations), "--repo", str(repo))
    assert code == 1
    assert "20990101000001_a.sql：與發行版 v0.0.1 裡的內容不同" in out
    assert "20990101000002_b.sql：發行版 v0.0.1 裡的 migration 被刪除" in out
