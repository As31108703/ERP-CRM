"""通路連線（細部設計 §5.5、§5.19）：通路帳號的連線方式、暫停與恢復、平台 API 憑證，以及通路頁
的讀取。

- 通路帳號主檔是子專案 2 的 `sal_channel_account`（新增、修改、封存走 `channel_account.*`）；
  這裡只管一對一的附表 `channel_connection`。沒有資料列時視為 `file`、`active`（`connection_of`），
  第一次寫入時以 `ensure` 建立。
- 命令（模組 `channels`、權限 `channels:manage`）：
  - `channel_connection.update {connection}`：改成 `api` 而轉接器沒有 `api_orders` 時 422
    `channel_capability_missing`（「{平台}目前只能用上傳報表的方式連線」）；
  - `channel_connection.pause`／`.resume`：`active` → `paused`；`paused` 或 `disconnected`
    （平台拒絕憑證）→ `active`（同時清除抓單時記下的寫入失敗）；
  - `channel_connection.disconnect`（系統命令，抓單排程在平台拒絕憑證時使用，Task 17）：
    `active` → `disconnected`，加 `row_version`、記稽核；
  - `channel_connection.set_credentials {values}`：存進憑證保管庫（`ref` 是通路帳號 id，
    裁定 R-1）；轉接器沒有憑證種類時 422 `channel_capability_missing`。稽核只記
    `{"changed": true}`。
- 另一家公司（或不存在）的通路帳號一律 404 `record_missing`；已封存的通路帳號 409
  `record_archived`。
- 平台名稱用 `einvoice.platforms.platform_name`、通路種類名稱用子專案 2 的 `KIND_LABELS`
  （裁定 R-9），這裡不另外維護名稱表。
"""

import ipaddress
import uuid
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.core.problem import ensure as require
from src.modules.channels.adapters.base import ChannelAdapter, find_adapter, has_capability
from src.modules.channels.entity import (
    CONNECTION_CAPABILITIES,
    CONNECTION_LABELS,
    CONNECTION_STATUS_LABELS,
    CONNECTIONS,
    DEFAULT_CONNECTION,
    DEFAULT_STATUS,
    INGEST_FAILURE_LABEL,
    ChannelConnectionRow,
    ChannelOrderRow,
)
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.common import master, routes
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.channels import KIND_LABELS, KINDS, shop_id_required
from src.platform import audit, commands, credentials
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.integrations.ssrf import blocked_category
from src.platform.records import parse_id, parse_record_version

AUDIT_TARGET = "channel_connection"
API_ONLY_FILE = "{platform}目前只能用上傳報表的方式連線"
NO_CREDENTIAL = "{platform}目前不需要設定 API 憑證"
ACTIVE = "active"
PAUSED = "paused"
DISCONNECTED = "disconnected"
DISCONNECT = "channel_connection.disconnect"
# 通路頁的命令（`router` 宣告；這裡只用來算帳號列的 `actions`）
UPDATE_ACTION = "channel_connection.update"
PAUSE_ACTION = "channel_connection.pause"
RESUME_ACTION = "channel_connection.resume"
SET_CREDENTIALS_ACTION = "channel_connection.set_credentials"

commands.register_production(
    "channels",
    Command(
        DISCONNECT, "channels:manage", "system", allow_system=True, label="平台拒絕憑證，中斷連線"
    ),
)

audit.register_table(
    ChannelConnectionRow.__tablename__, ("connection", "status", "authorized_until")
)
audit.register_target(AUDIT_TARGET, "通路連線")


def record_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個通路帳號")


def capability_missing(account: ChannelAccountRow, message: str) -> Problem:
    return Problem(
        422,
        "channel_capability_missing",
        message.format(platform=platform_name(account.kind, account.display_name)),
    )


def load_account(
    db: Session, company_id: uuid.UUID, channel_account_id: object, *, lock: bool = False
) -> ChannelAccountRow:
    """公司自己的通路帳號；不存在或屬於別家公司時 404 record_missing（不透露是否存在）。"""
    parsed = parse_id(channel_account_id)
    if parsed is None:
        raise record_missing()
    row = db.get(
        ChannelAccountRow,
        {"company_id": company_id, "id": parsed},
        with_for_update=lock or None,
        populate_existing=lock,
    )
    if row is None:
        raise record_missing()
    return row


def _active_account(ctx: CommandContext, channel_account_id: object) -> ChannelAccountRow:
    account = load_account(ctx.db, ctx.require_workspace().id, channel_account_id, lock=True)
    require(account.archived_at is None, 409, "record_archived", "這個通路帳號已封存")
    return account


def ensure(ctx: CommandContext, channel_account_id: uuid.UUID) -> ChannelConnectionRow:
    """通路帳號的連線附表（加列鎖）；沒有時以預設值（`file`、`active`）建立。

    呼叫端先確認通路帳號屬於這家公司（外鍵也帶公司，別家的帳號建不起來）。"""
    company_id = ctx.require_workspace().id
    ctx.db.execute(
        pg_insert(ChannelConnectionRow)
        .values(
            workspace_id=company_id,
            channel_account_id=channel_account_id,
            connection=DEFAULT_CONNECTION,
            status=DEFAULT_STATUS,
            row_version=1,
            updated_at=ctx.now,
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "channel_account_id"])
    )
    row = ctx.db.get(
        ChannelConnectionRow,
        {"workspace_id": company_id, "channel_account_id": channel_account_id},
        with_for_update=True,
        populate_existing=True,
    )
    assert row is not None
    return row


def _touch(ctx: CommandContext, row: ChannelConnectionRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


# --- 命令 ---------------------------------------------------------------------------------


def connection_version(header: str | None) -> int:
    """`If-Match-Record`：連線附表還沒有資料列時是 `0`，其他照 `parse_record_version`
    （缺少或格式不對 428 record_version_required）。"""
    return 0 if header == "0" else parse_record_version(header)


def update_connection(
    ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None
) -> str:
    """改連線方式。版本不符 409 record_stale（沒有附表時目前版本是 0，第一次寫入時建立）；
    命令管線已持有公司列鎖，同一家公司的命令依序執行。"""
    expected = connection_version(header)
    master.only_keys(body, frozenset({"connection"}))
    account = _active_account(ctx, rid)
    connection = body.get("connection")
    require(
        connection in CONNECTIONS, 422, "fields_invalid", "連線方式只能是上傳報表或 API 自動抓單"
    )
    if connection == "api" and not has_capability(find_adapter(account.kind), "api_orders"):
        raise capability_missing(account, API_ONLY_FILE)
    existing = ctx.db.get(
        ChannelConnectionRow,
        {"workspace_id": account.company_id, "channel_account_id": account.id},
        with_for_update=True,
        populate_existing=True,
    )
    current = existing.row_version if existing is not None else 0
    if current != expected:
        raise master.stale(current)
    row = ensure(ctx, account.id)
    if row.connection != connection:
        row.connection = connection  # type: ignore[assignment]
        _touch(ctx, row)
    audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(account.id))
    return str(account.id)


def _transition(ctx: CommandContext, rid: str | None, body: dict[str, Any], *, to: str) -> str:
    master.only_keys(body, frozenset())
    account = _active_account(ctx, rid)
    row = ensure(ctx, account.id)
    expected = (ACTIVE,) if to == PAUSED else (PAUSED, DISCONNECTED)
    if row.status not in expected:
        message = (
            "這個通路的同步不是進行中，不能暫停"
            if to == PAUSED
            else "這個通路的同步沒有暫停，不需要恢復"
        )
        raise Problem(409, "connection_status", message, detail={"status": row.status})
    row.status = to
    if to == ACTIVE:
        # 恢復同步：先前記下的寫入失敗由使用者確認過了，重新計算
        row.ingest_failures = 0
        row.last_failed_order = None
        row.last_failed_code = None
    _touch(ctx, row)
    audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(account.id))
    return str(account.id)


def pause(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    return _transition(ctx, rid, body, to=PAUSED)


def resume(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    return _transition(ctx, rid, body, to=ACTIVE)


def disconnect_handler(channel_account_id: uuid.UUID) -> Any:
    """`channel_connection.disconnect`：還是 `active` 時改成 `disconnected`（其他狀態不動）。"""

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        account = load_account(ctx.db, ctx.require_workspace().id, channel_account_id, lock=True)
        row = ensure(ctx, account.id)
        if row.status == ACTIVE:
            row.status = DISCONNECTED
            _touch(ctx, row)
        audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(account.id))
        return str(account.id)

    return handler


def set_credentials(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    """寫入平台 API 憑證。訊息、稽核、收據都不帶任何值（稽核只記 `{"changed": true}`）。"""
    master.only_keys(body, frozenset({"values"}))
    account = _active_account(ctx, rid)
    adapter = find_adapter(account.kind)
    kind = adapter.credential_kind if adapter is not None else None
    if kind is None:
        raise capability_missing(account, NO_CREDENTIAL)
    values = body.get("values")
    if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
        raise Problem(422, "credential_invalid", "憑證欄位不正確")
    credentials.put(ctx, kind, values, ref=str(account.id))
    ensure(ctx, account.id)
    audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(account.id), changes={"changed": True})
    return str(account.id)


# --- 讀取 ---------------------------------------------------------------------------------


def ingest_failures_of(row: ChannelConnectionRow | None) -> dict[str, Any] | None:
    """抓單或推播寫不進去的訂單 `{count, last_external_order_id, last_code}`；沒有時 None。"""
    if row is None or not row.ingest_failures:
        return None
    return {
        "count": row.ingest_failures,
        "last_external_order_id": row.last_failed_order,
        "last_code": row.last_failed_code,
    }


def status_label(row: ChannelConnectionRow | None) -> str:
    """連線狀態的一句話；有訂單寫不進去時一併說明（不帶訂單內容，只有平台訂單編號）。"""
    status = row.status if row is not None else DEFAULT_STATUS
    label = CONNECTION_STATUS_LABELS[status]
    failures = ingest_failures_of(row)
    if failures is None or status == DISCONNECTED:
        return label
    return INGEST_FAILURE_LABEL.format(status=label, order=failures["last_external_order_id"])


def status_notice(row: ChannelConnectionRow | None) -> str | None:
    """卡片上要特別提醒的狀態句：暫停、中斷或有訂單寫不進去時是 `status_label`；一切正常時 None
    （卡片不必每張都多一行「同步中」）。"""
    status = row.status if row is not None else DEFAULT_STATUS
    if status == ACTIVE and ingest_failures_of(row) is None:
        return None
    return status_label(row)


def account_actions(
    ctx: CommandContext, status: str, adapter: ChannelAdapter | None
) -> dict[str, bool]:
    """通路帳號列可以按的動作（依目前角色能執行的命令與連線狀態，SP4 actions 的先例）：
    `pause`（同步中）、`resume`（暫停或中斷）、`set_credentials`（平台有 API 憑證）。"""
    has_credential = adapter is not None and adapter.credential_kind is not None
    return {
        "pause": status == ACTIVE and routes.may_run(ctx, PAUSE_ACTION),
        "resume": status in (PAUSED, DISCONNECTED) and routes.may_run(ctx, RESUME_ACTION),
        "set_credentials": has_credential and routes.may_run(ctx, SET_CREDENTIALS_ACTION),
    }


def connection_of(row: ChannelConnectionRow | None) -> dict[str, Any]:
    """連線附表的欄位；沒有資料列時是預設值。"""
    return {
        "connection": row.connection if row is not None else DEFAULT_CONNECTION,
        "status": row.status if row is not None else DEFAULT_STATUS,
        "status_label": status_label(row),
        "status_notice": status_notice(row),
        "ingest_failures": ingest_failures_of(row),
        "authorized_until": _iso(row.authorized_until) if row is not None else None,
        "last_synced_at": _iso(row.last_synced_at) if row is not None else None,
        "last_import_at": _iso(row.last_import_at) if row is not None else None,
        "last_push_at": _iso(row.last_push_at) if row is not None else None,
        "row_version": row.row_version if row is not None else 0,
    }


def _iso(value: Any) -> str | None:
    return clock.iso(value) if value is not None else None


def _file_kinds(adapter: ChannelAdapter | None) -> list[dict[str, str]]:
    if adapter is None:
        return []
    return [{"kind": f.kind, "label": f.label} for f in adapter.file_kinds()]


def _capabilities(adapter: ChannelAdapter | None) -> list[str]:
    return sorted(adapter.capabilities) if adapter is not None else []


def connection_label(connection: str) -> str:
    return CONNECTION_LABELS.get(connection, connection)


def _connections(adapter: ChannelAdapter | None) -> list[dict[str, str]]:
    """這個平台可以選的連線方式 `[{value, label}]`（依轉接器能力）。"""
    return [
        {"value": value, "label": connection_label(value)}
        for value in CONNECTIONS
        if has_capability(adapter, CONNECTION_CAPABILITIES[value])
    ]


def _credential(
    known: dict[tuple[str, str], credentials.CredentialStatus],
    account: ChannelAccountRow,
    adapter: ChannelAdapter | None,
) -> dict[str, Any] | None:
    kind = adapter.credential_kind if adapter is not None else None
    if kind is None:
        return None
    status = known.get((kind, str(account.id)))
    if status is None:
        return {"configured": False, "last4": None}
    return {"configured": status.configured, "last4": status.last4}


def list_accounts(ctx: CommandContext) -> dict[str, Any]:
    """`GET /api/v1/channels/accounts`：公司未封存的通路帳號與連線狀態。"""
    company_id = ctx.require_workspace().id
    accounts = list(
        ctx.db.execute(
            select(ChannelAccountRow)
            .where(
                ChannelAccountRow.company_id == company_id,
                ChannelAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
            )
            .order_by(ChannelAccountRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )
    connections = {
        row.channel_account_id: row
        for row in ctx.db.execute(
            select(ChannelConnectionRow).where(ChannelConnectionRow.workspace_id == company_id)
        ).scalars()
    }
    attention = dict(
        ctx.db.execute(
            select(ChannelOrderRow.channel_account_id, func.count())
            .where(
                ChannelOrderRow.workspace_id == company_id,
                ChannelOrderRow.attention.is_not(None),  # type: ignore[union-attr]
            )
            .group_by(ChannelOrderRow.channel_account_id)
        ).all()
    )
    known = credentials.statuses(ctx.db, company_id)
    items = []
    for account in accounts:
        adapter = find_adapter(account.kind)
        conn = connection_of(connections.get(account.id))
        items.append(
            {
                "channel_account_id": str(account.id),
                "kind": account.kind,
                "kind_label": KIND_LABELS.get(account.kind, account.kind),
                "platform_name": platform_name(account.kind, account.display_name),
                "display_name": account.display_name,
                "external_shop_id": account.external_shop_id,
                "connection": conn["connection"],
                "connection_label": connection_label(conn["connection"]),
                "status": conn["status"],
                "status_label": conn["status_label"],
                "status_notice": conn["status_notice"],
                "ingest_failures": conn["ingest_failures"],
                "capabilities": _capabilities(adapter),
                "file_kinds": _file_kinds(adapter),
                "credential": _credential(known, account, adapter),
                "credential_fields": _credential_fields(adapter),
                "actions": account_actions(ctx, conn["status"], adapter),
                "last_synced_at": conn["last_synced_at"],
                "last_import_at": conn["last_import_at"],
                "attention_count": int(attention.get(account.id, 0)),
                "row_version": conn["row_version"],
            }
        )
    return {"items": items}


def _credential_fields(adapter: ChannelAdapter | None) -> list[dict[str, str]] | None:
    kind = adapter.credential_kind if adapter is not None else None
    return credentials.fields_of(kind) if kind is not None else None


def platforms() -> list[dict[str, Any]]:
    """`GET /api/v1/channels/platforms`（裁定 R-25）：每個通路種類的能力、報表與憑證欄位，由
    轉接器與憑證種類的登記推得；還沒有轉接器的種類能力是空的。"""
    out = []
    for kind in KINDS:
        adapter = find_adapter(kind)
        out.append(
            {
                "kind": kind,
                "kind_label": KIND_LABELS[kind],
                "platform_name": platform_name(kind, KIND_LABELS[kind]),
                "capabilities": _capabilities(adapter),
                "connections": _connections(adapter),
                "shop_id_required": shop_id_required(kind),
                "file_kinds": _file_kinds(adapter),
                "credential_fields": _credential_fields(adapter),
            }
        )
    return out


# 只在本機或區域網路使用的保留網域（RFC 6761、6762、8375，以及常見的 ICANN 保留內網後綴）
_PRIVATE_SUFFIXES = ("localhost", "local", "internal", "lan", "home.arpa")


def _public_host(host: str) -> bool:
    """網址看起來是公開主機：不是本機或內網保留網域（`.local`、`.internal`、`.lan`、
    `.home.arpa`）、不是單一標籤（容器名稱）、IP 不是私有或保留位址。不保證平台真的連得到。"""
    host = host.rstrip(".").casefold()
    if not host or any(host == s or host.endswith(f".{s}") for s in _PRIVATE_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return blocked_category(host) is None


def environment(settings: Settings) -> dict[str, Any]:
    """`GET /api/v1/channels/environment`：固定對外 IP、推播回呼網址的開頭與平台能不能推播進來。

    `push_reachable`：`APP__PUBLIC_URL` 是 https，而且主機不是本機或私有位址。
    三個替身旗標只反映設定，沒有任何機制保證正式上線時是 false；正式上線不應設定這些變數，
    部署前檢查要確認三個都是 false：
    - `logistics_stub`：綠界物流連的是替身（設了
      `INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE`）；通路端對端寫入資料前先確認它是
      true（裁定 R-27），因為情境會建立綠界寄件單；
    - `webhook_stub`：webhook 可以送到官網替身（設了 `INTEGRATIONS__WEBHOOK_STUB_HOST`；正式模式另需
      自架版的 `APP__WEBHOOK_ALLOW_PRIVATE`，裁定 T2-stubhost），端對端依它決定要不要驗官網替身
      收到的 webhook；
    - `stubs`：上面任一個是 true。"""
    logistics_stub = bool(settings.integrations.ecpay_logistics_base_url_override)
    webhook_stub = bool(settings.integrations.webhook_stub_host)
    public_url = settings.app.public_url
    reachable = False
    if public_url:
        try:
            parts = urlsplit(public_url)
            reachable = parts.scheme == "https" and _public_host(parts.hostname or "")
        except ValueError:
            reachable = False
    return {
        "egress_ip": settings.integrations.egress_ip,
        "callback_base_url": f"{public_url}/api/hooks" if public_url else None,
        "push_reachable": reachable,
        "stubs": logistics_stub or webhook_stub,
        "logistics_stub": logistics_stub,
        "webhook_stub": webhook_stub,
    }
