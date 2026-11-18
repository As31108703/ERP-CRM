"""`platform/secretbox`：唯一的 HKDF＋Fernet 加密元件；TOTP 金鑰改用它之後舊資料仍可解密。"""

import base64

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config.settings import Settings
from src.modules.auth import totp
from src.platform import secretbox


def _old_totp_encrypt(settings: Settings, secret: str) -> str:
    """改寫前 `auth/totp.py` 的加密方式（原樣照抄），代表資料庫裡既有的 TOTP 金鑰。"""
    key = settings.app.secret_key
    assert key is not None
    derived = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"erpcrm totp secret"
    ).derive(key.get_secret_value().encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived)).encrypt(secret.encode("ascii")).decode("ascii")


def test_existing_totp_secret_still_decrypts(prod_settings: Settings):
    secret = totp.new_secret()
    stored = _old_totp_encrypt(prod_settings, secret)
    assert totp.decrypt_secret(prod_settings, stored) == secret
    # 新寫入的也能以舊方式的金鑰解開（兩者是同一把金鑰）
    fresh = totp.encrypt_secret(prod_settings, secret)
    assert secretbox.decrypt_text(prod_settings, b"erpcrm totp secret", fresh) == secret


def test_purposes_are_separate(prod_settings: Settings):
    token = secretbox.encrypt_text(prod_settings, b"erpcrm carrier id", "/ABC1234")
    assert "ABC1234" not in token
    assert secretbox.decrypt_text(prod_settings, b"erpcrm carrier id", token) == "/ABC1234"
    with pytest.raises(secretbox.DecryptError) as exc:
        secretbox.decrypt_text(prod_settings, b"erpcrm totp secret", token)
    assert "ABC1234" not in str(exc.value)
    with pytest.raises(RuntimeError, match="TOTP"):
        totp.decrypt_secret(prod_settings, token)


def test_bound_encryption(prod_settings: Settings):
    purpose = b"test bound"
    token = secretbox.encrypt_bound(prod_settings, purpose, "秘密值", bind="a|1")
    assert "秘密值" not in token
    assert secretbox.decrypt_bound(prod_settings, purpose, token, bind="a|1") == "秘密值"
    with pytest.raises(secretbox.BindingMismatch) as exc:
        secretbox.decrypt_bound(prod_settings, purpose, token, bind="b|1")
    assert "秘密值" not in str(exc.value)
    # 用途不同解不開；未綁定的密文不能當成綁定的密文
    with pytest.raises(secretbox.DecryptError):
        secretbox.decrypt_bound(prod_settings, b"other", token, bind="a|1")
    plain = secretbox.encrypt_text(prod_settings, purpose, "秘密值")
    with pytest.raises(secretbox.DecryptError):
        secretbox.decrypt_bound(prod_settings, purpose, plain, bind="a|1")


def test_bound_decrypt_errors_keep_no_context(prod_settings: Settings):
    purpose = b"test bound"
    # 能解開但不是綁定格式（JSON 解析失敗、或格式不符）：例外鏈不留下解密內容
    for plain in ("秘密值-not-json", '{"x": "秘密值"}'):
        token = secretbox.encrypt_text(prod_settings, purpose, plain)
        with pytest.raises(secretbox.DecryptError) as exc:
            secretbox.decrypt_bound(prod_settings, purpose, token, bind="a|1")
        assert exc.value.__context__ is None and exc.value.__cause__ is None
        assert "秘密值" not in str(exc.value)
    # 解出的位元組不是 UTF-8：UnicodeDecodeError（帶著原始位元組）不留在例外鏈
    import base64 as _b64

    from cryptography.fernet import Fernet as _Fernet

    raw = _Fernet(_b64.urlsafe_b64encode(secretbox.derive_key(prod_settings, purpose)))
    token = raw.encrypt(b"\xff\xfesecret-bytes").decode("ascii")
    with pytest.raises(secretbox.DecryptError) as exc:
        secretbox.decrypt_text(prod_settings, purpose, token)
    assert exc.value.__context__ is None and exc.value.__cause__ is None
