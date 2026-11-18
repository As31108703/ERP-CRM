"""報表辨識的唯一性（裁定 R-32）：`tests/fixtures/channels` 的每一份報表檔都恰好被一個轉接器的
一種報表認得，而且是檔名前綴的那個轉接器。後續加入轉接器或報表格式（Task 14 的撥款報表）時，
這個測試保證辨識不會變得模稜兩可。

另含 mo店+ E106 的端對端匯入（Task 9；Task 18 的端對端情境沿用同一份測試檔，裁定 R-31）。
"""

from typing import Any

import pytest

from src.modules.channels.imports.detect import detect_file
from tests.erp.channels import fixture_builder as fb
from tests.erp.channels.helpers import ChnUser

REPORTS = sorted(p for p in fb.FIXTURES.iterdir() if p.suffix in (".csv", ".xlsx"))


def test_fixtures_present():
    assert REPORTS, "tests/fixtures/channels 沒有任何報表檔"
    names = {p.name for p in REPORTS}
    for kind in fb.REPORTS:
        assert fb.report_path(kind).name in names


@pytest.mark.parametrize("path", REPORTS, ids=lambda p: p.name)
def test_each_fixture_detected_by_exactly_one_adapter(path):
    found = detect_file(path.name, path.read_bytes())
    assert len(found.candidates) == 1, [c.import_kind for c in found.candidates]
    (candidate,) = found.candidates
    assert path.name.startswith(f"{candidate.adapter_kind}_"), candidate.adapter_kind


def _sales_orders(user: ChnUser) -> list[dict[str, Any]]:
    return user.rows(
        "SELECT channel_order_no, invoice_by FROM sal_order "
        "WHERE workspace_id = :c ORDER BY channel_order_no",
        c=user.company_id,
    )


def test_momo_store_import_end_to_end(chn_owner: ChnUser):
    chn_owner.ready_channels()
    account = chn_owner.channel_account("momo_store", "momo 測試商店")
    for code in ("A001", "A002", "A003"):
        chn_owner.item(code, qty_on_hand=10)  # 第 3 張已出貨，進件時直接出貨
    path = fb.report_path("momo_store")
    out = chn_owner.ok(chn_owner.upload_report(path.read_bytes(), path.name))
    assert out["import_kind"] == "channel_orders_momo_store"
    assert out["label"] == "mo店+ E106 訂單總覽"
    assert out["channel_account_id"] == account
    summary = chn_owner.import_summary(out["batch_id"])
    assert summary["orders"]["new"] == 3 and summary["orders"]["attention"] == 0
    assert summary["unparsable_rows"] == 0

    chn_owner.ok(chn_owner.confirm_import(out["batch_id"]))
    chn_owner.run_jobs()
    progress = chn_owner.import_summary(out["batch_id"])["progress"]
    assert progress == {"status": "done", "total": 3, "done": 3, "failed": 0}
    expected_ids = [o["source"]["external_order_id"] for o in fb.expected_of("momo_store")]
    orders = _sales_orders(chn_owner)
    assert [o["channel_order_no"] for o in orders] == sorted(expected_ids)
    # mo店+ 預設 momo 代開：平台開給消費者，商家定期開一張給 momo
    assert {o["invoice_by"] for o in orders} == {"platform_periodic"}
    assert chn_owner.attention_count()["total"] == 0
