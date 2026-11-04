"""值的通用正規化（細部設計 §5.18 第 4 項）。這些是格式規則，不是別名表。

- 數字：NFKC（全形轉半形），去掉千分位、空白、`NT$`、`$`；`-100` 與 `(100)` 都是負數。
  不接受指數、NaN 或其他文字。
- 日期：西元（`2026-11-04`、`2026/11/4`、`2026.11.4`、`20261104`、`2026年11月4日`）、
  民國（`115/11/04`、`1151104`、`民國115年11月4日`）與 Excel 日期序號（1–5 位數字，
  可有小數；只限 XLSX 的數字儲存格，`serial=True`）。後面接時間（`2026-11-04 08:00:00`）時只取日期。
"""

import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

_DIGITS = re.compile(r"\d+(\.\d*)?|\.\d+", re.ASCII)
_PAREN = re.compile(r"\((.*)\)")
_SEPARATED = re.compile(r"(\d{2,4})[/.-](\d{1,2})[/.-](\d{1,2})", re.ASCII)
_SERIAL = re.compile(r"\d{1,5}(\.\d+)?", re.ASCII)
_ROC_OFFSET = 1911
_EXCEL_EPOCH = date(1899, 12, 30)
# Excel 日期序號的合理範圍：1900-01-01 到 9999-12-31
_SERIAL_MAX = 2958465


def parse_number(s: str) -> Decimal | None:
    text = re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", s))
    negative = False
    match = _PAREN.fullmatch(text)
    if match:
        negative, text = True, match.group(1)
    sign = ""
    if text[:1] in ("+", "-"):
        sign, text = text[:1], text[1:]
    if text.casefold().startswith("nt$"):
        text = text[3:]
    elif text.startswith("$"):
        text = text[1:]
    if not sign and text[:1] in ("+", "-"):
        sign, text = text[:1], text[1:]
    if not _DIGITS.fullmatch(text) or (negative and sign):
        return None
    try:
        value = Decimal(sign + text)
    except InvalidOperation:
        return None
    return -value if negative else value


def _make(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(s: str, *, serial: bool = False) -> date | None:
    """`serial=True` 只給 XLSX 的數字儲存格：1–5 位數字視為 Excel 日期序號。文字的數字
    （例如 CSV 或 XLSX 文字格式的 "3"）不是日期。"""
    text = unicodedata.normalize("NFKC", s).strip()
    if not text:
        return None
    text = text.split()[0].split("T")[0]
    text = text.removeprefix("民國")
    text = text.replace("年", "/").replace("月", "/").removesuffix("日")
    match = _SEPARATED.fullmatch(text)
    if match:
        year, month, day = (int(g) for g in match.groups())
        if len(match.group(1)) < 4:
            year += _ROC_OFFSET
        return _make(year, month, day)
    if text.isascii() and text.isdigit() and len(text) == 8:
        return _make(int(text[:4]), int(text[4:6]), int(text[6:]))
    if text.isascii() and text.isdigit() and len(text) == 7:
        return _make(int(text[:3]) + _ROC_OFFSET, int(text[3:5]), int(text[5:]))
    if serial and _SERIAL.fullmatch(text):
        serial = int(Decimal(text))
        if 1 <= serial <= _SERIAL_MAX:
            return _EXCEL_EPOCH + timedelta(days=serial)
    return None
