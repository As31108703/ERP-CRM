"""官網轉接器（細部設計 §5.4、§5.11）：官網訂單來自開放 API，不上傳報表、也不向官網抓單。

與平台訂單走同一套進件與「待處理」；開放 API 的路由與驗證在 Task 8 接上。
"""

from typing import ClassVar

from src.modules.channels.adapters.base import BaseAdapter, register_adapter


class WebsiteAdapter(BaseAdapter):
    kind: ClassVar[str] = "website"
    capabilities: ClassVar[frozenset[str]] = frozenset({"open_api"})
    credential_kind: ClassVar[str | None] = None
    sku_fix_hint: ClassVar[str] = "請官網工程師在送出訂單時，把商品貨號填成本系統的商品編號"
    rate_per_second: ClassVar[float] = 0.0


register_adapter(WebsiteAdapter())
