"""綠界物流的檢查碼（CheckMacValue，MD5）。

官方範例取自綠界開發者文件「物流整合 API／附錄／檢查碼機制說明」
https://developers.ecpay.com.tw/7424.md （2026-11-19 查閱）：範例的參數、金鑰與結果逐字抄錄。
範例的金鑰是綠界公開的 C2C 測試特店值（「測試介接資訊」https://developers.ecpay.com.tw/7398.md），
不是任何真實帳號。
"""

import hashlib

from src.modules.logistics.providers.ecpay import checkmac

OFFICIAL_PARAMS = {
    "MerchantID": "2000933",
    "MerchantTradeNo": "A20130312153023",
    "MerchantTradeDate": "2013/03/12 15:30:23",
    "LogisticsType": "CVS",
    "LogisticsSubType": "FAMIC2C",
    "GoodsAmount": "1000",
    "IsCollection": "N",
    "ServerReplyURL": "https://www.ecpay.com.tw/ServerReplyURL",
    "SenderName": "寄件者姓名",
    "ReceiverName": "收件者姓名",
    "ReceiverStoreID": "001779",
}
OFFICIAL_KEY = "XBERn1YOvpM9nfZc"
OFFICIAL_IV = "h1ONHk4P4yqbl5LK"
OFFICIAL_RESULT = "692FD6E2CDB539CCDB7206C76DC239AD"


def test_official_example_vector():
    assert checkmac.compute(OFFICIAL_PARAMS, OFFICIAL_KEY, OFFICIAL_IV) == OFFICIAL_RESULT
    # 參數順序不影響；已帶的 CheckMacValue 不參與計算
    reordered = dict(reversed(list(OFFICIAL_PARAMS.items())))
    reordered[checkmac.FIELD] = "anything"
    assert checkmac.compute(reordered, OFFICIAL_KEY, OFFICIAL_IV) == OFFICIAL_RESULT


def test_verify_constant_time_and_tamper():
    signed = checkmac.sign(OFFICIAL_PARAMS, OFFICIAL_KEY, OFFICIAL_IV)
    assert signed[checkmac.FIELD] == OFFICIAL_RESULT
    assert checkmac.verify(signed, OFFICIAL_KEY, OFFICIAL_IV)
    # 大小寫不拘
    lower = {**signed, checkmac.FIELD: OFFICIAL_RESULT.lower()}
    assert checkmac.verify(lower, OFFICIAL_KEY, OFFICIAL_IV)
    # 檢查碼錯一碼、內容改一個字、金鑰不同、沒帶檢查碼
    wrong = OFFICIAL_RESULT[:-1] + ("0" if OFFICIAL_RESULT[-1] != "0" else "1")
    assert not checkmac.verify({**signed, checkmac.FIELD: wrong}, OFFICIAL_KEY, OFFICIAL_IV)
    assert not checkmac.verify({**signed, "GoodsAmount": "1001"}, OFFICIAL_KEY, OFFICIAL_IV)
    assert not checkmac.verify(signed, OFFICIAL_IV, OFFICIAL_KEY)
    assert not checkmac.verify(OFFICIAL_PARAMS, OFFICIAL_KEY, OFFICIAL_IV)


def test_sort_is_case_insensitive():
    """排序依官方 SDK 的 `strcasecmp`（不分大小寫）：`CollectionAmount` 在 `CVSPaymentNo` 前面
    （分大小寫時 `CVS…` 會排在前面）。"""
    params = {"CVSPaymentNo": "1", "CollectionAmount": "2"}
    raw = "hashkey%3dk%26collectionamount%3d2%26cvspaymentno%3d1%26hashiv%3dv"
    expected = hashlib.md5(raw.encode()).hexdigest().upper()  # noqa: S324
    assert checkmac.compute(params, "K", "V") == expected
    ordinal = "hashkey%3dk%26cvspaymentno%3d1%26collectionamount%3d2%26hashiv%3dv"
    assert checkmac.compute(params, "K", "V") != hashlib.md5(ordinal.encode()).hexdigest().upper()  # noqa: S324


def test_dotnet_url_encoding():
    """轉換表（https://developers.ecpay.com.tw/7446.md）的「.NET 編碼(ecpay)」欄：`-_.!*()` 不編碼、
    空白變 `+`、`~` 編成 `%7e`。"""
    params = {"A": "a-b_c.d!e*f(g)h i~j@k"}
    expected_raw = "hashkey%3dk%26a%3da-b_c.d!e*f(g)h+i%7ej%40k%26hashiv%3dv"
    expected = hashlib.md5(expected_raw.encode()).hexdigest().upper()  # noqa: S324
    assert checkmac.compute(params, "K", "V") == expected
