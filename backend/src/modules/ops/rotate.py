"""全系統金鑰輪換（子專案 6 Task 19，`python -m src.cli rotate-secret [--dry-run]`）。

只在主機上由維運人員執行，沒有對應的網頁或 API。步驟（runbook）：
1. 產生新的 `APP__SECRET_KEY`，把舊的放進 `APP__SECRET_KEYS_PREVIOUS`（JSON 陣列），
   `APP__SECRET_KEY_VERSION` 加 1，重新啟動；這時新舊金鑰都能解密，系統照常運作；
2. 執行 `rotate-secret`：依 `secretbox.registered_columns()`（各模組在加密程式旁登記）逐欄重新
   加密，以主鍵排序、每批 500 列、每列加鎖（`FOR UPDATE`），每批一個交易；
3. 重新產生備用碼的帳號數歸零（或已通知）、再執行一次確認「重新加密 0 筆、無法解開 0 筆」之後，
   才移除 `APP__SECRET_KEYS_PREVIOUS`。

安全性：
- 可以中斷、可以重複執行：每批在同一個交易內提交，中斷時每一列不是舊金鑰就是新金鑰加密，兩者
  都能解開；已經是目前金鑰加密的列直接略過（只在 `key_version_column` 與目前版本不同時補寫版本）；
- 有綁定（`bind`）的欄位先以綁定解開，綁定不符或解不開的列不動，只計入「無法解開」；
- 只能新增或送出後鎖定的表（發票請求、已送出的發票、作廢紀錄）在
  `SET LOCAL erpcrm.rotate_secret = 'on'` 下只放行密文那一個值改變（migration 000511）；
- 結果只有欄位名稱與筆數，不印、不記任何金鑰、密文或明文；錯誤訊息也不帶值。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, text

from src.config.settings import Settings
from src.platform import secretbox
from src.platform.company_data import quote

BATCH = 500
ROTATE_FLAG = "SET LOCAL erpcrm.rotate_secret = 'on'"


class RotateError(RuntimeError):
    """登記的欄位與資料庫不符（程式錯誤，訊息只有表與欄位名稱）。"""


@dataclass
class ColumnResult:
    label: str
    rotated: int = 0
    current: int = 0
    unreadable: int = 0


@dataclass
class RotateResult:
    dry_run: bool
    key_version: int
    columns: list[ColumnResult] = field(default_factory=list)
    # 備用碼以舊版金鑰計算、還沒重新產生的帳號數
    stale_backup_accounts: int = 0

    @property
    def unreadable(self) -> int:
        return sum(c.unreadable for c in self.columns)

    @property
    def rotated(self) -> int:
        return sum(c.rotated for c in self.columns)


def _columns_of(conn: Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": table},
    )
    return {r.column_name: r.data_type for r in rows}


def primary_key(conn: Connection, table: str) -> list[str]:
    """資料表的主鍵欄位（依主鍵定義的順序）。"""
    rows = conn.execute(
        text(
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
            "AND a.attnum = ANY (i.indkey) WHERE i.indrelid = CAST(:t AS regclass) "
            "AND i.indisprimary ORDER BY array_position(i.indkey, a.attnum)"
        ),
        {"t": f"public.{quote(table)}"},
    )
    return [r.attname for r in rows]


def _check_registered(conn: Connection, col: secretbox.EncryptedColumn) -> list[str]:
    """確認登記的欄位存在，回傳表的主鍵欄位。"""
    columns = _columns_of(conn, col.table)
    if col.column not in columns:
        raise RotateError(f"登記的加密欄位 {col.label} 不在資料庫中")
    pk = primary_key(conn, col.table)
    if not pk:
        raise RotateError(f"登記的加密欄位 {col.label} 所在的表沒有主鍵")
    if col.json_key is not None and columns[col.column] != "jsonb":
        raise RotateError(f"登記的加密欄位 {col.label} 不是 JSONB")
    if col.key_version_column is not None and col.key_version_column not in columns:
        raise RotateError(f"登記的加密欄位 {col.label} 沒有版本欄位")
    return pk


def _value(col: secretbox.EncryptedColumn, row: Mapping[str, Any]) -> str | None:
    raw = row[col.column]
    if col.json_key is not None:
        raw = raw.get(col.json_key) if isinstance(raw, dict) else None
    return raw if isinstance(raw, str) and raw else None


def _readable(
    settings: Settings, col: secretbox.EncryptedColumn, row: Mapping[str, Any], value: str
) -> bool:
    ok = False
    try:
        if col.bind is not None:
            secretbox.decrypt_bound(settings, col.purpose, value, bind=col.bind(row))
        else:
            secretbox.decrypt_text(settings, col.purpose, value)
        ok = True
    except secretbox.DecryptError:
        ok = False
    return ok


def _pk_params(pk: list[str], row: Mapping[str, Any]) -> dict[str, Any]:
    # 主鍵有 uuid 也有 bigint（發票請求）：以原本的型別傳入
    return {f"k{i}": row[name] for i, name in enumerate(pk)}


def _select(col: secretbox.EncryptedColumn, pk: list[str], *, lock: bool, after: bool) -> Any:
    table, column = quote(col.table), quote(col.column)
    if col.json_key is not None:
        present = f"jsonb_typeof({column} -> :key) = 'string'"
    else:
        present = f"{column} IS NOT NULL AND {column} <> ''"
    keys = ", ".join(quote(name) for name in pk)
    marks = ", ".join(f":k{i}" for i in range(len(pk)))
    sql = f"SELECT * FROM {table} WHERE {present}"
    if after:
        # 依主鍵分批（上一批最後一列之後）
        sql += f" AND ROW({keys}) > ROW({marks})"
    sql += f" ORDER BY {keys} LIMIT :n"
    return text(sql + (" FOR UPDATE" if lock else ""))


def _update(col: secretbox.EncryptedColumn, pk: list[str], *, value: bool, version: bool) -> Any:
    table, column = quote(col.table), quote(col.column)
    sets: list[str] = []
    if value:
        if col.json_key is not None:
            new = "to_jsonb(CAST(:v AS text))"
            sets.append(f"{column} = jsonb_set({column}, ARRAY[CAST(:key AS text)], {new})")
        else:
            sets.append(f"{column} = :v")
    if version:
        assert col.key_version_column is not None
        sets.append(f"{quote(col.key_version_column)} = :ver")
    where = " AND ".join(f"{quote(name)} = :k{i}" for i, name in enumerate(pk))
    return text(f"UPDATE {table} SET {', '.join(sets)} WHERE {where}")


def _rotate_column(
    engine: Engine,
    settings: Settings,
    col: secretbox.EncryptedColumn,
    pk: list[str],
    *,
    dry_run: bool,
    batch: int,
) -> ColumnResult:
    result = ColumnResult(col.label)
    version = settings.app.secret_key_version
    last: dict[str, Any] | None = None
    while True:
        with engine.connect() as conn:
            trans = conn.begin()
            conn.execute(text(ROTATE_FLAG))
            rows = list(
                conn.execute(
                    _select(col, pk, lock=not dry_run, after=last is not None),
                    {"key": col.json_key, "n": batch, **(last or {})},
                ).mappings()
            )
            for row in rows:
                value = _value(col, row)
                if value is None:
                    continue
                if not _readable(settings, col, row, value):
                    result.unreadable += 1
                    continue
                current = secretbox.is_current(settings, col.purpose, value)
                stale_version = (
                    col.key_version_column is not None and row[col.key_version_column] != version
                )
                if current:
                    result.current += 1
                else:
                    result.rotated += 1
                if dry_run or (current and not stale_version):
                    continue
                params: dict[str, Any] = {
                    **_pk_params(pk, row),
                    "key": col.json_key,
                    "ver": version,
                }
                if not current:
                    params["v"] = secretbox.rotate_text(settings, col.purpose, value)
                conn.execute(
                    _update(col, pk, value=not current, version=col.key_version_column is not None),
                    params,
                )
            if dry_run:
                trans.rollback()
            else:
                trans.commit()
        if len(rows) < batch:
            return result
        last = _pk_params(pk, rows[-1])


def stale_backup_accounts(engine: Engine, settings: Settings) -> int:
    """備用碼以舊版金鑰計算、還沒重新產生的帳號數（備用碼是 HMAC，無法重新加密）。"""
    with engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM account WHERE cardinality(backup_code_hashes) > 0 "
                "AND backup_codes_key_version <> :v"
            ),
            {"v": settings.app.secret_key_version},
        ).scalar_one()
    return int(count)


def run(
    engine: Engine, settings: Settings, *, dry_run: bool = False, batch: int = BATCH
) -> RotateResult:
    """依登記的加密欄位重新加密（見模組說明）。`dry_run` 只統計，不寫入。"""
    secretbox.keys(settings)  # 沒有目前的金鑰時直接拋錯（訊息不帶值）
    columns = secretbox.registered_columns()
    with engine.connect() as conn:
        keys = [_check_registered(conn, col) for col in columns]
    result = RotateResult(dry_run=dry_run, key_version=settings.app.secret_key_version)
    for col, pk in zip(columns, keys, strict=True):
        result.columns.append(
            _rotate_column(engine, settings, col, pk, dry_run=dry_run, batch=batch)
        )
    result.stale_backup_accounts = stale_backup_accounts(engine, settings)
    return result


def report(result: RotateResult) -> list[str]:
    """給命令列印出的文字：只有欄位名稱與筆數。"""
    lines: list[str] = []
    if result.dry_run:
        lines.append("試算（--dry-run）：只統計，不寫入資料庫")
    verb = "需要重新加密" if result.dry_run else "重新加密"
    for c in result.columns:
        lines.append(
            f"{c.label}：{verb} {c.rotated} 筆、已是目前的金鑰 {c.current} 筆、"
            f"無法解開 {c.unreadable} 筆"
        )
    if result.unreadable:
        lines.append(
            f"有 {result.unreadable} 筆無法以目前或舊的金鑰解開（金鑰設定不完整、密文被搬動或資料"
            "毀損）；查明之前不要移除 APP__SECRET_KEYS_PREVIOUS"
        )
    lines.append(
        f"{result.stale_backup_accounts} 個帳號的備用碼仍以舊金鑰驗證；"
        "移除 APP__SECRET_KEYS_PREVIOUS 之前，請通知他們重新產生備用碼"
    )
    return lines
