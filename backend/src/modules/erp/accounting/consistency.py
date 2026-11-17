"""會計不變式（細部設計 §5.7）：`check(db, company_id=None) -> list[str]`，全部成立時是空清單。

1. 已過帳的傳票借貸平衡且大於 0；
2. `acc_balance` 等於已過帳明細依（科目、期間、往來對象）的加總；
3. 未沖項目的 `settled_amount` 等於未取消的沖帳配對加總，且不超過 `amount`；
4. 試算平衡：每家公司所有科目的借方合計等於貸方合計；
5. 資產 = 負債 + 權益，權益含所有還沒結轉的損益類科目（收入、成本、費用、營業外、所得稅）；
6. 開帳傳票已過帳（且沒有沖回）時，它在統制科目（期初未沖項目所在的科目，以及目前逐筆記未沖
   項目的角色 `RoleDef.open_items` 所在的科目）的明細，依（科目、往來對象）等於期初未沖項目的
   原始金額合計（`amount`，後續沖帳之前）；在存貨角色科目的明細等於庫存期初開帳單依商品種類
   合計、四捨五入到元的金額（`inventory.api.opening_value`）。

測試在每個測試結束時斷言為空（`tests/erp/accounting/conftest.py`）。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core.twd import round_dollars
from src.modules.erp.accounting.coa import roles
from src.modules.erp.accounting.coa import service as coa
from src.modules.erp.accounting.opening.service import INVENTORY_ROLES
from src.modules.erp.inventory import api as inventory_api

_UNBALANCED = """
SELECT v.company_id, v.doc_no, COALESCE(SUM(l.debit), 0) AS d, COALESCE(SUM(l.credit), 0) AS c
FROM acc_voucher v
LEFT JOIN acc_voucher_line l ON l.company_id = v.company_id AND l.voucher_id = v.id
WHERE v.status = 'posted' {where}
GROUP BY v.company_id, v.id, v.doc_no
HAVING COALESCE(SUM(l.debit), 0) <> COALESCE(SUM(l.credit), 0) OR COALESCE(SUM(l.debit), 0) <= 0
"""

_BALANCE_DRIFT = """
WITH lines AS (
    SELECT l.company_id, l.account_id, v.period, COALESCE(l.party_kind, '') AS pk,
           l.party_id AS pid, SUM(l.debit) AS d, SUM(l.credit) AS c
    FROM acc_voucher_line l
    JOIN acc_voucher v ON v.company_id = l.company_id AND v.id = l.voucher_id
    WHERE v.status = 'posted' {where_v}
    GROUP BY 1, 2, 3, 4, 5
), bal AS (
    SELECT company_id, account_id, period, COALESCE(party_kind, '') AS pk, party_id AS pid,
           debit_total AS d, credit_total AS c
    FROM acc_balance b WHERE true {where_b}
)
SELECT COALESCE(lines.company_id, bal.company_id) AS company_id,
       COALESCE(lines.account_id, bal.account_id) AS account_id,
       COALESCE(lines.period, bal.period) AS period,
       COALESCE(lines.d, 0) AS line_d, COALESCE(lines.c, 0) AS line_c,
       COALESCE(bal.d, 0) AS bal_d, COALESCE(bal.c, 0) AS bal_c
FROM lines FULL OUTER JOIN bal
  ON bal.company_id = lines.company_id AND bal.account_id = lines.account_id
 AND bal.period = lines.period AND bal.pk = lines.pk
 AND bal.pid IS NOT DISTINCT FROM lines.pid
WHERE COALESCE(lines.d, 0) <> COALESCE(bal.d, 0) OR COALESCE(lines.c, 0) <> COALESCE(bal.c, 0)
"""

_SETTLED_DRIFT = """
SELECT i.company_id, i.id, i.amount, i.settled_amount, COALESCE(m.total, 0) AS matched
FROM acc_open_item i
LEFT JOIN (
    SELECT company_id, item_id, SUM(amount) AS total FROM (
        SELECT company_id, debit_item_id AS item_id, amount FROM acc_item_match
        WHERE voided_at IS NULL
        UNION ALL
        SELECT company_id, credit_item_id, amount FROM acc_item_match WHERE voided_at IS NULL
    ) x GROUP BY 1, 2
) m ON m.company_id = i.company_id AND m.item_id = i.id
WHERE (i.settled_amount <> COALESCE(m.total, 0) OR i.settled_amount > i.amount) {where}
"""

_BY_CATEGORY = """
SELECT b.company_id, a.category, SUM(b.debit_total) AS d, SUM(b.credit_total) AS c
FROM acc_balance b
JOIN acc_account a ON a.company_id = b.company_id AND a.id = b.account_id
WHERE true {where}
GROUP BY b.company_id, a.category
"""

_OPENING_CONTROL = """
WITH ov AS (
    SELECT v.company_id, v.id, v.doc_no FROM acc_voucher v
    WHERE v.kind = 'opening' AND v.source_kind = 'opening' AND v.status = 'posted'
      AND v.reversed_by_voucher_id IS NULL {where}
), items AS (
    SELECT i.company_id, i.account_id, COALESCE(i.party_kind, '') AS pk, i.party_id AS pid,
           SUM(CASE WHEN i.dc = 'debit' THEN i.amount ELSE -i.amount END) AS net
    FROM acc_open_item i JOIN ov ON ov.company_id = i.company_id
    WHERE i.doc_kind = 'acc_opening' AND i.origin_voucher_line_id IS NULL
    GROUP BY 1, 2, 3, 4
), control AS (
    SELECT DISTINCT company_id, account_id FROM items
    UNION
    SELECT r.company_id, r.account_id FROM acc_account_role r
    JOIN ov ON ov.company_id = r.company_id
    WHERE r.role = ANY(:roles)
), lines AS (
    SELECT l.company_id, l.account_id, COALESCE(l.party_kind, '') AS pk, l.party_id AS pid,
           SUM(l.debit - l.credit) AS net
    FROM acc_voucher_line l
    JOIN ov ON ov.company_id = l.company_id AND ov.id = l.voucher_id
    JOIN control c ON c.company_id = l.company_id AND c.account_id = l.account_id
    GROUP BY 1, 2, 3, 4
)
SELECT COALESCE(lines.company_id, items.company_id) AS company_id,
       COALESCE(lines.account_id, items.account_id) AS account_id,
       COALESCE(lines.pid, items.pid) AS party_id,
       COALESCE(lines.net, 0) AS line_net, COALESCE(items.net, 0) AS item_net
FROM lines FULL OUTER JOIN items
  ON items.company_id = lines.company_id AND items.account_id = lines.account_id
 AND items.pk = lines.pk AND items.pid IS NOT DISTINCT FROM lines.pid
WHERE COALESCE(lines.net, 0) <> COALESCE(items.net, 0)
"""

_OPENING_VOUCHERS = """
SELECT v.company_id, v.id FROM acc_voucher v
WHERE v.kind = 'opening' AND v.source_kind = 'opening' AND v.status = 'posted'
  AND v.reversed_by_voucher_id IS NULL {where}
"""

_OPEN_ITEM_ROLES = [r.key for r in roles.ROLES.values() if r.open_items]

_PL = ("revenue", "cost", "expense", "non_operating", "income_tax")


def _scope(column: str, company_id: uuid.UUID | None) -> str:
    return f"AND {column} = :c" if company_id is not None else ""


def check(db: Session, company_id: uuid.UUID | None = None) -> list[str]:
    params: dict[str, Any] = {"c": company_id} if company_id is not None else {}
    problems: list[str] = []

    for r in db.execute(text(_UNBALANCED.format(where=_scope("v.company_id", company_id))), params):
        problems.append(f"傳票 {r.doc_no} 借貸不平衡：借 {r.d}、貸 {r.c}（公司 {r.company_id}）")

    drift = _BALANCE_DRIFT.format(
        where_v=_scope("l.company_id", company_id), where_b=_scope("b.company_id", company_id)
    )
    for r in db.execute(text(drift), params):
        problems.append(
            f"科目餘額與明細不符：科目 {r.account_id} 期間 {r.period}"
            f" 明細 借 {r.line_d}／貸 {r.line_c}，餘額表 借 {r.bal_d}／貸 {r.bal_c}"
        )

    settled = _SETTLED_DRIFT.format(where=_scope("i.company_id", company_id))
    for r in db.execute(text(settled), params):
        problems.append(
            f"未沖項目 {r.id} 已沖 {r.settled_amount} 與沖帳紀錄 {r.matched} 不符"
            f"或超過金額 {r.amount}"
        )

    opening = _OPENING_CONTROL.format(where=_scope("v.company_id", company_id))
    for r in db.execute(text(opening), {**params, "roles": _OPEN_ITEM_ROLES}):
        problems.append(
            f"開帳傳票的統制科目 {r.account_id}（往來對象 {r.party_id}）是 {r.line_net}，"
            f"期初未沖項目合計是 {r.item_net}（公司 {r.company_id}）"
        )

    problems.extend(_opening_inventory(db, company_id, params))

    sums: dict[Any, dict[str, int]] = {}
    for r in db.execute(
        text(_BY_CATEGORY.format(where=_scope("b.company_id", company_id))), params
    ):
        sums.setdefault(r.company_id, {})[r.category] = int(r.d - r.c)
    for cid, net in sums.items():
        debit_minus_credit = sum(net.values())
        if debit_minus_credit != 0:
            problems.append(f"試算不平衡：借貸差 {debit_minus_credit}（公司 {cid}）")
        assets = net.get("asset", 0)
        liabilities = -net.get("liability", 0)
        equity = -net.get("equity", 0) - sum(net.get(c, 0) for c in _PL)
        if assets != liabilities + equity:
            problems.append(f"資產 {assets} 不等於負債 {liabilities} 加權益 {equity}（公司 {cid}）")
    return problems


def _opening_inventory(
    db: Session, company_id: uuid.UUID | None, params: dict[str, Any]
) -> list[str]:
    """第 6 條的存貨部分：開帳傳票在存貨角色科目的淨額＝庫存期初開帳單的金額（元）。"""
    out: list[str] = []
    rows = db.execute(
        text(_OPENING_VOUCHERS.format(where=_scope("v.company_id", company_id))), params
    ).all()
    for cid, voucher_id in rows:
        role_map = coa.role_map(db, cid)
        by_type = inventory_api.opening_value(db, cid)
        expected: dict[uuid.UUID, int] = {}
        for role, item_type in INVENTORY_ROLES.items():
            account_id = role_map.get(role)
            if account_id is not None:
                expected[account_id] = expected.get(account_id, 0) + round_dollars(
                    by_type.get(item_type, 0)
                )
        if not expected:
            continue
        posted = dict(
            db.execute(
                text(
                    "SELECT account_id, SUM(debit - credit) FROM acc_voucher_line"
                    " WHERE company_id = :c AND voucher_id = :v AND account_id = ANY(:a)"
                    " GROUP BY account_id"
                ),
                {"c": cid, "v": voucher_id, "a": list(expected)},
            ).all()
        )
        for account_id, amount in expected.items():
            actual = int(posted.get(account_id, 0))
            if actual != amount:
                out.append(
                    f"開帳傳票的存貨科目 {account_id} 是 {actual}，"
                    f"庫存期初開帳單是 {amount}（公司 {cid}）"
                )
    return out
