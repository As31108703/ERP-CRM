"""既有公司的主檔補建（migration 的 backfill 區段）與公司刪除時的外鍵串聯。"""

import re
from pathlib import Path

from sqlalchemy import Engine, text

from tests.erp.helpers import ErpUser
from tests.prod_helpers import CUSTOMERS, error

MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "20261104000004_erp_master.sql"
WAREHOUSES = "/api/v1/inventory/warehouses"
ITEMS = "/api/v1/inventory/items"


def _backfill_sql() -> str:
    match = re.search(r"-- backfill:begin\n(.*?)-- backfill:end", MIGRATION.read_text(), re.S)
    assert match is not None
    return match.group(1)


def _run_backfill(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(_backfill_sql())


def _wipe_master(engine: Engine) -> None:
    """模擬功能上線前建立的公司：沒有倉庫、運費商品與客戶交易資料，也沒有對應的取號計數。"""
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM party_bank_account"))
        conn.execute(text("DELETE FROM party_trade_profile"))
        conn.execute(text("DELETE FROM inv_item"))
        conn.execute(text("DELETE FROM inv_warehouse"))
        conn.execute(text("DELETE FROM doc_sequence WHERE doc_code IN ('WH', 'C', 'P')"))


def test_backfill_for_existing_company(prod_engine: Engine, owner: ErpUser):
    owner.ready()
    first = owner.create_customer("老客戶一")
    second = owner.create_customer("老客戶二")
    _wipe_master(prod_engine)
    _run_backfill(prod_engine)

    houses = owner.ok(owner.get(WAREHOUSES))["items"]
    assert [(h["code"], h["name"], h["kind"], h["nettable"]) for h in houses] == [
        ("WH01", "總倉", "warehouse", True)
    ]
    items = owner.ok(owner.get(ITEMS))["items"]
    assert [(i["code"], i["item_type"], i["tax_type"]) for i in items] == [
        ("SHIPPING", "service", "taxable")
    ]
    one = owner.ok(owner.get(f"{CUSTOMERS}/{first}/profile"))
    two = owner.ok(owner.get(f"{CUSTOMERS}/{second}/profile"))
    assert (one["code"], two["code"]) == ("C000001", "C000002")
    assert one["payment_terms"] == "cash" and one["price_includes_tax"] is True

    # 重跑不改變結果
    _run_backfill(prod_engine)
    assert len(owner.ok(owner.get(WAREHOUSES))["items"]) == 1
    assert owner.ok(owner.get(f"{CUSTOMERS}/{second}/profile"))["code"] == "C000002"

    # 之後的自動編號接續下去
    third = owner.create_customer("新客戶")
    assert owner.ok(owner.get(f"{CUSTOMERS}/{third}/profile"))["code"] == "C000003"
    new_house = owner.create_doc(WAREHOUSES, {"name": "二倉"})
    codes = {h["id"]: h["code"] for h in owner.ok(owner.get(WAREHOUSES))["items"]}
    assert codes[new_house] == "WH02"
    new_item = owner.create_doc(ITEMS, {"name": "新品"})
    assert owner.doc(ITEMS, new_item)["code"] == "P000001"


def test_missing_profile_is_not_recreated(prod_engine: Engine, owner: ErpUser):
    owner.ready()
    customer = owner.create_customer()
    with prod_engine.begin() as conn:
        conn.execute(text("DELETE FROM party_trade_profile"))
    assert error(owner.get(f"{CUSTOMERS}/{customer}/profile")) == (404, "profile_missing")
    res = owner.patch(f"{CUSTOMERS}/{customer}/profile", {"terms_days": 0}, record_version=1)
    assert error(res) == (404, "profile_missing")
    with prod_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM party_trade_profile")).scalar_one() == 0
        last = conn.execute(text("SELECT last_no FROM doc_sequence WHERE doc_code = 'C'"))
        assert last.scalar_one() == 1  # 只有建立客戶時用掉的號碼


def test_delete_company_cascades_master(prod_engine: Engine, owner: ErpUser):
    company = owner.ready()
    a = owner.create_doc(ITEMS, {"name": "甲"})
    owner.create_doc(
        ITEMS,
        {
            "name": "組",
            "item_type": "bundle",
            "bundle_lines": [{"component_item_id": a, "qty": "1"}],
        },
    )
    warehouse = owner.ok(owner.get(WAREHOUSES))["items"][0]["id"]
    with prod_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inv_balance (workspace_id, item_id, warehouse_id, qty) "
                "VALUES (:c, :i, :w, 1)"
            ),
            {"c": company, "i": a, "w": warehouse},
        )
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        conn.execute(text("DELETE FROM membership WHERE company_id = :c"), {"c": company})
        conn.execute(text("SET LOCAL session_replication_role = origin"))
        conn.execute(text("DELETE FROM workspace WHERE id = :c"), {"c": company})
        for table in ("inv_item", "inv_bundle_line", "inv_balance", "inv_warehouse"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
