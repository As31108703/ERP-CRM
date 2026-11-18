"""託運單號檔案（子專案 5 Task 11）：點選欄位、背景寫入、重新匯入是已存在、找不到的訂單。"""

from typing import Any

import pytest
from sqlalchemy import text

from src.modules.logistics import consignments
from src.modules.logistics.tracking_import import JOB_KIND
from src.platform.context import CommandContext
from tests.erp.logistics.helpers import LogUser

KIND = "logistics_tracking"


def _csv(rows: list[tuple[str, str]]) -> bytes:
    lines = ["單號,託運編號", *(f"{a},{b}" for a, b in rows)]
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_mapping_job_and_reimport(shop: LogUser) -> None:
    orders = [shop.accepted() for _ in range(3)]
    rows = [
        (orders[0]["external_order_id"], "8012345601"),
        (orders[1]["doc_no"], "8012345602"),
        (orders[2]["external_order_id"], "8012345603"),
    ]
    data = _csv(rows)
    batch_id = shop.upload_import(KIND, data, {"carrier": "hct"}, file_name="hct.csv")
    batch = shop.import_batch(batch_id)
    assert batch["status"] == "needs_mapping"
    assert set(batch["unmapped_required"]) == {"order_no", "tracking_no"}

    res = shop.import_verb(
        batch_id, "mapping", {"header_row": 0, "columns": {"order_no": 0, "tracking_no": 1}}
    )
    assert res.status_code == 200, res.text
    batch = shop.import_batch(batch_id)
    assert batch["status"] == "checked"
    assert batch["summary"]["ok"] == 3, batch["summary"]
    res = shop.import_verb(batch_id, "confirm")
    assert res.status_code == 200, res.text
    shop.run_jobs()
    for order, (_ref, number) in zip(orders, rows, strict=True):
        [shipment] = shop.shipments_of(order["sales_order_id"])
        assert (shipment["status"], shipment["tracking_no"]) == ("posted", number)
    result = shop.import_batch(batch_id)["result"]
    assert result == {"rows": 3, "done": 3, "failed": [], "finished": True}
    sources = {r["source"] for r in shop.rows("SELECT source FROM consignment_event")}
    assert sources == {"file"}
    [audit] = shop.rows(
        "SELECT actor_kind, on_behalf_of_account_id FROM audit_log "
        "WHERE event = 'consignment.attach_tracking' LIMIT 1"
    )
    assert audit["actor_kind"] == "system"
    assert str(audit["on_behalf_of_account_id"]) == str(shop.account_id)

    # 同一個檔案再匯入：欄位沿用上次的設定，三列都是已存在
    again = shop.upload_import(KIND, data, {"carrier": "hct"}, file_name="hct.csv")
    batch = shop.import_batch(again)
    assert batch["status"] == "checked"
    assert [r["level"] for r in batch["rows"]] == ["existing"] * 3

    # 有一列訂單不存在：error，略過後才能確認
    fourth = shop.accepted()
    data = _csv([(fourth["doc_no"], "8012345604"), ("NO-SUCH-ORDER", "8012345605")])
    third = shop.upload_import(KIND, data, {"carrier": "hct"}, file_name="hct2.csv")
    batch = shop.import_batch(third)
    [bad] = batch["rows"]
    assert (bad["row_no"], bad["level"], bad["code"]) == (3, "error", "order_ref_unknown")
    assert bad["message"] == "找不到訂單 NO-SUCH-ORDER"
    res = shop.import_verb(third, "confirm")
    assert res.status_code == 409 and res.json()["error"]["code"] == "import_unresolved"
    assert shop.import_verb(third, "skip", {"rows": [3], "skip": True}).status_code == 200
    assert shop.import_verb(third, "confirm").status_code == 200
    shop.run_jobs()
    [shipment] = shop.shipments_of(fourth["sales_order_id"])
    assert shipment["tracking_no"] == "8012345604"


def test_tracking_taken_and_bad_params(shop: LogUser) -> None:
    first, second = shop.accepted(), shop.accepted()
    assert shop.attach(first["doc_no"], "8012345601").status_code == 200
    data = _csv(
        [
            (second["doc_no"], "8012345601"),
            (second["doc_no"], "bad number!"),
        ]
    )
    res = shop.post(
        "/api/v1/imports/logistics_tracking/upload",
        {"file_name": "x.csv", "content_base64": "eA==", "params": {"carrier": "dhl"}},
    )
    assert res.status_code == 422, res.text
    batch_id = shop.upload_import(KIND, data, {"carrier": "hct"}, file_name="x.csv")
    shop.import_verb(
        batch_id, "mapping", {"header_row": 0, "columns": {"order_no": 0, "tracking_no": 1}}
    )
    rows = {r["row_no"]: r for r in shop.import_batch(batch_id)["rows"]}
    assert rows[2]["code"] == "tracking_taken"
    assert rows[2]["message"] == f"這張託運單號已經用在訂單 {first['doc_no']}"
    assert rows[3]["code"] == "tracking_invalid"


def test_last_attempt_records_unexpected_error(
    shop: LogUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工作的最後一次嘗試遇到非預期的例外：記在那一列並繼續，批次一定會 finished。"""
    orders = [shop.accepted() for _ in range(2)]
    data = _csv([(orders[0]["doc_no"], "8012345601"), (orders[1]["doc_no"], "8012345602")])
    batch_id = shop.upload_import(KIND, data, {"carrier": "hct"}, file_name="hct.csv")
    shop.import_verb(
        batch_id, "mapping", {"header_row": 0, "columns": {"order_no": 0, "tracking_no": 1}}
    )
    assert shop.import_verb(batch_id, "confirm").status_code == 200
    real = consignments.attach_tracking

    def broken(ctx: CommandContext, body: dict[str, Any], *, source: str = "manual") -> str:
        if body["tracking_number"] == "8012345601":
            raise RuntimeError("程式錯誤")
        return real(ctx, body, source=source)

    monkeypatch.setattr(consignments, "attach_tracking", broken)
    with shop.engine.begin() as conn:
        conn.execute(text("UPDATE bg_job SET max_attempts = 1 WHERE kind = :k"), {"k": JOB_KIND})
    shop.run_jobs()
    result = shop.import_batch(batch_id)["result"]
    assert result["finished"] is True and result["done"] == 1
    assert result["failed"] == [
        {"row_no": 2, "code": "internal_error", "params": {"message": "背景寫入多次失敗"}}
    ]
    [shipment] = shop.shipments_of(orders[1]["sales_order_id"])
    assert shipment["tracking_no"] == "8012345602"
