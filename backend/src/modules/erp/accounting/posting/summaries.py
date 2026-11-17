"""摘要用的格式（白話）；整數元加千分位用 `voucher.messages.yuan`。"""

from datetime import date


def md(d: date) -> str:
    """月／日，例如 2026-11-05 → 「11/5」。"""
    return f"{d.month}/{d.day}"


def month(period: str) -> int:
    """`202611` → 11。"""
    return int(period[4:6])
