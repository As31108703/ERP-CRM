"""綠界 `Data` 的加解密：來回一致（含中文），以及與官方文件範例逐字相同。"""

import pytest

from src.modules.einvoice.providers.ecpay.crypto import decrypt_data, encrypt_data
from src.modules.einvoice.providers.ecpay.stub import STUB_HASH_IV, STUB_HASH_KEY

# 綠界開發者文件「附錄：參數加密方式說明」https://developers.ecpay.com.tw/7958/
# （2026-11-17 查閱）公開的測試環境範例值，不是任何特店的金鑰
OFFICIAL_KEY = "ejCk326UnaZWKisg"
OFFICIAL_IV = "q9jcZX8Ib9LM8wYk"
OFFICIAL_PLAIN = {"Name": "Test", "ID": "A123456789"}
# 文件 3.1「特殊字元編碼後英文為大寫時加密結果」
OFFICIAL_UPPER = (
    "uvI4yrErM37XNQkXGAgRgJAgHn2t72jahaMZzYhWL1HmvH4WV18VJDP2i9pTbC+tby5nxVExLLFyAkbjbS2Dvg=="
)
# 文件 3.2「特殊字元編碼後英文為小寫時加密結果」
OFFICIAL_LOWER = (
    "ZD/z07UvdmL3aYz0tsVo+bFXF5VldNcns6ezyfea777KOmLiizrUNDYe+v1bh2QTT4AySf1NICgXxWXB6f7c6A=="
)


def test_roundtrip_and_official_vector():
    data = {
        "RelateNumber": "ABC123",
        "Items": [{"ItemName": "高山烏龍茶 300g", "ItemPrice": 10500, "ItemCount": 1.5}],
        "InvoiceRemark": "備註 & 符號 +/=?",
    }
    token = encrypt_data(data, STUB_HASH_KEY, STUB_HASH_IV)
    assert decrypt_data(token, STUB_HASH_KEY, STUB_HASH_IV) == data
    # 官方範例：加密結果逐字相同；大寫與小寫的百分比編碼都解得開
    assert encrypt_data(OFFICIAL_PLAIN, OFFICIAL_KEY, OFFICIAL_IV) == OFFICIAL_UPPER
    assert decrypt_data(OFFICIAL_UPPER, OFFICIAL_KEY, OFFICIAL_IV) == OFFICIAL_PLAIN
    assert decrypt_data(OFFICIAL_LOWER, OFFICIAL_KEY, OFFICIAL_IV) == OFFICIAL_PLAIN


def test_wrong_key_and_bad_lengths_do_not_leak():
    token = encrypt_data({"a": "秘密內容"}, STUB_HASH_KEY, STUB_HASH_IV)
    with pytest.raises(ValueError) as exc:
        decrypt_data(token, OFFICIAL_KEY, OFFICIAL_IV)
    assert "秘密" not in str(exc.value) and exc.value.__context__ is None
    with pytest.raises(ValueError) as exc:
        encrypt_data({}, "short", STUB_HASH_IV)
    assert "short" not in str(exc.value)
    with pytest.raises(ValueError):
        decrypt_data("不是 base64", STUB_HASH_KEY, STUB_HASH_IV)
