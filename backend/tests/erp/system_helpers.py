"""事件、背景工作與系統身分測試共用的測試命令（只在測試中宣告）。

- `test_sys.emit`：允許系統身分，payload `{"event_type", "n"}` 時寫 n 筆事件（每筆 `{"i": k}`）；
- `test_sys.denied`：未宣告 `allow_system`，系統身分執行時 403 permission_denied。
"""

import uuid
from typing import Any

from sqlalchemy import Engine

from src.config.settings import Settings
from src.platform import commands, events, pipeline
from src.platform.commands import Command
from src.platform.context import CommandContext

EMIT = "test_sys.emit"
DENIED = "test_sys.denied"

commands.register_production(
    "inventory",
    Command(EMIT, "inventory:write", "system", allow_system=True, label="測試：系統寫入事件"),
    Command(DENIED, "inventory:write", "system", label="測試：不允許系統身分"),
)


def emit_handler(ctx: CommandContext, payload: dict[str, Any]) -> str | None:
    last = None
    for i in range(int(payload.get("n", 1))):
        last = events.emit(
            ctx,
            str(payload.get("event_type", "test.happened")),
            events.DocRef("test_doc", uuid.uuid5(uuid.NAMESPACE_OID, str(i)), f"T-{i}"),
            {"i": i, "secret_note": payload.get("note")},
        )
    return str(last)


def run_emit(
    engine: Engine,
    settings: Settings,
    company_id: str,
    *,
    n: int = 1,
    key: str | None = None,
    event_type: str = "test.happened",
    on_behalf_of: uuid.UUID | None = None,
) -> pipeline.SystemResult:
    return pipeline.run_system(
        engine,
        settings,
        company_id=uuid.UUID(company_id),
        action=EMIT,
        handler=emit_handler,
        payload={"n": n, "event_type": event_type},
        key=key or uuid.uuid4().hex,
        on_behalf_of_account_id=on_behalf_of,
    )
