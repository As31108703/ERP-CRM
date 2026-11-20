"""全系統金鑰輪換（子專案 6 Task 19，`python -m src.cli rotate-secret [--dry-run]`）。

只在主機上由維運人員執行，沒有對應的網頁或 API。步驟（runbook）：
1. 產生新的 `APP__SECRET_KEY`，把舊的放進 `APP__SECRET_KEYS_PREVIOUS`（JSON 陣列），重新啟動；
   這時新舊金鑰都能解密，系統照常運作；
2. 執行 `rotate-secret`：依 `secretbox.registered_columns()`（各模組在加密程式旁登記）逐欄重新
   加密，以主鍵排序、每批 500 列、每列加鎖（`FOR UPDATE`），每批一個交易；
3. 最後一行是「可以移除舊金鑰」、備用碼的帳號數歸零（或已通知）之後，才移除
   `APP__SECRET_KEYS_PREVIOUS`。

輪換期間應用程式照常寫入，會把還沒輪換的舊密文原樣複製到已經做完的表（訂單的載具 → 發票請求
→ 發票 → 作廢更正；webhook 的 `secret_enc` → `previous_secret_enc`）。所以每一輪做完都再檢查
一次全部欄位，還有舊密文就再做一輪，最多 `MAX_PASSES` 輪；仍有舊密文時最後一行是
「還有 N 筆用舊金鑰，請再執行一次」，結束碼 2（修正回合 1 I-1）。複製的先後關係不另外維護清單。

安全性：
- 可以中斷、可以重複執行：每批在同一個交易內提交，中斷時每一列不是舊金鑰就是新金鑰加密，兩者
  都能解開；已經是目前金鑰加密的列直接略過。死結或序列化失敗時重做那一批（最多
  `BATCH_RETRIES` 次）；
- 有綁定（`bind`）的欄位先以綁定解開，綁定不符或解不開的列不動，只計入「無法解開」；
- 只能新增或送出後鎖定的表（發票請求、已送出的發票、作廢紀錄）在
  `SET LOCAL erpcrm.rotate_secret = 'on'` 下只放行密文那一個值換成另一個 Fernet 密文
  （migration 000511）；旗標隨交易結束；
- 開始前先確認資料庫裡名稱以 `_enc` 結尾或名為 `ciphertext` 的欄位全部有登記，漏登記就拒絕執行；
- 結果只有欄位名稱與筆數，不印、不記任何金鑰、密文或明文；錯誤訊息也不帶值。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from src.config.settings import Settings
from src.platform import secretbox
from src.platform.company_data import quote

BATCH = 500
MAX_PASSES = 3
BATCH_RETRIES = 3
ROTATE_FLAG = "SET LOCAL erpcrm.rotate_secret = 'on'"
# 死結、序列化失敗：重做那一批
_RETRY_SQLSTATES = frozenset({"40P01", "40001"})


class RotateError(RuntimeError):
    """登記的欄位與資料庫不符（程式錯誤，訊息只有表與欄位名稱）。"""


@dataclass
class ColumnResult:
    label: str
    # 這次重新加密的筆數（各輪合計）
    rotated: int = 0
    # 最後一次檢查時：已是目前的金鑰、仍是舊金鑰、無法解開的筆數
    current: int = 0
    remaining: int = 0
    unreadable: int = 0


@dataclass
class RotateResult:
    dry_run: bool
    columns: list[ColumnResult] = field(default_factory=list)
    passes: int = 0
    # 備用碼以舊金鑰計算、還沒重新產生的帳號數
    stale_backup_accounts: int = 0

    @property
    def unreadable(self) -> int:
        return sum(c.unreadable for c in self.columns)

    @property
    def rotated(self) -> int:
        return sum(c.rotated for c in self.columns)

    @property
    def remaining(self) -> int:
        return sum(c.remaining for c in self.columns)

    @property
    def exit_code(self) -> int:
        if self.unreadable:
            return 1
        if self.remaining and not self.dry_run:
            return 2
        return 0


@dataclass
class _Pass:
    rotated: int = 0
    current: int = 0
    remaining: int = 0
    unreadable: int = 0


def _columns_of(conn: Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": table},
    )
    return {r.column_name: r.data_type for r in rows}


def encrypted_catalog_columns(conn: Connection) -> set[tuple[str, str]]:
    """資料庫裡名稱以 `_enc` 結尾或名為 `ciphertext` 的欄位（盤點規則）。"""
    rows = conn.execute(
        text(
            "SELECT c.table_name, c.column_name FROM information_schema.columns c "
            "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
            "AND t.table_name = c.table_name WHERE c.table_schema = 'public' "
            "AND t.table_type = 'BASE TABLE' "
            "AND (c.column_name LIKE '%\\_enc' OR c.column_name = 'ciphertext')"
        )
    )
    return {(r.table_name, r.column_name) for r in rows}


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
    return pk


def _check_inventory(conn: Connection, columns: list[secretbox.EncryptedColumn]) -> None:
    """資料庫裡的加密欄位全部有登記（漏一個就拒絕執行，避免輪換後移除舊金鑰時資料解不開）。"""
    plain = {(c.table, c.column) for c in columns if c.json_key is None}
    missing = sorted(f"{t}.{c}" for t, c in encrypted_catalog_columns(conn) - plain)
    if missing:
        raise RotateError("加密欄位沒有登記輪換：" + "、".join(missing))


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


def _update(col: secretbox.EncryptedColumn, pk: list[str]) -> Any:
    table, column = quote(col.table), quote(col.column)
    if col.json_key is not None:
        new = "to_jsonb(CAST(:v AS text))"
        assignment = f"{column} = jsonb_set({column}, ARRAY[CAST(:key AS text)], {new})"
    else:
        assignment = f"{column} = :v"
    where = " AND ".join(f"{quote(name)} = :k{i}" for i, name in enumerate(pk))
    return text(f"UPDATE {table} SET {assignment} WHERE {where}")


def _batch(
    engine: Engine,
    settings: Settings,
    col: secretbox.EncryptedColumn,
    pk: list[str],
    last: dict[str, Any] | None,
    *,
    write: bool,
    batch: int,
) -> tuple[_Pass, list[Mapping[str, Any]]]:
    """處理一批（一個交易）：`write` 為 False 時只統計、不加鎖、回滾。"""
    counts = _Pass()
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text(ROTATE_FLAG))
            rows = list(
                conn.execute(
                    _select(col, pk, lock=write, after=last is not None),
                    {"key": col.json_key, "n": batch, **(last or {})},
                ).mappings()
            )
            for row in rows:
                value = _value(col, row)
                if value is None:
                    continue
                if not _readable(settings, col, row, value):
                    counts.unreadable += 1
                elif secretbox.is_current(settings, col.purpose, value):
                    counts.current += 1
                elif not write:
                    counts.remaining += 1
                else:
                    params = {**_pk_params(pk, row), "key": col.json_key}
                    params["v"] = secretbox.rotate_text(settings, col.purpose, value)
                    conn.execute(_update(col, pk), params)
                    counts.rotated += 1
        except BaseException:
            trans.rollback()
            raise
        if write:
            trans.commit()
        else:
            trans.rollback()
    return counts, rows


def _retryable(exc: DBAPIError) -> bool:
    return getattr(exc.orig, "sqlstate", None) in _RETRY_SQLSTATES


def _scan_column(
    engine: Engine,
    settings: Settings,
    col: secretbox.EncryptedColumn,
    pk: list[str],
    *,
    write: bool,
    batch: int,
) -> _Pass:
    """一欄從頭到尾一輪（`write` 為 False 時只統計）。"""
    total = _Pass()
    last: dict[str, Any] | None = None
    while True:
        attempt = 0
        while True:
            attempt += 1
            try:
                counts, rows = _batch(engine, settings, col, pk, last, write=write, batch=batch)
                break
            except DBAPIError as exc:
                # 死結或序列化失敗：那一批整個回滾了，重做（不印錯誤內容）
                if not _retryable(exc) or attempt >= BATCH_RETRIES:
                    raise
        total.rotated += counts.rotated
        total.current += counts.current
        total.remaining += counts.remaining
        total.unreadable += counts.unreadable
        if len(rows) < batch:
            return total
        last = _pk_params(pk, rows[-1])


def stale_backup_accounts(engine: Engine, settings: Settings) -> int:
    """備用碼以舊金鑰計算、還沒重新產生的帳號數（備用碼是 HMAC，無法重新加密）。比對產生時
    記下的金鑰指紋（`secretbox.key_id`）；NULL 是指紋欄位加入之前產生的，視為舊金鑰。"""
    with engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM account WHERE cardinality(backup_code_hashes) > 0 "
                "AND backup_codes_key_id IS DISTINCT FROM :k"
            ),
            {"k": secretbox.key_id(settings)},
        ).scalar_one()
    return int(count)


def _stamp_unknown_backup_codes(engine: Engine, settings: Settings) -> None:
    """沒有設定舊金鑰時，指紋是 NULL（指紋欄位加入前產生）的備用碼只可能以目前的金鑰驗證
    （沒有別的金鑰驗得過），補上目前的指紋，之後換金鑰時才算得出來。"""
    if settings.app.secret_keys_previous:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE account SET backup_codes_key_id = :k WHERE backup_codes_key_id IS NULL "
                "AND cardinality(backup_code_hashes) > 0"
            ),
            {"k": secretbox.key_id(settings)},
        )


def run(
    engine: Engine,
    settings: Settings,
    *,
    dry_run: bool = False,
    batch: int = BATCH,
    max_passes: int = MAX_PASSES,
) -> RotateResult:
    """依登記的加密欄位重新加密（見模組說明）。`dry_run` 只統計，不寫入。"""
    # 各模組在匯入時登記自己的加密欄位：確保全部匯入（重複呼叫沒有副作用）
    from src import bootstrap

    bootstrap.load()
    secretbox.keys(settings)  # 沒有目前的金鑰時直接拋錯（訊息不帶值）
    columns = secretbox.registered_columns()
    with engine.connect() as conn:
        _check_inventory(conn, columns)
        keys = [_check_registered(conn, col) for col in columns]
    result = RotateResult(dry_run=dry_run, columns=[ColumnResult(c.label) for c in columns])
    targets = list(zip(columns, keys, result.columns, strict=True))
    if not dry_run:
        while result.passes < max_passes:
            result.passes += 1
            for col, pk, out in targets:
                out.rotated += _scan_column(
                    engine, settings, col, pk, write=True, batch=batch
                ).rotated
            # 檢查：輪換期間新寫入（複製）的舊密文
            if _verify(engine, settings, targets, batch) == 0:
                break
        _stamp_unknown_backup_codes(engine, settings)
    else:
        _verify(engine, settings, targets, batch)
    result.stale_backup_accounts = stale_backup_accounts(engine, settings)
    return result


def _verify(
    engine: Engine,
    settings: Settings,
    targets: list[tuple[secretbox.EncryptedColumn, list[str], ColumnResult]],
    batch: int,
) -> int:
    """只統計一輪，寫進各欄的 current／remaining／unreadable；回傳仍是舊金鑰的筆數。"""
    for col, pk, out in targets:
        counts = _scan_column(engine, settings, col, pk, write=False, batch=batch)
        out.current, out.remaining, out.unreadable = (
            counts.current,
            counts.remaining,
            counts.unreadable,
        )
    return sum(out.remaining for _c, _p, out in targets)


def report(result: RotateResult) -> list[str]:
    """給命令列印出的文字：只有欄位名稱與筆數。最後一行說明可不可以移除舊金鑰。"""
    lines: list[str] = []
    if result.dry_run:
        lines.append("試算（--dry-run）：只統計，不寫入資料庫")
    for c in result.columns:
        if result.dry_run:
            head = f"{c.label}：需要重新加密 {c.remaining} 筆"
        else:
            head = f"{c.label}：重新加密 {c.rotated} 筆"
        lines.append(f"{head}、已是目前的金鑰 {c.current} 筆、無法解開 {c.unreadable} 筆")
    if result.unreadable:
        lines.append(
            f"有 {result.unreadable} 筆無法以目前或舊的金鑰解開（金鑰設定不完整、密文被搬動或資料"
            "毀損）；查明之前不要移除 APP__SECRET_KEYS_PREVIOUS"
        )
    lines.append(
        f"{result.stale_backup_accounts} 個帳號的備用碼仍以舊金鑰驗證；"
        "移除 APP__SECRET_KEYS_PREVIOUS 之前，請通知他們重新產生備用碼"
    )
    if result.dry_run:
        lines.append(f"試算：還有 {result.remaining} 筆用舊金鑰（沒有寫入）")
    elif result.remaining:
        lines.append(f"還有 {result.remaining} 筆用舊金鑰，請再執行一次")
    elif result.unreadable:
        lines.append("有無法解開的資料，查明之前不要移除舊金鑰")
    elif result.stale_backup_accounts:
        lines.append("可以移除舊金鑰（APP__SECRET_KEYS_PREVIOUS），但請先處理上一行的備用碼")
    else:
        lines.append("可以移除舊金鑰（APP__SECRET_KEYS_PREVIOUS）")
    return lines
