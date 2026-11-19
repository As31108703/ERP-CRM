"""綠界物流的代碼（對外部規格的翻譯，Global Constraints 允許的對照表；只放在這裡）。

來源（2026-11-19 查閱）：
- 物流方式一覽表 https://developers.ecpay.com.tw/7442.md 與門市訂單建立
  https://developers.ecpay.com.tw/8809.md 的 `LogisticsSubType`（OKMARTC2C 只出現在建單頁）。
- 物流狀態代碼：開發者文件的「物流狀態代碼一覽表」https://developers.ecpay.com.tw/7440.md 是圖片，
  連到的代碼表檔已失效（404）；表格內容取自綠界官方 GitHub 的同一份檔案
  `ECPay/ECPay-API-Skill/scripts/SDK_PHP/example/Logistics/logistics_status.xlsx`
  （欄位：物流類型、物流廠商、物流貨態代碼、訊息）。常用代碼另與「物流狀態通知」
  https://developers.ecpay.com.tw/7420.md 第 7 點的表核對過（2030／3024 到物流中心、
  2063／2073／3018 到店、2067／3022 取件、2074／3020 七天未取、2098 重新配達取件門市、
  2099 重新配達寄件門市）。
- 同一個代碼在超商（CVS）與宅配（HOME）可能意思不同（例如 5004：萊爾富「賣家未取包裹，待申請
  退回」、黑貓「一般單退回」），所以 `status_of` 先看物流類型。同一類型內，代碼表裡各超商共用的
  代碼意思相同。

只翻譯意思明確的里程碑；異常、遺失、門市關轉等狀態不在表內（`status_of` 回 None：照樣記下
貨態事件，不改託運單狀態，由人處理）。綠界說「各物流商貨態代碼會不定時更新」，新的代碼同樣
回 None。
"""

# 物流子類型 → （物流業者 `cvs_*`、寄送方式）。UNIMARTFREEZE（7-ELEVEN 冷凍店取）第一版不開放
SUB_TYPES: dict[str, tuple[str, str]] = {
    "FAMI": ("cvs_family", "cvs_b2c"),
    "UNIMART": ("cvs_711", "cvs_b2c"),
    "HILIFE": ("cvs_hilife", "cvs_b2c"),
    "FAMIC2C": ("cvs_family", "cvs_c2c"),
    "UNIMARTC2C": ("cvs_711", "cvs_c2c"),
    "HILIFEC2C": ("cvs_hilife", "cvs_c2c"),
    "OKMARTC2C": ("cvs_ok", "cvs_c2c"),
}
# 建單要帶 CollectionAmount 而且要等於 GoodsAmount 的子類型（8809「CollectionAmount」）
COLLECTION_EQUALS_GOODS = frozenset({"UNIMART", "UNIMARTC2C"})
# 建單時 GoodsName 與 SenderCellPhone 不可空白的子類型（8809）
NEEDS_GOODS_NAME = frozenset({"UNIMARTC2C", "HILIFEC2C", "OKMARTC2C"})
# 7-ELEVEN 交貨便代碼 = CVSPaymentNo + CVSValidationNo（8809、7418 的注意事項）
VALIDATION_NO_SUB_TYPES = frozenset({"UNIMARTC2C"})

# 列印託運單的端點（7406、8848、8858、8875）。OK 超商 C2C 的列印頁不在開發者文件的目錄內，
# 路徑取自官方 GitHub guides/06-logistics-domestic.md
PRINT_PATHS: dict[str, str] = {
    "UNIMARTC2C": "/Express/PrintUniMartC2COrderInfo",
    "FAMIC2C": "/Express/PrintFAMIC2COrderInfo",
    "HILIFEC2C": "/Express/PrintHILIFEC2COrderInfo",
    "OKMARTC2C": "/Express/PrintOKMARTC2COrderInfo",
    "FAMI": "/helper/printTradeDocument",
    "UNIMART": "/helper/printTradeDocument",
    "HILIFE": "/helper/printTradeDocument",
}

_CVS: dict[str, str] = {
    # 綠界已收到訂單、上傳或傳送物流成功
    **dict.fromkeys(("300", "310", "311", "2001", "2024"), "created"),
    # 物流中心驗收成功、理貨中、賣家已到門市寄件（C2C）
    **dict.fromkeys(("2030", "3024", "2041", "2068", "3032"), "in_transit"),
    # 包裹配達取件門市、配達指定取件門市、重新配達取件門市
    **dict.fromkeys(("2063", "2073", "3018", "3029", "2098"), "arrived_store"),
    # 買家已到店取貨
    **dict.fromkeys(("2067", "3022"), "delivered"),
    # 買家未取：將退回／已退回物流中心、包裹退至物流中心、退至寄件門市、重新配達寄件門市
    **dict.fromkeys(
        (
            "2065",
            "2074",
            "3020",
            "2076",
            "2078",
            "3025",
            "2055",
            "7255",
            "2072",
            "3019",
            "3031",
            "2099",
        ),
        "returning",
    ),
    # 賣家已取退回包裹
    **dict.fromkeys(("2070", "3023"), "returned"),
    # 訂單超過驗收期限（賣家未出貨）
    **dict.fromkeys(("2036", "7013"), "failed"),
}

_HOME: dict[str, str] = {
    **dict.fromkeys(("300", "310", "311", "320"), "created"),
    # 黑貓：轉運中、配送中、預備配送中；郵局：交寄、運轉中、投遞中
    **dict.fromkeys(("3001", "3006", "3120", "3301", "3312", "3313"), "in_transit"),
    # 黑貓：配完；郵局：投遞成功、i 郵箱取件成功
    **dict.fromkeys(("3003", "3307", "3308", "3309"), "delivered"),
    # 郵局：退回投遞中
    **dict.fromkeys(("3311",), "returning"),
    # 郵局：已退回寄件人；黑貓：退貨配完
    **dict.fromkeys(("3310", "5008"), "returned"),
}

_BY_TYPE: dict[str, dict[str, str]] = {"CVS": _CVS, "HOME": _HOME}


def logistics_type_of(value: str) -> str:
    """`CVS`／`HOME`；查詢 API 回傳的 `CVS_UNIMART` 這種寫法取底線前的部分。"""
    return value.strip().upper().split("_", 1)[0]


def status_of(logistics_type: str, rtn_code: str) -> str | None:
    """綠界的物流類型（`CVS`、`HOME`，或查詢回傳的 `CVS_UNIMART`）與狀態代碼 → 本系統的狀態
    （`created|in_transit|arrived_store|delivered|returning|returned|failed`）；
    沒有列出的回 None。"""
    table = _BY_TYPE.get(logistics_type_of(logistics_type or ""))
    if table is None:
        return None
    return table.get(str(rtn_code).strip())


def sub_type_for(carrier: str, service: str) -> str | None:
    """物流業者與寄送方式 → 物流子類型（`SUB_TYPES` 反查；沒有時 None）。"""
    return next((k for k, v in SUB_TYPES.items() if v == (carrier, service)), None)
