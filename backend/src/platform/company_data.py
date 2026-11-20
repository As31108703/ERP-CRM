"""一家公司的資料在哪些資料表：由資料庫結構推得，不維護表名清單（子專案 6 Task 10）。

停用期滿的刪除（`billing.purge`）與完整資料匯出包（`company_export`）共用：

- **公司表**：有 `company_id` 或 `workspace_id` 欄位的資料表，以該欄位等於公司 id 篩選；
- **明細表**：沒有公司欄位、但以外鍵指向公司表（或另一張明細表）的資料表（例如
  `einvoice_line`、`imp_row`），以「外鍵指向的上層列屬於這家公司」篩選；
- `delete_order()`：依外鍵的拓撲順序（`pg_constraint` 推得），明細與參照別人的表在前、被參照的
  表在後；同一張表參照自己不影響順序（同一個 DELETE 一起刪）。兩張以上的表互相參照（環）時
  拋 RuntimeError：之後有人加了這種結構，刪除的測試就會失敗，而不是刪到一半。

新增的業務資料表只要有公司欄位（或以外鍵掛在有公司欄位的表下面），刪除與匯出就自動涵蓋。

欄位是否為密鑰標在欄位說明（`COMMENT ON COLUMN`）上：以 `SECRET_MARK`（`[secret]`）開頭的是
密鑰（匯出包不輸出），以 `PLAIN_MARK`（`[not secret]`）開頭的是名稱像密鑰、其實不是的欄位
（migration 507，修正回合 1 m-4）。
`workspace` 本身不在其中（它的主鍵是 `id`），由呼叫端自己處理。
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlmodel import Session

COMPANY_COLUMNS = ("company_id", "workspace_id")
SCHEMA = "public"
SECRET_MARK = "[secret]"
PLAIN_MARK = "[not secret]"

_COLUMNS = text(
    "SELECT c.relname AS table_name, a.attname AS column_name, "
    "col_description(c.oid, a.attnum) AS comment "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "WHERE n.nspname = :schema AND c.relkind IN ('r', 'p') "
    "ORDER BY c.relname, a.attnum"
)
_FOREIGN_KEYS = text(
    "SELECT c.relname AS child, p.relname AS parent, "
    "  ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY k(n, i) "
    "        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.n "
    "        ORDER BY k.i)::text[] AS cols, "
    "  ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY k(n, i) "
    "        JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.n "
    "        ORDER BY k.i)::text[] AS refs "
    "FROM pg_constraint con "
    "JOIN pg_class c ON c.oid = con.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_class p ON p.oid = con.confrelid "
    "WHERE con.contype = 'f' AND n.nspname = :schema "
    "ORDER BY c.relname, con.conname"
)


@dataclass(frozen=True)
class ForeignKey:
    child: str
    parent: str
    cols: tuple[str, ...]
    refs: tuple[str, ...]


@dataclass
class CompanyTable:
    name: str
    # 公司欄位（`company_id` 或 `workspace_id`）；明細表為 None
    company_column: str | None
    columns: tuple[str, ...]
    # 明細表：指向公司資料的外鍵（任一條的上層列屬於這家公司就算）
    via: list[ForeignKey] = field(default_factory=list)
    # 欄位說明標為密鑰（`[secret]`）與標明不是密鑰（`[not secret]`）的欄位
    secret: frozenset[str] = frozenset()
    plain: frozenset[str] = frozenset()


def quote(name: str) -> str:
    """資料表與欄位名稱一律加雙引號（名稱來自系統目錄，不是使用者輸入）。"""
    return '"' + name.replace('"', '""') + '"'


@dataclass
class CompanySchema:
    tables: dict[str, CompanyTable]
    foreign_keys: list[ForeignKey]

    def condition(self, table: str, param: str = "company", alias: str | None = None) -> str:
        """`table` 中屬於公司 `:param` 的列的 WHERE 條件（`alias` 是查詢裡的別名）。"""
        info = self.tables[table]
        prefix = f"{quote(alias)}." if alias else f"{quote(table)}."
        if info.company_column is not None:
            return f"{prefix}{quote(info.company_column)} = :{param}"
        parts = []
        for fk in info.via:
            inner = f"p_{len(parts)}_{fk.parent}"[:60]
            cols = ", ".join(f"{prefix}{quote(c)}" for c in fk.cols)
            refs = ", ".join(f"{quote(inner)}.{quote(r)}" for r in fk.refs)
            parts.append(
                f"({cols}) IN (SELECT {refs} FROM {quote(fk.parent)} {quote(inner)} "
                f"WHERE {self.condition(fk.parent, param, inner)})"
            )
        return "(" + " OR ".join(parts) + ")"

    def delete_order(self, exclude: Iterable[str] = ()) -> list[str]:
        """刪除順序：參照別人的表在前、被參照的表在後（只看都在範圍內的外鍵）。"""
        skip = set(exclude)
        names = sorted(n for n in self.tables if n not in skip)
        wanted = set(names)
        # 父表 → 參照它的子表
        children: dict[str, set[str]] = {n: set() for n in names}
        for fk in self.foreign_keys:
            if fk.child in wanted and fk.parent in wanted and fk.child != fk.parent:
                children[fk.parent].add(fk.child)
        order: list[str] = []
        state: dict[str, int] = {}  # 1＝處理中、2＝完成

        def visit(name: str, path: tuple[str, ...]) -> None:
            if state.get(name) == 2:
                return
            if state.get(name) == 1:
                raise RuntimeError("公司資料表的外鍵有環，無法決定刪除順序：" + " → ".join(path))
            state[name] = 1
            for child in sorted(children[name]):
                visit(child, (*path, child))
            state[name] = 2
            order.append(name)

        for name in names:
            visit(name, (name,))
        return order


def discover(db: Session) -> CompanySchema:
    """讀取系統目錄，找出所有公司表與明細表。"""
    columns: dict[str, list[str]] = {}
    marks: dict[str, dict[str, set[str]]] = {}
    for row in db.execute(_COLUMNS, {"schema": SCHEMA}):
        columns.setdefault(row.table_name, []).append(row.column_name)
        comment = row.comment or ""
        for mark in (SECRET_MARK, PLAIN_MARK):
            if comment.startswith(mark):
                marks.setdefault(row.table_name, {}).setdefault(mark, set()).add(row.column_name)

    def marked(name: str, mark: str) -> frozenset[str]:
        return frozenset(marks.get(name, {}).get(mark, ()))

    fks = [
        ForeignKey(r.child, r.parent, tuple(r.cols), tuple(r.refs))
        for r in db.execute(_FOREIGN_KEYS, {"schema": SCHEMA})
    ]
    tables: dict[str, CompanyTable] = {}
    for name, cols in columns.items():
        company = next((c for c in COMPANY_COLUMNS if c in cols), None)
        if company is not None:
            tables[name] = CompanyTable(
                name,
                company,
                tuple(cols),
                secret=marked(name, SECRET_MARK),
                plain=marked(name, PLAIN_MARK),
            )
    # 明細表：反覆找「以外鍵指向範圍內的表、自己沒有公司欄位」的表，直到沒有新的
    changed = True
    while changed:
        changed = False
        for fk in fks:
            if fk.child in tables and tables[fk.child].company_column is not None:
                continue
            if fk.parent not in tables or fk.parent == fk.child:
                continue
            info = tables.get(fk.child)
            if info is None:
                info = CompanyTable(
                    fk.child,
                    None,
                    tuple(columns.get(fk.child, ())),
                    secret=marked(fk.child, SECRET_MARK),
                    plain=marked(fk.child, PLAIN_MARK),
                )
                tables[fk.child] = info
                changed = True
            if fk not in info.via:
                info.via.append(fk)
                changed = True
    return CompanySchema(tables, fks)
