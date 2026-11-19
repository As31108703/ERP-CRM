"""沙盒的模擬選店（子專案 5 §5.10、計畫裁定 12）：沙盒沒有綠界帳號，`POST /cvs-map-sessions`
回一個本系統內建的模擬選店頁，導回規則與正式相同。

- `open_session(ctx, body, base_url)`：`return_url` 的主機必須在金鑰登記的 `return_url_hosts`
  （以 `keys.host_key` 的寫法比對），否則 422 `return_url_not_allowed`；建立 30 分鐘、一次性的連結
  `{base_url}/api/open/v1/sandbox/cvs-map/{token}`，回 `{url, expires_at}`。選店工作階段只存權杖的
  sha256；但建立連結的回應（含網址）會照 Idempotency 回放的需要存在 API 金鑰收據裡，收據的
  24 小時清除由 Task 17 負責。存取日誌把網址中的權杖記成 `***`（`core.logs`、nginx）。
  同一個工作區已過期或已用過的連結在建立時一併刪除。
- `GET` 連結：伺服器產生的純 HTML（不載入任何外部資源；樣式以 nonce 允許），列出三家固定的
  「沙盒測試門市一／二／三」，以表單 POST 回同一個網址（表單不帶 action，頁面不重複寫出權杖）。
- `POST` 連結（`store=1|2|3`）：標記已用並記下門市，302 回 `return_url` 並在原本的 query
  之後附加 `store_id=&store_name=&store_address=&brand=&session=`（原本的 query 不重新編碼、
  fragment 保留；`brand` 是建立時的 `sub_type`，`session` 是選店工作階段的 id）。
- 過期、已用、不存在，或建立它的金鑰已撤銷、過期的連結一律 410 `cvs_session_expired` 頁
  「這個選店連結已經過期，請回到原網站重新選擇」（不分原因）。
頁面在 `/api` 底下，沿用安全標頭中介層（`no-store`、`nosniff`）；本頁自己的 CSP 只多允許 nonce
樣式，仍禁止嵌入頁框。
"""

import hashlib
import html
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import Column, DateTime, Engine, LargeBinary, delete, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, col, select
from starlette.responses import HTMLResponse, RedirectResponse, Response

from src.core import clock
from src.core.problem import Problem
from src.modules.developer import keys
from src.platform import records
from src.platform.context import CommandContext
from src.platform.integrations import apikeys
from src.platform.integrations.apikeys import ApiKeyRow

SESSION_TTL = timedelta(minutes=30)
PATH = "/api/open/v1/sandbox/cvs-map"
EXPIRED_MESSAGE = "這個選店連結已經過期，請回到原網站重新選擇"
RETURN_URL_MAX = 2000
_TOKEN_BYTES = 24
_FORM_LIMIT = 1024


@dataclass(frozen=True)
class SandboxStore:
    store_id: str
    name: str
    address: str


STORES: tuple[SandboxStore, ...] = (
    SandboxStore("SBX001", "沙盒測試門市一", "臺北市中正區沙盒路一段 1 號"),
    SandboxStore("SBX002", "沙盒測試門市二", "臺中市西區沙盒路二段 2 號"),
    SandboxStore("SBX003", "沙盒測試門市三", "高雄市前金區沙盒路三段 3 號"),
)


def _tz(nullable: bool = True) -> Any:
    return Column(DateTime(timezone=True), nullable=nullable)


class SandboxCvsSessionRow(SQLModel, table=True):
    """沙盒的選店工作階段（`dev_sandbox_cvs_session`）；只存權杖的 sha256。"""

    __tablename__ = "dev_sandbox_cvs_session"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    token_hash: bytes = Field(sa_column=Column(LargeBinary, nullable=False, unique=True))
    api_key_id: uuid.UUID
    sub_type: str
    return_url: str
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


def _not_allowed() -> Problem:
    return Problem(
        422,
        "return_url_not_allowed",
        "return_url 的網域不在這把金鑰登記的選店導回網域內；請在「開發者」頁的金鑰設定加入網域",
        detail={"field": "return_url"},
    )


def check_return_url(return_url: str, allowed_hosts: list[str]) -> None:
    """`return_url` 必須是 http(s) 的完整網址，主機在 `allowed_hosts` 內（不帶帳號密碼）。"""
    try:
        parts = urlsplit(return_url)
        host = parts.hostname
        _ = parts.port  # 格式不對的連接埠會拋 ValueError
    except ValueError:
        raise _not_allowed() from None
    if (
        len(return_url) > RETURN_URL_MAX
        or parts.scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or parts.password is not None
    ):
        raise _not_allowed()
    key = keys.host_key(host)
    if key is None or key not in allowed_hosts:
        raise _not_allowed()


def open_session(
    ctx: CommandContext, *, sub_type: str, return_url: str, base_url: str
) -> dict[str, Any]:
    key = ctx.api_key
    assert key is not None
    check_return_url(return_url, list(key.return_url_hosts))
    workspace_id = ctx.require_workspace().id
    ctx.db.execute(
        delete(SandboxCvsSessionRow).where(
            col(SandboxCvsSessionRow.workspace_id) == workspace_id,
            or_(
                col(SandboxCvsSessionRow.expires_at) <= ctx.now,
                col(SandboxCvsSessionRow.used_at).is_not(None),
            ),
        )
    )
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    row = SandboxCvsSessionRow(
        workspace_id=workspace_id,
        token_hash=_hash(token),
        api_key_id=key.id,
        sub_type=sub_type,
        return_url=return_url,
        expires_at=ctx.now + SESSION_TTL,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    records.check_record_limit(ctx.db, SandboxCvsSessionRow, str(workspace_id))
    return {"url": f"{base_url.rstrip('/')}{PATH}/{token}", "expires_at": clock.iso(row.expires_at)}


# --- 頁面 ---------------------------------------------------------------------------------


def _headers(nonce: str) -> dict[str, str]:
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; "
            "frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;"
    "color:#1f2933;background:#fff}h1{font-size:1.25rem}p.note{color:#52606d}"
    "button{display:block;width:100%;text-align:left;margin:.5rem 0;padding:.75rem 1rem;"
    "border:1px solid #cbd2d9;border-radius:.5rem;background:#f5f7fa;font:inherit;cursor:pointer}"
    "button span{display:block;color:#52606d;font-size:.875rem}"
)


def _document(title: str, body: str, nonce: str) -> str:
    return (
        '<!doctype html><html lang="zh-Hant-TW"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body>{body}</body></html>"
    )


def _expired_page() -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    body = (
        '<main data-error="cvs_session_expired"><h1>選店連結已失效</h1>'
        f"<p>{html.escape(EXPIRED_MESSAGE)}</p></main>"
    )
    return HTMLResponse(_document("選店連結已失效", body, nonce), 410, headers=_headers(nonce))


def _store_page(row: SandboxCvsSessionRow, status: int = 200) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    buttons = "".join(
        f'<button type="submit" name="store" value="{n}">{html.escape(s.name)}'
        f"<span>{html.escape(s.store_id)}・{html.escape(s.address)}</span></button>"
        for n, s in enumerate(STORES, start=1)
    )
    body = (
        "<main><h1>沙盒選店</h1>"
        '<p class="note">這是沙盒的模擬選店頁，不會連到超商的電子地圖；選好門市後會帶著門市資料'
        "回到原網站。</p>"
        f"<p>超商：{html.escape(row.sub_type)}</p>"
        f'<form method="post">{buttons}</form></main>'
    )
    return HTMLResponse(_document("沙盒選店", body, nonce), status, headers=_headers(nonce))


def _usable(db: Session, token: str, now: datetime, *, lock: bool) -> SandboxCvsSessionRow | None:
    """還能用的選店工作階段：未用過、未過期，而且建立它的金鑰仍然有效（撤銷或過期的金鑰
    建立的連結立即失效）。"""
    stmt = select(SandboxCvsSessionRow).where(SandboxCvsSessionRow.token_hash == _hash(token))
    if lock:
        stmt = stmt.with_for_update()
    row = db.exec(stmt).first()
    if row is None or row.used_at is not None or row.expires_at <= now:
        return None
    key = db.get(ApiKeyRow, {"workspace_id": row.workspace_id, "id": row.api_key_id})
    if key is None or not apikeys.usable(key, now):
        return None
    return row


def page(engine: Engine, token: str) -> HTMLResponse:
    with Session(engine) as db:
        row = _usable(db, token, clock.utcnow(), lock=False)
        return _expired_page() if row is None else _store_page(row)


def _redirect_url(row: SandboxCvsSessionRow, store: SandboxStore) -> str:
    """`return_url` 原本的 query 原樣保留（不重新編碼），在後面附加門市參數；fragment（例如
    hash 路由的 `#/shipping`）也保留。"""
    parts = urlsplit(row.return_url)
    added = urlencode(
        [
            ("store_id", store.store_id),
            ("store_name", store.name),
            ("store_address", store.address),
            ("brand", row.sub_type),
            ("session", str(row.id)),
        ]
    )
    query = f"{parts.query}&{added}" if parts.query else added
    return urlunsplit(parts._replace(query=query))


def _chosen(raw: bytes) -> SandboxStore | None:
    if len(raw) > _FORM_LIMIT:
        return None
    try:
        form = dict(parse_qsl(raw.decode("ascii"), strict_parsing=False))
    except (UnicodeDecodeError, ValueError):
        return None
    value = form.get("store", "")
    if value not in {str(n) for n in range(1, len(STORES) + 1)}:
        return None
    return STORES[int(value) - 1]


def choose(engine: Engine, token: str, raw: bytes) -> Response:
    """選擇門市：一次性（鎖住工作階段列再標記已用），302 回官網。"""
    with Session(engine, expire_on_commit=False) as db:
        now = clock.utcnow()
        row = _usable(db, token, now, lock=True)
        if row is None:
            db.rollback()
            return _expired_page()
        store = _chosen(raw)
        if store is None:
            db.rollback()
            return _store_page(row, status=422)
        row.used_at = now
        row.store = {
            "store_id": store.store_id,
            "store_name": store.name,
            "store_address": store.address,
            "brand": row.sub_type,
        }
        db.add(row)
        db.commit()
        target = _redirect_url(row, store)
    return RedirectResponse(target, status_code=302, headers={"Referrer-Policy": "no-referrer"})
