"""正式模式的超商選店工作階段（綠界電子地圖，細部設計 §5.10、§5.14，子專案 5 Task 15）。

綠界電子地圖的回傳沒有檢查碼（Task 13 疑慮 1），所以本系統只信任經過一次性網址回來的結果：
權杖只存 sha256、30 分鐘內有效、只能用一次。

- `open(ctx, *, sub_type, return_url, api_key) -> {url, expires_at}`（`MapSessionOut`）：
  - `sub_type` 是綠界的物流子類型（`codes.SUB_TYPES`），否則 422 `sub_type_invalid`；
  - 有金鑰時 `return_url` 的主機必須在金鑰的 `return_url_hosts`（與沙盒同一套比對），否則 422
    `return_url_not_allowed`；沒有金鑰（本系統畫面）時必須是本系統的對外網址；
  - 公司沒有啟用中、連線方式是 API、已設定憑證、而且開了這種寄送方式的綠界物流帳號 → 409
    `logistics_not_configured`；沒有設定 `APP__PUBLIC_URL` → 409 `public_url_missing`；
  - 同一家公司已過期或已用過的工作階段在建立時一併刪除。
- 開放 API `POST /api/open/v1/cvs-map-sessions`（scope `logistics:cvs_map`，命令
  `cvs_map_session.create`「建立選店工作階段」，只在正式模式；沙盒是同一個路徑的模擬選店）。
- 公開路由（`map_router`，只在正式模式、不需要登入，網址的權杖在存取日誌記成 `***`：
  `core/logs.py` 與 `frontend/nginx.conf` 的 `/api/hooks/…` 規則）：
  - `GET /api/hooks/cvs-map/{token}`：自動送出到綠界電子地圖的 HTML 表單（整頁導向；
    `frame-ancestors 'none'`，不能放在 iframe）。表單以工作階段的綠界物流帳號簽章，
    `ServerReplyURL` 是同一個權杖的 `/reply`。
  - `POST /api/hooks/cvs-map/{token}/reply`：綠界的選店結果（`parse_map_reply`），特店編號要是
    這個物流帳號的（常數時間比較）、子類型要與建立時相同；寫 `store`、`used_at`，302 到
    `return_url?…&store_id=&store_name=&store_address=&brand=&session=`（`brand` 是綠界的物流
    子類型，`session` 是工作階段 id；原本的 query 與 fragment 保留）。
  - 過期、已用、不存在，或建立它的金鑰已撤銷、過期 → 410 頁「這個選店連結已經過期，請回到原網站
    重新選擇」（不分原因）；回傳內容不正確 → 422 頁（不標記已用）。
"""

import hashlib
import hmac
import html
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from sqlalchemy import Column, DateTime, LargeBinary, delete, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, col
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, RedirectResponse, Response

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.developer import keys
from src.modules.developer.open_api.sandbox_cvs_page import RETURN_URL_MAX, check_return_url
from src.modules.logistics.ecpay_flows import credential_ready, not_configured
from src.modules.logistics.entity import MODULE, LogisticsAccountRow
from src.modules.logistics.providers.ecpay import codes
from src.modules.logistics.providers.ecpay.adapter import (
    CREDENTIAL_KIND,
    MSG_PUBLIC_URL,
    PROVIDER,
    EcpayAccount,
    EcpayLogisticsAdapter,
)
from src.platform import commands, credentials, records
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyRow

ACTION = "cvs_map_session.create"
SESSION_TTL = timedelta(minutes=30)
PATH = "/api/hooks/cvs-map"
EXPIRED_MESSAGE = "這個選店連結已經過期，請回到原網站重新選擇"
INVALID_MESSAGE = "選店結果不正確，請回到原網站重新選擇"
UNAVAILABLE_MESSAGE = "選店服務暫時無法使用，請回到原網站稍後再試"
_TOKEN_BYTES = 24
_FORM_LIMIT = 8 * 1024

commands.register_production(
    MODULE, Command(ACTION, "logistics:write", "create", label="建立選店工作階段")
)


def _tz(nullable: bool = True) -> Any:
    return Column(DateTime(timezone=True), nullable=nullable)


class CvsMapSessionRow(SQLModel, table=True):
    """選店工作階段（`cvs_map_session`）；只存權杖的 sha256。"""

    __tablename__ = "cvs_map_session"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    token_hash: bytes = Field(sa_column=Column(LargeBinary, nullable=False, unique=True))
    logistics_account_id: uuid.UUID
    sub_type: str
    return_url: str
    api_key_id: uuid.UUID | None = None
    created_by: uuid.UUID | None = None
    expires_at: datetime = Field(sa_column=_tz(nullable=False))
    used_at: datetime | None = Field(default=None, sa_column=_tz())
    store: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True)
    )
    created_at: datetime = Field(sa_column=_tz(nullable=False))

    def __repr_args__(self) -> Any:
        return [(k, v) for k, v in super().__repr_args__() if k != "token_hash"]


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def _public_url(settings: Settings) -> str:
    base = settings.app.public_url
    if not base:
        raise Problem(409, "public_url_missing", MSG_PUBLIC_URL)
    return base.rstrip("/")


def _check_own(return_url: str, public_url: str) -> None:
    """沒有金鑰（本系統畫面）時，導回網址只能是本系統的對外網址。"""
    own = keys.host_key(urlsplit(public_url).hostname or "")
    check_return_url(return_url, [own] if own else [])


def _account_for(ctx: CommandContext, service: str) -> LogisticsAccountRow:
    """可以選店的綠界物流帳號（依清單順序第一個）。"""
    rows = ctx.db.execute(
        select(LogisticsAccountRow)
        .where(
            LogisticsAccountRow.workspace_id == ctx.require_workspace().id,
            LogisticsAccountRow.provider == PROVIDER,
            LogisticsAccountRow.status == "active",
            LogisticsAccountRow.connection == "api",
        )
        .order_by(LogisticsAccountRow.seq)  # type: ignore[arg-type]
    ).scalars()
    for row in rows:
        if service in row.services and credential_ready(ctx.db, row):
            return row
    raise not_configured()


def open(
    ctx: CommandContext, *, sub_type: str, return_url: str, api_key: ApiKeyRow | None
) -> dict[str, Any]:
    if sub_type not in codes.SUB_TYPES:
        raise Problem(422, "sub_type_invalid", "超商類型不正確", detail={"field": "sub_type"})
    if len(return_url) > RETURN_URL_MAX:
        raise Problem(422, "return_url_not_allowed", "return_url 太長")
    if api_key is not None:
        check_return_url(return_url, list(api_key.return_url_hosts))
    else:
        _check_own(return_url, _public_url(ctx.settings))
    account = _account_for(ctx, codes.SUB_TYPES[sub_type][1])
    base = _public_url(ctx.settings)
    workspace_id = ctx.require_workspace().id
    ctx.db.execute(
        delete(CvsMapSessionRow).where(
            col(CvsMapSessionRow.workspace_id) == workspace_id,
            or_(
                col(CvsMapSessionRow.expires_at) <= ctx.now,
                col(CvsMapSessionRow.used_at).is_not(None),
            ),
        )
    )
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    row = CvsMapSessionRow(
        workspace_id=workspace_id,
        token_hash=_hash(token),
        logistics_account_id=account.id,
        sub_type=sub_type,
        return_url=return_url,
        api_key_id=api_key.id if api_key is not None else None,
        created_by=ctx.account.id if api_key is None and ctx.account is not None else None,
        expires_at=ctx.now + SESSION_TTL,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    records.check_record_limit(ctx.db, CvsMapSessionRow, str(workspace_id))
    return {"url": f"{base}{PATH}/{token}", "expires_at": clock.iso(row.expires_at)}


# --- 公開頁面 -----------------------------------------------------------------------------


def _headers(nonce: str, form_action: str = "'none'") -> dict[str, str]:
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            f"form-action {form_action}; base-uri 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;"
    "color:#1f2933;background:#fff}h1{font-size:1.25rem}"
    "button{padding:.75rem 1rem;border:1px solid #cbd2d9;border-radius:.5rem;font:inherit}"
)


def _document(title: str, body: str, nonce: str) -> str:
    return (
        '<!doctype html><html lang="zh-Hant-TW"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body>{body}</body></html>"
    )


def _message_page(status: int, code: str, title: str, message: str) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    body = (
        f'<main data-error="{html.escape(code)}"><h1>{html.escape(title)}</h1>'
        f"<p>{html.escape(message)}</p></main>"
    )
    return HTMLResponse(_document(title, body, nonce), status, headers=_headers(nonce))


def _expired() -> HTMLResponse:
    return _message_page(410, "cvs_session_expired", "選店連結已失效", EXPIRED_MESSAGE)


def _invalid() -> HTMLResponse:
    return _message_page(422, "cvs_store_invalid", "選店結果不正確", INVALID_MESSAGE)


def _unavailable() -> HTMLResponse:
    return _message_page(
        409, "logistics_not_configured", "選店服務暫時無法使用", UNAVAILABLE_MESSAGE
    )


def _usable(db: Session, token: str, now: datetime, *, lock: bool) -> CvsMapSessionRow | None:
    """還能用的工作階段：未用過、未過期；由金鑰建立的，金鑰也要仍然有效。"""
    stmt = select(CvsMapSessionRow).where(CvsMapSessionRow.token_hash == _hash(token))
    if lock:
        stmt = stmt.with_for_update()
    row = db.execute(stmt).scalar_one_or_none()
    if row is None or row.used_at is not None or row.expires_at <= now:
        return None
    if row.api_key_id is not None:
        key = db.get(ApiKeyRow, {"workspace_id": row.workspace_id, "id": row.api_key_id})
        if key is None or not apikeys.usable(key, now):
            return None
    return row


def _account(db: Session, settings: Settings, row: CvsMapSessionRow) -> EcpayAccount | None:
    account_row = db.get(
        LogisticsAccountRow, {"workspace_id": row.workspace_id, "id": row.logistics_account_id}
    )
    if account_row is None:
        return None
    try:
        return EcpayAccount.load(db, settings, account_row)
    except Problem:
        return None


def map_page(request: Request, token: str) -> Response:
    settings: Settings = request.app.state.settings
    with Session(request.app.state.engine) as db:
        row = _usable(db, token, clock.utcnow(), lock=False)
        if row is None:
            return _expired()
        account = _account(db, settings, row)
        sub_type = row.sub_type
    if account is None or not settings.app.public_url:
        return _unavailable()
    reply_url = f"{settings.app.public_url.rstrip('/')}{PATH}/{token}/reply"
    form = EcpayLogisticsAdapter(settings).map_form(account, sub_type, reply_url, "")
    target = urlsplit(form.action)
    nonce = secrets.token_urlsafe(16)
    inputs = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in form.fields.items()
    )
    body = (
        "<main><h1>前往超商電子地圖</h1><p>正在開啟超商的門市地圖，選好門市後會回到原網站。</p>"
        f'<form id="map" method="post" action="{html.escape(form.action)}">{inputs}'
        '<noscript><button type="submit">前往選擇門市</button></noscript></form></main>'
        f"<script nonce=\"{nonce}\">document.getElementById('map').submit()</script>"
    )
    headers = _headers(nonce, form_action=f"{target.scheme}://{target.netloc}")
    return HTMLResponse(_document("選擇取件門市", body, nonce), 200, headers=headers)


def _redirect_url(row: CvsMapSessionRow, store: dict[str, str]) -> str:
    """`return_url` 原本的 query 原樣保留，在後面附加門市參數；fragment 也保留。"""
    parts = urlsplit(row.return_url)
    added = urlencode(
        [
            ("store_id", store["store_id"]),
            ("store_name", store["store_name"]),
            ("store_address", store["store_address"]),
            ("brand", row.sub_type),
            ("session", str(row.id)),
        ]
    )
    query = f"{parts.query}&{added}" if parts.query else added
    return urlunsplit(parts._replace(query=query))


def _form(raw: bytes) -> dict[str, str] | None:
    if len(raw) > _FORM_LIMIT:
        return None
    try:
        return dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
    except (UnicodeDecodeError, ValueError):
        return None


def map_reply(request: Request, token: str, raw: bytes) -> Response:
    settings: Settings = request.app.state.settings
    adapter = EcpayLogisticsAdapter(settings)
    with Session(request.app.state.engine, expire_on_commit=False) as db:
        now = clock.utcnow()
        row = _usable(db, token, now, lock=True)
        if row is None:
            db.rollback()
            return _expired()
        form = _form(raw)
        try:
            store = adapter.parse_map_reply(form) if form is not None else None
            creds = credentials.load(
                db, settings, row.workspace_id, CREDENTIAL_KIND, ref=str(row.logistics_account_id)
            )
        except Problem:
            store = None
            creds = None
        merchant = str((form or {}).get("MerchantID", "")).encode("utf-8")
        same_merchant = creds is not None and hmac.compare_digest(
            creds["merchant_id"].get_secret_value().encode("utf-8"), merchant
        )
        if store is None or not same_merchant or store.sub_type != row.sub_type:
            db.rollback()
            return _invalid()
        row.used_at = now
        row.store = {
            "store_id": store.store_id,
            "store_name": store.store_name or "",
            "store_address": store.address or "",
            "brand": row.sub_type,
        }
        db.add(row)
        db.commit()
        target = _redirect_url(row, row.store)
    return RedirectResponse(target, status_code=302, headers={"Referrer-Policy": "no-referrer"})


map_router = APIRouter()


@map_router.get(PATH + "/{token}", include_in_schema=False)
def cvs_map_page(token: str, request: Request) -> Response:
    return map_page(request, token)


@map_router.post(PATH + "/{token}/reply", include_in_schema=False)
async def cvs_map_reply(token: str, request: Request) -> Response:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _FORM_LIMIT:
            return _invalid()
        chunks.append(chunk)
    return await run_in_threadpool(map_reply, request, token, b"".join(chunks))
