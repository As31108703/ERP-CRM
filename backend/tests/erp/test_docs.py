"""單據共同元件的 HTTP 形狀：以只在測試中存在的單據表走一遍建立、修改、過帳、作廢與清單。"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlmodel import Session, select

from src.modules.erp import api
from src.modules.erp.common import docs, routes
from src.modules.erp.common.docs import DocHeader, DocLine, VoidBlocker
from src.modules.erp.common.qty import parse_qty
from src.platform import commands, limits_counted
from src.platform.commands import Command
from src.platform.context import CommandContext
from tests.erp.helpers import ERP_SETTINGS, ErpUser
from tests.prod_helpers import error

BASE = "/api/v1/inventory/_probe-docs"


class ProbeDocRow(DocHeader, table=True):
    __tablename__ = "test_probe_doc"

    blocked: bool = False


class ProbeLineRow(DocLine, table=True):
    __tablename__ = "test_probe_line"

    qty: str


_DDL = """
CREATE TABLE IF NOT EXISTS test_probe_doc (
    workspace_id UUID NOT NULL, id UUID NOT NULL, doc_no TEXT NOT NULL, doc_date DATE NOT NULL,
    status TEXT NOT NULL, row_version INT NOT NULL, notes TEXT, source_kind TEXT, source_id UUID,
    created_by UUID, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
    posted_by UUID, posted_at TIMESTAMPTZ, voided_by UUID, voided_at TIMESTAMPTZ,
    void_reason TEXT, seq BIGSERIAL, blocked BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (workspace_id, id)
);
CREATE TABLE IF NOT EXISTS test_probe_line (
    workspace_id UUID NOT NULL, id UUID NOT NULL, doc_id UUID NOT NULL, line_no INT NOT NULL,
    source_line_id UUID, qty TEXT NOT NULL, PRIMARY KEY (workspace_id, id)
);
"""


def _lines(ctx: CommandContext, body: dict[str, Any]) -> list[ProbeLineRow]:
    raw = body.get("lines")
    assert isinstance(raw, list)
    return [
        ProbeLineRow(qty=str(parse_qty(line.get("qty"), allow_fraction=True)), workspace_id=None)
        for line in raw
    ]


def _create(ctx: CommandContext, body: dict[str, Any]) -> str:
    doc_date = routes.parse_date(body.get("doc_date"))
    doc = docs.new_doc(ctx, ProbeDocRow, doc_date=doc_date, notes=body.get("notes"))
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, ProbeLineRow, doc, _lines(ctx, body))
    return str(doc.id)


def _update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = docs.load(ctx, ProbeDocRow, doc_id, expect_version=version)
    docs.require_status(doc, "draft", verb="修改")
    doc.notes = body.get("notes")
    docs.replace_lines(ctx, ProbeLineRow, doc, _lines(ctx, body))
    docs.touch(ctx, doc)
    return str(doc.id)


def _post(ctx: CommandContext, _body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = docs.load(ctx, ProbeDocRow, doc_id, expect_version=version)
    docs.require_status(doc, "draft", verb="過帳")
    docs.mark_posted(ctx, doc)
    return str(doc.id)


def _blockers(doc: ProbeDocRow) -> list[VoidBlocker]:
    if doc.blocked:
        return [VoidBlocker("已經有退回單", "test_probe_return", "改開退回單", "return")]
    return []


def _void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    doc = docs.load(ctx, ProbeDocRow, doc_id, expect_version=version)
    docs.require_status(doc, "draft", "posted", verb="作廢")
    docs.ensure_voidable(_blockers(doc))
    docs.mark_voided(ctx, doc, body.get("reason"))
    return str(doc.id)


def _out(ctx: CommandContext, doc: ProbeDocRow) -> dict[str, Any]:
    lines = ctx.db.exec(
        select(ProbeLineRow)
        .where(ProbeLineRow.workspace_id == doc.workspace_id, ProbeLineRow.doc_id == doc.id)
        .order_by(ProbeLineRow.line_no)  # type: ignore[arg-type]
    )
    return docs.header_out(
        doc,
        lines=[{"line_no": r.line_no, "qty": r.qty} for r in lines],
        flow=[],
        void=docs.void_out(_blockers(doc), allowed_status=doc.status != "voided"),
        next_action={"verb": "post", "label": "確認"} if doc.status == "draft" else None,
    )


def _summary(_ctx: CommandContext, doc: ProbeDocRow) -> dict[str, Any]:
    return {"id": str(doc.id), "doc_no": doc.doc_no, "status": doc.status}


@pytest.fixture
def probe(
    erp_app: TestClient, prod_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    with prod_engine.begin() as conn:
        for stmt in _DDL.split(";"):
            if stmt.strip():
                conn.execute(text(stmt))
    monkeypatch.setattr(docs, "_TABLES", dict(docs._TABLES))
    monkeypatch.setattr(limits_counted, "_COUNTED", dict(limits_counted._COUNTED))
    monkeypatch.setattr(commands, "_COMMANDS", dict(commands._COMMANDS))
    monkeypatch.setattr(commands, "_PRODUCTION_ACTIONS", set(commands._PRODUCTION_ACTIONS))
    docs.register_doc_table(
        "test_probe_doc", ProbeDocRow, code="TP", label="測試單", action_prefix="tp"
    )
    commands.register_production(
        "inventory",
        Command("tp.create", "inventory:write", "create", label="建立測試單"),
        Command("tp.update", "inventory:write", "update", label="修改測試單"),
        Command("tp.post", "inventory:write", "transition", label="確認測試單"),
        Command("tp.void", "inventory:write", "transition", label="作廢測試單"),
    )
    router = APIRouter()
    routes.mount(
        router,
        routes.DocResource(
            base=BASE,
            action_prefix="tp",
            module="inventory",
            read_permission="inventory:read",
            model=ProbeDocRow,
            create=_create,
            update=_update,
            verbs={"post": ("tp.post", _post), "void": ("tp.void", _void)},
            out=_out,
            summary=_summary,
        ),
    )
    erp_app.app.include_router(router)
    yield
    with prod_engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS test_probe_doc, test_probe_line"))


def test_doc_lifecycle(owner: ErpUser, probe: None, prod_engine: Engine):
    owner.ready()
    opening = owner.settings()["opening_date"]
    doc_id = owner.create_doc(BASE, {"doc_date": opening, "lines": [{"qty": "1.5"}]})
    doc = owner.doc(BASE, doc_id)
    assert doc["doc_no"] == f"TP-{opening[:4]}{opening[5:7]}-0001"
    assert (doc["kind"], doc["status"], doc["row_version"]) == ("test_probe_doc", "draft", 1)
    assert doc["lines"] == [{"line_no": 1, "qty": "1.5000"}]
    assert doc["void"] == {"allowed": True, "reason": None, "alternative": None}
    assert doc["next_action"] == {"verb": "post", "label": "確認"}
    yyyymm = opening[:4] + opening[5:7]
    with Session(prod_engine) as db:
        counts = api.draft_counts(db, uuid.UUID(owner.company_id), yyyymm)
    assert counts == {"test_probe_doc": 1}

    # 修改：缺少紀錄版本 428、版本不符 409、正確時取代明細並加 1
    body = {"notes": "改", "lines": [{"qty": "2"}, {"qty": "3"}]}
    assert error(owner.patch(f"{BASE}/{doc_id}", body)) == (428, "record_version_required")
    assert error(owner.patch(f"{BASE}/{doc_id}", body, record_version=9)) == (409, "record_stale")
    assert owner.patch(f"{BASE}/{doc_id}", body, record_version=1).status_code == 200
    doc = owner.doc(BASE, doc_id)
    assert (doc["notes"], doc["row_version"], len(doc["lines"])) == ("改", 2, 2)

    assert owner.verb(BASE, doc_id, "post").status_code == 200
    doc = owner.doc(BASE, doc_id)
    assert (doc["status"], doc["row_version"]) == ("posted", 3)
    assert doc["posted_at"] is not None
    res = owner.patch(f"{BASE}/{doc_id}", body, record_version=3)
    assert error(res) == (409, "doc_status")
    assert res.json()["error"]["message"] == "這張單據目前是『已過帳』，不能修改"

    # 有過帳單據之後，開帳日不能再改
    assert owner.settings()["opening_date_locked"] is True
    res = owner.patch(ERP_SETTINGS, {"opening_date": "2030-01-01"}, record_version=1)
    assert error(res) == (409, "opening_date_locked")

    # 有下游時不能作廢，回傳原因與改開的單據
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE test_probe_doc SET blocked = true"))
    doc = owner.doc(BASE, doc_id)
    alternative = {"kind": "test_probe_return", "verb": "return", "label": "改開退回單"}
    assert doc["void"] == {"allowed": False, "reason": "已經有退回單", "alternative": alternative}
    res = owner.verb(BASE, doc_id, "void", {"reason": "打錯"})
    assert error(res) == (409, "doc_has_downstream")
    assert res.json()["error"]["detail"] == {"reason": "已經有退回單", "alternative": alternative}
    with prod_engine.begin() as conn:
        conn.execute(text("UPDATE test_probe_doc SET blocked = false"))
    assert error(owner.verb(BASE, doc_id, "void", {"reason": "  "})) == (
        422,
        "void_reason_required",
    )
    assert owner.verb(BASE, doc_id, "void", {"reason": "打錯"}).status_code == 200
    doc = owner.doc(BASE, doc_id)
    assert (doc["status"], doc["void_reason"]) == ("voided", "打錯")
    assert owner.settings()["opening_date_locked"] is False

    items = owner.ok(owner.get("/api/v1/company/audit?event=tp.void"))["items"]
    assert (items[0]["event_label"], items[0]["target_label"]) == ("作廢測試單", "測試單")


def test_doc_list_and_missing(owner: ErpUser, probe: None):
    owner.ready()
    opening = owner.settings()["opening_date"]
    ids = [
        owner.create_doc(BASE, {"doc_date": opening, "notes": f"第{i}張", "lines": [{"qty": 1}]})
        for i in range(3)
    ]
    page = owner.ok(owner.get(f"{BASE}?limit=2"))
    assert [d["id"] for d in page["items"]] == [ids[2], ids[1]]
    rest = owner.ok(owner.get(f"{BASE}?limit=2&cursor={page['next_cursor']}"))
    assert [d["id"] for d in rest["items"]] == [ids[0]]
    assert rest["next_cursor"] is None
    found = owner.ok(owner.get(f"{BASE}?q=第1"))["items"]
    assert [d["id"] for d in found] == [ids[1]]
    assert owner.ok(owner.get(f"{BASE}?status=posted"))["items"] == []
    assert owner.ok(owner.get(f"{BASE}?from={opening}&to={opening}"))["items"]
    for bad in ("limit=0", "limit=201", "limit=x", "cursor=x", "from=2026-1-1"):
        assert error(owner.get(f"{BASE}?{bad}")) == (422, "query_invalid"), bad
    assert error(owner.get(f"{BASE}/{uuid.uuid4()}")) == (404, "doc_missing")
    assert error(owner.get(f"{BASE}/not-a-uuid")) == (404, "doc_missing")
    # 數量格式由共同元件檢查
    res = owner.post(BASE, {"doc_date": opening, "lines": [{"qty": 1.5}]})
    assert error(res) == (422, "quantity_invalid")


def test_doc_body_limit(owner: ErpUser, probe: None):
    """單據的 body 上限約 1 MiB（R-F18），超過時 413。"""
    owner.ready()
    opening = owner.settings()["opening_date"]
    big = {"doc_date": opening, "notes": "x" * 100_000, "lines": [{"qty": 1}]}
    assert owner.post(BASE, big).status_code == 200
    huge = {"doc_date": opening, "notes": "x" * (1024 * 1024), "lines": [{"qty": 1}]}
    assert error(owner.post(BASE, huge)) == (413, "body_limit")
