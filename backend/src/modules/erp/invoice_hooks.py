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


def applies(handler: object, ctx: CommandContext) -> bool:
    """處理器是否適用這家公司：處理器可以宣告 `enabled(ctx)`（例如公司沒有啟用電子發票時回
    False，裁定 R-15），沒有宣告視為適用。門市發票登錄的處理器（`store_invoice_hooks`）共用。"""
    enabled = getattr(handler, "enabled", None)
    return enabled is None or bool(enabled(ctx))


def for_company(ctx: CommandContext) -> InvoiceRequestHandler | None:
    """已登記而且適用這家公司的處理器（見 `applies`）。"""
    handler = current()
    return handler if handler is not None and applies(handler, ctx) else None
