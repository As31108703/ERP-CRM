"""密碼規則與 argon2id 雜湊。"""

from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from src.core.ids import token_hex
from src.core.problem import Problem

MIN_LENGTH = 12
# 上限只為了避免超長輸入拖慢雜湊，不是強度規則
MAX_LENGTH = 1024

# argon2-cffi 的預設就是 argon2id（RFC 9106 建議的低記憶體參數）
_HASHER = PasswordHasher()


def check_policy(password: object) -> str:
    """至少 12 個字元（以字元計，不是位元組），不限制字元種類。不符時 422 password_weak。

    錯誤訊息只說明規則，不帶入輸入的值。"""
    if not isinstance(password, str) or not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        raise Problem(422, "password_weak", f"密碼至少需要 {MIN_LENGTH} 個字元")
    return password


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


@cache
def _dummy_hash() -> str:
    return _HASHER.hash(token_hex(16))


def verify(password_hash: str | None, password: object) -> bool:
    """比對密碼。帳號不存在時傳 None，仍做一次同樣成本的雜湊，讓回應時間不透露帳號是否存在。"""
    candidate = password if isinstance(password, str) else ""
    try:
        return (
            _HASHER.verify(password_hash or _dummy_hash(), candidate) and password_hash is not None
        )
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    return _HASHER.check_needs_rehash(password_hash)
