"""新臺幣金額與營業稅計算元件的單元測試；純計算，不碰資料庫。"""

from collections.abc import Iterator
from decimal import Decimal

import pytest

from src.core.tax import DEFAULT_TAX_RATE, add_tax, split_inclusive
from src.core.twd import format_twd, line_total_cents, round_dollars


# 本模組必須維持不碰資料庫：只測純函式，若日後加入需要資料庫的測試，請移除這個覆寫或改放其他檔案
@pytest.fixture(autouse=True)
def _truncate_tables() -> Iterator[None]:
    # 覆寫 conftest 的同名 autouse fixture：這裡只測純函式，不需要建立測試資料庫
    yield


def test_add_tax_taxable() -> None:
    assert add_tax(1000, "taxable") == (1000, 50, 1050)


def test_add_tax_rounds_half_up_to_dollars() -> None:
    assert add_tax(1, "taxable") == (1, 0, 1)  # 0.05 元四捨五入為 0
    assert add_tax(10, "taxable") == (10, 1, 11)  # 0.5 元進位


def test_split_inclusive_taxable() -> None:
    assert split_inclusive(1050, "taxable") == (1000, 50, 1050)
    assert split_inclusive(100, "taxable") == (95, 5, 100)


def test_zero_rated_and_exempt_have_no_tax() -> None:
    assert add_tax(1000, "zero_rated") == (1000, 0, 1000)
    assert add_tax(1000, "exempt") == (1000, 0, 1000)
    assert split_inclusive(1000, "zero_rated") == (1000, 0, 1000)
    assert split_inclusive(1000, "exempt") == (1000, 0, 1000)


def test_rate_is_a_parameter() -> None:
    assert DEFAULT_TAX_RATE == Decimal("0.05")
    assert add_tax(1000, "taxable", Decimal("0.1")) == (1000, 100, 1100)
    assert split_inclusive(1100, "taxable", Decimal("0.1")) == (1000, 100, 1100)


def test_unknown_tax_type_rejected() -> None:
    with pytest.raises(ValueError):
        add_tax(1000, "vat")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        split_inclusive(1000, "vat")  # type: ignore[arg-type]


def test_float_amounts_rejected() -> None:
    with pytest.raises(TypeError):
        add_tax(10.5, "taxable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        round_dollars(12.5)  # type: ignore[arg-type]


def test_round_dollars_half_up() -> None:
    assert round_dollars(1250) == 13
    assert round_dollars(1249) == 12
    assert round_dollars(-1250) == -13


def test_line_total_cents() -> None:
    assert line_total_cents(1250, 3) == 3750
    assert round_dollars(line_total_cents(1250, 3)) == 38


def test_format_twd() -> None:
    assert format_twd(1234567) == "NT$ 1,234,567"
    assert format_twd(1234) == "NT$ 1,234"
    assert format_twd(-1234) == "-NT$ 1,234"
    assert format_twd(0) == "NT$ 0"


def test_negative_amounts_are_symmetric() -> None:
    assert add_tax(-10, "taxable") == (-10, -1, -11)
    assert split_inclusive(-1050, "taxable") == (-1000, -50, -1050)
    assert split_inclusive(-30, "taxable") == (-29, -1, -30)


def test_float_rate_rejected() -> None:
    with pytest.raises(TypeError):
        add_tax(1000, "taxable", 0.05)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        split_inclusive(1050, "taxable", 0.05)  # type: ignore[arg-type]
    assert add_tax(1000, "taxable", "0.05") == (1000, 50, 1050)  # type: ignore[arg-type]


def test_very_large_amounts_round_without_error() -> None:
    big = 10**40
    assert round_dollars(big * 100 + 50) == big + 1
    assert add_tax(big, "taxable") == (big, big // 20, big + big // 20)
