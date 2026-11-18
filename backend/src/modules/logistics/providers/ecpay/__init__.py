"""綠界物流轉接器：`checkmac`（檢查碼）、`client`（表單呼叫與錯誤分類）、`codes`（物流子類型與
狀態代碼的翻譯）、`adapter`（`EcpayLogisticsAdapter`）、`stub`／`stub_server`（測試替身）。

匯入時登記轉接器的能力（`EcpayLogisticsSpec`，任何模式都可以）與憑證種類 `ecpay_logistics`。
"""

from src.modules.logistics.adapters.base import register_logistics_adapter
from src.modules.logistics.providers.ecpay.adapter import (
    CREDENTIAL_FIELDS,
    CREDENTIAL_KIND,
    CREDENTIAL_LABELS,
    EcpayLogisticsSpec,
)
from src.platform import credentials

register_logistics_adapter(EcpayLogisticsSpec())
credentials.register_kind(CREDENTIAL_KIND, CREDENTIAL_FIELDS, "hash_key", CREDENTIAL_LABELS)
