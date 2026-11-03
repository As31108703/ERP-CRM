"""統一編號（營利事業統一編號）檢查。

8 碼數字，依財政部的檢查碼規則：每一碼乘上權數 1、2、1、2、1、2、4、1，
乘積的十位數與個位數相加後加總。2023 年起採新制，總和可被 5 整除即合法
（舊制的可被 10 整除也一定可被 5 整除）。第 7 碼為 7 時，4 × 7 = 28，
2 + 8 = 10 可以視為 1 或 0，因此總和加 1 後可被 5 整除也合法。
"""

from src.core.problem import Problem

WEIGHTS = (1, 2, 1, 2, 1, 2, 4, 1)
LENGTH = 8
_DIGITS = frozenset("0123456789")


def _invalid() -> Problem:
    return Problem(422, "tax_id_invalid", "統一編號不正確，請確認 8 碼數字")


def _checksum(digits: str) -> int:
    total = 0
    for ch, weight in zip(digits, WEIGHTS, strict=True):
        product = int(ch) * weight
        total += product // 10 + product % 10
    return total


def validate(value: object) -> str:
    """合法時回傳原值；不是 8 碼半形數字或檢查碼不符時 422 tax_id_invalid。"""
    if not isinstance(value, str) or len(value) != LENGTH or not set(value) <= _DIGITS:
        raise _invalid()
    total = _checksum(value)
    if total % 5 == 0 or (value[6] == "7" and (total + 1) % 5 == 0):
        return value
    raise _invalid()
