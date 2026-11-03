"""正式模式測試的輔助：直接在資料庫建立已驗證的帳號、登入，並以公司身分送出請求。

每個 `User` 有自己的 TestClient（各自的 cookie），共用同一個 app 與資料庫。
"""

import uuid
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session

from src.config.settings import MailConfig
from src.core import clock
from src.modules.auth import passwords
from src.modules.auth import service as auth_service

ORIGIN = "http://testserver"
PASSWORD = "correct horse battery"
COMPANY = "/api/v1/company"
CUSTOMERS = "/api/v1/crm/customers"
VIEW = "/api/v1/workspace/view"
SITE = "https://erp.example.test"
CLOUD_MAIL = MailConfig(backend="smtp", host="smtp.example.test", sender="noreply@example.test")
# 合法的統一編號（財政部檢查碼，2023 年起可被 5 整除的新制）
TAX_IDS = ("22099131", "53100003", "87654322", "24680241", "13579134", "99009904")

# 預設帶目前的公司；傳 None 表示不帶 X-Company-Id
_DEFAULT: Any = object()

# argon2 很慢，同一個密碼只雜湊一次
_HASH: list[str] = []


def _password_hash() -> str:
    if not _HASH:
        _HASH.append(passwords.hash_password(PASSWORD))
    return _HASH[0]


def make_account(engine: Engine, email: str, name: str = "測試帳號") -> uuid.UUID:
    """直接建立已驗證的帳號（略過註冊與驗證信）。"""
    with Session(engine) as db:
        account_id = auth_service.insert_account(
            db,
            clock.utcnow(),
            email=email,
            key=auth_service.email_key(email),
            display_name=name,
            password_hash=_password_hash(),
            verified=True,
        )
        db.commit()
    assert account_id is not None
    return account_id


def error(res: httpx.Response) -> tuple[int, str]:
    return res.status_code, res.json()["error"]["code"]


class User:
    """一個登入的帳號：自己的 cookie、csrf 與目前的公司。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        self.client = TestClient(app, base_url="http://testserver")
        self.email = email
        self.account_id = make_account(engine, email) if create else None
        self.company_id: str | None = None
        self.csrf = ""
        self.login()

    def login(self) -> httpx.Response:
        res = self.client.post(
            "/api/v1/auth/login",
            json={"email": self.email, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert res.status_code == 200, res.text
        self.csrf = res.json()["csrf"]
        return res

    def headers(self, company: Any = _DEFAULT, key: str | None = None) -> dict[str, str]:
        out = {"Origin": ORIGIN, "x-csrf-token": self.csrf}
        company_id = self.company_id if company is _DEFAULT else company
        if company_id is not None:
            out["X-Company-Id"] = str(company_id)
        out["Idempotency-Key"] = key or uuid.uuid4().hex
        return out

    def get(self, path: str, company: Any = _DEFAULT) -> httpx.Response:
        headers = {}
        company_id = self.company_id if company is _DEFAULT else company
        if company_id is not None:
            headers["X-Company-Id"] = str(company_id)
        return self.client.get(path, headers=headers)

    def send(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        company: Any = _DEFAULT,
        key: str | None = None,
        record_version: int | None = None,
    ) -> httpx.Response:
        headers = self.headers(company, key)
        if record_version is not None:
            # 正式模式更新 crm 紀錄時的紀錄版本（Task 5）
            headers["If-Match-Record"] = str(record_version)
        return self.client.request(method, path, json=body or {}, headers=headers)

    def post(self, path: str, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.send("POST", path, body, **kw)

    def patch(self, path: str, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.send("PATCH", path, body, **kw)

    def create_company(self, tax_id: str, name: str = "甲公司", industry: str = "retail") -> str:
        res = self.post(
            COMPANY, {"tax_id": tax_id, "name": name, "industry": industry}, company=None
        )
        assert res.status_code == 200, res.text
        self.company_id = res.json()["company"]["id"]
        # 建立公司會切換目前的公司並輪換 csrf（§5.6）
        assert res.json()["csrf"] != self.csrf
        self.csrf = res.json()["csrf"]
        return self.company_id

    def view(self) -> dict[str, Any]:
        res = self.get(VIEW)
        assert res.status_code == 200, res.text
        return res.json()

    def create_customer(self, name: str = "客戶甲", **kw: Any) -> str:
        res = self.post(CUSTOMERS, {"name": name}, **kw)
        assert res.status_code == 200, res.text
        return res.json()["result"]
