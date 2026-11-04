"""正式版進銷存測試的輔助：建立公司、單據的共同 HTTP 形狀，以及直接以命令 context 呼叫元件。

後續 Task 只在 `ErpUser` 新增方法，不改既有方法的行為。
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.platform.context import CommandContext, WorkspaceRow
from tests.prod_helpers import TAX_IDS, User

ERP_SETTINGS = "/api/v1/erp/settings"


class ErpUser(User):
    """正式模式的使用者，加上單據的共同操作。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        self.engine = engine

    def ready(self, industry: str = "retail", tax_id: str = TAX_IDS[0]) -> str:
        """建立公司（並切換到這家公司），回傳公司 id。"""
        return self.create_company(tax_id, industry=industry)

    def ok(self, res: httpx.Response) -> dict[str, Any]:
        assert res.status_code == 200, res.text
        return res.json()

    def doc(self, base: str, doc_id: str) -> dict[str, Any]:
        return self.ok(self.get(f"{base}/{doc_id}"))

    def create_doc(self, base: str, body: dict[str, Any]) -> str:
        return self.ok(self.post(base, body))["result"]

    def verb(
        self, base: str, doc_id: str, verb: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        """`POST {base}/{id}/{verb}`，自動帶單據目前的 row_version。"""
        version = self.doc(base, doc_id)["row_version"]
        return self.post(f"{base}/{doc_id}/{verb}", body, record_version=version)

    def settings(self) -> dict[str, Any]:
        return self.ok(self.get(ERP_SETTINGS))


@contextmanager
def erp_ctx(
    engine: Engine, settings: Settings, company_id: str, *, commit: bool = True
) -> Iterator[CommandContext]:
    """直接呼叫元件用的正式模式 context（不經過 HTTP）；`settings` 用 `prod_settings`。"""
    with Session(engine, expire_on_commit=False) as db:
        company = db.get(WorkspaceRow, uuid.UUID(company_id))
        assert company is not None
        ctx = CommandContext(
            db=db,
            session_row=None,
            workspace=company,
            now=clock.utcnow(),
            settings=settings,
            mode="production",
        )
        yield ctx
        if commit:
            db.commit()


def add_member(engine: Engine, user: "ErpUser", company: str, role: str) -> None:
    """直接把 `user` 加為公司成員（略過邀請）；之後 `user` 的請求都帶這家公司。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO membership (company_id, account_id, status, joined_at) "
                "VALUES (:c, :a, 'active', now())"
            ),
            {"c": company, "a": user.account_id},
        )
        conn.execute(
            text("INSERT INTO membership_role (company_id, account_id, role) VALUES (:c, :a, :r)"),
            {"c": company, "a": user.account_id, "r": role},
        )
    user.company_id = company
