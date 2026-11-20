"""交易資料與供應商的命令和查詢（子專案 2 §5.3，藍圖 #19、#63）。

- 客戶與供應商的比對鍵是統一編號與 `code`（同集合內唯一）；銀行帳號只留數字，同一公司內
  同一帳號只能屬於一個往來對象。個人客戶沒有統一編號時，以 email、手機（只留數字）提示
  可能重複，只提示、不合併。
- 供應商是 crm 的正式模式專用集合 `suppliers`，與交易資料在同一交易建立；模擬模式沒有供應商。
- 稽核：地址與銀行帳戶是個資，只記「已變更」。
"""

import uuid
from typing import Any

from sqlalchemy import delete, or_, select
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.core.text import digits_only
from src.modules.company import tax_id as tax_ids
from src.modules.crm import personal, snapshot
from src.modules.crm import records as crm_records
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.common import master
from src.modules.erp.common.sequence import next_code
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import WarehouseRow
from src.modules.erp.parties.entity import BankAccountRow, ProfileRow
from src.modules.privacy import mask
from src.platform import audit
from src.platform.context import CommandContext

CODE_MAX = 40
TEXT_MAX = 200
BANK_ACCOUNTS_MAX = 20
ACCOUNT_DIGITS = (6, 16)
PREFIX = {"customers": "C", "suppliers": "S"}
# 收付款條件與白話名稱（`GET /erp/options` 的 `payment_terms`、搬遷範本的下拉選單都取自這裡）
PAYMENT_TERMS_LABELS: dict[str, str] = {"cash": "現結", "monthly": "月結"}
PAYMENT_TERMS = tuple(PAYMENT_TERMS_LABELS)

PROFILE_FIELDS = frozenset(
    {
        "code",
        "tax_id",
        "invoice_title",
        "billing_address",
        "shipping_address",
        "payment_terms",
        "terms_days",
        "price_includes_tax",
        "default_warehouse_id",
        "bank_accounts",
    }
)
PERSONAL = frozenset({"billing_address", "shipping_address"})
PROFILE_AUDIT = (
    "code",
    "tax_id",
    "invoice_title",
    "billing_address",
    "shipping_address",
    "payment_terms",
    "terms_days",
    "price_includes_tax",
    "default_warehouse_id",
)
SUPPLIER_FIELDS = frozenset({"name", "phone", "email", "notes", "profile"})
RECORD_KEYS = ("name", "phone", "email", "notes")

audit.register_table(ProfileRow.__tablename__, PROFILE_AUDIT, personal=PERSONAL)
audit.register_target("supplier", "供應商")
audit.register_target("customer_profile", "客戶交易資料")
# 客戶的統一編號已由另一家公司使用（例如訂閱帳單的客戶公司刪除後，統一編號被重新註冊）
TAX_ID_DETACHED = "customer_profile.tax_id_detached"
audit.register_event(TAX_ID_DETACHED, "customer_profile", "移除客戶的統一編號")


def profile_missing() -> Problem:
    return Problem(404, "profile_missing", "找不到這位往來對象的交易資料")


def _bank_invalid() -> Problem:
    return Problem(422, "bank_account_invalid", "銀行帳號要填 3 碼銀行代號與 6 至 16 碼數字帳號")


# --- 解析 -------------------------------------------------------------------------------


def _warehouse_ok(ctx: CommandContext, warehouse_id: uuid.UUID | None) -> None:
    if warehouse_id is None:
        return
    row = ctx.db.get(WarehouseRow, {"workspace_id": ctx.require_workspace().id, "id": warehouse_id})
    if row is None:
        raise Problem(404, "warehouse_missing", "找不到預設倉庫")
    if row.archived_at is not None:
        raise Problem(409, "record_archived", "這個倉庫已封存，不能設為預設倉庫")


def _taken(
    ctx: CommandContext, collection: str, column: str, value: str, exclude: uuid.UUID | None
) -> bool:
    stmt = select(ProfileRow.party_id).where(
        ProfileRow.company_id == ctx.require_workspace().id,
        ProfileRow.collection == collection,
        getattr(ProfileRow, column) == value,
    )
    return any(p != exclude for p in ctx.db.execute(stmt).scalars())


def parse_banks(raw: object) -> list[tuple[str, str]]:
    """`[{bank_code, account_no}]` → 正規化後的 `[(bank_code, account_no)]`（重複的只留一個）。"""
    ensure(
        isinstance(raw, list) and len(raw) <= BANK_ACCOUNTS_MAX,
        422,
        "bank_account_invalid",
        "銀行帳號格式不正確",
    )
    out: list[tuple[str, str]] = []
    for item in raw:  # type: ignore[union-attr]
        if (
            not isinstance(item, dict)
            or set(item) != {"bank_code", "account_no"}
            or not isinstance(item["bank_code"], str)
            or not isinstance(item["account_no"], str)
            or len(item["account_no"]) > 100
        ):
            raise _bank_invalid()
        bank = digits_only(item["bank_code"])
        account = digits_only(item["account_no"])
        if len(bank) != 3 or not ACCOUNT_DIGITS[0] <= len(account) <= ACCOUNT_DIGITS[1]:
            raise _bank_invalid()
        if (bank, account) not in out:
            out.append((bank, account))
    return out


def parse_profile(
    ctx: CommandContext, collection: str, body: dict[str, Any], party_id: uuid.UUID | None
) -> dict[str, Any]:
    """body 中有出現的交易資料欄位轉成資料列的值（`bank_accounts` 轉成正規化的清單）；
    編號、統一編號與銀行帳號的唯一性在這裡檢查。"""
    master.only_keys(body, PROFILE_FIELDS)
    out: dict[str, Any] = {}
    if body.get("code") not in (None, ""):
        code = master.text_value(body["code"], field="code", max_len=CODE_MAX, required=True)
        assert code is not None
        key = normalize_code(code)
        ensure(key != "", 422, "fields_invalid", "編號不正確")
        if _taken(ctx, collection, "code_key", key, party_id):
            raise Problem(409, "code_taken", "這個編號已經有人使用")
        out |= {"code": code, "code_key": key}
    elif "code" in body and party_id is not None:
        raise Problem(422, "fields_invalid", "編號不能清空", detail={"field": "code"})
    if "tax_id" in body:
        value = master.text_value(body["tax_id"], field="tax_id", max_len=20)
        if value is not None:
            tax_ids.validate(value)
            if _taken(ctx, collection, "tax_id", value, party_id):
                raise Problem(409, "tax_id_taken", "這個統一編號已經有人使用")
        out["tax_id"] = value
    for key in ("invoice_title", "billing_address", "shipping_address"):
        if key in body:
            out[key] = master.text_value(body[key], field=key, max_len=TEXT_MAX)
    if "payment_terms" in body:
        ensure(
            body["payment_terms"] in PAYMENT_TERMS, 422, "payment_terms_invalid", "付款方式不正確"
        )
        out["payment_terms"] = body["payment_terms"]
    if "terms_days" in body:
        out["terms_days"] = master.int_value(
            body["terms_days"], "terms_days", min_=0, max_=180, code="payment_terms_invalid"
        )
    if "price_includes_tax" in body:
        out["price_includes_tax"] = master.bool_value(
            body["price_includes_tax"], "price_includes_tax"
        )
    if "default_warehouse_id" in body:
        warehouse_id = master.id_value(body["default_warehouse_id"], "default_warehouse_id")
        _warehouse_ok(ctx, warehouse_id)
        out["default_warehouse_id"] = warehouse_id
    if "bank_accounts" in body:
        banks = parse_banks(body["bank_accounts"])
        _banks_free(ctx, banks, party_id)
        out["bank_accounts"] = banks
    return out


def _banks_free(
    ctx: CommandContext, banks: list[tuple[str, str]], party_id: uuid.UUID | None
) -> None:
    if not banks:
        return
    stmt = select(
        BankAccountRow.bank_code, BankAccountRow.account_no, BankAccountRow.party_id
    ).where(
        BankAccountRow.company_id == ctx.require_workspace().id,
        BankAccountRow.account_no.in_([a for _, a in banks]),
    )
    wanted = set(banks)
    for bank, account, owner in ctx.db.execute(stmt):
        if (bank, account) in wanted and owner != party_id:
            raise Problem(409, "bank_account_taken", "這個銀行帳號已經登記在另一個往來對象")


# --- 資料列 -----------------------------------------------------------------------------


def _company(ctx: CommandContext) -> uuid.UUID:
    return ctx.require_workspace().id


def find_profile(db: Session, company_id: uuid.UUID, party_id: uuid.UUID) -> ProfileRow | None:
    return db.get(ProfileRow, {"company_id": company_id, "party_id": party_id})


def banks_of(db: Session, company_id: uuid.UUID, party_id: uuid.UUID) -> list[tuple[str, str]]:
    stmt = (
        select(BankAccountRow.bank_code, BankAccountRow.account_no)
        .where(BankAccountRow.company_id == company_id, BankAccountRow.party_id == party_id)
        .order_by(BankAccountRow.bank_code, BankAccountRow.account_no)
    )
    return [(b, a) for b, a in db.execute(stmt)]


def _replace_banks(ctx: CommandContext, party_id: uuid.UUID, banks: list[tuple[str, str]]) -> None:
    ctx.db.flush()
    ctx.db.execute(
        delete(BankAccountRow)
        .where(BankAccountRow.company_id == _company(ctx), BankAccountRow.party_id == party_id)
        .execution_options(synchronize_session=False)
    )
    for bank, account in banks:
        ctx.db.add(
            BankAccountRow(
                company_id=_company(ctx), party_id=party_id, bank_code=bank, account_no=account
            )
        )
    ctx.db.flush()


def _auto_code(ctx: CommandContext, collection: str) -> tuple[str, str]:
    for _ in range(1000):
        code = next_code(ctx, PREFIX[collection])
        key = normalize_code(code)
        if not _taken(ctx, collection, "code_key", key, None):
            return code, key
    raise RuntimeError("往來對象編號流水號用盡")


def _check_terms(row: ProfileRow) -> None:
    ensure(
        row.payment_terms == "monthly" or row.terms_days == 0,
        422,
        "payment_terms_invalid",
        "現結不能設定帳期天數",
    )


def _insert_profile(ctx: CommandContext, party: CrmRecordRow, fields: dict[str, Any]) -> ProfileRow:
    values = {k: v for k, v in fields.items() if k != "bank_accounts"}
    if "code" not in values:
        values["code"], values["code_key"] = _auto_code(ctx, party.collection)
    row = ProfileRow(
        company_id=party.workspace_id,
        party_id=party.id,
        collection=party.collection,
        created_at=ctx.now,
        updated_at=ctx.now,
        **values,
    )
    _check_terms(row)
    ctx.db.add(row)
    ctx.db.flush()
    if fields.get("bank_accounts"):
        _replace_banks(ctx, party.id, fields["bank_accounts"])
    return row


def ensure_profile(ctx: CommandContext, party: CrmRecordRow) -> ProfileRow:
    """正式模式建立客戶時的掛鉤：同一個交易建立預設的交易資料（編號依流水號，現結）。
    已經有交易資料時原樣回傳。"""
    existing = find_profile(ctx.db, party.workspace_id, party.id)
    if existing is not None:
        return existing
    return _insert_profile(ctx, party, {})


crm_records.register_production_create_hook("customers", lambda ctx, row: ensure_profile(ctx, row))


def profile_out(ctx: CommandContext, row: ProfileRow) -> dict[str, Any]:
    return {
        "party_id": str(row.party_id),
        "collection": row.collection,
        "code": row.code,
        "tax_id": row.tax_id,
        "invoice_title": row.invoice_title,
        "billing_address": row.billing_address,
        "shipping_address": row.shipping_address,
        "payment_terms": row.payment_terms,
        "terms_days": row.terms_days,
        "price_includes_tax": row.price_includes_tax,
        "default_warehouse_id": (
            str(row.default_warehouse_id) if row.default_warehouse_id is not None else None
        ),
        "bank_accounts": [
            {"bank_code": b, "account_no": a}
            for b, a in banks_of(ctx.db, row.company_id, row.party_id)
        ],
        "row_version": row.row_version,
    }


# --- 稽核 -------------------------------------------------------------------------------


def _view(
    ctx: CommandContext, party: CrmRecordRow | None, profile: ProfileRow | None
) -> dict[str, Any]:
    """稽核比對用的欄位值：crm 紀錄與交易資料合併；銀行帳戶整份當成一個欄位。"""
    out: dict[str, Any] = {}
    if party is not None:
        out |= {k: getattr(party, k) for k in (*RECORD_KEYS, "archived_at")}
    if profile is not None:
        out |= {k: getattr(profile, k) for k in PROFILE_AUDIT}
        out["bank_accounts"] = [
            f"{b}-{a}" for b, a in banks_of(ctx.db, profile.company_id, profile.party_id)
        ]
    return out


def _note(
    ctx: CommandContext, before: dict[str, Any], party: CrmRecordRow | None, profile: ProfileRow
) -> None:
    personal_keys = personal.PERSONAL_FIELDS | PERSONAL | {"bank_accounts"}
    after = _view(ctx, party, profile)
    audit.note(ctx, changes=audit.diff(before, after, frozenset(personal_keys)))


# --- 客戶交易資料 -----------------------------------------------------------------------


def update_customer_profile(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`customer_profile.update`：紀錄版本是交易資料的 `row_version`；沒有交易資料 404。"""
    customer = crm_records.find_record(ctx, "customers", rid)
    ensure(customer.archived_at is None, 409, "record_archived", "這筆資料已封存")
    # 每個客戶都有交易資料（建立時與 migration 補建）；沒有就是資料不一致，不在這裡補建
    profile = ctx.db.get(
        ProfileRow,
        {"company_id": customer.workspace_id, "party_id": customer.id},
        with_for_update=True,
        populate_existing=True,
    )
    if profile is None:
        raise profile_missing()
    if profile.row_version != version:
        raise master.stale(profile.row_version)
    # 業務、倉管看到的是遮罩值（子專案 6 Task 20）：原樣存回時不改
    body = mask.keep_unmasked(body, ProfileRow.__tablename__, profile)
    fields = parse_profile(ctx, "customers", body, customer.id)
    before = _view(ctx, None, profile)
    banks = fields.pop("bank_accounts", None)
    for key, value in fields.items():
        setattr(profile, key, value)
    _check_terms(profile)
    profile.row_version += 1
    profile.updated_at = ctx.now
    ctx.db.add(profile)
    ctx.db.flush()
    if banks is not None:
        _replace_banks(ctx, customer.id, banks)
    _note(ctx, before, None, profile)
    return str(customer.id)


def detach_tax_id(ctx: CommandContext, party_id: uuid.UUID, reason: str) -> bool:
    """清掉這位客戶交易資料的統一編號（統一編號改由另一家公司使用；封存的客戶也可以），版本加 1，
    並寫一筆公司稽核（`customer_profile.tax_id_detached`，記原本的統一編號與原因），會計看得到
    客戶為什麼沒有統一編號了。已經沒有統一編號時不改，回傳 False。"""
    profile = ctx.db.get(
        ProfileRow,
        {"company_id": _company(ctx), "party_id": party_id},
        with_for_update=True,
        populate_existing=True,
    )
    if profile is None or profile.tax_id is None:
        return False
    before = profile.tax_id
    profile.tax_id = None
    profile.row_version += 1
    profile.updated_at = ctx.now
    ctx.db.add(profile)
    ctx.db.flush()
    changes = {"tax_id": {"from": before, "to": None}, "reason": reason}
    audit.record(ctx, TAX_ID_DETACHED, "customer_profile", str(party_id), changes)
    return True


def read_customer_profile(ctx: CommandContext, customer_id: str) -> dict[str, Any]:
    customer = crm_records.find_record(ctx, "customers", customer_id)
    profile = find_profile(ctx.db, customer.workspace_id, customer.id)
    if profile is None:
        raise profile_missing()
    return mask.mask_personal(ctx, ProfileRow.__tablename__, profile_out(ctx, profile))


# --- 可能重複 ---------------------------------------------------------------------------


def contact_keys(email: str | None, phone: str | None) -> tuple[str, str]:
    """「可能重複」比對用的鍵：email 去除空白並 `casefold`、手機只留數字（沒填為空字串）。
    `possible_duplicates` 與搬遷預檢的整批比對共用，「對得上」的定義完全相同。"""
    return (email.strip().casefold() if email else "", digits_only(phone) if phone else "")


def possible_duplicates(
    db: Session,
    company_id: uuid.UUID,
    collection: str,
    *,
    email: str | None,
    phone: str | None,
) -> list[uuid.UUID]:
    """email 去除空白並 `casefold` 後相同、手機只留數字後相同的往來對象（含已封存）。
    只提示可能重複，不合併。"""
    want_email, want_phone = contact_keys(email, phone)
    if not want_email and not want_phone:
        return []
    stmt = (
        select(CrmRecordRow.id, CrmRecordRow.email, CrmRecordRow.phone)
        .where(CrmRecordRow.workspace_id == company_id, CrmRecordRow.collection == collection)
        .where(or_(CrmRecordRow.email.is_not(None), CrmRecordRow.phone.is_not(None)))
        .order_by(CrmRecordRow.seq)
    )
    out: list[uuid.UUID] = []
    for record_id, row_email, row_phone in db.execute(stmt):
        row_email_key, row_phone_key = contact_keys(row_email, row_phone)
        if (want_email and row_email_key == want_email) or (
            want_phone and row_phone_key == want_phone
        ):
            out.append(record_id)
    return out


# --- 供應商與客戶的建立、修改（客戶的建立與修改是服務層函式，搬遷用） ------------------------

NAME_REQUIRED = {"suppliers": "請填供應商名稱", "customers": "請填客戶名稱"}


def _record_payload(body: dict[str, Any], *, creating: bool, collection: str) -> dict[str, Any]:
    out = {k: body[k] for k in RECORD_KEYS if k in body}
    name = out.get("name")
    if creating or "name" in out:
        ensure(
            isinstance(name, str) and name.strip() != "",
            422,
            "name_required",
            NAME_REQUIRED[collection],
        )
        out["name"] = name.strip()  # type: ignore[union-attr]
    return out


def _profile_body(body: dict[str, Any]) -> dict[str, Any]:
    profile = body.get("profile", {})
    ensure(isinstance(profile, dict), 422, "fields_invalid", "欄位不符")
    return profile


def create_supplier(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    master.only_keys(body, SUPPLIER_FIELDS)
    payload = _record_payload(body, creating=True, collection="suppliers")
    fields = parse_profile(ctx, "suppliers", _profile_body(body), None)
    party = crm_records.create_production_record(ctx, "suppliers", payload)
    profile = _insert_profile(ctx, party, fields)
    _note(ctx, {}, party, profile)
    return str(party.id)


def create_customer(ctx: CommandContext, body: dict[str, Any], *_: Any) -> str:
    """`{name, phone, email, notes, profile: {code, tax_id, …}}`：與 `create_supplier` 相同的形狀。
    crm 客戶紀錄與交易資料在同一個交易建立（交易資料帶 `profile.code`，沒填時依流水號），
    所以每一位客戶一定有交易資料；不經過建立掛鉤（掛鉤只會建立預設的交易資料）。
    只在正式模式使用（搬遷匯入）。"""
    if ctx.mode != "production":
        raise ValueError("客戶的交易資料只在正式模式存在")
    master.only_keys(body, SUPPLIER_FIELDS)
    payload = _record_payload(body, creating=True, collection="customers")
    fields = parse_profile(ctx, "customers", _profile_body(body), None)
    party = crm_records.new_record(ctx, "customers", payload)
    profile = _insert_profile(ctx, party, fields)
    _note(ctx, {}, party, profile)
    return str(party.id)


def _update_party(
    ctx: CommandContext, collection: str, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    assert version is not None
    master.only_keys(body, SUPPLIER_FIELDS)
    party = crm_records.find_record(ctx, collection, rid, expect_version=version)
    ensure(party.archived_at is None, 409, "record_archived", "這筆資料已封存")
    payload = _record_payload(body, creating=False, collection=collection)
    profile = find_profile(ctx.db, party.workspace_id, party.id)
    if profile is None:
        raise profile_missing()
    fields = parse_profile(ctx, collection, _profile_body(body), party.id)
    before = _view(ctx, party, profile)
    crm_records.generic_update(
        ctx, collection, {**payload, "id": str(party.id)}, record_version=str(version)
    )
    banks = fields.pop("bank_accounts", None)
    if fields or banks is not None:
        for key, value in fields.items():
            setattr(profile, key, value)
        _check_terms(profile)
        profile.row_version += 1
        profile.updated_at = ctx.now
        ctx.db.add(profile)
        ctx.db.flush()
        if banks is not None:
            _replace_banks(ctx, party.id, banks)
    _note(ctx, before, party, profile)
    return str(party.id)


def update_supplier(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """`supplier.update`：紀錄版本是 crm 紀錄的 `row_version`；只改交易資料時也會加 1。"""
    return _update_party(ctx, "suppliers", body, rid, version)


def update_customer(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    """與 `update_supplier` 相同的形狀與版本規則（crm 紀錄的 `row_version`），給搬遷的
    「用檔案內容更新」；沒有交易資料 404 `profile_missing`（不在這裡補建）。"""
    return _update_party(ctx, "customers", body, rid, version)


def _set_archived(
    ctx: CommandContext,
    body: dict[str, Any],
    rid: str | None,
    version: int | None,
    *,
    archived: bool,
) -> str:
    party = crm_records.find_record(ctx, "suppliers", rid)
    return crm_records.set_archived(
        ctx,
        "suppliers",
        {**body, "id": str(party.id)},
        archived=archived,
        record_version=str(version),
    )


def archive_supplier(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    return _set_archived(ctx, body, rid, version, archived=True)


def restore_supplier(
    ctx: CommandContext, body: dict[str, Any], rid: str | None, version: int | None
) -> str:
    master.only_keys(body, frozenset())
    return _set_archived(ctx, body, rid, version, archived=False)


def supplier_out(
    ctx: CommandContext, row: CrmRecordRow, profile: ProfileRow | None
) -> dict[str, Any]:
    return {
        **snapshot.record_out(row),
        "archived_at": clock.iso(row.archived_at) if row.archived_at is not None else None,
        "row_version": row.row_version,
        "profile": profile_out(ctx, profile) if profile is not None else None,
    }


def read_supplier(ctx: CommandContext, supplier_id: str) -> dict[str, Any]:
    row = crm_records.find_record(ctx, "suppliers", supplier_id)
    return supplier_out(ctx, row, find_profile(ctx.db, row.workspace_id, row.id))


def list_parties(
    ctx: CommandContext,
    collection: str,
    *,
    q: str | None,
    include_archived: bool,
    cursor: str | None,
    limit: str | None,
) -> dict[str, Any]:
    """供應商或客戶清單（含交易資料），給單據的對象選擇器搜尋用。

    `q`：先以 casefold 正規化（通用機械規則），再以不分大小寫的「包含」比對名稱、交易資料的
    編號與統一編號；`limit` 1–200（預設 50），依建立順序以 `cursor` 翻頁。"""
    from src.modules.erp.common.routes import _limit

    company_id = _company(ctx)
    n = _limit(limit)
    stmt = (
        select(CrmRecordRow, ProfileRow)
        .outerjoin(
            ProfileRow,
            (ProfileRow.company_id == CrmRecordRow.workspace_id)
            & (ProfileRow.party_id == CrmRecordRow.id),
        )
        .where(CrmRecordRow.workspace_id == company_id, CrmRecordRow.collection == collection)
    )
    if not include_archived:
        stmt = stmt.where(CrmRecordRow.archived_at.is_(None))
    if (text_q := master.query_text(q)) is not None:
        pattern = f"%{master.escape_like(text_q.casefold())}%"
        stmt = stmt.where(
            or_(
                CrmRecordRow.name.ilike(pattern, escape="\\"),
                ProfileRow.code.ilike(pattern, escape="\\"),
                ProfileRow.tax_id.ilike(pattern, escape="\\"),
            )
        )
    if (after := master.cursor_value(cursor)) is not None:
        stmt = stmt.where(CrmRecordRow.seq > after)
    pairs = list(ctx.db.execute(stmt.order_by(CrmRecordRow.seq).limit(n + 1)).all())
    more = len(pairs) > n
    pairs = pairs[:n]
    items = [supplier_out(ctx, r, p) for r, p in pairs]
    if collection == "customers":
        items = [masked_customer(ctx, item, r) for item, (r, _p) in zip(items, pairs, strict=True)]
    return {"items": items, "next_cursor": str(pairs[-1][0].seq) if more and pairs else None}


CUSTOMER_EXPORT_HEADER = ["編號", "名稱", "統一編號", "電話", "Email", "發票地址", "送貨地址"]


def customer_export_rows(ctx: CommandContext, limit: int) -> tuple[list[str], list[list[Any]]]:
    """客戶清單匯出的列（依建立順序，未封存的客戶），與畫面清單相同的遮罩。"""
    stmt = (
        select(CrmRecordRow, ProfileRow)
        .outerjoin(
            ProfileRow,
            (ProfileRow.company_id == CrmRecordRow.workspace_id)
            & (ProfileRow.party_id == CrmRecordRow.id),
        )
        .where(
            CrmRecordRow.workspace_id == _company(ctx),
            CrmRecordRow.collection == "customers",
            CrmRecordRow.archived_at.is_(None),
        )
        .order_by(CrmRecordRow.seq)
        .limit(limit)
    )
    rows = []
    for record, profile in ctx.db.execute(stmt).all():
        item = masked_customer(ctx, supplier_out(ctx, record, profile), record)
        prof = item.get("profile") or {}
        rows.append(
            [
                prof.get("code"),
                item.get("name"),
                prof.get("tax_id"),
                item.get("phone"),
                item.get("email"),
                prof.get("billing_address"),
                prof.get("shipping_address"),
            ]
        )
    return CUSTOMER_EXPORT_HEADER, rows


def masked_customer(ctx: CommandContext, item: dict[str, Any], row: CrmRecordRow) -> dict[str, Any]:
    """客戶（含交易資料）的遮罩顯示（業務、倉管）：電話、地址依個資宣告遮罩（子專案 6 Task 20）。"""
    mask.mask_personal(ctx, CrmRecordRow.__tablename__, item, row)
    if isinstance(item.get("profile"), dict):
        mask.mask_personal(ctx, ProfileRow.__tablename__, item["profile"])
    return item


def list_suppliers(ctx: CommandContext, **kw: Any) -> dict[str, Any]:
    return list_parties(ctx, "suppliers", **kw)


def list_customers(ctx: CommandContext, **kw: Any) -> dict[str, Any]:
    return list_parties(ctx, "customers", **kw)
