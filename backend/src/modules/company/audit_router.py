"""公司的稽核紀錄（`GET /api/v1/company/audit`），需要 `audit:read`（細部設計 §5.8）。

列出這家公司的紀錄，以及成員在成為成員期間的驗證事件（登入、登入失敗、改密碼…，這些事件
屬於帳號，`company_id` 為 null）。依時間新到舊，以不透明的游標分頁。

每筆只回傳結構化資料，白話說明由前端產生：
`{at, actor:{id,display_name}, actor_kind, on_behalf_of:{id,display_name}|null,
api_key:{id,name}|null, firm:{id,name}|null, platform_operator:{id,display_name}|null,
support_grant_id, event, event_kind, event_label, target_kind,
target_label, target_id, changes, value_labels, ip, user_agent}`
- `actor_kind`：`account`（帳號）、`system`（背景工作，`actor` 為 null）、`api_key`
  （外部系統以 API 金鑰呼叫，`actor` 為 null）或 `platform_operator`（平台支援人員，`actor`
  為 null）；
- `on_behalf_of`：系統身分代表的帳號（例如上傳檔案的人），沒有時為 null；
- `api_key`：API 金鑰身分的金鑰 `{id, name}`（句子主詞「API 金鑰『name』」），其他身分為 null；
- `platform_operator`、`support_grant_id`：`actor_kind` 為 `platform_operator`（平台支援人員依
  支援授權查看，事件 `support.viewed`，子專案 6 Task 12）時的營運人員 `{id, display_name}` 與
  授權 id，其他身分為 null。句子由前端組成，例如「平台支援人員 陳大文（依你的授權 #3）查看了
  出貨單 SH-202701-0012」（單號在 `changes.doc_no`）；
- `event_kind`：命令事件取自命令表的類型；驗證事件固定為 "auth"；
- `event_label`：驗證事件為固定的中文說明；命令事件為命令宣告的 `label`（沒有宣告為 null）；
- `target_label`：目標種類登記的白話名詞（`audit.register_target`），未登記為 null；
- `value_labels`：`changes` 裡代碼值的白話名稱 `{代碼: 名稱}`（目前是成員角色 `roles` 的值，
  例如 `{"owner": "老闆"}`）；沒有時是空物件。前端顯示變動時以它取代代碼。
"""

import base64
import binascii
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from src.core import clock
from src.core.problem import Problem
from src.platform import audit, commands, permissions
from src.platform.context import CommandContext
from src.platform.pipeline import company_read
from src.platform.records import parse_loose_instant

router = APIRouter(prefix="/api/v1/company")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
EVENT_MAX = 100

_COLUMNS = "a.id, a.at, a.account_id, a.firm_id, a.event, a.target_kind, a.target_id, " + (
    "a.changes, a.ip, a.user_agent, a.actor_kind, a.on_behalf_of_account_id, a.api_key_id, "
    "a.platform_operator_id, a.support_grant_id"
)
# 兩段各自依索引取前 n 筆再合併：公司的紀錄，以及成員在成員期間的驗證事件
_QUERY = f"""
SELECT u.*, acc.display_name, ob.display_name AS on_behalf_name, f.name AS firm_name,
       k.name AS api_key_name, po.display_name AS platform_operator_name
FROM (
    (SELECT {_COLUMNS} FROM audit_log a
     WHERE a.company_id = :company {{filters}}
     ORDER BY a.at DESC, a.id DESC LIMIT :n)
    UNION ALL
    (SELECT {_COLUMNS} FROM audit_log a
     JOIN membership m ON m.company_id = :company AND m.account_id = a.account_id
     WHERE a.company_id IS NULL AND a.event LIKE 'auth.%'
       AND a.at >= m.joined_at AND (m.removed_at IS NULL OR a.at <= m.removed_at) {{filters}}
     ORDER BY a.at DESC, a.id DESC LIMIT :n)
) u
LEFT JOIN account acc ON acc.id = u.account_id
LEFT JOIN account ob ON ob.id = u.on_behalf_of_account_id
LEFT JOIN firm f ON f.id = u.firm_id
LEFT JOIN api_key k ON k.workspace_id = :company AND k.id = u.api_key_id
LEFT JOIN platform_operator po ON po.id = u.platform_operator_id
ORDER BY u.at DESC, u.id DESC
LIMIT :n
"""


def _filter_invalid() -> Problem:
    return Problem(422, "filter_invalid", "篩選條件不符")


def _cursor_invalid() -> Problem:
    return Problem(422, "cursor_invalid", "分頁位置不符，請重新整理")


def encode_cursor(at: datetime, row_id: int) -> str:
    raw = json.dumps([at.astimezone(UTC).isoformat(), row_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        at_raw, row_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        at = datetime.fromisoformat(at_raw)
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        raise _cursor_invalid() from None
    if at.tzinfo is None or not isinstance(row_id, int) or isinstance(row_id, bool):
        raise _cursor_invalid()
    return at, row_id


def _instant(value: str | None) -> datetime | None:
    if value is None or value == "":
        return None
    parsed = parse_loose_instant(value)
    if parsed is None:
        raise _filter_invalid()
    return parsed


def _event_kind(event: str) -> str | None:
    if event in audit.AUTH_EVENTS:
        return audit.AUTH_KIND
    if (info := audit.event_info(event)) is not None:
        return info[0]
    try:
        return commands.get(event).kind
    except KeyError:
        return None


def _event_label(event: str) -> str | None:
    if event in audit.AUTH_EVENTS:
        return audit.AUTH_EVENTS[event]
    if (info := audit.event_info(event)) is not None:
        return info[1]
    try:
        return commands.get(event).label
    except KeyError:
        return None


# `changes` 裡值是代碼的欄位 → 代碼的白話名稱（後端定義）
_CODED_FIELDS = {"roles": permissions.role_label}


def _value_labels(changes: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(changes, dict):
        return out
    for key, label_of in _CODED_FIELDS.items():
        change = changes.get(key)
        if not isinstance(change, dict):
            continue
        for side in ("from", "to"):
            values = change.get(side)
            if isinstance(values, list):
                out.update({str(v): label_of(str(v)) for v in values})
    return out


def _item(row: Any) -> dict[str, Any]:
    return {
        "at": clock.iso(row.at),
        "actor": (
            {"id": str(row.account_id), "display_name": row.display_name}
            if row.account_id is not None
            else None
        ),
        "actor_kind": row.actor_kind,
        "on_behalf_of": (
            {"id": str(row.on_behalf_of_account_id), "display_name": row.on_behalf_name}
            if row.on_behalf_of_account_id is not None
            else None
        ),
        "api_key": (
            {"id": str(row.api_key_id), "name": row.api_key_name}
            if row.api_key_id is not None
            else None
        ),
        "firm": (
            {"id": str(row.firm_id), "name": row.firm_name} if row.firm_id is not None else None
        ),
        "platform_operator": (
            {"id": str(row.platform_operator_id), "display_name": row.platform_operator_name}
            if row.platform_operator_id is not None
            else None
        ),
        "support_grant_id": row.support_grant_id,
        "event": row.event,
        "event_kind": _event_kind(row.event),
        "event_label": _event_label(row.event),
        "target_kind": row.target_kind,
        "target_label": audit.target_noun(row.target_kind),
        "target_id": row.target_id,
        "changes": row.changes,
        "value_labels": _value_labels(row.changes),
        "ip": row.ip,
        "user_agent": row.user_agent,
    }


@router.get("/audit")
def list_audit(
    ctx: CommandContext = Depends(company_read("audit:read")),
    account: str | None = None,
    event: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """依人員（account）、動作（event）、時間（from 含、to 不含）篩選；`limit` 夾在 1–200。"""
    company = ctx.require_workspace()
    n = min(max(limit, 1), MAX_LIMIT)
    params: dict[str, Any] = {"company": company.id, "n": n + 1}
    filters: list[str] = []
    if account:
        try:
            params["account"] = uuid.UUID(account)
        except ValueError:
            raise _filter_invalid() from None
        filters.append("a.account_id = :account")
    if event:
        if len(event) > EVENT_MAX:
            raise _filter_invalid()
        params["event"] = event
        filters.append("a.event = :event")
    start, end = _instant(from_), _instant(to)
    if start is not None:
        params["start"] = start
        filters.append("a.at >= :start")
    if end is not None:
        params["end"] = end
        filters.append("a.at < :end")
    if cursor:
        params["cursor_at"], params["cursor_id"] = decode_cursor(cursor)
        filters.append("(a.at, a.id) < (:cursor_at, :cursor_id)")
    sql = _QUERY.format(filters="".join(f" AND {f}" for f in filters))
    rows = list(ctx.db.execute(text(sql), params))
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [_item(r) for r in rows],
        "next_cursor": encode_cursor(rows[-1].at, rows[-1].id) if more else None,
    }
