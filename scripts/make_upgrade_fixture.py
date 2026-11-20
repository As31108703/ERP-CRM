"""產生自架版升級測試的基準資料庫夾具（子專案 6 Task 16，preflight R-37）。

用法（在 backend 目錄，用後端的虛擬環境執行；需要主機上的 goose、pg_dump 16 與 git）：
    uv run python ../scripts/make_upgrade_fixture.py --until 20261104000500

舊版本的資料必須由舊程式產生：
1. 在暫存目錄以 `git worktree add --detach` 取出 `--commit`（預設 c825481，子專案 6 開始前的
   dev，最後一個 migration 是 20261104000412）；
2. 在 `erpcrm_test_sp6_t16_fixture`（`--database-url`，名稱必須以 `_fixture` 結尾）以那個版本的
   goose migration 套用到 `--until`；
3. 以那個版本的程式與測試輔助（`tests.erp.accounting.helpers.AccUser`）建立範例資料：自架版
   一家公司、商品、進貨、出貨（入帳讀取方產生傳票）與一張手動傳票；
4. `pg_dump --format=plain --no-owner --no-privileges` 輸出兩個純文字檔到
   `backend/tests/launch/upgrade_fixtures/`：
   - `baseline-{until}-schema.sql`：只有結構；
   - `baseline-{until}-sample.sql`：結構加範例資料（升級測試以 psql 還原這一份）；
5. DROP 夾具資料庫並移除暫存的 worktree。

只會建立與刪除夾具資料庫，不碰其他資料庫。夾具裡的帳號密碼與金鑰都是測試用的假值。

注意：舊版程式是以「目前」後端虛擬環境的直譯器與套件執行（不是舊 commit 的 uv.lock）。
c825481 到現在只新增過套件、沒有移除或降版，所以可以執行；之後若有套件被移除或大改版，要改用
舊版 worktree 自己的 `uv run --frozen` 產生。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

REPO = Path(__file__).resolve().parent.parent
OUT_DIR = REPO / "backend" / "tests" / "launch" / "upgrade_fixtures"
DEFAULT_COMMIT = "c825481"
DEFAULT_URL = "postgresql://erpcrm:erpcrm@localhost:5437/erpcrm_test_sp6_t16_fixture"

# 在舊版本的 backend 目錄執行（匯入的 src 與 tests 都是舊程式）
SAMPLE = r"""
import os
from urllib.parse import unquote, urlsplit

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine

from src.app import create_app
from src.config.settings import AppConfig, DatabaseConfig, MailConfig, Settings
from tests.erp.accounting.helpers import AccUser, consume_all

url = os.environ["FIXTURE_DATABASE_URL"]
parts = urlsplit(url)
settings = Settings(
    app=AppConfig(
        mode="production",
        deployment="self_hosted",
        secret_key=SecretStr("upgrade-fixture-not-a-real-secret-key"),
        allowed_origins=[],
    ),
    mail=MailConfig(backend="disabled"),
    database=DatabaseConfig(
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        name=parts.path.lstrip("/"),
    ),
)
engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
app = create_app(settings)
# 進入 lifespan：寫入資料庫的模式標記（production）
with TestClient(app, base_url="http://testserver"):
    owner = AccUser(app, engine, "owner@example.com")
    owner.books()
    tea = owner.item("茉莉綠茶", sale_price_minor=10000)
    cookie = owner.item("手工餅乾", sale_price_minor=8000)
    warehouse = owner.main_warehouse()
    owner.stock(tea, warehouse, "200")
    owner.stock(cookie, warehouse, "50")
    customer = owner.create_customer("好客商行")
    order = owner.confirmed_order(
        customer, [{"item_id": tea, "qty": "12"}, {"item_id": cookie, "qty": "3"}]
    )
    owner.ship(order)
    consume_all(engine, settings)
    owner.post_voucher("2026-11-05", [("6115", 300, 0), ("cash", 0, 300)], "文具")
engine.dispose()
print("範例資料已建立")
"""


def _admin_url(url: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path="/postgres"))


def _pg_env(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    env = dict(os.environ)
    env.update(
        {
            "PGHOST": parts.hostname or "localhost",
            "PGPORT": str(parts.port or 5432),
            "PGUSER": unquote(parts.username or ""),
            "PGPASSWORD": unquote(parts.password or ""),
            "PGDATABASE": parts.path.lstrip("/"),
        }
    )
    return env


def _psql_admin(url: str, sql: str) -> None:
    env = _pg_env(url) | {"PGDATABASE": "postgres"}
    subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "-q", "-c", sql], env=env, check=True)


def _goose_dsn(url: str) -> str:
    parts = urlsplit(url)
    return (
        f"host={parts.hostname or 'localhost'} port={parts.port or 5432} "
        f"user={unquote(parts.username or '')} dbname={parts.path.lstrip('/')}"
    )


# pg_dump 16.10 起在純文字輸出加上 `\restrict <隨機值>`／`\unrestrict <隨機值>`；
# 每次產生都不一樣，去掉這兩行讓夾具可重現（還原時不需要）
_RESTRICT = re.compile(r"^\\(un)?restrict .*\n", re.MULTILINE)


def _dump(url: str, path: Path, *extra: str) -> None:
    result = subprocess.run(
        ["pg_dump", "--format=plain", "--no-owner", "--no-privileges", *extra],
        env=_pg_env(url),
        check=True,
        capture_output=True,
        text=True,
    )
    path.write_text(_RESTRICT.sub("", result.stdout), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="產生自架版升級測試的基準資料庫夾具")
    parser.add_argument("--until", type=int, default=20261104000500)
    parser.add_argument("--commit", default=DEFAULT_COMMIT)
    parser.add_argument("--database-url", default=DEFAULT_URL)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)

    name = urlsplit(args.database_url).path.lstrip("/")
    if not re.fullmatch(r"[a-z0-9_]+_fixture", name):
        print("夾具資料庫的名稱必須以 _fixture 結尾（會被刪除重建）", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="erpcrm-fixture-") as tmp:
        worktree = Path(tmp) / "old"
        subprocess.run(
            ["git", "-C", str(REPO), "worktree", "add", "--detach", str(worktree), args.commit],
            check=True,
            capture_output=True,
        )
        backend = worktree / "backend"
        try:
            _psql_admin(args.database_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            _psql_admin(args.database_url, f'CREATE DATABASE "{name}"')
            try:
                subprocess.run(
                    [
                        "goose",
                        "-dir",
                        str(backend / "migrations"),
                        "postgres",
                        _goose_dsn(args.database_url),
                        "up-to",
                        str(args.until),
                    ],
                    env=_pg_env(args.database_url),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    [sys.executable, "-c", SAMPLE],
                    cwd=backend,
                    env=os.environ
                    | {"PYTHONPATH": str(backend), "FIXTURE_DATABASE_URL": args.database_url},
                    check=True,
                )
                args.out_dir.mkdir(parents=True, exist_ok=True)
                prefix = f"baseline-{args.until}"
                _dump(args.database_url, args.out_dir / f"{prefix}-schema.sql", "--schema-only")
                _dump(args.database_url, args.out_dir / f"{prefix}-sample.sql")
            finally:
                _psql_admin(args.database_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            subprocess.run(
                ["git", "-C", str(REPO), "worktree", "remove", "--force", str(worktree)],
                check=False,
                capture_output=True,
            )
    print(f"已產生 {args.out_dir}/baseline-{args.until}-schema.sql 與 -sample.sql")
    return 0


if __name__ == "__main__":
    sys.exit(main())
