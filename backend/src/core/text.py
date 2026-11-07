"""文字的通用機械正規化（零維護規則，不含任何對照表）。"""

import unicodedata

_ASCII_DIGITS = frozenset("0123456789")


def digits_only(s: str) -> str:
    """NFKC 之後只留下 ASCII 數字 0–9（全形數字會先轉成半形；其他字元一律丟棄）。

    條碼、銀行帳號與手機號碼的比對共用這個函式，三處「對得上」的定義完全相同。"""
    return "".join(ch for ch in unicodedata.normalize("NFKC", s) if ch in _ASCII_DIGITS)
