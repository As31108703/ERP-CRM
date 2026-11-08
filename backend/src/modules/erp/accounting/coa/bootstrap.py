"""建立公司時的科目表：依會計設定的 `coa_template` 建立範本科目與系統角色。

由會計模組的建立公司掛鉤（`accounting.module`）在會計設定寫入之後、同一個交易呼叫。
"""

import uuid
from datetime import datetime

from sqlmodel import Session

from src.modules.erp.accounting.coa import roles, templates
from src.modules.erp.accounting.coa.entity import AccountRoleRow, AccountRow


def create_chart(db: Session, company_id: uuid.UUID, template_key: str, now: datetime) -> None:
    module = templates.template(template_key)
    parents = templates.template_parents(template_key)
    has_children = {p for p in parents.values() if p is not None}
    level_of = {r.code: r.level for r in templates.official(template_key)}
    # 範本科目是否需要往來對象：預設放在它身上的角色需要（例如應收帳款、應付帳款）
    party_codes = {
        code for role, code in module.ROLE_CODES.items() if roles.ROLES[role].requires_party
    }
    ids: dict[str, uuid.UUID] = {}
    for account in module.ACCOUNTS:
        category = templates.category_of(account.code)
        ids[account.code] = uuid.uuid4()
        parent = parents[account.code]
        db.add(
            AccountRow(
                company_id=company_id,
                id=ids[account.code],
                code=account.code,
                name=account.name,
                parent_id=ids[parent] if parent is not None else None,
                level=level_of[account.code],
                category=category,
                normal_side=templates.normal_side_of(category, account.name, account.normal_side),
                postable=account.code not in has_children,
                cost_class=templates.cost_class_of(template_key, account.code),
                requires_party=account.code in party_codes,
                template_code=account.code,
                explanation=account.explanation,
                created_at=now,
                updated_at=now,
            )
        )
    # 範本依官方順序排列，上一級一定排在前面；同一張表依加入順序寫入，外鍵不會指到還沒寫的列
    db.flush()
    for role, code in module.ROLE_CODES.items():
        db.add(
            AccountRoleRow(company_id=company_id, role=role, account_id=ids[code], updated_at=now)
        )
    db.flush()
