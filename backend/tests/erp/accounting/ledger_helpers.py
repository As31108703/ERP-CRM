"""帳簿與報表測試（Task 12）共用：路徑、追查加總與固定資料。"""

from typing import Any
from urllib.parse import urlencode

from tests.erp.accounting.helpers import ACC, AccUser

BOOKS = f"{ACC}/books"
REPORTS = f"{ACC}/reports"
DRILL = f"{REPORTS}/drill"
DASHBOARD = f"{ACC}/dashboard"


def url(path: str, **query: Any) -> str:
    return f"{path}?{urlencode({k: v for k, v in query.items() if v is not None})}"


def drill_rows(owner: AccUser, entry: dict[str, Any]) -> dict[str, Any]:
    query = {
        "account_ids": ",".join(entry["account_ids"]),
        "from": entry["period_from"],
        "to": entry["period_to"],
        "party_kind": entry.get("party_kind"),
        "party_id": entry.get("party_id"),
    }
    return owner.ok(owner.get(url(DRILL, **query)))


def drill_sum(owner: AccUser, entries: list[dict[str, Any]], column: str = "amount") -> int:
    """依追查條件逐組讀取組成的傳票，回傳 `column` 欄的合計。"""
    total = 0
    for entry in entries:
        assert set(entry) >= {"account_ids", "period_from", "period_to"}
        assert len(entry["period_from"]) == 6 and len(entry["period_to"]) == 6
        data = drill_rows(owner, entry)
        assert any(c["key"] == "summary" for c in data["columns"])
        total += sum(r["cells"][column] for r in data["rows"])
    return total


def assert_drills_sum(owner: AccUser, report: dict[str, Any]) -> int:
    """報表每個可以追查的數字：各組追查的傳票淨額加總等於該數字。回傳檢查的格數。"""
    checked = 0
    for row in report["rows"]:
        for key, entries in row.get("drills", {}).items():
            assert isinstance(entries, list) and entries, (row["key"], key)
            if key in ("debit", "credit"):
                # 試算表的借方、貸方欄是發生額：追查清單的借方、貸方欄加總等於它
                assert drill_sum(owner, entries, key) == row["cells"][key], (row["label"], key)
            else:
                assert drill_sum(owner, entries) == row["cells"][key], (row["label"], key)
            checked += 1
    return checked
