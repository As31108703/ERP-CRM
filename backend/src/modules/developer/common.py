"""開發者命令與讀取共用的小工具：模組閘、id 與 body 檢查、時間輸出。"""

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from src.core import clock
from src.core.problem import Problem, ensure
from src.platform.context import CommandContext, WorkspaceRow

MODULE = "developer"
MANAGE = "developer:manage"
COMPANY_ARCHIVED = "公司已封存"
MODULE_OFF = "開發者模組未啟用"


def require(ctx: CommandContext) -> uuid.UUID:
    """目前的公司（正式模式）或沙盒工作區（模擬模式）；沒有工作區 409 workspace_missing，
    正式模式未啟用 developer 403 module_disabled。"""
    workspace = ctx.require_workspace()
    if ctx.mode == "production":
        ensure(MODULE in workspace.modules, 403, "module_disabled", "模組未啟用")
    return workspace.id


def inactive_reason(workspace: WorkspaceRow | None) -> str | None:
    """正式模式的公司不再送 webhook 的原因（已封存、關閉了 developer 模組）；可以送時為 None。
    只用於正式模式：沙盒工作區沒有 developer 模組，清除時投遞隨工作區一起刪除。"""
    if workspace is None or workspace.archived_at is not None:
        return COMPANY_ARCHIVED
    if MODULE not in workspace.modules:
        return MODULE_OFF
    return None


def is_production(ctx: CommandContext) -> bool:
    return ctx.mode == "production"


def actor_id(ctx: CommandContext) -> uuid.UUID | None:
    """執行命令的帳號（模擬模式沒有帳號）。"""
    return ctx.account.id if ctx.account is not None else None


def payload_invalid(message: str = "參數不符") -> Problem:
    return Problem(422, "payload_invalid", message)


def only_fields(body: dict[str, Any], allowed: Iterable[str]) -> None:
    unknown = set(body) - set(allowed)
    ensure(not unknown, 422, "payload_invalid", "參數不符")


def parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    # 只接受標準寫法，避免同一個 id 有多種寫法
    return parsed if str(parsed) == value.lower() else None


def str_list(value: object, field: str, *, max_items: int, max_len: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise payload_invalid(f"{field} 必須是最多 {max_items} 項的清單")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not 1 <= len(item.strip()) <= max_len:
            raise payload_invalid(f"{field} 的內容不正確")
        out.append(item.strip())
    return out


def iso(value: datetime | None) -> str | None:
    return clock.iso(value) if value is not None else None
