"""通路轉接器：介面與登記處在 `base`；每個平台一個模組，匯入時以 `register_adapter` 登記。

本套件匯入時登記官網轉接器（`website`）；其他平台由各自的 Task 加入。
"""

from src.modules.channels.adapters import website as _website  # noqa: F401  (登記官網轉接器)
