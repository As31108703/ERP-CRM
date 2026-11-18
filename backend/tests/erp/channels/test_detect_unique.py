"""報表辨識的唯一性（裁定 R-32）：`tests/fixtures/channels` 的每一份報表檔都恰好被一個轉接器的
一種報表認得。後續加入轉接器或報表格式（Task 9、14）時，這個測試保證辨識不會變得模稜兩可。"""

import pytest

from src.modules.channels.imports.detect import detect_file
from tests.erp.channels.fixture_builder import FIXTURES

REPORTS = sorted(p for p in FIXTURES.iterdir() if p.suffix in (".csv", ".xlsx"))


def test_fixtures_present():
    assert REPORTS, "tests/fixtures/channels 沒有任何報表檔"


@pytest.mark.parametrize("path", REPORTS, ids=lambda p: p.name)
def test_detect_unique(path):
    found = detect_file(path.name, path.read_bytes())
    assert len(found.candidates) == 1, [c.import_kind for c in found.candidates]
