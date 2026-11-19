"""通路轉接器：介面與登記處在 `base`；每個平台一個模組，匯入時以 `register_adapter` 登記。

本套件匯入時登記官網（`website`）、蝦皮（`shopee`，Task 7）、momo 商店、momo 購物網供應商與
PChome 24h（Task 9）轉接器。
"""

from src.modules.channels.adapters import momo_store as _momo_store  # noqa: F401
from src.modules.channels.adapters import momo_supplier as _momo_supplier  # noqa: F401
from src.modules.channels.adapters import pchome_24h as _pchome_24h  # noqa: F401
from src.modules.channels.adapters import shopee as _shopee  # noqa: F401  (登記蝦皮轉接器)
from src.modules.channels.adapters import website as _website  # noqa: F401  (登記官網轉接器)
