"""通路平台在電子發票畫面上的名稱（Task 7；裁定 R-38：產品顯示規則，不用來比對任何資料）。

`PLATFORM_NAMES` 以子專案 2 通路帳號的 `kind` 為鍵，給「請到{平台}加值中心開立…」這類句子用；
`channels.KIND_LABELS`（例如「momo 店家」「蝦皮購物」）是通路種類的名稱，放進這類句子不通順。
新增通路種類時與 Task 9 的 `channel_modes.MODES` 一起補上；沒有列出的種類以通路帳號的顯示名稱
代替（`platform_name`）。
"""

PLATFORM_NAMES: dict[str, str] = {
    "shopee": "蝦皮",
    "momo_store": "momo",
    "momo_supplier": "momo",
    "pchome_24h": "PChome",
}


def platform_name(kind: str | None, display_name: str | None) -> str:
    """通路平台的名稱；沒有列出的種類用通路帳號的顯示名稱，兩者都沒有時是「平台」。"""
    if kind is not None and kind in PLATFORM_NAMES:
        return PLATFORM_NAMES[kind]
    return display_name or "平台"
