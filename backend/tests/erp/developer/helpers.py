"""開發者測試的輔助：`DevUser`（正式模式的 owner）、可以前進的時鐘、記錄請求的官網替身。"""

import json
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import Engine, text

from src.config.settings import Settings
from src.modules.developer import delivery, outbound
from src.platform import http
from tests.erp.helpers import CHANNELS, ErpUser, erp_ctx
from tests.job_helpers import run_due_once

DEV = "/api/v1/developer"
HOOK_URL = "https://hooks.example.com/erp/webhook"
PUBLIC_IP = "93.184.216.34"
_KINDS = (delivery.DELIVER_KIND, delivery.HEALTH_KIND)


class FrozenClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)

    def at(self, start: datetime, delta: timedelta) -> None:
        self.now = start + delta


class Receiver:
    """官網的替身：記下收到的請求，回應由 `respond(request)` 決定（預設 200）。"""

    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.respond = respond or (lambda _r: httpx.Response(200, text="ok"))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)

    def install(self) -> "Receiver":
        http.set_transport_for_tests(httpx.MockTransport(self))
        return self

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def run_jobs(engine: Engine, settings: Settings) -> int:
    """執行到期的投遞與端點檢查工作，直到沒有可執行的。"""
    total = 0
    while True:
        ran = sum(run_due_once(engine, settings, kind=k) for k in _KINDS)
        if not ran:
            return total
        total += ran
        assert total <= 200, "背景工作一直沒有做完"


def rows(engine: Engine, sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


class DevUser(ErpUser):
    """正式模式的使用者，加上開發者頁的操作。"""

    def __init__(self, app: FastAPI, engine: Engine, email: str, *, create: bool = True) -> None:
        super().__init__(app, engine, email, create=create)
        self.app_settings: Settings = app.state.settings

    def website(self, name: str = "官網") -> str:
        return self.channel(name)

    def shop(self, kind: str = "shopee", name: str = "蝦皮賣場") -> str:
        return self.create_doc(
            CHANNELS,
            {"kind": kind, "display_name": name, "external_shop_id": f"s-{uuid.uuid4().hex[:8]}"},
        )

    def dev_get(self, path: str) -> dict[str, Any]:
        return self.ok(self.get(f"{DEV}{path}"))

    def create_key(self, body: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        return self.post(f"{DEV}/keys", {"name": "官網", **(body or {})}, **kw)

    def create_hook(
        self, url: str = HOOK_URL, events: list[str] | None = None, **kw: Any
    ) -> httpx.Response:
        return self.post(
            f"{DEV}/webhooks",
            {"url": url, "events": ["order.accepted"] if events is None else events},
            **kw,
        )

    def hook(self, url: str = HOOK_URL, events: list[str] | None = None) -> tuple[str, str]:
        """新增端點，回傳 (id, 密鑰原文)。"""
        res = self.create_hook(url, events)
        assert res.status_code == 200, res.text
        body = res.json()
        return body["result"], body["reveal"]["secret"]

    def hook_verb(self, endpoint_id: str, verb: str) -> httpx.Response:
        return self.post(f"{DEV}/webhooks/{endpoint_id}/{verb}")

    def publish(self, type: str = "order.accepted", data: dict[str, Any] | None = None) -> str:
        assert self.company_id is not None
        with erp_ctx(self.engine, self.app_settings, self.company_id) as ctx:
            event_id = outbound.publish(
                ctx, type, data or {"order": {"id": "SO-1"}}, dedup_key=uuid.uuid4().hex
            )
        assert event_id is not None
        return event_id

    def run_jobs(self) -> int:
        return run_jobs(self.engine, self.app_settings)

    def deliveries(self) -> list[dict[str, Any]]:
        return rows(
            self.engine,
            "SELECT * FROM webhook_delivery WHERE workspace_id = :w ORDER BY id",
            w=self.company_id,
        )

    def endpoint(self, endpoint_id: str) -> dict[str, Any]:
        return rows(self.engine, "SELECT * FROM webhook_endpoint WHERE id = :i", i=endpoint_id)[0]
