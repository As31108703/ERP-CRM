"""附件可以掛上的單據（`attachments.register_owner`）：傳票、費用單、收款單、付款單與呆帳沖銷。

每種單據宣告怎麼找到它（同一家公司）、誰能看（讀它的附件）、誰能附加（除了 `expense:write` 之外）。
費用單沒有 `accounting:read` 時只看得到自己建立的（Ruling FINAL-I2-expense）。
付款單屬於供應商那一邊，讀與寫都另要 `purchasing:read`（T11-I2 裁決）。
"""

import uuid
from typing import Any

from src.modules.erp.accounting.arap.entity import PaymentRow, ReceiptRow, SettlementRow
from src.modules.erp.accounting.archive.attachments import OwnerSpec, has_all, register_owner
from src.modules.erp.accounting.expense import expenses
from src.modules.erp.accounting.expense.expenses import ExpenseRow
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.platform.context import CommandContext


def _voucher(ctx: CommandContext, owner_id: uuid.UUID) -> Any | None:
    return ctx.db.get(VoucherRow, {"company_id": ctx.require_workspace().id, "id": owner_id})


def _doc(model: type[Any]) -> Any:
    def load(ctx: CommandContext, owner_id: uuid.UUID) -> Any | None:
        return ctx.db.get(model, {"workspace_id": ctx.require_workspace().id, "id": owner_id})

    return load


def _bad_debt(ctx: CommandContext, owner_id: uuid.UUID) -> Any | None:
    row = _doc(SettlementRow)(ctx, owner_id)
    return row if row is not None and row.kind == "bad_debt" else None


register_owner(
    OwnerSpec(
        kind="voucher",
        noun="傳票",
        load=_voucher,
        readable=has_all("accounting:read"),
        writable=has_all("accounting:write"),
    )
)
register_owner(
    OwnerSpec(
        kind="expense",
        noun="費用單",
        load=_doc(ExpenseRow),
        # 沒有 accounting:read 時只看得到自己建立的費用單，掛到別人的要 accounting:write
        # （Ruling FINAL-I2-expense）
        readable=lambda ctx, row: has_all("expense:write")(ctx, row) and expenses.visible(ctx, row),
        writable=lambda ctx, row: (
            has_all("expense:write")(ctx, row) and expenses.manageable(ctx, row)
        ),
    )
)
register_owner(
    OwnerSpec(
        kind="receipt",
        noun="收款單",
        load=_doc(ReceiptRow),
        readable=has_all("arap:read"),
        writable=has_all("arap:write"),
    )
)
register_owner(
    OwnerSpec(
        kind="payment",
        noun="付款單",
        load=_doc(PaymentRow),
        readable=has_all("arap:read", "purchasing:read"),
        writable=has_all("arap:write", "purchasing:read"),
    )
)
register_owner(
    OwnerSpec(
        kind="bad_debt",
        noun="呆帳沖銷",
        load=_bad_debt,
        readable=has_all("arap:read"),
        writable=has_all("arap:write"),
    )
)
