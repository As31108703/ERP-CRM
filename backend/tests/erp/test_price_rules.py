"""價格規則（子專案 2 §5.12）：特價與數量折扣在訂單自動套用、特價優先、移除規則、停用。"""

from datetime import datetime, timedelta
from typing import Any

from src.platform.events import TAIPEI
from tests.erp.helpers import PRICE_RULES, SALES_ORDERS, ErpUser
from tests.prod_helpers import error


def _today() -> datetime:
    return datetime.now(TAIPEI)


def _line(owner: ErpUser, customer: str, item: str, qty: str, **extra: Any) -> dict[str, Any]:
    so = owner.create_doc(
        SALES_ORDERS,
        {"customer_id": customer, "lines": [{"item_id": item, "qty": qty, **extra}]},
    )
    return owner.doc(SALES_ORDERS, so)["lines"][0]


def test_special_price_and_qty_discount(owner: ErpUser):
    owner.ready()
    customer = owner.create_customer("客戶甲")
    tea = owner.item("茉莉綠茶", sale_price_minor=10000, category="茶飲")
    oolong = owner.item("烏龍茶", sale_price_minor=10000, category="茶飲")
    today = _today().date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    special = owner.create_doc(
        PRICE_RULES,
        {
            "kind": "special_price",
            "label": "週年慶特價",
            "item_id": tea,
            "price_minor": 8000,
            "price_includes_tax": True,
            "starts_on": tomorrow,
            "ends_on": (today + timedelta(days=10)).isoformat(),
        },
    )
    # 期間外不套用
    line = _line(owner, customer, tea, "1")
    assert (line["unit_price_minor"], line["applied_rule_label"]) == (10000, None)
    res = owner.patch(
        f"{PRICE_RULES}/{special}", {"starts_on": today.isoformat()}, record_version=1
    )
    assert res.status_code == 200, res.text
    line = _line(owner, customer, tea, "1")
    assert (line["unit_price_minor"], line["applied_rule_label"]) == (8000, "週年慶特價")

    owner.create_doc(
        PRICE_RULES,
        {
            "kind": "qty_discount",
            "label": "茶飲買三件九折",
            "category": "茶飲",
            "min_qty": "3",
            "discount_pct": "10",
        },
    )
    line = _line(owner, customer, oolong, "3")
    assert (line["unit_price_minor"], line["discount_pct"], line["applied_rule_label"]) == (
        10000,
        "10",
        "茶飲買三件九折",
    )
    assert _line(owner, customer, oolong, "2")["applied_rule_label"] is None
    # 兩種都符合時取特價
    line = _line(owner, customer, tea, "3")
    assert (line["unit_price_minor"], line["discount_pct"], line["applied_rule_label"]) == (
        8000,
        None,
        "週年慶特價",
    )
    # 移除規則後恢復原價
    line = _line(owner, customer, tea, "3", remove_rule=True)
    assert (line["unit_price_minor"], line["applied_rule_label"], line["remove_rule"]) == (
        10000,
        None,
        True,
    )

    rules = owner.ok(owner.get(PRICE_RULES))["items"]
    by_label = {r["label"]: r for r in rules}
    assert by_label["週年慶特價"]["item_name"] == "茉莉綠茶"
    assert by_label["茶飲買三件九折"]["discount_pct"] == "10"
    # 停用（沒有還原）之後不再套用
    res = owner.post(f"{PRICE_RULES}/{special}/archive", {}, record_version=2)
    assert res.status_code == 200, res.text
    assert _line(owner, customer, tea, "1")["applied_rule_label"] is None
    assert [r["label"] for r in owner.ok(owner.get(PRICE_RULES))["items"]] == ["茶飲買三件九折"]
    assert len(owner.ok(owner.get(f"{PRICE_RULES}?include_archived=true"))["items"]) == 2
    assert owner.post(f"{PRICE_RULES}/{special}/restore", {}, record_version=3).status_code in (
        404,
        405,
    )


def test_cheapest_rule_and_tax_conversion(owner: ErpUser):
    owner.ready()
    customer = owner.create_customer("客戶甲")
    tea = owner.item("茉莉綠茶", sale_price_minor=10000)
    for label, price, includes in (("特價甲", 9000, True), ("特價乙", 8000, False)):
        owner.create_doc(
            PRICE_RULES,
            {
                "kind": "special_price",
                "label": label,
                "item_id": tea,
                "price_minor": price,
                "price_includes_tax": includes,
            },
        )
    # 訂單含稅：未稅 80 元 = 含稅 84 元，比含稅 90 元便宜
    line = _line(owner, customer, tea, "1")
    assert (line["unit_price_minor"], line["applied_rule_label"]) == (8400, "特價乙")


def test_rule_validation(owner: ErpUser):
    owner.ready()
    tea = owner.item("茉莉綠茶", sale_price_minor=10000)
    base = {"label": "規則", "item_id": tea}
    bad = [
        {"kind": "special_price", "category": "茶飲", "price_minor": 1, "label": "x"},
        {**base, "kind": "special_price"},
        {**base, "kind": "qty_discount", "min_qty": "3", "discount_pct": "100"},
        {**base, "kind": "qty_discount", "min_qty": "0", "discount_pct": "10"},
        {**base, "kind": "qty_discount", "min_qty": "3", "discount_pct": "10", "category": "茶"},
        {**base, "kind": "bogus"},
        {
            **base,
            "kind": "special_price",
            "price_minor": 100,
            "starts_on": "2026-12-02",
            "ends_on": "2026-12-01",
        },
    ]
    for body in bad:
        assert error(owner.post(PRICE_RULES, body))[0] == 422, body
    # 數量折扣改套用範圍：只送新的範圍，另一個自動清掉
    rule = owner.create_doc(
        PRICE_RULES,
        {**base, "kind": "qty_discount", "min_qty": "3", "discount_pct": "10"},
    )
    res = owner.patch(f"{PRICE_RULES}/{rule}", {"category": "茶飲"}, record_version=1)
    assert res.status_code == 200, res.text
    [row] = owner.ok(owner.get(PRICE_RULES))["items"]
    assert (row["item_id"], row["category"]) == (None, "茶飲")
