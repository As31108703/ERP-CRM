"""賣場編號每家公司各自唯一（使用者決定 a，migration 000515）。

- 兩家公司可以登記同一個平台賣場編號；衝突只在同一家公司內（含已封存的帳號），訊息不提其他公司。
- 以賣場編號找通路帳號（報表匯入的 `resolve_account`）只看本公司的帳號。
- 進件以 `(公司, channel_account_id)` 決定，不會因為編號相同而跑到另一家公司。
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src.core.problem import Problem
from src.modules.channels.imports import detect
from tests.erp.channels import fixture_builder as fb
from tests.erp.channels.helpers import ChnUser
from tests.erp.helpers import CHANNELS, erp_ctx
from tests.prod_helpers import TAX_IDS, error

SHOP = "SHOP-SAME-001"


@pytest.fixture
def two(erp_app: TestClient, prod_engine: Engine, chn_owner: ChnUser) -> tuple[ChnUser, ChnUser]:
    chn_owner.ready_channels()
    other = ChnUser(erp_app.app, prod_engine, "other-shop@example.com")
    other.ready_channels(tax_id=TAX_IDS[1])
    return chn_owner, other


def test_same_shop_id_two_companies(two: tuple[ChnUser, ChnUser]):
    a, b = two
    body = {"kind": "momo_store", "display_name": "momo", "external_shop_id": SHOP}
    first_a = a.create_doc(CHANNELS, body)
    first_b = b.create_doc(CHANNELS, body)
    assert first_a != first_b
    # 公司內仍唯一，訊息只說本公司，不提其他公司
    res = a.post(CHANNELS, body)
    assert error(res) == (409, "channel_account_taken")
    assert "公司" not in res.text
    # 封存後同一家公司仍不能用同一個編號再建（既有語意，限本公司）
    version = next(c for c in a.ok(a.get(CHANNELS))["items"] if c["id"] == first_a)["row_version"]
    assert a.post(f"{CHANNELS}/{first_a}/archive", record_version=version).status_code == 200
    assert error(a.post(CHANNELS, body)) == (409, "channel_account_taken")
    # 另一家公司不受 a 的封存帳號影響：改編號再改回來都可以
    other = b.create_doc(CHANNELS, {**body, "external_shop_id": "SHOP-B-OTHER"})
    version_b = next(c for c in b.ok(b.get(CHANNELS))["items"] if c["id"] == other)["row_version"]
    # 改成本公司已有的編號 → 衝突；改成只有別家公司有的編號 → 可以
    assert error(
        b.patch(f"{CHANNELS}/{other}", {"external_shop_id": SHOP}, record_version=version_b)
    ) == (409, "channel_account_taken")
    a_only = a.create_doc(CHANNELS, {**body, "external_shop_id": "SHOP-A-ONLY"})
    assert a_only
    assert (
        b.patch(
            f"{CHANNELS}/{other}", {"external_shop_id": "SHOP-A-ONLY"}, record_version=version_b
        ).status_code
        == 200
    )
    with a.engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(DISTINCT company_id) FROM sal_channel_account "
                "WHERE external_shop_id = :s"
            ),
            {"s": SHOP},
        ).scalar_one()
    assert count == 2


def test_resolve_account_by_shop_scoped_to_company(two: tuple[ChnUser, ChnUser]):
    """報表有賣場編號欄時以編號完全相等比對：只比對本公司的帳號。"""
    a, b = two
    a1 = a.channel_account("shopee", "蝦皮一", SHOP)
    a.channel_account("shopee", "蝦皮二", "SHOP-A-2")
    b1 = b.channel_account("shopee", "蝦皮一", SHOP)
    b.channel_account("shopee", "蝦皮二", "SHOP-B-2")
    with erp_ctx(a.engine, a.app_settings, a.company_id, commit=False) as ctx:  # type: ignore[arg-type]
        assert str(detect.resolve_account(ctx, "shopee", None, [SHOP])) == a1
        # 只有別家公司才有的編號：不會選到別家的帳號，請使用者選本公司的
        with pytest.raises(Problem) as exc:
            detect.resolve_account(ctx, "shopee", None, ["SHOP-B-2"])
        assert exc.value.code == "channel_account_required"
        assert {x["id"] for x in exc.value.detail["accounts"]} <= {  # type: ignore[index]
            r["id"] for r in a.ok(a.get(CHANNELS))["items"]
        }
        # 直接給別家公司的帳號 id：404（不透露是否存在）
        with pytest.raises(Problem) as exc:
            detect.resolve_account(ctx, "shopee", b1, [])
        assert exc.value.code == "record_missing"
    with erp_ctx(b.engine, b.app_settings, b.company_id, commit=False) as ctx:  # type: ignore[arg-type]
        assert str(detect.resolve_account(ctx, "shopee", None, [SHOP])) == b1


def _orders(user: ChnUser) -> list[dict[str, str]]:
    return user.rows(
        "SELECT workspace_id::text AS company, channel_account_id::text AS account, "
        "external_order_id FROM channel_order WHERE workspace_id = :c ORDER BY external_order_id",
        c=user.company_id,
    )


def test_ingest_goes_to_right_company(two: tuple[ChnUser, ChnUser]):
    a, b = two
    account_a = a.channel_account("momo_store", "momo", SHOP)
    account_b = b.channel_account("momo_store", "momo", SHOP)
    for user in (a, b):
        for code in ("A001", "A002", "A003"):
            user.item(code, qty_on_hand=10)
    path = fb.report_path("momo_store")
    # 兩家公司上傳同一份報表（同一個賣場編號）：各自進到自己的帳號
    for user, account in ((a, account_a), (b, account_b)):
        out = user.ok(user.upload_report(path.read_bytes(), path.name))
        assert out["channel_account_id"] == account
        user.ok(user.confirm_import(out["batch_id"]))
        user.run_jobs()
    rows_a, rows_b = _orders(a), _orders(b)
    assert len(rows_a) == len(rows_b) == 3
    assert {r["company"] for r in rows_a} == {a.company_id}
    assert {r["account"] for r in rows_a} == {account_a}
    assert {r["account"] for r in rows_b} == {account_b}

    # 系統進件以 (公司, channel_account_id) 決定：拿 b 的帳號 id 進 a 的公司 → 404
    order = a.unified(
        source={"channel_account_id": account_b, "external_order_id": f"X-{uuid.uuid4().hex[:6]}"}
    )
    with pytest.raises(Problem) as exc:
        a.ingest(order)
    assert exc.value.status == 404
    assert len(_orders(b)) == 3
