"""webhook 端點（子專案 5 §5.12）：建立、修改、輪換密鑰、停用與啟用、測試事件、自動停用。

- 網址：建立與修改時以 `ssrf.check_url` 檢查（正式模式只接受 https、443；自架版
  `APP__WEBHOOK_ALLOW_PRIVATE` 允許內部位址）；每次送出前 `http.request_webhook` 會再檢查並解析。
- 密鑰：`whsec_` 加 32 位元組隨機值的 base62（43 字元），以 `secretbox.encrypt_bound` 加密並綁定
  `[workspace_id, id]`（裁定 R-2），把密文搬到別的端點就解不開（`BindingMismatch`）。原文只在
  建立與輪換當下以 `ctx.reveal = {"secret": …}` 回給使用者一次，不寫入收據、history 與稽核。
- 輪換：舊密鑰移到 `previous_secret_enc`，24 小時內新舊密鑰都會簽章（`secrets_for`）。
- 模擬模式（沙盒）沒有 `APP__SECRET_KEY` 時無法保存密鑰：建立或輪換回 409
  `sandbox_secret_unavailable`（裁定 R-21）。
- 自動停用（裁定 R-19，`developer.endpoint_health` 工作）：正式模式以系統身分執行
  `webhook_endpoint.auto_disable` 並寄信給公司的 owner；模擬模式直接停用、不寄信。
"""

import json
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlmodel import Session, col, select

from src.config.settings import Settings
from src.core.problem import Problem, ensure
from src.modules.developer import common, outbound
from src.modules.developer.entity import WebhookEndpointRow
from src.platform import audit, secretbox
from src.platform.context import CommandContext
from src.platform.integrations import ssrf

WEBHOOK_EVENTS = (
    "order.accepted",
    "order.cancelled",
    "order.shipped",
    "order.delivered",
    "order.returned",
    "invoice.issued",
    "invoice.voided",
    "allowance.issued",
)
EVENT_LABELS: dict[str, str] = {
    "order.accepted": "訂單已接單",
    "order.cancelled": "訂單已取消",
    "order.shipped": "訂單已出貨",
    "order.delivered": "訂單已送達",
    "order.returned": "訂單已退貨",
    "invoice.issued": "發票已開立",
    "invoice.voided": "發票已作廢",
    "allowance.issued": "折讓已開立",
}
STATUS_LABELS = {"active": "啟用中", "disabled": "已停用"}
WEBHOOK_PURPOSE = b"webhook-secret/v1"
SECRET_PREFIX = "whsec_"
ROTATION_OVERLAP = timedelta(hours=24)
# 連續送不到超過這段時間就自動停用（裁定 R-19）
DISABLE_AFTER = timedelta(days=3)
URL_MAX = 2000
# 每家公司（或沙盒工作區）最多幾個端點：每個事件會對每個端點各送一次
ENDPOINT_MAX = 10
# 輪換前的說明（畫面照這句顯示，重疊期改了也跟著變）
ROTATION_NOTE = (
    f"輪換後會產生新的密鑰。新舊密鑰在 {int(ROTATION_OVERLAP.total_seconds() // 3600)} 小時內"
    "都有效，請在這段時間內把官網換成新的密鑰。"
)
PREVIOUS_REVOKED = "上一次輪換保留的舊密鑰已立即失效，只剩剛換掉的那把在 24 小時內仍有效"
MANUAL_REASON = "手動停用"
AUTO_REASON = "連續 3 天送不到"
AUTO_SUBJECT = "官網通知已暫停：webhook 端點連續 3 天送不到"

_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_SECRET_BYTES = 32
_SECRET_LENGTH = 43
_SANDBOX_SECRET = "沙盒需要伺服器設定 APP__SECRET_KEY 才能保存 webhook 密鑰，請聯絡系統管理員"

# 網址不登記：路徑與查詢字串常帶著權杖。建立與修改時由 `_audit_url` 只記協定與主機
audit.register_table(
    WebhookEndpointRow.__tablename__,
    ("events", "status", "disabled_reason", "previous_expires_at"),
)
audit.register_target("webhook_endpoint", "webhook 端點")


def _new_secret() -> str:
    value = int.from_bytes(secrets.token_bytes(_SECRET_BYTES), "big")
    out = []
    for _ in range(_SECRET_LENGTH):
        value, digit = divmod(value, 62)
        out.append(_ALPHABET[digit])
    return SECRET_PREFIX + "".join(reversed(out))


def _bind(workspace_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return json.dumps([str(workspace_id), str(endpoint_id)], ensure_ascii=False)


def _encrypt(ctx: CommandContext, endpoint_id: uuid.UUID, secret: str) -> str:
    workspace_id = ctx.require_workspace().id
    try:
        return secretbox.encrypt_bound(
            ctx.settings, WEBHOOK_PURPOSE, secret, bind=_bind(workspace_id, endpoint_id)
        )
    except RuntimeError:
        # 只有缺少 APP__SECRET_KEY 會走到這裡；正式模式啟動時已檢查過
        if common.is_production(ctx):
            raise
        raise Problem(409, "sandbox_secret_unavailable", _SANDBOX_SECRET) from None


def secrets_for(settings: Settings, endpoint: WebhookEndpointRow, now: datetime) -> list[str]:
    """簽章用的密鑰：目前的密鑰，輪換後 24 小時內再加上舊密鑰。密文被搬到別的端點時拋
    `secretbox.BindingMismatch`；無法解密時拋 `secretbox.DecryptError`。"""
    bind = _bind(endpoint.workspace_id, endpoint.id)
    out = [secretbox.decrypt_bound(settings, WEBHOOK_PURPOSE, endpoint.secret_enc, bind=bind)]
    if (
        endpoint.previous_secret_enc is not None
        and endpoint.previous_expires_at is not None
        and endpoint.previous_expires_at > now
    ):
        out.append(
            secretbox.decrypt_bound(
                settings, WEBHOOK_PURPOSE, endpoint.previous_secret_enc, bind=bind
            )
        )
    return out


# --- 輸入檢查 ------------------------------------------------------------------------


def _url(ctx: CommandContext, value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= URL_MAX:
        raise Problem(422, ssrf.INVALID, "請填 webhook 網址")
    url = value.strip()
    ssrf.check_url(
        url,
        mode=ctx.settings.app.mode,
        stub_host=ctx.settings.integrations.webhook_stub_host,
        allow_private=ctx.settings.app.webhook_allow_private,
    )
    return url


def _events(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        raise common.payload_invalid("請至少選一個要接收的事件")
    if any(not isinstance(v, str) or v not in WEBHOOK_EVENTS for v in value):
        raise common.payload_invalid("事件種類不正確")
    return list(dict.fromkeys(value))


def _missing() -> Problem:
    return Problem(404, "webhook_endpoint_missing", "找不到這個 webhook 端點")


def load(ctx: CommandContext, rid: object, *, lock: bool = False) -> WebhookEndpointRow:
    """本公司（或沙盒工作區）的端點；不存在或屬於別家公司時 404。"""
    workspace_id = common.require(ctx)
    endpoint_id = common.parse_uuid(rid)
    if endpoint_id is None:
        raise _missing()
    row = ctx.db.get(
        WebhookEndpointRow,
        {"workspace_id": workspace_id, "id": endpoint_id},
        with_for_update=lock or None,
        populate_existing=lock,
    )
    if row is None:
        raise _missing()
    return row


def origin(url: str) -> str:
    """網址的協定與主機（含非預設的連接埠），不含路徑、查詢字串。"""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return ""
    return f"{parts.scheme}://{host}{port}"


def _audit_url(ctx: CommandContext, changes: dict[str, Any]) -> None:
    audit.note(ctx, changes=changes or None)


def _touch(row: WebhookEndpointRow) -> None:
    row.row_version += 1


# --- 命令 ---------------------------------------------------------------------------


def create(ctx: CommandContext, _rid: object, body: dict[str, Any]) -> str:
    workspace_id = common.require(ctx)
    common.only_fields(body, ("url", "events"))
    url = _url(ctx, body.get("url"))
    events = _events(body.get("events"))
    count = ctx.db.execute(
        text("SELECT count(*) FROM webhook_endpoint WHERE workspace_id = :w"),
        {"w": workspace_id},
    ).scalar_one()
    ensure(
        count < ENDPOINT_MAX,
        409,
        "webhook_endpoint_limit",
        f"最多只能設定 {ENDPOINT_MAX} 個 webhook 端點",
    )
    endpoint_id = uuid.uuid4()
    secret = _new_secret()
    row = WebhookEndpointRow(
        workspace_id=workspace_id,
        id=endpoint_id,
        url=url,
        events=events,
        secret_enc=_encrypt(ctx, endpoint_id, secret),
        created_by=common.actor_id(ctx),
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    _audit_url(
        ctx,
        {
            "url": {"from": None, "to": origin(url)},
            "events": {"from": None, "to": events},
            "status": {"from": None, "to": row.status},
        },
    )
    ctx.reveal = {"secret": secret}
    return str(endpoint_id)


def update(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    common.only_fields(body, ("url", "events"))
    ensure(bool(body), 422, "payload_invalid", "請填要修改的網址或事件")
    row = load(ctx, rid, lock=True)
    changes: dict[str, Any] = {}
    if "url" in body:
        url = _url(ctx, body["url"])
        if url != row.url:
            changes["url"] = {"from": origin(row.url), "to": origin(url)}
            row.url = url
            # 換了網址：舊網址的連續失敗不算在新網址上（不會因此被自動停用，斷路器也關閉）
            reset_failures(row)
    if "events" in body:
        events = _events(body["events"])
        if events != list(row.events):
            changes["events"] = {"from": list(row.events), "to": events}
            row.events = events
    _touch(row)
    _audit_url(ctx, changes)
    return str(row.id)


def rotate_secret(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    common.only_fields(body, ())
    row = load(ctx, rid, lock=True)
    secret = _new_secret()
    new_enc = _encrypt(ctx, row.id, secret)
    if row.previous_expires_at is not None and row.previous_expires_at > ctx.now:
        # 只保留一把舊密鑰：上一次輪換留下、還在 24 小時重疊期內的那把立刻失效
        ctx.warnings.append({"code": "previous_secret_revoked", "label": PREVIOUS_REVOKED})
    row.previous_secret_enc = row.secret_enc
    row.previous_expires_at = ctx.now + ROTATION_OVERLAP
    row.secret_enc = new_enc
    _touch(row)
    ctx.reveal = {"secret": secret}
    return str(row.id)


def disable(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    common.only_fields(body, ())
    row = load(ctx, rid, lock=True)
    ensure(row.status == "active", 409, "webhook_endpoint_disabled", "這個端點已經停用")
    row.status = "disabled"
    row.disabled_reason = MANUAL_REASON
    _touch(row)
    return str(row.id)


def enable(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    common.only_fields(body, ())
    row = load(ctx, rid, lock=True)
    ensure(row.status == "disabled", 409, "webhook_endpoint_active", "這個端點已經是啟用中")
    row.status = "active"
    row.disabled_reason = None
    reset_failures(row)
    _touch(row)
    return str(row.id)


def send_test(ctx: CommandContext, rid: object, body: dict[str, Any]) -> str:
    """只對這個端點發一個 `ping`；回傳事件 id。"""
    common.only_fields(body, ())
    row = load(ctx, rid, lock=True)
    ensure(
        row.status == "active",
        409,
        "webhook_endpoint_disabled",
        "這個端點已停用，請先重新啟用再傳送測試事件",
    )
    event_id = outbound.publish(
        ctx,
        outbound.PING,
        {"endpoint_id": str(row.id), "message": "這是測試事件"},
        dedup_key=f"ping:{row.id}:{uuid.uuid4().hex}",
        endpoint_id=row.id,
    )
    assert event_id is not None
    audit.note(ctx, target_kind="webhook_endpoint", target_id=str(row.id), changes=None)
    return event_id


# --- 自動停用（裁定 R-19） -------------------------------------------------------------


def _owner_emails(db: Session, company_id: uuid.UUID) -> list[str]:
    return list(
        db.execute(
            text(
                "SELECT a.email FROM membership m "
                "JOIN membership_role r ON r.company_id = m.company_id "
                "AND r.account_id = m.account_id "
                "JOIN account a ON a.id = m.account_id "
                "WHERE m.company_id = :c AND m.status = 'active' AND r.role = 'owner' "
                "ORDER BY a.email"
            ),
            {"c": company_id},
        ).scalars()
    )


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or url
    except ValueError:
        return url


def _auto_mail(ctx: CommandContext, row: WebhookEndpointRow) -> str:
    company = ctx.require_workspace().company_name
    # 只寫主機名稱：webhook 的路徑常帶著權杖
    return (
        f"「{company}」的官網 webhook 端點（{_host(row.url)}）連續 3 天送不到通知，"
        "系統已暫停送出。\n\n"
        "請官網工程師確認接收網址正常後，到「開發者」頁的「進階」重新啟用；"
        "暫停期間沒送到的通知可以在投遞紀錄手動重送。"
    )


def reset_failures(row: WebhookEndpointRow) -> None:
    """清除連續失敗的紀錄（送達、重新啟用、換網址）：自動停用的計時與斷路器都重來。"""
    row.consecutive_failure_since = None
    row.consecutive_failures = 0
    row.probe_after = None


def still_failing(row: WebhookEndpointRow | None, since: datetime) -> bool:
    """端點仍啟用、而且從 `since` 起一直送不到（中間沒有送達或重新啟用）。"""
    return (
        row is not None
        and row.status == "active"
        and row.consecutive_failure_since is not None
        and int(row.consecutive_failure_since.timestamp()) == int(since.timestamp())
    )


def mark_auto_disabled(row: WebhookEndpointRow) -> None:
    row.status = "disabled"
    row.disabled_reason = AUTO_REASON
    _touch(row)


def auto_disable(ctx: CommandContext, payload: dict[str, Any]) -> str | None:
    """`webhook_endpoint.auto_disable`（系統身分，正式模式）：停用並寄信給 owner。
    端點已恢復（送達、重新啟用）或已停用時不做任何事。"""
    workspace_id = ctx.require_workspace().id
    endpoint_id = uuid.UUID(payload["endpoint_id"])
    since = datetime.fromisoformat(payload["since"])
    row = ctx.db.get(
        WebhookEndpointRow,
        {"workspace_id": workspace_id, "id": endpoint_id},
        with_for_update=True,
        populate_existing=True,
    )
    if row is None or not still_failing(row, since):
        return None
    mark_auto_disabled(row)
    ctx.db.flush()
    content = _auto_mail(ctx, row)
    for email in _owner_emails(ctx.db, workspace_id):
        ctx.mails.append((email, AUTO_SUBJECT, content))
    return str(row.id)


# --- 讀取 ---------------------------------------------------------------------------


def view(row: WebhookEndpointRow, now: datetime) -> dict[str, Any]:
    overlap = (
        row.previous_expires_at
        if (row.previous_expires_at is not None and row.previous_expires_at > now)
        else None
    )
    return {
        "id": str(row.id),
        "url": row.url,
        "events": list(row.events),
        "status": row.status,
        "status_label": STATUS_LABELS[row.status],
        "disabled_reason": row.disabled_reason,
        "consecutive_failure_since": common.iso(row.consecutive_failure_since),
        "previous_expires_at": common.iso(overlap),
        "created_at": common.iso(row.created_at),
        "row_version": row.row_version,
        # 這個端點目前可以按的動作（依狀態；讀寫都要 developer:manage，見 router）
        "actions": {
            "test": row.status == "active",
            "rotate_secret": row.status == "active",
            "disable": row.status == "active",
            "enable": row.status == "disabled",
        },
    }


def list_endpoints(ctx: CommandContext) -> dict[str, Any]:
    workspace_id = common.require(ctx)
    rows = ctx.db.exec(
        select(WebhookEndpointRow)
        .where(WebhookEndpointRow.workspace_id == workspace_id)
        .order_by(col(WebhookEndpointRow.created_at), col(WebhookEndpointRow.id))
    ).all()
    return {"items": [view(r, ctx.now) for r in rows]}


def event_options() -> list[dict[str, str]]:
    return [{"value": e, "label": EVENT_LABELS[e]} for e in WEBHOOK_EVENTS]
