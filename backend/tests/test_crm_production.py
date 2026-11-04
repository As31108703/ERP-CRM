"""正式模式的 crm：紀錄版本（If-Match-Record）、封存與還原、分頁讀取，以及模擬模式不變。"""

import base64
import json
import threading
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from sqlalchemy import Engine, text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.modules.crm import invariants as crm_invariants
from src.modules.crm import service as crm_service
from src.modules.crm.entity import CrmRecordRow
from src.platform import commands, records
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import CommandPipeline, MutationResponse, get_pipeline, raw_body
from tests.helpers import ApiClient
from tests.prod_helpers import CLOUD_MAIL, CUSTOMERS, SITE, TAX_IDS, User, error
from tests.test_company import join

CRM = "/api/v1/crm"
CONTACTS = f"{CRM}/contacts"
RECORDS = f"{CRM}/records"
# 模擬模式快照中 crm 通用紀錄的鍵（修改前的格式，固定清單）
SIMULATION_RECORD_KEYS = {
    "id",
    "name",
    "title",
    "customer_id",
    "case_id",
    "status",
    "notes",
    "lost_reason",
    "due_at",
    "email",
    "phone",
    "amount_minor",
    "created_at",
    "updated_at",
}


RAW_ACTION = "test.crm_raw_write"


def _raw_write(ctx: CommandContext, body: dict) -> str:
    """不經過 crm 的任何輔助函式，直接以 ORM 寫入 crm 紀錄（模擬日後新增的寫入路徑）。"""
    ws = ctx.require_workspace().id
    ref = uuid.UUID(body["customer_id"])
    if "contact_id" in body:
        row = ctx.db.get(CrmRecordRow, {"workspace_id": ws, "id": uuid.UUID(body["contact_id"])})
        assert row is not None
        row.customer_id = ref
    else:
        row = CrmRecordRow(
            workspace_id=ws,
            collection="contacts",
            name="直接寫入",
            customer_id=ref,
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        ctx.db.add(row)
    return str(row.id)


def _raw_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/_test")

    @router.post("/crm-raw")
    def raw_write(
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        return pipeline.mutate(request, raw, action=RAW_ACTION, handler=_raw_write)

    return router


@pytest.fixture
def app(make_prod_client):
    """雲端正式模式的 app；`/_test/crm-raw` 的命令在 fixture 內登記（未登記的命令一律 404）。"""
    commands.register("test", Command(RAW_ACTION, "crm:write", "system"))
    client = make_prod_client(deployment="cloud", mail=CLOUD_MAIL, public_url=SITE)
    client.app.include_router(_raw_router())
    yield client.app
    commands._COMMANDS.pop(RAW_ACTION, None)


def _send(
    user: User, method: str, path: str, body: dict[str, Any] | None, version: object
) -> httpx.Response:
    headers = user.headers()
    if version is not None:
        headers["If-Match-Record"] = str(version)
    return user.client.request(method, path, json=body or {}, headers=headers)


def update(user: User, path: str, body: dict[str, Any], version: object) -> httpx.Response:
    return _send(user, "PATCH", path, body, version)


def archive(user: User, collection: str, record_id: str, version: object) -> httpx.Response:
    return _send(user, "POST", f"{CRM}/{collection}/{record_id}/archive", None, version)


def restore(user: User, collection: str, record_id: str, version: object) -> httpx.Response:
    return _send(user, "POST", f"{CRM}/{collection}/{record_id}/restore", None, version)


def page(user: User, **params: Any) -> dict[str, Any]:
    res = user.client.get(RECORDS, params=params, headers={"X-Company-Id": user.company_id})
    assert res.status_code == 200, res.text
    return res.json()


def record(user: User, record_id: str, collection: str = "customers") -> dict[str, Any]:
    items = page(user, collection=collection, include_archived="true", limit=200)["items"]
    return next(i for i in items if i["id"] == record_id)


def _owner(app: FastAPI, engine: Engine, email: str = "a@example.com", n: int = 0) -> User:
    user = User(app, engine, email)
    user.create_company(TAX_IDS[n])
    return user


# --- 紀錄版本 ------------------------------------------------------------------------


def test_concurrent_edit_conflict(app, prod_engine: Engine, outbox: list):
    a = _owner(app, prod_engine)
    b = User(app, prod_engine, "b@example.com")
    join(a, b, outbox, ["sales"])
    customer = a.create_customer("客戶甲")
    # A、B 都讀到 row_version=1
    assert record(a, customer)["row_version"] == 1
    assert record(b, customer)["row_version"] == 1
    path = f"{CUSTOMERS}/{customer}"
    res = update(a, path, {"name": "A 改的"}, 1)
    assert res.status_code == 200, res.text
    assert record(a, customer)["row_version"] == 2
    res = update(b, path, {"name": "B 改的"}, 1)
    assert error(res) == (409, "record_stale")
    assert res.json()["error"]["detail"] == {"current_version": 2}
    assert record(b, customer)["name"] == "A 改的"
    res = update(b, path, {"name": "B 改的"}, 2)
    assert res.status_code == 200, res.text
    assert record(a, customer)["name"] == "B 改的"
    assert record(a, customer)["row_version"] == 3


def test_different_records_no_conflict(app, prod_engine: Engine, outbox: list):
    a = _owner(app, prod_engine)
    b = User(app, prod_engine, "b@example.com")
    join(a, b, outbox, ["sales"])
    first = a.create_customer("客戶一")
    second = a.create_customer("客戶二")
    res_a = update(a, f"{CUSTOMERS}/{first}", {"name": "一改"}, 1)
    res_b = update(b, f"{CUSTOMERS}/{second}", {"name": "二改"}, 1)
    assert res_a.status_code == 200, res_a.text
    assert res_b.status_code == 200, res_b.text
    assert record(a, first)["row_version"] == 2
    assert record(a, second)["row_version"] == 2


def test_update_requires_record_version(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    customer = a.create_customer()
    contact = a.post(CONTACTS, {"name": "聯絡人", "customer_id": customer}).json()["result"]
    for path in (f"{CUSTOMERS}/{customer}", f"{CONTACTS}/{contact}"):
        assert error(a.patch(path, {"name": "改"})) == (428, "record_version_required")
        for bad in ("", "abc", "1.0", "-1", "0", "01", "1,2", "99999999999"):
            assert error(update(a, path, {"name": "改"}, bad)) == (
                428,
                "record_version_required",
            ), bad
    # 失敗的更新不改變版本與內容
    assert record(a, customer)["row_version"] == 1
    assert record(a, customer)["name"] == "客戶甲"
    # 建立新紀錄不需要 If-Match-Record
    assert a.post(CUSTOMERS, {"name": "新客戶"}).status_code == 200


def test_update_missing_record(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    b = _owner(app, prod_engine, "b@example.com", n=1)
    b_customer = b.create_customer("乙的客戶")
    for record_id in (b_customer, str(uuid.uuid4()), "not-a-uuid"):
        assert error(update(a, f"{CUSTOMERS}/{record_id}", {"name": "改"}, 1)) == (
            404,
            "record_missing",
        )
        assert error(archive(a, "customers", record_id, 1)) == (404, "record_missing")
        assert error(restore(a, "customers", record_id, 1)) == (404, "record_missing")
    # 集合不符（以聯絡人路徑改客戶）
    a_customer = a.create_customer()
    assert error(update(a, f"{CONTACTS}/{a_customer}", {"name": "改"}, 1)) == (
        404,
        "record_missing",
    )
    assert record(b, b_customer)["name"] == "乙的客戶"


# --- 封存與還原 ----------------------------------------------------------------------


def _names(user: User, **params: Any) -> list[str]:
    return [i["name"] for i in page(user, collection="customers", **params)["items"]]


def test_archive_hides_from_list_and_restore(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    kept = a.create_customer("保留")
    gone = a.create_customer("封存")
    assert set(_names(a)) == {"保留", "封存"}
    res = archive(a, "customers", gone, 1)
    assert res.status_code == 200, res.text
    assert res.json()["result"] == gone
    assert _names(a) == ["保留"]
    archived = record(a, gone)
    assert archived["archived_at"] is not None
    assert archived["row_version"] == 2
    assert set(_names(a, include_archived="true")) == {"保留", "封存"}
    res = restore(a, "customers", gone, 2)
    assert res.status_code == 200, res.text
    assert set(_names(a)) == {"保留", "封存"}
    restored = record(a, gone)
    assert restored["archived_at"] is None
    assert restored["row_version"] == 3
    assert record(a, kept)["row_version"] == 1
    with prod_engine.connect() as conn:
        actions = conn.execute(text("SELECT action FROM history ORDER BY seq")).scalars().all()
    assert actions[-2:] == ["customer.archive", "customer.restore"]


def test_archive_restore_rules(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    customer = a.create_customer()
    # If-Match-Record 必填，舊版本 409
    assert error(archive(a, "customers", customer, None)) == (428, "record_version_required")
    assert error(archive(a, "customers", customer, "x")) == (428, "record_version_required")
    res = archive(a, "customers", customer, 5)
    assert error(res) == (409, "record_stale")
    assert res.json()["error"]["detail"] == {"current_version": 1}
    # 未封存時還原 409
    assert error(restore(a, "customers", customer, 1)) == (409, "record_not_archived")
    assert archive(a, "customers", customer, 1).status_code == 200
    # 重複封存 409
    assert error(archive(a, "customers", customer, 2)) == (409, "record_archived")
    # 已封存的紀錄不能更新
    assert error(update(a, f"{CUSTOMERS}/{customer}", {"name": "改"}, 2)) == (
        409,
        "record_archived",
    )
    assert error(restore(a, "customers", customer, 1)) == (409, "record_stale")
    assert record(a, customer)["row_version"] == 2
    # body 只能是空的
    res = _send(a, "POST", f"{CRM}/customers/{customer}/restore", {"name": "x"}, 2)
    assert error(res) == (422, "fields_invalid")


def test_contacts_and_archived_customer(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    customer = a.create_customer("舊客戶")
    other = a.create_customer("新客戶")
    contact = a.post(CONTACTS, {"name": "王小明", "customer_id": customer}).json()["result"]
    # 客戶有聯絡人時仍可封存，聯絡人維持原狀
    assert archive(a, "customers", customer, 1).status_code == 200
    kept = record(a, contact, "contacts")
    assert kept["customer_id"] == customer
    assert kept["archived_at"] is None
    # 新建或改指向已封存的客戶：409
    assert error(a.post(CONTACTS, {"name": "李", "customer_id": customer})) == (
        409,
        "record_archived",
    )
    # 指向已封存客戶的聯絡人，改其他欄位仍可以（參照沒有改變，帶相同的 customer_id 也一樣）
    res = update(a, f"{CONTACTS}/{contact}", {"phone": "02-1234-5678", "customer_id": customer}, 1)
    assert res.status_code == 200, res.text
    # 改指向有效的客戶可以
    res = update(a, f"{CONTACTS}/{contact}", {"customer_id": other}, 2)
    assert res.status_code == 200, res.text
    # 改回指向已封存的客戶：409，版本不變
    assert error(update(a, f"{CONTACTS}/{contact}", {"customer_id": customer}, 3)) == (
        409,
        "record_archived",
    )
    assert record(a, contact, "contacts")["customer_id"] == other
    # 聯絡人的封存與還原
    assert archive(a, "contacts", contact, 3).status_code == 200
    assert [i["id"] for i in page(a, collection="contacts")["items"]] == []
    assert restore(a, "contacts", contact, 4).status_code == 200
    assert [i["id"] for i in page(a, collection="contacts")["items"]] == [contact]
    with prod_engine.connect() as conn:
        actions = conn.execute(text("SELECT action FROM history ORDER BY seq")).scalars().all()
    assert actions[-2:] == ["contact.archive", "contact.restore"]


def test_production_rejects_dangling_reference(app, prod_engine: Engine, monkeypatch):
    """正式模式的參照檢查只查這次異動的紀錄（不載入整家公司的 crm 紀錄），仍拒絕懸空參照。"""

    def _forbidden(*_a: object, **_k: object) -> list:
        raise AssertionError("正式模式的參照檢查不應載入全部紀錄")

    monkeypatch.setattr(crm_service, "all_records", _forbidden)
    monkeypatch.setattr("src.modules.crm.invariants.all_records", _forbidden)
    a = _owner(app, prod_engine)
    b = _owner(app, prod_engine, "b@example.com", n=1)
    b_customer = b.create_customer("乙的客戶")
    customer = a.create_customer()
    contact = a.post(CONTACTS, {"name": "聯絡人", "customer_id": customer}).json()["result"]
    for ref in (str(uuid.uuid4()), b_customer, contact, "not-a-uuid"):
        assert error(a.post(CONTACTS, {"name": "懸空", "customer_id": ref})) == (
            404,
            "record_missing",
        ), ref
        assert error(update(a, f"{CONTACTS}/{contact}", {"customer_id": ref}, 1)) == (
            404,
            "record_missing",
        ), ref
    # 正式模式沒有案件：任何 case_id 都是懸空參照
    assert error(a.post(CONTACTS, {"name": "懸空", "case_id": str(uuid.uuid4())})) == (
        404,
        "record_missing",
    )
    assert record(a, contact, "contacts")["customer_id"] == customer
    assert record(a, contact, "contacts")["row_version"] == 1


def test_unregistered_write_path_still_checked(app, prod_engine: Engine):
    """參照檢查從 Session 機械收集這次寫入的 crm 紀錄，不依賴寫入路徑自行登記。"""
    a = _owner(app, prod_engine)
    customer = a.create_customer()
    contact = a.post(CONTACTS, {"name": "聯絡人", "customer_id": customer}).json()["result"]
    dangling = str(uuid.uuid4())
    # 新增（Session.new）
    res = a.post("/api/v1/_test/crm-raw", {"customer_id": dangling})
    assert error(res) == (404, "record_missing")
    # 修改既有紀錄（Session.dirty）
    res = a.post("/api/v1/_test/crm-raw", {"customer_id": dangling, "contact_id": contact})
    assert error(res) == (404, "record_missing")
    assert record(a, contact, "contacts")["customer_id"] == customer
    # 合法的參照可以寫入
    res = a.post("/api/v1/_test/crm-raw", {"customer_id": customer})
    assert res.status_code == 200, res.text


def _dangling_contact(db: Session, ws: uuid.UUID) -> None:
    now = clock.utcnow()
    db.add(
        CrmRecordRow(
            workspace_id=ws,
            collection="contacts",
            name="懸空",
            customer_id=uuid.uuid4(),
            created_at=now,
            updated_at=now,
        )
    )
    db.flush()


def test_reference_check_mode_fallback(app, prod_engine: Engine):
    """模式不明時退回完整檢查；正式模式只檢查這個 Session 寫入的紀錄。"""
    a = _owner(app, prod_engine)
    ws = uuid.UUID(a.company_id)
    with Session(prod_engine) as db:
        _dangling_contact(db, ws)
        # 沒有標記模式：完整檢查，找到懸空參照
        with pytest.raises(Problem) as exc:
            crm_invariants.check_references(db, str(ws))
        assert exc.value.code == "record_missing"
        db.commit()
    with Session(prod_engine) as db:
        db.info[records.MODE_KEY] = "production"
        # 正式模式、這個 Session 沒有寫入：不載入既有紀錄
        crm_invariants.check_references(db, str(ws))
        _dangling_contact(db, ws)
        with pytest.raises(Problem):
            crm_invariants.check_references(db, str(ws))
        db.rollback()


def test_concurrent_patch_same_version(app, prod_engine: Engine, outbox: list):
    a = _owner(app, prod_engine)
    b = User(app, prod_engine, "b@example.com")
    join(a, b, outbox, ["sales"])
    customer = a.create_customer()
    barrier = threading.Barrier(2)
    results: list[httpx.Response] = []

    def run(user: User, name: str) -> None:
        barrier.wait()
        results.append(update(user, f"{CUSTOMERS}/{customer}", {"name": name}, 1))

    threads = [threading.Thread(target=run, args=(u, n)) for u, n in ((a, "甲改"), (b, "乙改"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 409], [r.text for r in results]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"] == loser.json()["error"] | {
        "code": "record_stale",
        "detail": {"current_version": 2},
    }
    assert record(a, customer)["row_version"] == 2


def test_read_only_role_cannot_archive(app, prod_engine: Engine, outbox: list):
    a = _owner(app, prod_engine)
    w = User(app, prod_engine, "w@example.com")
    join(a, w, outbox, ["warehouse"])
    customer = a.create_customer()
    # crm:read 可以讀
    assert [i["id"] for i in page(w, collection="customers")["items"]] == [customer]
    assert error(archive(w, "customers", customer, 1)) == (403, "permission_denied")
    assert archive(a, "customers", customer, 1).status_code == 200
    assert error(restore(w, "customers", customer, 2)) == (403, "permission_denied")
    assert record(a, customer)["row_version"] == 2


# --- 分頁讀取 ------------------------------------------------------------------------


def _insert_customers(engine: Engine, company_id: str, names: list[str]) -> None:
    """直接寫入資料庫；每 7 筆共用同一個 updated_at，用來驗證同時間的排序穩定。"""
    base = clock.utcnow()
    with Session(engine) as db:
        for i, name in enumerate(names):
            at = base - timedelta(seconds=i // 7)
            db.add(
                CrmRecordRow(
                    workspace_id=uuid.UUID(company_id),
                    collection="customers",
                    name=name,
                    created_at=at,
                    updated_at=at,
                )
            )
        db.commit()


def test_records_paging(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    _insert_customers(prod_engine, a.company_id, [f"客戶{i:03d}" for i in range(120)])
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, Any] = {"collection": "customers", "limit": 50}
        if cursor is not None:
            params["cursor"] = cursor
        body = page(a, **params)
        pages += 1
        assert len(body["items"]) <= 50
        seen += [i["id"] for i in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    assert len(seen) == 120
    assert len(set(seen)) == 120
    # 依 updated_at 由新到舊、同時間依 id
    items = page(a, collection="customers", limit=200)["items"]
    keys = [(i["updated_at"], i["id"]) for i in items]
    assert [i["id"] for i in items] == seen
    for prev, cur in zip(keys, keys[1:], strict=False):
        assert prev[0] > cur[0] or (prev[0] == cur[0] and prev[1] < cur[1])
    item = items[0]
    assert set(item) == SIMULATION_RECORD_KEYS | {"collection", "row_version", "archived_at"}
    assert item["collection"] == "customers"


def test_records_limit_and_cursor_checks(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    _insert_customers(prod_engine, a.company_id, [f"客戶{i}" for i in range(210)])
    assert len(page(a, collection="customers", limit=0)["items"]) == 1
    assert len(page(a, collection="customers", limit=-5)["items"]) == 1
    assert len(page(a, collection="customers", limit=1000)["items"]) == 200
    assert len(page(a, collection="customers")["items"]) == 50
    cursor = page(a, collection="customers", limit=10)["next_cursor"]
    assert cursor is not None
    raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    forged = base64.urlsafe_b64encode(json.dumps({**raw, "i": "x"}).encode()).decode()
    headers = {"X-Company-Id": a.company_id}
    for bad in ("abc", "!!!!", cursor[:-3], forged, "e30", "W10", "x" * 600):
        params = {"collection": "customers", "cursor": bad}
        res = a.client.get(RECORDS, params=params, headers=headers)
        assert error(res) == (422, "cursor_invalid"), bad


def test_records_search(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    for name in ("台北 Alpha 商行", "alpha 貿易", "100% 純棉", "1000 純棉", "a_b 公司", "axb 公司"):
        a.create_customer(name)
    assert set(_names(a, q="ALPHA")) == {"台北 Alpha 商行", "alpha 貿易"}
    assert _names(a, q="100%") == ["100% 純棉"]
    assert _names(a, q="a_b") == ["a_b 公司"]
    assert _names(a, q="%") == ["100% 純棉"]
    assert _names(a, q="不存在") == []
    assert len(_names(a, q="")) == 6
    assert len(_names(a, q="   ")) == 6
    headers = {"X-Company-Id": a.company_id}
    for bad in ("x" * 101, "a\x00b"):
        params = {"collection": "customers", "q": bad}
        assert error(a.client.get(RECORDS, params=params, headers=headers)) == (
            422,
            "query_invalid",
        )


def test_records_scoped_to_company_and_permission(app, prod_engine: Engine, outbox: list):
    a = _owner(app, prod_engine)
    b = _owner(app, prod_engine, "b@example.com", n=1)
    a.create_customer("甲的客戶")
    b.create_customer("乙的客戶")
    assert _names(a) == ["甲的客戶"]
    assert _names(b) == ["乙的客戶"]
    res = a.client.get(
        RECORDS, params={"collection": "customers"}, headers={"X-Company-Id": b.company_id}
    )
    assert error(res) == (404, "company_missing")
    anon = a.client.get(RECORDS, params={"collection": "customers"})
    assert error(anon) == (422, "company_required")


def test_crm_production_collections_only(app, prod_engine: Engine):
    a = _owner(app, prod_engine)
    headers = {"X-Company-Id": a.company_id}
    for collection in ("deals", "cases", "tasks", "quotes", "unknown", ""):
        res = a.client.get(RECORDS, params={"collection": collection}, headers=headers)
        assert error(res) == (404, "not_available_in_production"), collection
    assert error(a.client.get(RECORDS, headers=headers)) == (404, "not_available_in_production")
    assert error(a.post(f"{CRM}/deals", {"name": "商機"})) == (404, "not_available_in_production")
    assert error(a.patch(f"{CRM}/deals/{uuid.uuid4()}", {"name": "商機"})) == (
        404,
        "not_available_in_production",
    )


# --- 模擬模式不變 --------------------------------------------------------------------


def test_simulation_snapshot_unchanged(api: ApiClient):
    api.setup("general", modules=["crm"])
    customer = api.ok("POST", f"{CRM}/customers", {"name": "模擬客戶"})["result"]
    contact = api.ok("POST", f"{CRM}/contacts", {"name": "模擬聯絡人", "customer_id": customer})[
        "result"
    ]
    # 模擬模式的更新不需要 If-Match-Record
    api.ok("PATCH", f"{CRM}/customers/{customer}", {"name": "改名"})
    snap = api.snapshot()
    for collection in ("customers", "contacts", "deals", "cases"):
        assert snap[collection], collection
        for item in snap[collection]:
            keys = set(item) - ({"followups"} if collection == "deals" else set())
            assert keys == SIMULATION_RECORD_KEYS, collection
    assert {c["id"] for c in snap["contacts"]} == {contact}
    # 正式模式專用的路由在模擬模式不存在
    assert api.get(f"{RECORDS}?collection=customers").status_code == 404
    assert api.get(f"{RECORDS}?collection=customers").json()["error"]["code"] == "not_found"
    res = api.mutate("POST", f"{CRM}/customers/{customer}/archive", {})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    res = api.mutate("POST", f"{CRM}/customers/{customer}/restore", {})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")
    # 備份匯出的 crm 紀錄格式相同
    exported = api.get("/api/v1/backup/export").json()
    assert exported["collections"]["customers"]
    for item in exported["collections"]["customers"]:
        assert set(item) == SIMULATION_RECORD_KEYS
