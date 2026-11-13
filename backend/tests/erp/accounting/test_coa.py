"""科目表範本、系統角色與科目命令（子專案 3 Task 2）。"""

import csv
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.erp import routers as _routers  # noqa: F401
from src.modules.erp.accounting import api as acc_api
from src.modules.erp.accounting.coa import roles, service, templates
from src.modules.erp.accounting.coa.roles import ROLES
from src.modules.erp.accounting.coa.templates import tw112, tw117
from tests.erp.accounting.helpers import ACCOUNTS, AccUser
from tests.erp.helpers import add_member, erp_ctx
from tests.prod_helpers import TAX_IDS, error

OFFICIAL = Path(templates.__file__).resolve().parent.parent / "official"


def _official(name: str) -> dict[str, str]:
    with (OFFICIAL / name).open(encoding="utf-8", newline="") as fh:
        return {r["code"]: r["name"] for r in csv.DictReader(fh)}


def _move(user: AccUser, role: str, code: str):
    return user.post(f"{ACCOUNTS}/roles/{role}/move", {"to_account_id": user.account(code)["id"]})


def test_template_matches_official():
    for module, name in ((tw112, "tw112.csv"), (tw117, "tw117.csv")):
        official = _official(name)
        for account in module.ACCOUNTS:
            assert official.get(account.code) == account.name, (name, account.code)
        assert set(module.ROLE_CODES) == set(ROLES)
    assert tw112.ROLE_CODES["ap"] == "2171"
    assert tw117.ROLE_CODES["ap"] == "2181"
    # 兩版相同、已查證的代碼
    for module in (tw112, tw117):
        codes = module.ROLE_CODES
        assert (codes["cash"], codes["ar"], codes["bank"], codes["notes_receivable"]) == (
            "1111",
            "1191",
            "1113",
            "1181",
        )
        # 每個角色各在一個科目上：官方表沒有各自的科目時用預先建立的系統子科目
        assert (codes["sales_allowance"], codes["sales_discount"]) == ("4114-01", "4114-02")
        assert (codes["bank_fee"], codes["platform_fee"]) == ("7243-01", "7243-02")
        assert (codes["wip"], codes["inventory_semi"]) == ("1237-01", "1237-02")
        assert (codes["other_expense"], codes["rounding"]) == ("6134-01", "6134-02")
        assert len(set(codes.values())) == len(codes)
        assert [a.code for a in module.SUB_ACCOUNTS][:3] == ["1213-01", "1237-01", "1237-02"]
        # 營業稅應退稅款（Task 19 修正波次 1）：官方表沒有，放在其他應收款—其他之下
        assert codes["vat_refund_receivable"] == "1213-01"
        assert (codes["input_vat"], codes["output_vat"], codes["vat_payable"]) == (
            "1268",
            "2204",
            "2194",
        )
    # 官方表的抽取結果：完整的四級代碼、117 版負債改號
    assert len(_official("tw112.csv")) == 553 and len(_official("tw117.csv")) == 573
    assert _official("tw112.csv")["2161"] == "應付票據"
    assert _official("tw117.csv")["2161"] == "預收貨款"
    assert _official("tw117.csv")["2171"] == "應付票據"
    templates.check()


def test_rules_from_official_table():
    assert templates.cost_class_of("tw-112", "5141") == "mfg_labor"
    assert templates.cost_class_of("tw-117", "5169") == "mfg_overhead"
    assert templates.cost_class_of("tw-112", "6111") is None
    assert templates.category_of("7243") == "non_operating"
    # 方向：範本明確標記的優先，否則依類別（不以名稱猜測）
    assert templates.normal_side_of("asset") == "debit"
    assert templates.normal_side_of("asset", "credit") == "credit"
    assert templates.template_side("tw-112", "1199") == "credit"
    assert templates.template_side("tw-112", "4114-02") == "debit"
    assert templates.template_side("tw-117", "7111") == "credit"
    # 可以加入的標準科目：官方表中沒有下層項目的列；8 字頭只有 82（所得稅費用）之下
    for key in ("tw-112", "tw-117"):
        addable = {r.code for r in templates.standard_rows(key)}
        assert "8211" in addable and "7232" in addable
        assert not {"86", "88", "811", "831", "8411", "8412", "8711", "8761", "111"} & addable
        parents = templates.official_parents(key)
        assert not {p for p in parents.values() if p is not None} & addable
    # 沒有下層的三級項目也可以加入（不只四級）：112 版的 218、117 版的 234
    assert "218" in {r.code for r in templates.standard_rows("tw-112")}
    assert "234" not in {r.code for r in templates.standard_rows("tw-112")}  # 112 版有下層
    assert "234" in {r.code for r in templates.standard_rows("tw-117")}
    parents = templates.official_parents("tw-112")
    assert (parents["1111"], parents["111"], parents["11-12"], parents["1"]) == (
        "111",
        "11-12",
        "1",
        None,
    )
    assert parents["5161"] == "515-516"


def test_new_company_chart_and_roles(acc_owner: AccUser):
    acc_owner.ready_books()
    items = acc_owner.accounts()
    by_code = {i["code"]: i for i in items}
    holders: dict[str, list[str]] = {}
    for item in items:
        for role in item["system_roles"]:
            holders.setdefault(role, []).append(item["code"])
    assert {r: len(c) for r, c in holders.items()} == {r: 1 for r in ROLES}
    assert by_code["1191"]["system_roles"] == ["ar"] and by_code["1191"]["requires_party"]
    assert by_code["1191"]["system_role"] == "ar"
    assert by_code["2171"]["system_roles"] == ["ap"] and by_code["2171"]["requires_party"]
    assert by_code["2197"]["system_roles"] == ["other_payable"]
    assert not by_code["2197"]["requires_party"]
    assert not by_code["1111"]["requires_party"]
    assert by_code["111"]["postable"] is False and by_code["1111"]["postable"] is True
    assert by_code["111"]["parent_id"] == by_code["11-12"]["id"]
    assert by_code["1111"]["parent_id"] == by_code["111"]["id"]
    assert by_code["5141"]["cost_class"] == "mfg_labor"
    assert by_code["5161"]["cost_class"] == "mfg_overhead"
    assert by_code["4114"]["system_roles"] == [] and by_code["4114"]["postable"] is False
    assert by_code["4114-01"]["system_roles"] == ["sales_allowance"]
    assert by_code["4114-02"]["system_role"] == "sales_discount"
    assert by_code["4114-02"]["normal_side"] == "debit"
    assert by_code["4114-02"]["parent_id"] == by_code["4114"]["id"]
    assert by_code["4114-02"]["template_code"] is None and by_code["4114-02"]["level"] == 5
    assert by_code["1237-01"]["system_roles"] == ["wip"]
    assert by_code["1237-02"]["system_roles"] == ["inventory_semi"]
    assert by_code["6134-02"]["system_roles"] == ["rounding"]
    assert by_code["5911-02"]["system_roles"] == ["production_loss"]
    assert by_code["5161"]["cost_class"] == "mfg_overhead"
    # 範本的科目方向固定；可以分細項（銀行、通路專用的科目除外）
    assert by_code["1191"]["normal_side_editable"] is False
    assert by_code["6112"]["normal_side_editable"] is False
    assert by_code["6112"]["allows_children"] is True
    assert by_code["1199"]["normal_side"] == "credit"
    assert by_code["7111"]["normal_side"] == "credit"
    assert by_code["7243"]["category"] == "non_operating"
    assert by_code["7243"]["category_label"] == "營業外收益及費損"
    assert by_code["1113"]["template_code"] == "1113"
    assert by_code["1113"]["row_version"] == 1 and by_code["1113"]["balance"] == 0
    assert by_code["1"]["level"] == 1 and by_code["1111"]["level"] == 4
    # 角色的選項由後端提供
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))["account_roles"]
    assert [o["value"] for o in options] == list(ROLES)
    assert {"value": "ar", "label": "應收帳款"} in options
    sides = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))["normal_sides"]
    assert sides == [{"value": "debit", "label": "借方"}, {"value": "credit", "label": "貸方"}]
    assert by_code["1199"]["normal_side_label"] == "貸方"


def test_tw117_company_uses_new_codes(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(clock, "utcnow", lambda: datetime(2028, 1, 4, 16, 30, tzinfo=UTC))
    later = AccUser(erp_app.app, prod_engine, "later@example.com")
    later.ready_books("manufacturing", tax_id=TAX_IDS[1])
    by_code = {i["code"]: i for i in later.accounts()}
    assert by_code["2181"]["system_roles"] == ["ap"]
    assert by_code["2171"]["system_roles"] == ["notes_payable"]
    assert by_code["2161"]["system_roles"] == ["advance_receipts"]
    assert by_code["2161"]["requires_party"]


def test_child_account_rules(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    acc_owner.ready_books()
    # 系統子科目已經預先建立：7243 不可入帳，再新增細項不移動角色
    parent = acc_owner.account("7243")
    assert parent["postable"] is False and parent["system_roles"] == []
    assert acc_owner.account("7243-01")["system_roles"] == ["bank_fee"]
    assert acc_owner.account("7243-02")["system_roles"] == ["platform_fee"]
    res = acc_owner.add_child("7243", "信用卡手續費")
    assert res["moved_roles"] == []
    assert acc_owner.account("7243-03")["id"] == res["result"]

    # 可入帳的角色科目第一次分細項：角色移到細項
    res = acc_owner.add_child("6115", "宅配運費", explanation="黑貓與郵局")
    assert res["moved_roles"] == ["shipping_expense"]
    parent, child = acc_owner.account("6115"), acc_owner.account("6115-01")
    assert res["result"] == child["id"]
    assert parent["postable"] is False and parent["system_roles"] == []
    assert child["postable"] is True and child["name"] == "宅配運費"
    assert child["category"] == "expense" and child["parent_id"] == parent["id"]
    assert child["normal_side"] == "debit" and child["level"] == 5
    assert child["system_roles"] == ["shipping_expense"]
    assert child["template_code"] is None and child["explanation"] == "黑貓與郵局"
    assert child["normal_side_editable"] is False  # 身上有角色

    second = acc_owner.add_child("6115", "海運運費")
    assert second["moved_roles"] == []
    assert acc_owner.account("6115-02")["explanation"] == acc_owner.account("6115")["explanation"]
    assert acc_owner.account("6115-02")["normal_side_editable"] is True
    # 角色可以移過去的科目由後端算好：同類別、同方向、可入帳、沒有其他角色、不含目前所在的科目
    targets = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/role-targets?role=shipping_expense"))
    codes = [t["code"] for t in targets]
    assert "6115-02" in codes and "6115-01" not in codes and "6115" not in codes
    assert "6111" in codes and "6118" not in codes  # 6118 有廣告費角色
    assert all(set(t) == {"id", "code", "name"} for t in targets)
    assert "7243-03" not in codes  # 類別不同
    res = _move(acc_owner, "shipping_expense", "6115-02")
    assert res.status_code == 200, res.text
    assert acc_owner.account("6115-02")["system_roles"] == ["shipping_expense"]
    assert acc_owner.account("6115-01")["system_roles"] == []
    # 移到不可入帳的母科目、不同類別、已有其他角色的科目或不認得的角色 → 422
    assert error(_move(acc_owner, "shipping_expense", "6115")) == (422, "payload_invalid")
    assert error(_move(acc_owner, "shipping_expense", "7243-03")) == (422, "payload_invalid")
    assert error(_move(acc_owner, "shipping_expense", "6118")) == (422, "payload_invalid")
    res = acc_owner.post(f"{ACCOUNTS}/roles/nope/move", {"to_account_id": child["id"]})
    assert error(res) == (422, "payload_invalid")
    assert error(acc_owner.get(f"{ACCOUNTS}/role-targets?role=nope")) == (422, "payload_invalid")
    # 移動角色寫入稽核紀錄
    items = acc_owner.ok(acc_owner.get("/api/v1/company/audit?event=account.move_role"))["items"]
    assert items[0]["changes"]["shipping_expense"] == {
        "from": "6115-01 宅配運費",
        "to": "6115-02 海運運費",
    }

    # 已有傳票的科目不能再分細項
    ar_id = uuid.UUID(acc_owner.account("1191")["id"])
    monkeypatch.setitem(service._ledger, "has_entries", lambda _db, _c, a: a == ar_id)
    res = acc_owner.post(ACCOUNTS, {"parent_id": str(ar_id), "name": "應收帳款－蝦皮"})
    assert error(res) == (409, "account_has_balance")
    assert res.json()["error"]["message"] == (
        "『1191 應收帳款』已經有傳票，不能再分細項；請改在同一層新增科目，或把角色移到新科目"
    )
    # 欄位檢查
    assert error(acc_owner.post(ACCOUNTS, {"parent_id": child["id"]})) == (422, "payload_invalid")
    res = acc_owner.post(ACCOUNTS, {"parent_id": str(uuid.uuid4()), "name": "x"})
    assert error(res) == (404, "record_missing")
    res = acc_owner.post(ACCOUNTS, {"parent_id": child["id"], "name": "x", "code": "9"})
    assert error(res) == (422, "payload_invalid")


def test_requires_party_follows_role(acc_owner: AccUser):
    acc_owner.ready_books()
    res = acc_owner.add_child("1191", "應收帳款－門市")
    assert res["moved_roles"] == ["ar"]
    child = acc_owner.account("1191-01")
    assert child["requires_party"] is True and child["system_roles"] == ["ar"]
    # 角色移到原本不需要往來對象的科目時，該科目改為需要往來對象
    acc_owner.ok(acc_owner.post(ACCOUNTS, {"template_code": "1197"}))
    assert acc_owner.account("1197")["requires_party"] is False
    assert _move(acc_owner, "ar", "1197").status_code == 200
    assert acc_owner.account("1197")["requires_party"] is True


def test_role_missing_message(acc_owner: AccUser, prod_engine: Engine):
    company = acc_owner.ready_books()
    with Session(prod_engine) as db:
        assert service.role_account(db, company, "ar") == uuid.UUID(acc_owner.acc_account_id("ar"))
        accounts = service.RoleAccounts(db, company)
        assert accounts.get("bank") == uuid.UUID(acc_owner.account("1113")["id"])
    with prod_engine.begin() as conn:
        conn.execute(
            text("UPDATE acc_account SET archived_at = now() WHERE company_id = :c AND code = :k"),
            {"c": company, "k": "1191"},
        )
    with Session(prod_engine) as db, pytest.raises(Problem) as caught:
        service.role_account(db, company, "ar")
    assert (caught.value.status, caught.value.code) == (409, "account_role_missing")
    assert caught.value.message == (
        "系統找不到『應收帳款』要記在哪個科目。請到科目表把『應收帳款』角色放到一個科目上"
    )
    assert caught.value.detail == {"role": "ar"}


def test_archive_and_role_missing(acc_owner: AccUser, monkeypatch: pytest.MonkeyPatch):
    acc_owner.ready_books()
    fee = acc_owner.account("7243-01")
    res = acc_owner.post(f"{ACCOUNTS}/{fee['id']}/archive", {}, record_version=fee["row_version"])
    assert error(res) == (409, "account_role_missing")
    assert "銀行手續費" in res.json()["error"]["message"]
    assert res.json()["error"]["detail"] == {"roles": ["bank_fee"]}

    # 加入官方表沒有預建的科目，名稱照官方
    res = acc_owner.post(ACCOUNTS, {"template_code": "7232"})
    assert res.status_code == 200, res.text
    added = acc_owner.account("7232")
    assert res.json()["result"] == added["id"] and res.json()["moved_roles"] == []
    assert added["name"] == "佣金收入" and added["template_code"] == "7232"
    assert added["parent_id"] == acc_owner.account("723-724")["id"]
    # 加入的標準科目先用類別的方向（營業外為借方），沒有傳票前可以改
    assert added["normal_side"] == "debit" and added["postable"]
    assert added["normal_side_editable"] is True and added["allows_children"] is True
    url = f"{ACCOUNTS}/{added['id']}"
    res = acc_owner.patch(url, {"normal_side": "sideways"}, record_version=added["row_version"])
    assert error(res) == (422, "payload_invalid")
    res = acc_owner.patch(url, {"normal_side": "credit"}, record_version=added["row_version"])
    assert res.status_code == 200, res.text
    assert acc_owner.account("7232")["normal_side"] == "credit"
    added = acc_owner.account("7232")
    monkeypatch.setitem(service._ledger, "has_entries", lambda _db, _c, a: str(a) == added["id"])
    monkeypatch.setitem(
        service._ledger, "accounts_with_entries", lambda _db, _c: {uuid.UUID(added["id"])}
    )
    assert acc_owner.account("7232")["normal_side_editable"] is False
    res = acc_owner.patch(url, {"normal_side": "debit"}, record_version=added["row_version"])
    assert error(res) == (409, "account_has_balance")
    monkeypatch.setitem(service._ledger, "has_entries", lambda *_: False)
    monkeypatch.setitem(service._ledger, "accounts_with_entries", lambda *_: set())
    # 範本科目的方向不能改
    cash = acc_owner.account("1111")
    res = acc_owner.patch(
        f"{ACCOUNTS}/{cash['id']}", {"normal_side": "credit"}, record_version=cash["row_version"]
    )
    assert error(res) == (422, "payload_invalid")
    # 上一級還不在科目表時一併加入（官方表的層級）
    res = acc_owner.post(ACCOUNTS, {"template_code": "7141"})
    assert res.status_code == 200, res.text
    header = acc_owner.account("714")
    assert header["name"] == "股利收入" and header["postable"] is False
    assert header["parent_id"] == acc_owner.account("71-72")["id"]
    assert acc_owner.account("7141")["parent_id"] == header["id"]
    res = acc_owner.post(ACCOUNTS, {"template_code": "2116"})
    assert res.status_code == 200, res.text
    assert acc_owner.account("2116")["parent_id"] == acc_owner.account("211")["id"]
    res = acc_owner.post(ACCOUNTS, {"template_code": "1185"})
    assert res.status_code == 200, res.text
    assert (
        acc_owner.account("1185")["normal_side"] == "debit"
    )  # 預設依類別，備抵科目由使用者改為貸方
    # 官方表沒有、已經有、或不是可以直接記帳的層級 → 422／409
    assert error(acc_owner.post(ACCOUNTS, {"template_code": "9999"})) == (422, "payload_invalid")
    assert error(acc_owner.post(ACCOUNTS, {"template_code": "111"})) == (422, "payload_invalid")
    # 損益表的小計與其他綜合損益不能加入
    for code in ("86", "811", "8411", "8711"):
        res = acc_owner.post(ACCOUNTS, {"template_code": code})
        assert error(res) == (422, "payload_invalid"), code
    assert error(acc_owner.post(ACCOUNTS, {"template_code": "7232"})) == (409, "code_taken")
    assert error(acc_owner.post(ACCOUNTS, {"template_code": "1111", "name": "x"})) == (
        422,
        "payload_invalid",
    )
    # 標準科目清單：尚未加入的，代碼或名稱以 NFKC＋casefold 比對
    standard = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/standard?q=手續費"))["items"]
    assert [s["code"] for s in standard] == []
    standard = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/standard?q=%EF%BC%97%EF%BC%92%EF%BC%93"))
    assert {"code": "7231", "name": "捐贈收入", "level": 4} in standard["items"]
    assert all(s["code"] != "7243" for s in standard["items"])
    standard = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/standard?q=8"))["items"]

    assert all(s["code"] not in ("86", "8411") for s in standard)

    # 角色移走、沒有餘額後可以封存；封存後不能再改
    acc_owner.add_child("7243", "銀行手續費（新）")
    assert _move(acc_owner, "bank_fee", "7243-03").status_code == 200
    fee = acc_owner.account("7243-01")
    res = acc_owner.post(f"{ACCOUNTS}/{fee['id']}/archive", {}, record_version=fee["row_version"])
    assert res.status_code == 200, res.text
    fee = acc_owner.account("7243-01")
    assert fee["archived"] is True
    res = acc_owner.patch(
        f"{ACCOUNTS}/{fee['id']}", {"explanation": "x"}, record_version=fee["row_version"]
    )
    assert error(res) == (409, "record_archived")
    assert all(i["code"] != "7243-01" for i in acc_owner.ok(acc_owner.get(ACCOUNTS))["items"])
    # 封存的科目不能再放角色
    assert error(_move(acc_owner, "bank_fee", "7243-01")) == (422, "payload_invalid")

    # 有傳票或有餘額時不能封存
    petty = acc_owner.account("1112")
    monkeypatch.setitem(service._ledger, "has_entries", lambda _db, _c, a: str(a) == petty["id"])
    url = f"{ACCOUNTS}/{petty['id']}/archive"
    res = acc_owner.post(url, {}, record_version=petty["row_version"])
    assert error(res) == (409, "account_has_balance")
    monkeypatch.setitem(service._ledger, "has_entries", lambda *_: False)
    monkeypatch.setitem(service._ledger, "balances", lambda _db, _c: {uuid.UUID(petty["id"]): 500})
    assert acc_owner.account("1112")["balance"] == 500
    res = acc_owner.post(url, {}, record_version=petty["row_version"])
    assert error(res) == (409, "account_has_balance")
    # 底下還有沒封存的細項時，母科目不能封存
    parent = acc_owner.account("7243")
    res = acc_owner.post(
        f"{ACCOUNTS}/{parent['id']}/archive", {}, record_version=parent["row_version"]
    )
    assert error(res) == (409, "account_has_balance")


def test_update_account(acc_owner: AccUser):
    acc_owner.ready_books()
    cash = acc_owner.account("1111")
    url = f"{ACCOUNTS}/{cash['id']}"
    # 官方科目不能改名稱，可以改說明
    assert error(acc_owner.patch(url, {"name": "現金"}, record_version=1)) == (
        422,
        "payload_invalid",
    )
    assert error(acc_owner.patch(url, {"explanation": "x"})) == (428, "record_version_required")
    assert error(acc_owner.patch(url, {"explanation": "x"}, record_version=9)) == (
        409,
        "record_stale",
    )
    assert error(acc_owner.patch(url, {"code": "9"}, record_version=1)) == (422, "payload_invalid")
    res = acc_owner.patch(url, {"name": "庫存現金", "explanation": "收銀機"}, record_version=1)
    assert res.status_code == 200, res.text
    after = acc_owner.account("1111")
    assert (after["explanation"], after["row_version"]) == ("收銀機", 2)
    # 自己建的子科目可以改名稱
    acc_owner.add_child("6112", "倉庫租金")
    child = acc_owner.account("6112-01")
    res = acc_owner.patch(
        f"{ACCOUNTS}/{child['id']}", {"name": "倉庫房租"}, record_version=child["row_version"]
    )
    assert res.status_code == 200, res.text
    assert acc_owner.account("6112-01")["name"] == "倉庫房租"
    items = acc_owner.ok(acc_owner.get("/api/v1/company/audit?event=account.update"))["items"]
    assert items[0]["event_label"] == "修改科目"
    assert items[0]["changes"]["name"] == {"from": "倉庫租金", "to": "倉庫房租"}


def test_chart_api_for_migration(acc_owner: AccUser, prod_engine: Engine, prod_settings):
    company = acc_owner.ready_books()
    with erp_ctx(prod_engine, prod_settings, company) as ctx:
        new_id = acc_api.create_account(ctx, "1191-01", "應收帳款－舊系統", "1191")
    with Session(prod_engine) as db:
        rows = {r["code"]: r for r in acc_api.chart(db, uuid.UUID(company))}
    assert rows["1191-01"]["id"] == str(new_id)
    assert rows["1191-01"]["name"] == "應收帳款－舊系統"
    assert rows["1191"]["postable"] is False
    assert rows["1191-01"]["system_roles"] == ["ar"] and rows["1191-01"]["requires_party"]
    with erp_ctx(prod_engine, prod_settings, company, commit=False) as ctx:
        with pytest.raises(Problem) as caught:
            acc_api.create_account(ctx, "1191-01", "重複", "1191")
    assert (caught.value.status, caught.value.code) == (409, "code_taken")
    assert set(rows["1191-01"]) >= {
        "id",
        "code",
        "name",
        "parent_id",
        "category",
        "normal_side",
        "postable",
        "system_roles",
        "system_role",
        "cost_class",
        "requires_party",
        "explanation",
        "archived",
    }


def test_permissions(erp_app: TestClient, prod_engine: Engine):
    owner = AccUser(erp_app.app, prod_engine, "owner@example.com")
    company = owner.ready_books()
    sales = AccUser(erp_app.app, prod_engine, "sales@example.com")
    add_member(prod_engine, sales, company, "sales")
    assert error(sales.get(ACCOUNTS)) == (403, "permission_denied")
    res = sales.post(ACCOUNTS, {"parent_id": owner.account("6112")["id"], "name": "x"})
    assert error(res) == (403, "permission_denied")
    accountant = AccUser(erp_app.app, prod_engine, "acc@example.com")
    add_member(prod_engine, accountant, company, "accountant")
    assert accountant.accounts()
    assert accountant.add_child("6112", "倉庫租金")["moved_roles"] == []


def test_accounts_hidden_in_simulation(client: TestClient):
    assert client.get(ACCOUNTS).status_code == 404
    assert client.post(ACCOUNTS, json={"template_code": "1111"}).status_code == 404


def test_role_labels_are_unique():
    labels = [r.label for r in ROLES.values()]
    assert len(labels) == len(set(labels))
    assert set(roles.CATEGORY_LABELS) == {r.category for r in ROLES.values()} | {"income_tax"}


def test_startup_check_rejects_shared_role_account(monkeypatch: pytest.MonkeyPatch):
    """不同角色不能預設在同一個科目（月結的尾差、存貨檢查讀角色科目的餘額）。"""
    codes = dict(tw112.ROLE_CODES, rounding=tw112.ROLE_CODES["other_expense"])
    monkeypatch.setattr(tw112, "ROLE_CODES", codes)
    with pytest.raises(RuntimeError, match="同一個科目"):
        templates.check()


def test_add_childless_level3_standard_account(acc_owner: AccUser):
    """官方表中沒有下層的三級項目（112 年度版的 218 應付建造合約款）可以加入並直接記帳。"""
    acc_owner.ready_books()
    standard = acc_owner.ok(acc_owner.get(f"{ACCOUNTS}/standard?q=218"))["items"]
    assert {"code": "218", "name": "應付建造合約款", "level": 3} in standard
    res = acc_owner.post(ACCOUNTS, {"template_code": "218"})
    assert res.status_code == 200, res.text
    added = acc_owner.account("218")
    assert added["postable"] is True and added["level"] == 3 and added["template_code"] == "218"
    assert added["parent_id"] == acc_owner.account("21-22")["id"]
    # 有下層的項目仍不能加入
    assert error(acc_owner.post(ACCOUNTS, {"template_code": "217"})) == (422, "payload_invalid")


def test_ledger_registered():
    """傳票核心在匯入時登記科目表的掛鉤（`accounting.module` 匯入時確認）。"""
    from src.modules.erp import routers  # noqa: F401  (匯入全部正式版模組)

    assert service.ledger_registered()
