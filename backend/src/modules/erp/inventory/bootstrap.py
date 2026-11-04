"""建立公司時的庫存主檔（子專案 2 §5.3）：「總倉」與勞務商品「運費」。

掛鉤 `"erp.inventory"` 與建立公司在同一個交易。倉庫編號與之後的自動編號共用同一個計數器，
所以總倉是 `WH01`，下一個倉庫是 `WH02`。
"""

import uuid
from datetime import datetime

from sqlmodel import Session

from src.modules.company import hooks
from src.modules.erp.common.sequence import next_code_db
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.platform.context import WorkspaceRow

HOOK_NAME = "erp.inventory"
MAIN_WAREHOUSE_NAME = "總倉"
SHIPPING_CODE = "SHIPPING"
SHIPPING_NAME = "運費"


def _create_defaults(db: Session, company: WorkspaceRow, now: datetime) -> None:
    code = next_code_db(db, company.id, "WH", 2)
    db.add(
        WarehouseRow(
            workspace_id=company.id,
            id=uuid.uuid4(),
            code=code,
            code_key=normalize_code(code),
            name=MAIN_WAREHOUSE_NAME,
            kind="warehouse",
            nettable=True,
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        ItemRow(
            workspace_id=company.id,
            id=uuid.uuid4(),
            code=SHIPPING_CODE,
            code_key=normalize_code(SHIPPING_CODE),
            name=SHIPPING_NAME,
            item_type="service",
            stock_unit="式",
            purchase_unit="式",
            tax_type="taxable",
            sale_price_minor=0,
            created_at=now,
            updated_at=now,
        )
    )


hooks.register(HOOK_NAME, _create_defaults)
