"""資料驗證（子專案 6 §5.4.3 ⑤；升級後與 `python -m src.cli verify` 執行）。

`run_checks` 只回代碼、是否通過與計數，不含商品、傳票或資料表的名稱（結果會寫進
`app_upgrade_log.checks` 與診斷包）：

- `inventory_balance_mismatch`：庫存餘額表（`inv_balance`）與異動（`inv_move`）合計不一致的
  商品數（以公司＋商品計，同一商品多個倉庫只算一次）；
- `voucher_unbalanced`：已過帳的傳票借貸合計不相等（或沒有分錄）的張數；
- `audit_trigger_missing`：稽核紀錄表（名稱以 `audit_log` 結尾，即 `audit_log`、
  `platform_audit_log`）應有的 trigger 不存在的數目；
- `append_only_trigger_missing`：其餘「只能新增／拒絕刪除」的 trigger（Task 10 改寫為支援期滿
  刪除的那些）不存在的數目；
- `migrations_pending`：`migrations/` 裡還沒套用的 migration 數（含編號比已套用的還小、晚合併
  進來的，`goose -allow-missing` 會補套）。

應有的 trigger 不另外維護清單：直接解析「已套用的 migration」的 Up 區段裡的 `CREATE TRIGGER`
（扣掉 Up 區段裡的 `DROP TRIGGER`），與 `pg_trigger` 比對。之後新增的 migration 建立的 trigger
自動納入。
"""

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.inventory import consistency

MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"

INVENTORY = "inventory_balance_mismatch"
VOUCHER = "voucher_unbalanced"
AUDIT_TRIGGER = "audit_trigger_missing"
APPEND_ONLY_TRIGGER = "append_only_trigger_missing"
PENDING = "migrations_pending"
CODES = (INVENTORY, VOUCHER, AUDIT_TRIGGER, APPEND_ONLY_TRIGGER, PENDING)

_MIGRATION_RE = re.compile(r"^(\d+)_.+\.sql$")
_DOWN_RE = re.compile(r"^\s*--\s*\+goose\s+Down\b", re.IGNORECASE | re.MULTILINE)
_CREATE_TRIGGER_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+(\w+)\s+.*?\bON\s+"
    r"(?:\w+\.)?(\w+)",
    re.IGNORECASE | re.DOTALL,
)
_DROP_TRIGGER_RE = re.compile(
    r"\bDROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?(\w+)\s+ON\s+(?:\w+\.)?(\w+)", re.IGNORECASE
)
_LINE_COMMENT_RE = re.compile(r"--[^\n]*")

_UNBALANCED = text(
    "SELECT count(*) FROM acc_voucher v "
    "LEFT JOIN (SELECT company_id, voucher_id, sum(debit) AS d, sum(credit) AS c, count(*) AS n "
    "  FROM acc_voucher_line GROUP BY company_id, voucher_id) l "
    "  ON l.company_id = v.company_id AND l.voucher_id = v.id "
    "WHERE v.status = 'posted' AND (l.n IS NULL OR l.d <> l.c)"
)
_TRIGGERS = text(
    "SELECT t.tgname, c.relname FROM pg_trigger t "
    "JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE NOT t.tgisinternal AND n.nspname = 'public'"
)
_HAS_GOOSE = text("SELECT to_regclass('public.goose_db_version')")
_APPLIED = text(
    "SELECT DISTINCT ON (version_id) version_id, is_applied FROM goose_db_version "
    "ORDER BY version_id, id DESC"
)


@dataclass(frozen=True)
class CheckResult:
    code: str
    ok: bool
    count: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def migration_files(migrations_dir: Path = MIGRATIONS_DIR) -> dict[int, Path]:
    """版本號 → migration 檔（檔名開頭的數字是 goose 的版本號）。"""
    out: dict[int, Path] = {}
    for path in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_RE.match(path.name)
        if match:
            out[int(match.group(1))] = path
    return out


def applied_versions(db: Session) -> set[int]:
    """已套用的 goose 版本（每個版本以最後一筆紀錄為準；版本 0 是 goose 自己的起點）。
    全新的資料庫（還沒有 goose 的版本表）是空集合。"""
    if db.execute(_HAS_GOOSE).scalar() is None:
        return set()
    return {int(v) for v, applied in db.execute(_APPLIED) if applied and v > 0}


def current_version(db: Session) -> int:
    """目前的 goose 版本（已套用中最大的；沒有時 0）。"""
    return max(applied_versions(db), default=0)


def _up_section(path: Path) -> str:
    body = _DOWN_RE.split(path.read_text(encoding="utf-8"), maxsplit=1)[0]
    return _LINE_COMMENT_RE.sub("", body)


def expected_triggers(
    versions: set[int], migrations_dir: Path = MIGRATIONS_DIR
) -> set[tuple[str, str]]:
    """已套用的 migration 的 Up 區段建立、之後沒有再刪除的 trigger：{(trigger 名稱, 表名)}。"""
    expected: set[tuple[str, str]] = set()
    for version, path in sorted(migration_files(migrations_dir).items()):
        if version not in versions:
            continue
        up = _up_section(path)
        events: list[tuple[int, str, tuple[str, str]]] = []
        for match in _CREATE_TRIGGER_RE.finditer(up):
            events.append((match.start(), "create", (match.group(1), match.group(2))))
        for match in _DROP_TRIGGER_RE.finditer(up):
            events.append((match.start(), "drop", (match.group(1), match.group(2))))
        for _pos, kind, key in sorted(events):
            if kind == "create":
                expected.add(key)
            else:
                expected.discard(key)
    return expected


def _is_audit_table(table: str) -> bool:
    return table.endswith("audit_log")


def _inventory_mismatch(db: Session) -> int:
    return len({(row["company_id"], row["item_id"]) for row in consistency.check(db)})


def run_checks(db: Session, migrations_dir: Path = MIGRATIONS_DIR) -> list[CheckResult]:
    """全部檢查；計數 0 為通過。"""
    applied = applied_versions(db)
    actual = {(name, table) for name, table in db.execute(_TRIGGERS)}
    missing = expected_triggers(applied, migrations_dir) - actual
    audit_missing = sum(1 for _name, table in missing if _is_audit_table(table))
    pending = len(set(migration_files(migrations_dir)) - applied)
    counts = {
        INVENTORY: _inventory_mismatch(db),
        VOUCHER: int(db.execute(_UNBALANCED).scalar_one()),
        AUDIT_TRIGGER: audit_missing,
        APPEND_ONLY_TRIGGER: len(missing) - audit_missing,
        PENDING: pending,
    }
    return [CheckResult(code, counts[code] == 0, counts[code]) for code in CODES]


def table_counts(db: Session) -> dict[str, int]:
    """public schema 每張表的列數（精確計數；給診斷與還原演練比對用）。"""
    names = db.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    ).scalars()
    out: dict[str, int] = {}
    for name in list(names):
        quoted = '"' + name.replace('"', '""') + '"'
        out[name] = int(db.execute(text(f"SELECT count(*) FROM public.{quoted}")).scalar_one())
    return out
