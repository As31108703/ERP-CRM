"""憑證保管庫（子專案 4 §5.3，子專案 5 沿用）：公司填入的第三方金鑰（綠界 HashKey／HashIV、
物流或賣場 API 金鑰…）。

- 資料表 `integration_credential` 只存密文與顯示用的末四碼；同一種類可以有多筆，以 `ref`
  區分（例如兩個 momo 賣場），沒有指定時是 `DEFAULT_REF`。`(company_id, kind, ref)` 唯一，
  資料列不能刪除，換金鑰就覆寫同一列（id 不變）。
- 加密走唯一的 `secretbox`（R-F14），用途 `CREDENTIAL_PURPOSE`，並綁定
  `[公司, 憑證 id, 種類, 識別]`（JSON 編碼）：把一列的密文搬到另一列（別家公司、別的種類
  或別的 ref）就解不開。
- 末四碼只在值至少 8 字時保留（最多露出一半）；寫入前去掉值的前後空白。
- 只在呼叫外部服務前的那一刻以 `load` 解密，值包在 `SecretStr`；畫面只用 `status`
  （是否已設定、末四碼、更新時間）。
- 錯誤訊息與稽核紀錄都不帶任何金鑰值；更新憑證的命令在稽核紀錄只記 `{"changed": true}`。
- 種類由使用方在匯入時以 `register_kind` 登記（欄位、顯示末四碼的欄位、欄位的白話名稱）。
"""

import json
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy import Column, DateTime
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Field, Session, SQLModel, select

from src.config.settings import Settings
from src.core.problem import Problem
from src.platform import audit, secretbox

CREDENTIAL_PURPOSE = b"integration-credentials/v1"
DEFAULT_REF = "default"
REF_MAX = 64
# 值至少這麼長才保留末四碼（最多露出一半）
LAST4_MIN_LENGTH = 8


class IntegrationCredentialRow(SQLModel, table=True):
    __tablename__ = "integration_credential"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    kind: str
    ref: str = DEFAULT_REF
    ciphertext: str
    last4: str | None = None
    key_version: int = 1
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_by: uuid.UUID | None = None


@dataclass(frozen=True)
class CredentialKind:
    fields: tuple[str, ...]
    display_field: str
    labels: dict[str, str]


@dataclass(frozen=True)
class CredentialStatus:
    configured: bool
    last4: str | None
    updated_at: datetime | None


_KINDS: dict[str, CredentialKind] = {}


def register_kind(
    kind: str, fields: tuple[str, ...], display_field: str, labels: dict[str, str]
) -> None:
    """登記一種憑證（使用方在匯入時呼叫）。同名重複登記時取代原本的設定。"""
    if not fields:
        raise ValueError(f"憑證種類 {kind} 沒有欄位")
    if display_field not in fields:
        raise ValueError(f"憑證種類 {kind} 的顯示欄位不在欄位清單中")
    missing = [f for f in fields if not labels.get(f)]
    if missing:
        raise ValueError(f"憑證種類 {kind} 缺少欄位名稱：{'、'.join(missing)}")
    _KINDS[kind] = CredentialKind(tuple(fields), display_field, dict(labels))


def _kind(kind: str) -> CredentialKind:
    spec = _KINDS.get(kind)
    if spec is None:
        raise RuntimeError(f"未登記的憑證種類：{kind}")
    return spec


def fields_of(kind: str) -> list[dict[str, str]]:
    """種類的欄位與白話名稱 `[{key, label}]`（畫面的輸入欄位；不含任何值）。"""
    spec = _kind(kind)
    return [{"key": name, "label": spec.labels[name]} for name in spec.fields]


def _check_ref(ref: str) -> None:
    """識別：1–64 字、不含控制字元（Unicode 類別 C*）。訊息不帶任何值。"""
    if (
        not isinstance(ref, str)
        or not 1 <= len(ref) <= REF_MAX
        or any(unicodedata.category(ch).startswith("C") for ch in ref)
    ):
        raise Problem(422, "credential_invalid", "憑證識別不正確")


def _bind(company_id: uuid.UUID, credential_id: uuid.UUID, kind: str, ref: str) -> str:
    """綁定字串：以 JSON 陣列編碼 `[公司, 憑證 id, 種類, 識別]`，任何欄位含分隔字元都不會
    與另一組值撞在一起。"""
    return json.dumps([str(company_id), str(credential_id), kind, ref], ensure_ascii=False)


secretbox.register_column(
    secretbox.EncryptedColumn(
        table="integration_credential",
        column="ciphertext",
        purpose=CREDENTIAL_PURPOSE,
        bind=lambda row: _bind(row["company_id"], row["id"], row["kind"], row["ref"]),
        key_version_column="key_version",
    )
)


def _find(
    db: Session, company_id: uuid.UUID, kind: str, ref: str, *, lock: bool = False
) -> IntegrationCredentialRow | None:
    stmt = select(IntegrationCredentialRow).where(
        IntegrationCredentialRow.company_id == company_id,
        IntegrationCredentialRow.kind == kind,
        IntegrationCredentialRow.ref == ref,
    )
    if lock:
        stmt = stmt.with_for_update()
    return db.exec(stmt).first()


def put(ctx: Any, kind: str, values: dict[str, str], *, ref: str = DEFAULT_REF) -> uuid.UUID:
    """寫入（或覆寫）公司的一筆憑證，回傳憑證 id。只在正式模式提供。

    缺欄位或空值 422 `credential_invalid`（「缺少 {欄位名稱}」）；識別不正確同樣 422；
    訊息都不帶任何值。稽核只記 `{"changed": true}`。"""
    if ctx.mode != "production" or ctx.settings.app.mode != "production":
        raise RuntimeError("憑證保管庫只在正式模式提供")
    spec = _kind(kind)
    _check_ref(ref)
    if not isinstance(values, dict) or any(key not in spec.fields for key in values):
        raise Problem(422, "credential_invalid", "憑證欄位不正確")
    # 去掉前後空白（貼上時常夾帶空白或換行，加值中心會以簽章錯誤拒絕）；只剩空白視為缺少
    cleaned: dict[str, str] = {}
    for name in spec.fields:
        value = values.get(name)
        value = value.strip() if isinstance(value, str) else ""
        if not value:
            raise Problem(422, "credential_invalid", f"缺少{spec.labels[name]}")
        cleaned[name] = value

    company = ctx.require_workspace()
    company_id = uuid.UUID(str(company.id))
    # 第一次寫入時兩個請求可能同時新增：以 ON CONFLICT DO NOTHING 佔位，後到的等先到的提交後
    # 直接沿用同一列（id 不變），不會撞唯一鍵而變成 500
    ctx.db.execute(
        pg_insert(IntegrationCredentialRow)
        .values(
            id=uuid.uuid4(),
            company_id=company_id,
            kind=kind,
            ref=ref,
            ciphertext="",
            key_version=ctx.settings.app.secret_key_version,
            updated_at=ctx.now,
        )
        .on_conflict_do_nothing(index_elements=["company_id", "kind", "ref"])
    )
    row = _find(ctx.db, company_id, kind, ref, lock=True)
    assert row is not None
    plaintext = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    row.ciphertext = secretbox.encrypt_bound(
        ctx.settings,
        CREDENTIAL_PURPOSE,
        plaintext,
        bind=_bind(company_id, row.id, kind, ref),
    )
    display = cleaned[spec.display_field]
    # 末四碼最多露出一半：少於 LAST4_MIN_LENGTH 字的值不留末四碼，畫面只顯示「已設定」
    row.last4 = display[-4:] if len(display) >= LAST4_MIN_LENGTH else None
    row.key_version = ctx.settings.app.secret_key_version
    row.updated_at = ctx.now
    account = getattr(ctx, "account", None)
    row.updated_by = account.id if account is not None else ctx.on_behalf_of_account_id
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(ctx, changes={"changed": True})
    return row.id


def load(
    db: Session,
    settings: Settings,
    company_id: uuid.UUID | str,
    kind: str,
    *,
    ref: str = DEFAULT_REF,
) -> dict[str, SecretStr]:
    """解開公司的一筆憑證（只在呼叫外部服務前使用）。

    沒有設定 409 `credential_missing`；解不開（金鑰換過、密文被搬到別列）409
    `credential_unreadable`。"""
    spec = _kind(kind)
    _check_ref(ref)
    cid = uuid.UUID(str(company_id))
    row = _find(db, cid, kind, ref)
    if row is None:
        raise Problem(409, "credential_missing", "尚未設定金鑰")
    data: Any = None
    try:
        raw = secretbox.decrypt_bound(
            settings, CREDENTIAL_PURPOSE, row.ciphertext, bind=_bind(cid, row.id, kind, ref)
        )
        data = json.loads(raw)
    except (secretbox.DecryptError, ValueError):
        data = None
    # 在 except 區塊外拋出：`__context__` 不會留下帶著解密內容的 JSON 錯誤
    if not isinstance(data, dict) or any(not isinstance(data.get(f), str) for f in spec.fields):
        raise Problem(409, "credential_unreadable", "金鑰無法解開，請重新輸入")
    return {name: SecretStr(data[name]) for name in spec.fields}


def status(
    db: Session, company_id: uuid.UUID | str, kind: str, *, ref: str = DEFAULT_REF
) -> CredentialStatus:
    """畫面用的狀態：是否已設定、末四碼、更新時間（不解密）。"""
    _kind(kind)
    _check_ref(ref)
    row = _find(db, uuid.UUID(str(company_id)), kind, ref)
    if row is None:
        return CredentialStatus(configured=False, last4=None, updated_at=None)
    return CredentialStatus(configured=True, last4=row.last4, updated_at=row.updated_at)


def statuses(db: Session, company_id: uuid.UUID | str) -> dict[tuple[str, str], CredentialStatus]:
    """公司所有憑證的狀態 `{(種類, 識別): 狀態}`（一次查詢；畫面列出多個帳號時用）。"""
    rows = db.exec(
        select(IntegrationCredentialRow).where(
            IntegrationCredentialRow.company_id == uuid.UUID(str(company_id))
        )
    )
    return {
        (row.kind, row.ref): CredentialStatus(
            configured=True, last4=row.last4, updated_at=row.updated_at
        )
        for row in rows
    }
