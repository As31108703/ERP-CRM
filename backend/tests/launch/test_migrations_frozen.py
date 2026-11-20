"""已發行的 migration 不可修改（子專案 6 Task 16，`scripts/release_migrations.py`）。

`backend/migrations/RELEASED.sha256` 目前列到 20261104000412（子專案 6 之前已發行的版本，
preflight R-37）；子專案 6 的 migration 在發行時 `freeze`。
"""

import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "release_migrations.py"
MIGRATIONS = REPO / "backend" / "migrations"


def _run(*args: str) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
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
