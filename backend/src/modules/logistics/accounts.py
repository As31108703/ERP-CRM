"""物流帳號（細部設計 §5.5、§5.10、§5.19）：命令與讀取。

命令（模組 `logistics`，權限 `logistics:manage`，只有老闆）：
- `logistics_account.create {provider, display_name, merchant_ref?, environment?, connection?,
  services?, b2c_verified?, sender?}`（「新增物流帳號」）：轉接器宣告不能建立帳號的物流服務
  （平台物流、自行輸入單號）→ 422 `fields_invalid`（`detail.field = provider`）。
  `route_token` 是 32 字元的隨機路由碼
  （`secrets.token_hex(16)`，全系統唯一；貨態通知網址用它找帳號，不用公司 id）。
  `connection = "api"` 而轉接器沒有 `create` 能力 → 422 `logistics_capability_missing`。
- `logistics_account.update`（「修改物流帳號」，`If-Match-Record`）：`provider` 不能改。
- `logistics_account.pause`／`.resume`（「暫停物流帳號」「恢復物流帳號」）：`active` ↔ `paused`。
- `logistics_account.set_credentials {values}`（「設定物流憑證」）：存進憑證保管庫
  （`ref = str(物流帳號 id)`，裁定 R-1）；轉接器沒有憑證種類 → 422 `logistics_capability_missing`。
  訊息、稽核、收據都不帶任何值（稽核只記 `{"changed": true}`）。

`GET /api/v1/logistics/providers`（`providers`）：設定畫面的物流服務選項（寄送方式、連線方式、
憑證欄位與說明），取自轉接器宣告。

讀取（`logistics:read`）：`GET /api/v1/logistics/accounts` → `{items: [...]}`（見 `account_out`；
`push_reachable` 與通路的判斷相同）；
憑證只回 `{configured, last4}`；`route_token` 不出現在任何回應；寄件人資料只給有
`logistics:manage` 的人（其他角色為 null）。

別家公司（或不存在）的物流帳號一律 404 `record_missing`。
"""

import re
import secrets
import unicodedata
import uuid
from typing import Any

from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.modules.channels import connections
from src.modules.erp.common import master, routes
from src.modules.logistics import labels
from src.modules.logistics.adapters.base import find_logistics_adapter, has_capability
from src.modules.logistics.entity import (
    CONNECTIONS,
    ENVIRONMENTS,
    PROVIDERS,
    SERVICES,
    STATUS_POLL_EVERY,
    LogisticsAccountRow,
)
from src.platform import audit, credentials, permissions
from src.platform.context import CommandContext
from src.platform.records import parse_id, parse_record_version

MANAGE = "logistics:manage"
CREATE = "logistics_account.create"
UPDATE = "logistics_account.update"
PAUSE = "logistics_account.pause"
RESUME = "logistics_account.resume"
SET_CREDENTIALS = "logistics_account.set_credentials"
AUDIT_TARGET = "logistics_account"
NAME_MAX = 100
REF_MAX = 100
SENDER_KEYS = frozenset({"name", "phone", "zip", "address"})
SENDER_MAX = 200
# 店到店（C2C）的寄件人手機：物流商要 09 開頭 10 碼（綠界 /8809.md SenderCellPhone）
CELL_PHONE = re.compile(r"09\d{8}", re.ASCII)
MSG_PHONE = "寄件人電話只能有數字（可以用空白或 - 分隔）"
MSG_C2C_CELL = "勾選超商店到店時要填寄件人手機（09 開頭 10 碼）"
PERSONAL = frozenset({"sender"})
CREATE_KEYS = frozenset(
    {
        "provider",
        "display_name",
        "merchant_ref",
        "environment",
        "connection",
        "services",
        "b2c_verified",
        "sender",
    }
)
UPDATE_KEYS = CREATE_KEYS - {"provider"}
NO_API = "{provider}目前沒有 API，請在物流商的系統建單後把託運單號帶回"
NO_CREDENTIAL = "{provider}目前不需要設定 API 憑證"
# 收不到物流商貨態通知時的說明（依貨態查詢的間隔）
POLL_NOTE = f"貨態每 {int(STATUS_POLL_EVERY.total_seconds() // 3600)} 小時查詢一次。"
# 以 API 建單時，勾了這些寄送方式要填的欄位（畫面照 `/providers` 的旗標顯示，規則見 `_apply`）
SENDER_CELL_SERVICES = frozenset({"cvs_c2c"})
B2C_VERIFY_SERVICES = frozenset({"cvs_b2c"})

audit.register_table(
    LogisticsAccountRow.__tablename__,
    (
        "provider",
        "display_name",
        "merchant_ref",
        "environment",
        "connection",
        "status",
        "services",
        "b2c_verified",
        "sender",
    ),
    personal=frozenset({"sender"}),
)
audit.register_target(AUDIT_TARGET, "物流帳號")


def account_creatable(provider: str) -> bool:
    """轉接器宣告能建立物流帳號（平台物流與自行輸入單號不能）。"""
    adapter = find_logistics_adapter(provider)
    return adapter is not None and bool(getattr(adapter, "account_creatable", True))


def record_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個物流帳號")


def _capability_missing(provider: str, message: str) -> Problem:
    return Problem(
        422,
        "logistics_capability_missing",
        message.format(provider=labels.PROVIDER_LABELS.get(provider, provider)),
    )


def load_account(
    ctx: CommandContext, account_id: object, *, lock: bool = False
) -> LogisticsAccountRow:
    parsed = parse_id(account_id)
    row = (
        ctx.db.get(
            LogisticsAccountRow,
            {"workspace_id": ctx.require_workspace().id, "id": parsed},
            with_for_update=lock or None,
            populate_existing=lock,
        )
        if parsed is not None
        else None
    )
    if row is None:
        raise record_missing()
    return row


# --- 欄位檢查 -----------------------------------------------------------------------------


def _choice(value: object, options: tuple[str, ...], field: str, message: str) -> str:
    if value not in options:
        raise Problem(422, "fields_invalid", message, detail={"field": field})
    return str(value)


def _services(value: object) -> list[str]:
    if not isinstance(value, list) or not all(v in SERVICES for v in value):
        raise Problem(422, "fields_invalid", "寄送方式不正確", detail={"field": "services"})
    return [s for s in SERVICES if s in value]


def _sender(value: object) -> dict[str, str]:
    """寄件人資料 `{name, phone, zip, address}`（都可省略）；不帶輸入值的錯誤訊息。"""
    if not isinstance(value, dict) or not set(value) <= SENDER_KEYS:
        raise Problem(422, "fields_invalid", "寄件人資料不正確", detail={"field": "sender"})
    out: dict[str, str] = {}
    for key in sorted(SENDER_KEYS):
        text = master.text_value(value.get(key), field=f"sender.{key}", max_len=SENDER_MAX)
        if text is not None:
            out[key] = _phone(text) if key == "phone" else text
    return out


def _phone(text: str) -> str:
    """通用機械正規化：NFKC（全形轉半形），去掉空白與 `-`；剩下的要全是數字。"""
    phone = "".join(c for c in unicodedata.normalize("NFKC", text) if not c.isspace() and c != "-")
    if not phone.isascii() or not phone.isdigit():
        raise Problem(422, "fields_invalid", MSG_PHONE, detail={"field": "sender.phone"})
    return phone


def _check_c2c_sender(row: LogisticsAccountRow) -> None:
    """以 API 建超商店到店寄件單時，寄件人手機要是 09 開頭 10 碼（不然每張寄件單都會失敗）。"""
    if row.connection != "api" or not SENDER_CELL_SERVICES & set(row.services):
        return
    if not CELL_PHONE.fullmatch(str((row.sender or {}).get("phone") or "")):
        raise Problem(422, "fields_invalid", MSG_C2C_CELL, detail={"field": "sender.phone"})


def _apply(row: LogisticsAccountRow, body: dict[str, Any]) -> None:
    if "display_name" in body:
        row.display_name = master.text_value(
            body["display_name"], field="display_name", max_len=NAME_MAX, required=True
        )  # type: ignore[assignment]
    if "merchant_ref" in body:
        row.merchant_ref = master.text_value(
            body["merchant_ref"], field="merchant_ref", max_len=REF_MAX
        )
    if "environment" in body:
        row.environment = _choice(
            body["environment"], ENVIRONMENTS, "environment", "環境只能是測試或正式"
        )
    if "connection" in body:
        row.connection = _choice(
            body["connection"], CONNECTIONS, "connection", "連線方式只能是 API 或自行建單"
        )
    if "services" in body:
        row.services = _services(body["services"])
    if "b2c_verified" in body:
        row.b2c_verified = master.bool_value(body["b2c_verified"], "b2c_verified")
    if "sender" in body:
        row.sender = _sender(body["sender"])
    # 只在這次有改到相關欄位時檢查，舊帳號改名稱等不受影響
    if body.keys() & {"connection", "services", "sender"}:
        _check_c2c_sender(row)
    if row.connection == "api" and not has_capability(
        find_logistics_adapter(row.provider), "create"
    ):
        raise _capability_missing(row.provider, NO_API)


def _snapshot(row: LogisticsAccountRow | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {
        "provider": row.provider,
        "display_name": row.display_name,
        "merchant_ref": row.merchant_ref,
        "environment": row.environment,
        "connection": row.connection,
        "status": row.status,
        "services": list(row.services),
        "b2c_verified": row.b2c_verified,
        "sender": dict(row.sender or {}),
    }


def _touch(ctx: CommandContext, row: LogisticsAccountRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)


# --- 命令 ---------------------------------------------------------------------------------


def create(ctx: CommandContext, _rid: str | None, body: dict[str, Any]) -> str:
    master.only_keys(body, CREATE_KEYS)
    provider = _choice(body.get("provider"), PROVIDERS, "provider", "物流服務不正確")
    if not account_creatable(provider):
        raise Problem(
            422,
            "fields_invalid",
            f"{labels.PROVIDER_LABELS.get(provider, provider)}不需要建立物流帳號",
            detail={"field": "provider"},
        )
    row = LogisticsAccountRow(
        workspace_id=ctx.require_workspace().id,
        id=uuid.uuid4(),
        provider=provider,
        display_name="",
        route_token=secrets.token_hex(16),
        services=[],
        sender={},
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    _apply(row, {"display_name": body.get("display_name"), **body})
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes=audit.diff({}, _snapshot(row), PERSONAL) or None,
    )
    return str(row.id)


def update(ctx: CommandContext, rid: str | None, body: dict[str, Any], header: str | None) -> str:
    expected = parse_record_version(header)
    master.only_keys(body, UPDATE_KEYS)
    row = load_account(ctx, rid, lock=True)
    if row.row_version != expected:
        raise master.stale(row.row_version)
    before = _snapshot(row)
    _apply(row, body)
    after = _snapshot(row)
    if after != before:
        _touch(ctx, row)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes=audit.diff(before, after, PERSONAL) or None,
    )
    return str(row.id)


def _transition(ctx: CommandContext, rid: str | None, body: dict[str, Any], *, to: str) -> str:
    master.only_keys(body, frozenset())
    row = load_account(ctx, rid, lock=True)
    expected = "active" if to == "paused" else "paused"
    if row.status != expected:
        message = (
            "這個物流帳號不是使用中，不能暫停"
            if to == "paused"
            else "這個物流帳號沒有暫停，不需要恢復"
        )
        raise Problem(409, "account_status", message, detail={"status": row.status})
    row.status = to
    _touch(ctx, row)
    audit.note(
        ctx,
        target_kind=AUDIT_TARGET,
        target_id=str(row.id),
        changes={"status": {"from": expected, "to": to}},
    )
    return str(row.id)


def pause(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    return _transition(ctx, rid, body, to="paused")


def resume(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    return _transition(ctx, rid, body, to="active")


def set_credentials(ctx: CommandContext, rid: str | None, body: dict[str, Any]) -> str:
    master.only_keys(body, frozenset({"values"}))
    row = load_account(ctx, rid, lock=True)
    adapter = find_logistics_adapter(row.provider)
    kind = adapter.credential_kind if adapter is not None else None
    if kind is None:
        raise _capability_missing(row.provider, NO_CREDENTIAL)
    values = body.get("values")
    if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
        raise Problem(422, "credential_invalid", "憑證欄位不正確")
    credentials.put(ctx, kind, values, ref=str(row.id))
    audit.note(ctx, target_kind=AUDIT_TARGET, target_id=str(row.id), changes={"changed": True})
    return str(row.id)


# --- 讀取 ---------------------------------------------------------------------------------


def _credential_fields(adapter: Any) -> list[dict[str, Any]]:
    """憑證欄位 `[{name, label, hint}]`（含「去哪裡找」）；沒有 API 憑證的物流服務是空的。"""
    kind = adapter.credential_kind if adapter is not None else None
    if kind is None:
        return []
    hints: dict[str, str] = getattr(adapter, "credential_hints", {}) or {}
    return [
        {"name": f["key"], "label": f["label"], "hint": hints.get(f["key"])}
        for f in credentials.fields_of(kind)
    ]


def account_actions(ctx: CommandContext, row: LogisticsAccountRow) -> dict[str, bool]:
    """物流帳號列可以按的動作（依目前角色能執行的命令與帳號狀態，SP4 actions 的先例）。"""
    adapter = find_logistics_adapter(row.provider)
    has_credential = adapter is not None and adapter.credential_kind is not None
    return {
        "pause": row.status == "active" and routes.may_run(ctx, PAUSE),
        "resume": row.status == "paused" and routes.may_run(ctx, RESUME),
        "set_credentials": has_credential and routes.may_run(ctx, SET_CREDENTIALS),
    }


def account_out(
    row: LogisticsAccountRow,
    known: dict[tuple[str, str], credentials.CredentialStatus],
    *,
    show_sender: bool,
    reachable: bool = False,
    actions: dict[str, bool] | None = None,
) -> dict[str, Any]:
    adapter = find_logistics_adapter(row.provider)
    kind = adapter.credential_kind if adapter is not None else None
    credential: dict[str, Any] | None = None
    if kind is not None:
        status = known.get((kind, str(row.id)))
        credential = {
            "configured": status is not None,
            "last4": status.last4 if status is not None else None,
        }
    return {
        "id": str(row.id),
        "provider": row.provider,
        "provider_label": labels.PROVIDER_LABELS.get(row.provider, row.provider),
        "display_name": row.display_name,
        "merchant_ref": row.merchant_ref,
        "environment": row.environment,
        "environment_label": labels.ENVIRONMENT_LABELS.get(row.environment, row.environment),
        "connection": row.connection,
        "connection_label": labels.CONNECTION_LABELS.get(row.connection, row.connection),
        "status": row.status,
        "status_label": labels.ACCOUNT_STATUS_LABELS.get(row.status, row.status),
        "services": [{"value": s, "label": labels.SERVICE_LABELS.get(s, s)} for s in row.services],
        "b2c_verified": row.b2c_verified,
        "sender": dict(row.sender or {}) if show_sender else None,
        "capabilities": sorted(adapter.capabilities) if adapter is not None else [],
        # 物流商能不能把貨態通知送進來（同通路的判斷：APP__PUBLIC_URL 是 https 的公開網址）
        "push_reachable": reachable and has_capability(adapter, "status_push"),
        # 收不到通知、改由排程查詢貨態時的說明句（其他情況 null）
        "poll_note": (
            POLL_NOTE
            if not (reachable and has_capability(adapter, "status_push"))
            and has_capability(adapter, "status_poll")
            else None
        ),
        "credential": credential,
        "credential_fields": _credential_fields(adapter),
        "actions": actions or {"pause": False, "resume": False, "set_credentials": False},
        "updated_at": clock.iso(row.updated_at),
        "row_version": row.row_version,
    }


def list_accounts(ctx: CommandContext) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    rows = ctx.db.execute(
        select(LogisticsAccountRow)
        .where(LogisticsAccountRow.workspace_id == company_id)
        .order_by(LogisticsAccountRow.seq)  # type: ignore[arg-type]
    ).scalars()
    known = credentials.statuses(ctx.db, company_id)
    show_sender = permissions.has(ctx.roles, MANAGE)
    reachable = bool(connections.environment(ctx.settings)["push_reachable"])
    return {
        "items": [
            account_out(
                r,
                known,
                show_sender=show_sender,
                reachable=reachable,
                actions=account_actions(ctx, r),
            )
            for r in rows
        ]
    }


def providers() -> list[dict[str, Any]]:
    """`GET /api/v1/logistics/providers`：物流帳號設定畫面的選項，全部取自轉接器的宣告
    （畫面不另存清單）。每筆 `{provider, label, capabilities, services: [{value, label}],
    connections: [{value, label}], credential_fields: [{name, label, hint}]}`；沒有 API 憑證的
    物流服務 `credential_fields` 是空的；`connections` 的 `api` 只給有建單能力的；
    `environments: [{value, label, hint}]`；`services[]` 另有 `needs_sender_cell`（以 API 建單時
    要填寄件人手機）與 `needs_b2c_verification`（要確認完成 B2C 測標）；
    `account_creatable`：能不能建立物流帳號（取自轉接器宣告，平台物流與自行輸入單號是 false）。"""
    out: list[dict[str, Any]] = []
    for provider in PROVIDERS:
        adapter = find_logistics_adapter(provider)
        if adapter is None:
            continue
        fields = _credential_fields(adapter)
        services = getattr(adapter, "services", SERVICES)
        connections = [c for c in CONNECTIONS if c != "api" or has_capability(adapter, "create")]
        out.append(
            {
                "provider": provider,
                "label": labels.PROVIDER_LABELS.get(provider, provider),
                "capabilities": sorted(adapter.capabilities),
                "account_creatable": account_creatable(provider),
                "services": [
                    {
                        "value": v,
                        "label": labels.SERVICE_LABELS.get(v, v),
                        # 以 API 建單時要填寄件人手機、要確認完成 B2C 測標
                        "needs_sender_cell": v in SENDER_CELL_SERVICES,
                        "needs_b2c_verification": v in B2C_VERIFY_SERVICES,
                    }
                    for v in SERVICES
                    if v in services
                ],
                "environments": [
                    {
                        "value": e,
                        "label": labels.ENVIRONMENT_LABELS.get(e, e),
                        "hint": labels.ENVIRONMENT_HINTS.get(e) or None,
                    }
                    for e in ENVIRONMENTS
                ],
                "connections": [
                    {"value": c, "label": labels.CONNECTION_LABELS.get(c, c)} for c in connections
                ],
                "credential_fields": fields,
            }
        )
    return out
