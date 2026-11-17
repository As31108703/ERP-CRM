"""原始憑證附件（發票、收據的照片或 PDF）。

- 上傳 `attachment.upload {file_name, content_base64}`：只接受 PDF、JPG、PNG，**以檔頭位元組判斷**
  （不看副檔名，其他 422 `payload_invalid`），單檔 10 MB（413 `file_too_large`）。檔案存在
  `{storage_dir}/attachments/{company_id}/{sha256[:2]}/{sha256}`，資料庫只記雜湊、檔名、類型、大小與
  路徑（`acc_attachment`）；同一家公司同一個內容只存一份，重複上傳回傳既有的 id。上傳的帳號記在
  `acc_attachment_holder`：上傳證明他手上有這個檔案，所以重複上傳拿到的既有 id 他一定讀得到、
  掛得上自己的單據（M-5）。檔案內容不寫進日誌、稽核紀錄或錯誤訊息。
- 連結 `attachment.link {owner_kind, owner_id, attachment_id}`（`acc_attachment_link`）：擁有者是
  `voucher`、`expense`、`receipt`、`payment`、`bad_debt`；每種擁有者以 `register_owner` 登記
  （怎麼找到這張單據、誰能看、誰能附加；登記在 `archive.owners`），這個模組不 import 那些單據。
- 讀取 `read_file`：要上傳過這個內容（並有上傳的權限 `expense:write`），或看得到掛著它的其中
  一張單據（例如費用單：沒有 `accounting:read` 時只看得到自己建立的，Ruling FINAL-I2-expense）。
  讀不到的附件與別家公司的附件一樣 404 `record_missing`（不透露有沒有這個附件）。
- 單據輸出的 `attachments: [{id, file_name, mime}]`：`of_owner`。
"""

import base64
import binascii
import hashlib
import os
import re
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import BigInteger, Column, delete, select
from sqlmodel import Field, Session, SQLModel

from src.core.problem import Problem
from src.modules.erp.common import docs, master
from src.platform import audit, permissions
from src.platform.context import CommandContext

MAX_BYTES = 10 * 1024 * 1024
MAX_MB = MAX_BYTES // (1024 * 1024)
# base64 會把內容放大 4/3 倍：超過這個長度的字串解開後一定超過上限，不必解碼
_MAX_BASE64 = (MAX_BYTES + 2) // 3 * 4
FILE_NAME_MAX = 200
UPLOAD_PERMISSION = "expense:write"

# 檔頭位元組 → 類型（法規之外的檔案格式規則：PDF、JPEG、PNG 的檔頭）
PDF = "application/pdf"
JPEG = "image/jpeg"
PNG = "image/png"
_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", PDF),
    (b"\xff\xd8\xff", JPEG),
    (b"\x89PNG\r\n\x1a\n", PNG),
)

OWNER_KINDS = ("voucher", "expense", "receipt", "payment", "bad_debt")


class AttachmentRow(SQLModel, table=True):
    __tablename__ = "acc_attachment"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    sha256: str
    file_name: str
    mime: str
    size: int = Field(sa_column=Column(BigInteger, nullable=False))
    path: str
    created_by: uuid.UUID | None = None
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


class AttachmentHolderRow(SQLModel, table=True):
    """上傳過這個附件內容的帳號（見模組說明）。"""

    __tablename__ = "acc_attachment_holder"

    company_id: uuid.UUID = Field(primary_key=True)
    attachment_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


class AttachmentLinkRow(SQLModel, table=True):
    __tablename__ = "acc_attachment_link"

    company_id: uuid.UUID = Field(primary_key=True)
    owner_kind: str = Field(primary_key=True)
    owner_id: uuid.UUID = Field(primary_key=True)
    attachment_id: uuid.UUID = Field(primary_key=True)
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


# 稽核紀錄只記檔名、類型與大小，不記內容
audit.register_target("attachment", "憑證附件")
audit.register_table("acc_attachment", ("sha256", "file_name", "mime", "size"))


# --- 擁有者登記 -------------------------------------------------------------------------------


@dataclass(frozen=True)
class OwnerSpec:
    """附件可以掛上的單據種類。

    - `load(ctx, owner_id)`：這家公司的那張單據（找不到時 None）；
    - `readable(ctx, row)`：目前身分能不能看這張單據（看得到才能讀它的附件）；
    - `writable(ctx, row)`：除了 `expense:write` 之外，附加到這張單據還需要的權限（例如傳票要
      `accounting:write`）。"""

    kind: str
    noun: str
    load: Callable[[CommandContext, uuid.UUID], Any | None]
    readable: Callable[[CommandContext, Any], bool]
    writable: Callable[[CommandContext, Any], bool]


_OWNERS: dict[str, OwnerSpec] = {}


def register_owner(spec: OwnerSpec) -> None:
    if spec.kind not in OWNER_KINDS:
        raise ValueError(f"附件的擁有者種類 {spec.kind} 不在資料表允許的種類內")
    _OWNERS[spec.kind] = spec


def has_all(*names: str) -> Callable[[CommandContext, Any], bool]:
    """擁有這些權限（全部）時成立；給 `OwnerSpec.readable`／`writable` 用。"""

    def check(ctx: CommandContext, _row: Any) -> bool:
        return all(permissions.has(ctx.roles, n) for n in names)

    return check


# --- 錯誤 -------------------------------------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _too_large() -> Problem:
    return Problem(
        413, "file_too_large", f"檔案太大，單一檔案最多 {MAX_MB} MB；請把照片縮小或分開上傳"
    )


def attachment_missing() -> Problem:
    return Problem(404, "record_missing", "找不到這個附件，可能已被刪除或不屬於這家公司")


def _owner_missing(noun: str) -> Problem:
    return Problem(404, "record_missing", f"找不到這張{noun}，可能已被刪除或不屬於這家公司")


def _denied() -> Problem:
    return Problem(403, "permission_denied", "您的角色沒有這項操作的權限")


# --- 檔案 -------------------------------------------------------------------------------------


def file_name(value: object) -> str:
    """只取最後一段（去掉路徑），去頭尾空白，1–200 字、沒有控制字元。"""
    if not isinstance(value, str):
        raise _invalid("請提供檔名")
    name = re.split(r"[\\/]", value)[-1].strip()
    if not name or len(name) > FILE_NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise _invalid(f"檔名不正確（{FILE_NAME_MAX} 字以內，不能有特殊控制字元）")
    return name


def decode(value: object) -> bytes:
    if not isinstance(value, str) or not value:
        raise _invalid("請選擇要上傳的檔案")
    if len(value) > _MAX_BASE64:
        raise _too_large()
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise _invalid("檔案內容的格式不正確，請重新選擇檔案") from None
    if len(data) > MAX_BYTES:
        raise _too_large()
    if not data:
        raise _invalid("檔案是空的，請重新選擇檔案")
    return data


def sniff(data: bytes) -> str:
    """以檔頭位元組判斷類型；不是 PDF、JPG、PNG 時 422。"""
    for signature, mime in _SIGNATURES:
        if data.startswith(signature):
            return mime
    raise _invalid("只能上傳 PDF、JPG 或 PNG 檔（系統依檔案內容判斷，不看副檔名）")


def _storage_root(ctx: CommandContext) -> Path:
    return Path(ctx.settings.app.storage_dir)


def relative_path(company_id: uuid.UUID, digest: str) -> str:
    return f"attachments/{company_id}/{digest[:2]}/{digest}"


def _write(root: Path, rel: str, data: bytes) -> None:
    """寫到同一個目錄的暫存檔再改名，讀的人不會看到寫一半的檔案。"""
    target = root / rel
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".upload-")
    except OSError:
        raise Problem(
            503,
            "storage_unavailable",
            "附件的存放空間沒辦法寫入，請系統管理員確認 APP__STORAGE_DIR 的目錄存在而且可以寫入",
        ) from None
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# --- 命令 -------------------------------------------------------------------------------------

UPLOAD_KEYS = frozenset({"file_name", "content_base64"})
LINK_KEYS = frozenset({"owner_kind", "owner_id", "attachment_id"})


def upload(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    master.require_module(ctx, "accounting")
    if not set(body) <= UPLOAD_KEYS:
        raise _invalid("欄位不正確")
    name = file_name(body.get("file_name"))
    data = decode(body.get("content_base64"))
    mime = sniff(data)
    company_id = ctx.require_workspace().id
    digest = hashlib.sha256(data).hexdigest()
    rel = relative_path(company_id, digest)
    root = _storage_root(ctx)
    existing = ctx.db.execute(
        select(AttachmentRow).where(
            AttachmentRow.company_id == company_id, AttachmentRow.sha256 == digest
        )
    ).scalar_one_or_none()
    if existing is not None:
        # 同一個內容已經上傳過：回傳既有的 id（檔案不見了就補寫回去），並記下這個人也有這個檔案
        if not (root / existing.path).is_file():
            _write(root, existing.path, data)
        _hold(ctx, existing.id)
        return str(existing.id)
    _write(root, rel, data)
    row = AttachmentRow(
        company_id=company_id,
        id=uuid.uuid4(),
        sha256=digest,
        file_name=name,
        mime=mime,
        size=len(data),
        path=rel,
        created_by=docs.account_id(ctx),
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    _hold(ctx, row.id)
    return str(row.id)


def _hold(ctx: CommandContext, attachment_id: uuid.UUID) -> None:
    account = docs.account_id(ctx)
    if account is None:
        return
    key = {
        "company_id": ctx.require_workspace().id,
        "attachment_id": attachment_id,
        "account_id": account,
    }
    if ctx.db.get(AttachmentHolderRow, key) is None:
        ctx.db.add(AttachmentHolderRow(**key, created_at=ctx.now))
        ctx.db.flush()


def get(ctx: CommandContext, attachment_id: object) -> AttachmentRow:
    """這家公司的附件；格式不對、不存在或屬於別家公司一律 404。"""
    try:
        key = uuid.UUID(str(attachment_id))
    except ValueError:
        raise attachment_missing() from None
    company_id = ctx.require_workspace().id
    row = ctx.db.get(AttachmentRow, {"company_id": company_id, "id": key})
    if row is None:
        raise attachment_missing()
    return row


def _owner(ctx: CommandContext, kind: object, raw_id: object) -> tuple[OwnerSpec, Any]:
    spec = _OWNERS.get(kind) if isinstance(kind, str) else None
    if spec is None:
        raise _invalid("要附加到哪一種單據不正確")
    owner_id = master.id_value(raw_id, "owner_id", code="payload_invalid")
    if owner_id is None:
        raise _invalid("請指定要附加到哪一張單據")
    row = spec.load(ctx, owner_id)
    if row is None:
        raise _owner_missing(spec.noun)
    return spec, row


def _link_row(
    ctx: CommandContext, kind: str, owner_id: uuid.UUID, attachment_id: uuid.UUID
) -> None:
    company_id = ctx.require_workspace().id
    key = {
        "company_id": company_id,
        "owner_kind": kind,
        "owner_id": owner_id,
        "attachment_id": attachment_id,
    }
    if ctx.db.get(AttachmentLinkRow, key) is None:
        ctx.db.add(AttachmentLinkRow(**key, created_at=ctx.now))
        ctx.db.flush()


def link(
    ctx: CommandContext, body: dict[str, Any], _rid: str | None = None, _v: int | None = None
) -> str:
    """`attachment.link`：已經掛上的再掛一次不重複（回傳附件 id）。"""
    master.require_module(ctx, "accounting")
    if set(body) != LINK_KEYS:
        raise _invalid("欄位不正確")
    attachment = readable(ctx, body.get("attachment_id"))
    spec, owner = _owner(ctx, body.get("owner_kind"), body.get("owner_id"))
    if not spec.readable(ctx, owner):
        raise _owner_missing(spec.noun)
    if not spec.writable(ctx, owner):
        raise _denied()
    _link_row(ctx, spec.kind, owner.id, attachment.id)
    return str(attachment.id)


def parse_ids(raw: object) -> list[uuid.UUID]:
    """單據 body 的 `attachment_ids`（可省略或 null 表示沒有）；重複的只算一次。"""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        raise _invalid("附件的格式不正確（最多 50 個）")
    out: list[uuid.UUID] = []
    for value in raw:
        parsed = master.id_value(value, "attachment_ids", code="payload_invalid")
        if parsed is None:
            raise _invalid("附件的格式不正確")
        if parsed not in out:
            out.append(parsed)
    return out


def require_all(ctx: CommandContext, ids: list[uuid.UUID]) -> None:
    """每個附件都要是這家公司的、而且目前身分讀得到（否則一律 404，不透露有沒有這個附件；拿到
    別人單據上的附件 id，也不能掛到自己的單據上再讀出來）。"""
    for attachment_id in ids:
        readable(ctx, attachment_id)


def link_many(ctx: CommandContext, kind: str, owner_id: uuid.UUID, ids: list[uuid.UUID]) -> None:
    """單據自己的命令（例如建立費用、沖銷呆帳）一併附加附件；權限由那個命令負責。"""
    require_all(ctx, ids)
    for attachment_id in ids:
        _link_row(ctx, kind, owner_id, attachment_id)


def replace_links(
    ctx: CommandContext, kind: str, owner_id: uuid.UUID, ids: list[uuid.UUID]
) -> None:
    """整份取代單據的附件（修改草稿時）。"""
    require_all(ctx, ids)
    company_id = ctx.require_workspace().id
    ctx.db.execute(
        delete(AttachmentLinkRow)
        .where(
            AttachmentLinkRow.company_id == company_id,  # type: ignore[arg-type]
            AttachmentLinkRow.owner_kind == kind,  # type: ignore[arg-type]
            AttachmentLinkRow.owner_id == owner_id,  # type: ignore[arg-type]
        )
        .execution_options(synchronize_session=False)
    )
    ctx.db.flush()
    for attachment_id in ids:
        _link_row(ctx, kind, owner_id, attachment_id)


# --- 讀取 -------------------------------------------------------------------------------------


def of_owner(
    db: Session, company_id: uuid.UUID, kind: str, owner_id: uuid.UUID
) -> list[dict[str, str]]:
    """單據的附件 `[{id, file_name, mime}]`，依附加的先後。"""
    stmt = (
        select(AttachmentRow, AttachmentLinkRow.created_at)
        .join(
            AttachmentLinkRow,
            (AttachmentLinkRow.company_id == AttachmentRow.company_id)  # type: ignore[arg-type]
            & (AttachmentLinkRow.attachment_id == AttachmentRow.id),
        )
        .where(
            AttachmentLinkRow.company_id == company_id,
            AttachmentLinkRow.owner_kind == kind,
            AttachmentLinkRow.owner_id == owner_id,
        )
        .order_by(AttachmentLinkRow.created_at, AttachmentRow.file_name, AttachmentRow.id)
    )
    return [
        {"id": str(row.id), "file_name": row.file_name, "mime": row.mime}
        for row, _at in db.execute(stmt).all()
    ]


def _holds(ctx: CommandContext, attachment: AttachmentRow) -> bool:
    account = docs.account_id(ctx)
    if account is None or not permissions.has(ctx.roles, UPLOAD_PERMISSION):
        return False
    key = {
        "company_id": attachment.company_id,
        "attachment_id": attachment.id,
        "account_id": account,
    }
    return ctx.db.get(AttachmentHolderRow, key) is not None


def ids_of_owner(db: Session, company_id: uuid.UUID, kind: str, owner_id: uuid.UUID) -> list[str]:
    return [a["id"] for a in of_owner(db, company_id, kind, owner_id)]


def _may_read(ctx: CommandContext, attachment: AttachmentRow) -> bool:
    """上傳過這個內容，或看得到掛著它的其中一張單據。"""
    if _holds(ctx, attachment):
        return True
    links = list(
        ctx.db.execute(
            select(AttachmentLinkRow).where(
                AttachmentLinkRow.company_id == attachment.company_id,
                AttachmentLinkRow.attachment_id == attachment.id,
            )
        ).scalars()
    )
    for row in links:
        spec = _OWNERS.get(row.owner_kind)
        if spec is None:
            continue
        owner = spec.load(ctx, row.owner_id)
        if owner is not None and spec.readable(ctx, owner):
            return True
    return False


def readable(ctx: CommandContext, attachment_id: object) -> AttachmentRow:
    """目前身分讀得到的這家公司附件；讀不到與不存在一樣 404 `record_missing`。"""
    row = get(ctx, attachment_id)
    if not _may_read(ctx, row):
        raise attachment_missing()
    return row


def read_file(ctx: CommandContext, attachment_id: str) -> tuple[AttachmentRow, bytes]:
    master.require_module(ctx, "accounting")
    row = readable(ctx, attachment_id)
    path = _storage_root(ctx) / row.path
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise Problem(
            404, "file_missing", "附件的檔案不見了（可能是存放空間被清掉），請重新上傳"
        ) from None
    return row, data
