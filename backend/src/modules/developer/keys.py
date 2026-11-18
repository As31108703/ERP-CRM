"""API 金鑰的管理（子專案 5 §5.11）：建立、撤銷與清單。驗證在 `platform/integrations/apikeys`。

- 正式模式：`environment="live"`，金鑰必須綁定本公司的官網（`website`）通路帳號。沒指定而
  公司恰有一個官網帳號時自動帶入；沒有、不只一個、或指定的不是本公司的官網帳號時 409
  `channel_account_required`。
- 模擬模式（沙盒）：`environment="test"`，不綁通路帳號。
- 未撤銷的金鑰超過方案上限（`apikeys.limits_for(...).max_keys`）時 409 `api_key_limit`。
- 原文只在建立當下以 `ctx.reveal = {"key": …}` 回給使用者一次（裁定 R-11）；命令結果與收據
  只有金鑰 id，同一個 Idempotency-Key 重送時沒有 `reveal`。
"""

import ipaddress
import re
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel import col, select

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.developer import common
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyRow

SCOPE_LABELS: dict[str, str] = {
    "orders:write": "建立訂單",
    "orders:read": "查詢訂單",
    "products:read": "讀取商品",
    "inventory:read": "讀取庫存",
    "logistics:cvs_map": "超商選店",
    "events:read": "補查通知事件",
}
NAME_MAX = 100
IP_MAX = 50
HOSTS_MAX = 20
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_HOST_MAX = 253

# 金鑰雜湊不登記；IP 白名單是網段物件，不放進差異
audit.register_table(
    ApiKeyRow.__tablename__,
    ("name", "scopes", "return_url_hosts", "channel_account_id", "expires_at", "revoked_at"),
)
audit.register_target("api_key", "API 金鑰")


def _channel_required(message: str) -> Problem:
    return Problem(409, "channel_account_required", message)


def website_accounts(ctx: CommandContext) -> list[dict[str, str]]:
    """本公司未封存的官網通路帳號（建立金鑰的候選）；模擬模式沒有。"""
    if not common.is_production(ctx):
        return []
    rows = ctx.db.execute(
        text(
            "SELECT id, display_name FROM sal_channel_account "
            "WHERE company_id = :c AND kind = 'website' AND archived_at IS NULL "
            "ORDER BY seq"
        ),
        {"c": ctx.require_workspace().id},
    ).all()
    return [{"id": str(r.id), "display_name": r.display_name} for r in rows]


def _channel_account(ctx: CommandContext, value: object) -> uuid.UUID | None:
    if not common.is_production(ctx):
        ensure(value is None, 422, "payload_invalid", "沙盒的金鑰不綁定通路帳號")
        return None
    candidates = website_accounts(ctx)
    if value is None:
        if len(candidates) == 1:
            return uuid.UUID(candidates[0]["id"])
        if not candidates:
            raise _channel_required("請先在『通路帳號』建立自家官網，再建立 API 金鑰")
        raise _channel_required("公司有不只一個自家官網，請選擇這把金鑰要給哪一個官網")
    chosen = common.parse_uuid(value)
    if chosen is None or str(chosen) not in {c["id"] for c in candidates}:
        raise _channel_required("API 金鑰只能綁定本公司的自家官網通路帳號")
    return chosen


def _name(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= NAME_MAX:
        raise common.payload_invalid(f"請填金鑰名稱（最多 {NAME_MAX} 字）")
    return value.strip()


def _scopes(value: object) -> list[str]:
    if value is None:
        return list(apikeys.DEFAULT_SCOPES)
    if not isinstance(value, list) or not value:
        raise common.payload_invalid("請至少選一個權限範圍")
    if any(not isinstance(s, str) or s not in apikeys.SCOPES for s in value):
        raise common.payload_invalid("API 金鑰的權限範圍不正確")
    return list(dict.fromkeys(value))


def _ip_allowlist(value: object) -> list[str]:
    items = common.str_list(value, "IP 白名單", max_items=IP_MAX, max_len=50)
    for item in items:
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise common.payload_invalid("IP 白名單的格式不正確") from None
    return items


def _host(raw: str) -> str:
    host = raw.casefold().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise common.payload_invalid("選店導回網域的格式不正確") from None
    if len(host) > _HOST_MAX or not all(_HOST_LABEL.fullmatch(p) for p in host.split(".")):
        raise common.payload_invalid("選店導回網域的格式不正確（只填網域，例如 shop.example.com）")
    return host


def host_key(raw: str) -> str | None:
    """網域的比對鍵（與 `return_url_hosts` 存的寫法相同：casefold、去掉結尾的點、IDNA）；
    格式不對時 None。選店的 `return_url` 以這個鍵比對金鑰登記的網域。"""
    try:
        return _host(raw)
    except Problem:
        return None


def _return_hosts(value: object) -> list[str]:
    items = common.str_list(value, "選店導回網域", max_items=HOSTS_MAX, max_len=_HOST_MAX)
    return list(dict.fromkeys(_host(h) for h in items))


def _expires_at(value: object, now: datetime) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise common.payload_invalid("到期時間的格式不正確")
    try:
        expires = clock.parse_instant(value)
    except Problem:
        raise common.payload_invalid("到期時間的格式不正確") from None
    ensure(expires > now, 422, "payload_invalid", "到期時間必須在現在之後")
    return expires


def _active_count(ctx: CommandContext, workspace_id: uuid.UUID) -> int:
    return ctx.db.execute(
        text("SELECT count(*) FROM api_key WHERE workspace_id = :w AND revoked_at IS NULL"),
        {"w": workspace_id},
    ).scalar_one()


# --- 命令 ---------------------------------------------------------------------------


def create(ctx: CommandContext, _rid: object, body: dict[str, Any]) -> str:
    workspace_id = common.require(ctx)
    common.only_fields(
        body,
        ("name", "scopes", "ip_allowlist", "expires_at", "return_url_hosts", "channel_account_id"),
    )
    name = _name(body.get("name"))
    scopes = _scopes(body.get("scopes"))
    ip_allowlist = _ip_allowlist(body.get("ip_allowlist"))
    return_hosts = _return_hosts(body.get("return_url_hosts"))
    expires_at = _expires_at(body.get("expires_at"), ctx.now)
    channel_account_id = _channel_account(ctx, body.get("channel_account_id"))
    limit = apikeys.limits_for(ctx.db, workspace_id).max_keys
    if limit is not None:
        ensure(
            _active_count(ctx, workspace_id) < limit,
            409,
            "api_key_limit",
            f"目前的方案最多 {limit} 把 API 金鑰，請先撤銷不用的金鑰",
        )
    row, generated = apikeys.insert_key(
        ctx.db,
        workspace_id=workspace_id,
        environment="live" if common.is_production(ctx) else "test",
        name=name,
        now=ctx.now,
        scopes=scopes,
        ip_allowlist=ip_allowlist,
        return_url_hosts=return_hosts,
        channel_account_id=channel_account_id,
        expires_at=expires_at,
        created_by=common.actor_id(ctx),
    )
    ctx.reveal = {"key": generated.token}
    return str(row.id)


def _missing() -> Problem:
    return Problem(404, "api_key_missing", "找不到這把 API 金鑰")


def revoke(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    workspace_id = common.require(ctx)
    common.only_fields(body, ())
    key_id = common.parse_uuid(rid)
    if key_id is None:
        raise _missing()
    row = ctx.db.get(
        ApiKeyRow,
        {"workspace_id": workspace_id, "id": key_id},
        with_for_update=True,
        populate_existing=True,
    )
    if row is None:
        raise _missing()
    ensure(row.revoked_at is None, 409, "api_key_revoked", "這把 API 金鑰已經撤銷")
    row.revoked_at = ctx.now
    row.revoked_by = common.actor_id(ctx)
    return str(row.id)


# --- 讀取 ---------------------------------------------------------------------------


def view(row: ApiKeyRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "prefix": f"erp_{row.environment}_{row.public_id}",
        "last4": row.last4,
        "scopes": list(row.scopes),
        "ip_allowlist": [str(n) for n in row.ip_allowlist],
        "return_url_hosts": list(row.return_url_hosts),
        "channel_account_id": str(row.channel_account_id) if row.channel_account_id else None,
        "expires_at": common.iso(row.expires_at),
        "last_used_at": common.iso(row.last_used_at),
        "revoked_at": common.iso(row.revoked_at),
        "created_at": common.iso(row.created_at),
    }


def list_keys(ctx: CommandContext) -> dict[str, Any]:
    workspace_id = common.require(ctx)
    rows = ctx.db.exec(
        select(ApiKeyRow)
        .where(ApiKeyRow.workspace_id == workspace_id)
        .order_by(col(ApiKeyRow.created_at).desc(), col(ApiKeyRow.id))
    ).all()
    return {"items": [view(r) for r in rows]}


def scope_options() -> list[dict[str, Any]]:
    return [
        {"value": s, "label": SCOPE_LABELS[s], "default": s in apikeys.DEFAULT_SCOPES}
        for s in apikeys.SCOPES
    ]
