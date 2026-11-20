"""搬遷的欄位定義表（細部設計 §5.3.2、§5.3.3）與權限（§5.3.10）。"""

import pytest

from src.core.problem import Problem
from src.core.tax import TAX_TYPE_LABELS
from src.modules.erp.inventory.items import ITEM_TYPE_LABELS
from src.modules.erp.inventory.warehouses import KIND_LABELS
from src.modules.erp.parties.service import PAYMENT_TERMS_LABELS
from src.modules.migration import fields, kinds
from src.modules.migration.messages import MESSAGES
from src.platform import commands
from src.platform.fileimport import kinds as fileimport
from src.platform.fileimport.kinds import NormalizedRow
from src.platform.permissions import ROLE_HINTS, ROLE_PERMISSIONS

# 第 1 版範本的欄位鍵（凍結）：之後只能新增，退役的鍵要記在 RETIRED_KEYS
V1_KEYS: dict[str, set[str]] = {
    "migration.warehouse": {"code", "name", "kind"},
    "migration.item": {
        "code",
        "name",
        "spec",
        "barcode",
        "category",
        "item_type",
        "stock_unit",
        "purchase_unit",
        "purchase_factor",
        "allow_fraction",
        "tax_type",
        "sale_price",
        "wholesale_price",
        "purchase_price",
        "lot_tracked",
        "shelf_life_days",
        "safety_stock",
        "reorder_point",
    },
    "migration.bundle_line": {"bundle_code", "component_code", "qty"},
    "migration.customer": {
        "code",
        "name",
        "tax_id",
        "invoice_title",
        "phone",
        "email",
        "billing_address",
        "shipping_address",
        "payment_terms",
        "terms_days",
        "notes",
    },
    "migration.supplier": {
        "code",
        "name",
        "tax_id",
        "invoice_title",
        "phone",
        "email",
        "billing_address",
        "payment_terms",
        "terms_days",
        "bank_code",
        "bank_account",
        "notes",
    },
    "migration.member": {"member_no", "name", "phone", "email", "birthday", "joined_on", "notes"},
    "migration.opening_stock": {
        "warehouse_code",
        "item_code",
        "lot_no",
        "expiry_date",
        "qty",
        "unit_cost",
    },
    "migration.receivable": {
        "party_code",
        "doc_no",
        "doc_date",
        "due_date",
        "original_amount",
        "open_amount",
        "invoice_no",
    },
    "migration.payable": {
        "party_code",
        "doc_no",
        "doc_date",
        "due_date",
        "original_amount",
        "open_amount",
        "invoice_no",
    },
    "migration.account": {"code", "name", "parent_code"},
    "migration.account_balance": {"code", "debit", "credit"},
}


def test_every_kind_has_one_name_per_key(monkeypatch: pytest.MonkeyPatch):
    assert list(fields.KINDS) == list(V1_KEYS)
    for kdef in fields.KINDS.values():
        keys = [f.key for f in kdef.fields]
        labels = [f.label for f in kdef.fields]
        assert len(keys) == len(set(keys)), kdef.kind
        assert len(labels) == len(set(labels)), kdef.kind
        for f in kdef.fields:
            if f.field.type == "enum":
                # 列舉的顯示字一個值一個，與內部值一一對應（框架的 options）
                assert len(f.field.enum_labels) == len(f.field.enum_values), f.key
                assert len(set(f.field.enum_labels)) == len(f.field.enum_labels), f.key
            if f.required:
                assert f.help and f.example, (kdef.kind, f.key)
        assert len(kdef.samples) == 3, kdef.kind
        for sample in kdef.samples:
            assert set(sample) <= set(keys), kdef.kind
        assert fields.template_id(kdef.kind) == f"{kdef.kind}@1"
    # 每一種都能登記成框架的匯入種類（框架的欄位與列舉檢查）
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    monkeypatch.setattr(fileimport, "_KINDS", dict(fileimport._KINDS))
    for name in fields.KINDS:
        k = kinds.register(name, precheck=lambda *_: [], commit=lambda *_: "")
        assert k.module == "migration" and k.background and k.retain_rows
        assert k.template_id_prefix == f"{name}@"
        assert k.read_permission == "migration:read"
        assert commands.get(f"import.{name}.commit").allow_system


def test_enum_labels_come_from_the_master_dicts():
    """列舉的顯示字取自主檔自己的白話名稱（裁定 R-14），沒有第二份。"""
    item = fields.KINDS["migration.item"]
    assert item.field("item_type").field.enum_labels == tuple(ITEM_TYPE_LABELS.values())
    assert item.field("item_type").field.enum_values == tuple(ITEM_TYPE_LABELS)
    assert item.field("tax_type").field.enum_labels == ("應稅", "零稅率", "免稅")
    assert item.field("tax_type").field.enum_values == tuple(TAX_TYPE_LABELS)
    assert item.field("lot_tracked").field.enum_labels == tuple(fields.YES_NO.values())
    warehouse = fields.KINDS["migration.warehouse"]
    assert warehouse.field("kind").field.enum_values == tuple(KIND_LABELS)
    assert warehouse.field("kind").field.enum_labels == ("一般倉庫", "門市", "委外加工廠")
    for name in ("migration.customer", "migration.supplier"):
        terms = fields.KINDS[name].field("payment_terms").field
        assert terms.enum_values == tuple(PAYMENT_TERMS_LABELS)
        assert terms.enum_labels == ("現結", "月結")
    # 付款與收款條件只有顯示名稱不同
    assert fields.KINDS["migration.payable"].field("party_code").label == "供應商編號"
    assert fields.KINDS["migration.payable"].field("open_amount").label == "未付金額"
    assert fields.KINDS["migration.receivable"].field("open_amount").label == "未收金額"


def test_v1_keys_frozen():
    for name, frozen in V1_KEYS.items():
        current = {f.key for f in fields.KINDS[name].fields}
        missing = frozen - current
        assert missing <= fields.RETIRED_KEYS.get(name, frozenset()), (name, missing)


def test_kind_settings():
    k = fields.KINDS
    assert {n: d.permission for n, d in k.items()} == {
        "migration.warehouse": "migration:master",
        "migration.item": "migration:master",
        "migration.bundle_line": "migration:master",
        "migration.customer": "migration:master",
        "migration.supplier": "migration:master",
        "migration.member": "migration:master",
        "migration.opening_stock": "migration:inventory",
        "migration.receivable": "migration:finance",
        "migration.payable": "migration:finance",
        "migration.account": "migration:finance",
        "migration.account_balance": "migration:finance",
    }
    assert k["migration.opening_stock"].existing == "error"
    assert k["migration.account_balance"].existing == "none"
    assert [n for n, d in k.items() if not d.allow_partial] == [
        "migration.receivable",
        "migration.payable",
        "migration.account",
        "migration.account_balance",
    ]
    assert all(d.max_rows == 50000 for d in k.values())
    item = k["migration.item"]
    assert item.field("sale_price").money == "minor"
    assert item.field("sale_price").format_text() == "金額，元，最多 2 位小數"
    # 期初庫存的單位成本不擋小數位數，寫入時四捨五入到分（說明頁照實寫）
    unit_cost = k["migration.opening_stock"].field("unit_cost")
    assert unit_cost.format_text() == "金額，元；超過 2 位小數會四捨五入到分"
    assert k["migration.receivable"].field("open_amount").format_text() == "金額，整數元"


def test_total_row():
    check = fields.total_row("migration.opening_stock")
    assert check is not None
    total = {"warehouse_code": None, "item_code": None, "qty": "300", "unit_cost": None}
    assert check(NormalizedRow(9, total, []))
    data = {**total, "item_code": "A-1001"}
    assert not check(NormalizedRow(8, data, []))
    assert kinds.is_total_row("migration.opening_stock", total)
    # 沒有數字欄的種類沒有合計列
    assert fields.total_row("migration.warehouse") is None
    # 會員的權威鍵是第一個必填文字欄（姓名）
    assert fields.authority_key("migration.member") == "name"


def test_params():
    item = kinds.params_for(fields.KINDS["migration.item"])
    assert item(None, {}) == {"existing_policy": "skip"}  # type: ignore[arg-type]
    assert item(None, {"existing_policy": "update"}) == {"existing_policy": "update"}  # type: ignore[arg-type]
    stock = kinds.params_for(fields.KINDS["migration.opening_stock"])
    assert stock(None, {}) == {}  # type: ignore[arg-type]
    for bad in ({"existing_policy": "update"}, {"store": "x"}):
        with pytest.raises(Problem) as err:
            stock(None, bad)  # type: ignore[arg-type]
        assert err.value.status == 422


def test_messages_have_no_row_prefix():
    """問題說明不帶列號（裁定 R-15）；細部設計的原句照用。"""
    assert all(not text.startswith("第") for text in MESSAGES.values())
    assert MESSAGES["number_invalid"].format_map({"field_label": "單位成本", "value": "十二"}) == (
        "『單位成本』是『十二』，這裡要填數字，例如 12 或 12.5。"
    )
    assert MESSAGES["warehouse_missing"].format_map(
        {"value": "W9", "warehouses": "W1 總倉、W2 中山店"}
    ) == ("『倉庫代號』W9 不存在。目前的倉庫有：W1 總倉、W2 中山店。")
    assert MESSAGES["barcode_duplicate_in_file"].format_map(
        {"value": "4710000000000", "other_row": 2}
    ) == (
        "條碼 4710000000000 和第 2 列重複。一個條碼只能對應一項商品，"
        "請刪掉其中一列，或把其中一列的條碼清空"
    )
    for code in ("tax_id_checksum", "lot_required"):
        assert code in MESSAGES


def test_permission_rows():
    warehouse = ROLE_PERMISSIONS["warehouse"]
    assert {"migration:read", "migration:inventory"} <= warehouse
    assert "migration:master" not in warehouse
    bookkeeper = ROLE_PERMISSIONS["bookkeeper"]
    assert "migration:finance" in bookkeeper
    assert "migration:complete" not in bookkeeper
    assert not {p for p in ROLE_PERMISSIONS["sales"] if p.startswith("migration:")}
    for role in ("owner", "accountant"):
        assert {
            "migration:read",
            "migration:master",
            "migration:inventory",
            "migration:finance",
            "migration:complete",
        } <= ROLE_PERMISSIONS[role]
    # 角色說明跟著權限表（裁定 R-46）
    assert "從舊系統搬資料" in ROLE_HINTS["owner"]
    assert "從舊系統搬資料" in ROLE_HINTS["accountant"]
    assert "匯入期初庫存" in ROLE_HINTS["warehouse"]
    assert "匯入期初應收應付與科目餘額" in ROLE_HINTS["bookkeeper"]
    assert "搬" not in ROLE_HINTS["sales"]
