"""摘要用的格式（白話、整數元加千分位）。"""

from datetime import date

from src.modules.erp.accounting.voucher import messages


def yuan(n: int) -> str:
    """整數元加千分位，例如 10500 → 「10,500」。"""
    return messages.yuan(n)


def md(d: date) -> str:
    """月／日，例如 2026-11-05 → 「11/5」。"""
    return f"{d.month}/{d.day}"


def month(period: str) -> int:
    """`202611` → 11。"""
    return int(period[4:6])
