"""正式模式的稽核紀錄（細部設計 §5.8）：只能新增的 `audit_log`。

寫入：
- 命令：命令管線在正式模式每個成功的命令後（第 14 步，與命令的效果同一個交易）呼叫
  `command(ctx, action, result)`，命令失敗或回滾時稽核紀錄一併消失；回放收據不再寫入。
- 驗證事件（`AUTH_EVENTS`）由 auth 模組以 `record(...)` 寫入；登入失敗在 handler 的
  SAVEPOINT 回滾之後另外寫入並提交（`AuthContext.after_failure`，排在節流計數之後）；
  帳號不存在的登入失敗不寫入（沒有任何公司讀得到，只會被拿來灌爆資料表）。
- 不經過命令管線的帳號層級操作（建立公司、接受邀請、以邀請建立帳號、切換公司）由公司模組
  自己呼叫 `record(...)`。

變動的欄位以通用方式取得，不需要各模組改寫命令：管線在 handler 之前呼叫 `track(db, request)`，
在這個 Session 掛上 `before_flush`，記下登記過的資料表（`register_table`）中被新增或修改的
資料列的原值；寫入稽核紀錄時與目前的值比對（`diff`）。只比對登記的欄位，個資欄位
（由各模組宣告，例如 crm 的 `PERSONAL_FIELDS`）只記 `{"changed": true}`，不記前後的值，
日後刪除個資時就不必改動只能新增的稽核表。沒有登記的資料表不記欄位，只記事件與目標。

handler 也可以用 `note(ctx, ...)` 明確指定目標與變動（例如成員角色以 SQL 整批取代時）。

絕不寫入：密碼、權杖、TOTP 金鑰、備用碼、csrf；寫入的只有事件名稱、目標 id、
登記欄位的差異、IP 與 User-Agent。
"""

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import Request
from sqlalchemy import BigInteger, Column, DateTime, insert, inspect
from sqlalchemy import event as sa_event
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

USER_AGENT_MAX = 300
TARGET_ID_MAX = 100

# 驗證事件與固定的中文說明（event_kind 一律為 "auth"）
AUTH_EVENTS: dict[str, str] = {
    "auth.login": "登入",
    "auth.login_failed": "登入失敗",
    "auth.logout": "登出",
    "auth.logout_all": "登出其他裝置",
    "auth.profile_updated": "修改顯示名稱",
    "auth.password_changed": "修改密碼",
    "auth.password_reset": "重設密碼",
    "auth.totp_enabled": "啟用兩步驟驗證",
    "auth.totp_disabled": "關閉兩步驟驗證",
}
AUTH_KIND = "auth"

_TRACKED_KEY = "audit_tracked"
_CLIENT_KEY = "audit_client"
_NOTE_KEY = "audit_note"
_UNSET: Any = object()


class AuditLogRow(SQLModel, table=True):
    """稽核紀錄（只能新增；資料庫 trigger 拒絕 UPDATE、DELETE 與 TRUNCATE）。"""

    __tablename__ = "audit_log"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None
    firm_id: uuid.UUID | None = None
    event: str
    target_kind: str | None = None
    target_id: str | None = None
    changes: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    ip: str | None = None
    user_agent: str | None = None
    at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # 身分種類（account／system…）與系統身分代表的帳號（子專案 2 §5.18 第 3 項）
    actor_kind: str = "account"
    on_behalf_of_account_id: uuid.UUID | None = None
    # API 金鑰身分（actor_kind="api_key"）的金鑰（子專案 5）
    api_key_id: uuid.UUID | None = None
    # 平台支援人員（actor_kind="platform_operator"）與依據的支援授權（子專案 6 Task 12）
    platform_operator_id: uuid.UUID | None = None
    support_grant_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))


# --- 欄位差異 --------------------------------------------------------------------------


def _json_value(value: Any) -> Any:
    """轉成可以存進 JSONB 的值：UUID、時間與 Decimal（數量）轉字串，序列逐項轉換。"""
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        text = format(value.normalize(), "f")
        return "0" if text in ("-0", "0") else text
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [_json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    return value


def diff(before: dict, after: dict, personal_fields: frozenset[str]) -> dict:
    """`{field: {"from": x, "to": y}}`，只列出有變動的欄位（缺少的欄位視為 null）；
    `personal_fields` 中的欄位改記 `{field: {"changed": true}}`，不留前後的值。"""
    out: dict[str, Any] = {}
    for name in [*before, *(k for k in after if k not in before)]:
        old, new = _json_value(before.get(name)), _json_value(after.get(name))
        if old == new:
            continue
        out[name] = {"changed": True} if name in personal_fields else {"from": old, "to": new}
    return out


# --- 登記的資料表 ----------------------------------------------------------------------


@dataclass(frozen=True)
class TableSpec:
    # 要記錄差異的欄位（白名單）；資料表沒有的欄位略過
    fields: tuple[str, ...]
    # 這一列的個資欄位（可依資料列決定，例如聯絡人的姓名）
    personal: Callable[[Any], frozenset[str]]


_TABLES: dict[str, TableSpec] = {}


def register_table(
    table: str,
    fields: Iterable[str],
    personal: frozenset[str] | Callable[[Any], frozenset[str]] = frozenset(),
) -> None:
    """登記要記錄欄位差異的資料表。同名重複登記時取代原本的設定。"""
    if isinstance(personal, frozenset):
        fixed = personal

        def personal_of(_row: Any) -> frozenset[str]:
            return fixed

        _TABLES[table] = TableSpec(tuple(fields), personal_of)
    else:
        _TABLES[table] = TableSpec(tuple(fields), personal)


def personal_columns(table: str, row: Any = None) -> frozenset[str]:
    """資料表登記的個資欄位（`register_table(..., personal=…)`；依資料列決定的以 `row` 計算，
    沒有給 `row` 時以空的資料列計算）。沒有登記的資料表為空集合。個資保護（遮罩、匯出、
    停止利用並遮蔽，子專案 6 Task 20）以這份宣告為準，不另外維護欄位清單。"""
    spec = _TABLES.get(table)
    if spec is None:
        return frozenset()
    return spec.personal(row)


def _spec_of(obj: Any) -> TableSpec | None:
    table = getattr(type(obj), "__tablename__", None)
    return _TABLES.get(table) if isinstance(table, str) else None


def _columns(obj: Any, spec: TableSpec) -> list[str]:
    names = inspect(type(obj)).columns.keys()
    return [f for f in spec.fields if f in names]


def _committed(obj: Any, fields: list[str]) -> dict[str, Any]:
    """資料列在這次 flush 之前（資料庫中）的值；尚未載入的欄位以 None 表示。"""
    state = inspect(obj)
    out: dict[str, Any] = {}
    for name in fields:
        hist = state.attrs[name].history
        if hist.deleted:
            out[name] = hist.deleted[0]
        elif hist.unchanged:
            out[name] = hist.unchanged[0]
        else:
            out[name] = None
    return out


def _before_flush(session: Session, _flush_context: Any, _instances: Any) -> None:
    tracked: dict[int, tuple[Any, dict[str, Any]]] = session.info.setdefault(_TRACKED_KEY, {})
    for obj in [*session.new, *session.dirty]:
        if id(obj) in tracked:
            continue
        spec = _spec_of(obj)
        if spec is None:
            continue
        before = {} if obj in session.new else _committed(obj, _columns(obj, spec))
        tracked[id(obj)] = (obj, before)


def track(db: Session, request: Request | None) -> None:
    """命令管線在 handler 之前呼叫：開始記錄這個 Session 中登記資料表的變動，
    並記下請求的 IP 與 User-Agent。"""
    db.info[_TRACKED_KEY] = {}
    db.info[_CLIENT_KEY] = _client_of(request)
    db.info.pop(_NOTE_KEY, None)
    if not sa_event.contains(db, "before_flush", _before_flush):
        sa_event.listen(db, "before_flush", _before_flush)


def note(
    ctx: Any,
    *,
    target_kind: str | None = _UNSET,
    target_id: str | None = _UNSET,
    changes: dict | None = _UNSET,
    event: str = _UNSET,
) -> None:
    """handler 明確指定這個命令的稽核目標與變動（取代通用的推得方式）。`event` 改寫稽核的
    事件名稱（預設是命令的 action；例如 `pii.reveal` 記成 `pii.revealed`），不是命令的事件
    要以 `register_event` 登記說明。"""
    current: dict[str, Any] = ctx.db.info.setdefault(_NOTE_KEY, {})
    for key, value in (
        ("target_kind", target_kind),
        ("target_id", target_id),
        ("changes", changes),
        ("event", event),
    ):
        if value is not _UNSET:
            current[key] = value


def _tracked_changes(db: Session, target_id: str | None) -> dict | None:
    """通用推得的變動：優先取 id 等於目標的資料列；否則只有一列有變動時取那一列。"""
    tracked: dict[int, tuple[Any, dict[str, Any]]] = db.info.get(_TRACKED_KEY, {})
    diffs: list[tuple[Any, dict]] = []
    for obj, before in tracked.values():
        spec = _spec_of(obj)
        if spec is None:
            continue
        fields = _columns(obj, spec)
        after = {name: getattr(obj, name) for name in fields}
        changed = diff(before, after, spec.personal(obj))
        if changed:
            diffs.append((obj, changed))
    for obj, changed in diffs:
        if target_id is not None and str(getattr(obj, "id", "")) == target_id:
            return changed
    if len(diffs) == 1:
        return diffs[0][1]
    return None


# --- 目標名詞 --------------------------------------------------------------------------

# target_kind → 白話名詞（例如 "item" → "商品"）；由各模組在載入時登記
_TARGETS: dict[str, str] = {}


def register_target(kind: str, noun: str) -> None:
    """登記稽核目標種類的白話名詞。同名重複登記時取代原本的設定。"""
    _TARGETS[kind] = noun


def target_noun(kind: str | None) -> str | None:
    """目標種類的白話名詞；未登記或沒有目標時為 None。"""
    return _TARGETS.get(kind) if kind is not None else None


# --- 路由目標（支援人員的查看紀錄）----------------------------------------------------------

# 單號之類的白話識別：(db, 公司 id, 目標 id) → 例如 "SH-202701-0012"；查不到時 None
Describe = Callable[[Session, uuid.UUID, str], str | None]


@dataclass(frozen=True)
class RouteTarget:
    kind: str
    # 目標 id 所在的路徑參數；清單之類沒有單一目標的路由為 None
    param: str | None
    describe: Describe | None = None


# 路由樣板（例如 `/api/v1/sales/shipments/{doc_id}`）→ 目標；由掛路由的地方登記
_ROUTE_TARGETS: dict[str, RouteTarget] = {}


def register_route_target(
    path_template: str, kind: str, param: str | None = None, describe: Describe | None = None
) -> None:
    """登記讀取路由的稽核目標（平台支援人員每次查看寫一筆 `support.viewed`，子專案 6 Task 12）：
    `kind` 是 `target_kind`（與命令的目標種類相同，例如 `shipment`），`param` 是目標 id 所在的
    路徑參數，`describe` 給出白話識別（單號）。同一個樣板重複登記時取代原本的設定。"""
    _ROUTE_TARGETS[path_template] = RouteTarget(kind, param, describe)


def route_target(path_template: str | None) -> RouteTarget | None:
    """路由樣板登記的目標；沒有登記時 None（只記路由）。"""
    return _ROUTE_TARGETS.get(path_template) if path_template is not None else None


# --- 命令表以外的事件 ------------------------------------------------------------------------

# 事件 → (event_kind, 白話說明)；由產生事件的模組登記（例如 `support.viewed`）
_EVENTS: dict[str, tuple[str, str]] = {}


def register_event(event: str, kind: str, label: str) -> None:
    """登記不在命令表、也不是驗證事件的稽核事件（稽核 API 的 `event_kind`、`event_label`）。"""
    _EVENTS[event] = (kind, label)


def event_info(event: str) -> tuple[str, str] | None:
    return _EVENTS.get(event)


# --- 寫入 ------------------------------------------------------------------------------


def _client_of(request: Request | None) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    # 與登入節流相同：不讀 X-Forwarded-For（部署在代理後面時由 uvicorn 的 proxy headers 處理）
    ip = request.client.host if request.client is not None else None
    agent = request.headers.get("user-agent", "")[:USER_AGENT_MAX] or None
    return ip, agent


def _target_id(result: object) -> str | None:
    """命令結果是 id 時才當成目標；其他結果（可能含任何值）不寫入。"""
    if not isinstance(result, str) or len(result) > TARGET_ID_MAX:
        return None
    try:
        uuid.UUID(result)
    except ValueError:
        return None
    return result


def record(
    ctx: Any,
    event: str,
    target_kind: str | None,
    target_id: str | None,
    changes: dict | None,
    *,
    company_id: uuid.UUID | None = _UNSET,
    account_id: uuid.UUID | None = _UNSET,
    firm_id: uuid.UUID | None = _UNSET,
) -> None:
    """在 `ctx.db` 目前的交易寫入一筆稽核紀錄。

    `ctx` 可以是命令的 `CommandContext` 或驗證路由的 `AuthContext`：
    - 公司：預設取 `ctx.workspace`（命令）；驗證事件沒有公司。帳號層級的公司操作以
      `company_id=` 指定；
    - 帳號：預設取 `ctx.account`；以 `account_id=` 指定（例如登入失敗、以邀請建立帳號）；
    - 事務所：`ctx.firm_id`（以記帳士身分操作時）；帳號層級的操作以 `firm_id=` 指定
      （例如記帳士以委任身分切換進客戶公司）；
    - IP 與 User-Agent：`ctx.request`（驗證路由），或 `track` 記下的請求（命令）；
    - 身分種類：`ctx.actor_kind`（沒有這個屬性時為 account）；系統身分另記
      `ctx.on_behalf_of_account_id`（觸發工作的人），API 金鑰身分另記 `ctx.api_key_id`，
      平台支援人員另記 `ctx.platform_operator_id` 與 `ctx.support_grant_id`。"""
    if company_id is _UNSET:
        workspace = getattr(ctx, "workspace", None)
        company_id = workspace.id if workspace is not None else None
    if account_id is _UNSET:
        account = getattr(ctx, "account", None)
        account_id = account.id if account is not None else None
    if firm_id is _UNSET:
        firm_id = getattr(ctx, "firm_id", None)
    request = getattr(ctx, "request", None)
    ip, agent = (
        _client_of(request) if request is not None else ctx.db.info.get(_CLIENT_KEY, (None, None))
    )
    ctx.db.execute(
        insert(AuditLogRow.__table__).values(  # type: ignore[attr-defined]
            company_id=company_id,
            account_id=account_id,
            firm_id=firm_id,
            event=event,
            target_kind=target_kind,
            target_id=target_id,
            changes=_json_value(changes) if changes else None,
            ip=ip,
            user_agent=agent,
            at=ctx.now,
            actor_kind=getattr(ctx, "actor_kind", "account"),
            on_behalf_of_account_id=getattr(ctx, "on_behalf_of_account_id", None),
            api_key_id=getattr(ctx, "api_key_id", None),
            platform_operator_id=getattr(ctx, "platform_operator_id", None),
            support_grant_id=getattr(ctx, "support_grant_id", None),
        )
    )


def command(ctx: Any, action: str, result: str | None) -> None:
    """命令管線第 14 步：正式模式每個成功的命令寫入一筆。

    目標預設為 action 的前綴（`customer.update` → `customer`）與命令結果的 id；
    變動預設由 `track` 記下的資料列推得。handler 以 `note` 指定的值優先。"""
    if ctx.mode != "production":
        return
    db: Session = ctx.db
    noted: dict[str, Any] = db.info.pop(_NOTE_KEY, {})
    target_kind = noted.get("target_kind", action.split(".", 1)[0])
    target_id = noted["target_id"] if "target_id" in noted else _target_id(result)
    changes = noted["changes"] if "changes" in noted else _tracked_changes(db, target_id)
    record(ctx, noted.get("event", action), target_kind, target_id, changes)
