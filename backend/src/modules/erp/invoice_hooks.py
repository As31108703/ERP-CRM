"""發票請求的處理器掛鉤（子專案 2 §5.12，藍圖 #31–#33）。

發票請求由本子專案擁有，子專案 4 以 `register(handler)` 註冊處理器把請求變成發票；
這裡不知道子專案 4 的存在。沒有處理器時請求停在 `pending`。

- `accept(ctx, request)`：寫入請求後在同一個交易內呼叫；以 request id 冪等。
  拋出例外時整個命令回滾（請求也不存在）。
- `withdraw(ctx, request)`：`request` 是新寫入的撤回請求（`kind = "withdraw"`，
  `original_request_id` 指向要撤回的請求）；回 `too_late`（發票已送到加值中心或已開立）時
  呼叫端回 409 `invoice_in_progress`。
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from src.platform.context import CommandContext

if TYPE_CHECKING:
    from src.modules.erp.invoice_requests import InvoiceRequestRow


@dataclass(frozen=True)
class AcceptResult:
    accepted: bool
    note: str | None = None


class InvoiceRequestHandler(Protocol):
    def accept(self, ctx: CommandContext, request: "InvoiceRequestRow") -> AcceptResult: ...

    def withdraw(
        self, ctx: CommandContext, request: "InvoiceRequestRow"
    ) -> Literal["withdrawn", "too_late"]: ...


_HANDLER: list[InvoiceRequestHandler] = []


def register(handler: InvoiceRequestHandler) -> None:
    """註冊處理器（只有一個；再註冊時取代原本的）。"""
    _HANDLER[:] = [handler]


def current() -> InvoiceRequestHandler | None:
    return _HANDLER[0] if _HANDLER else None


def clear() -> None:
    _HANDLER.clear()
