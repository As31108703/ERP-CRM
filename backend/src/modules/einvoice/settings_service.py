"""電子發票設定精靈的後端（細部設計 §5.3、§5.4；Task 8）：賣方資料與預設值、加值中心金鑰、
連線測試、啟用、暫停與恢復。試開在 `trial`，累積待送在 `backlog`。

設定狀態 `not_configured` → `testing`（測試金鑰存好）→ `live`（啟用）；`live` ↔ `suspended`
（暫停與恢復）。

- `settings_out`：設定、金鑰狀態（只有是否已設定、末四碼與更新時間）、試開摘要與精靈七步的
  完成狀態。只有 `einvoice:read` 的角色只看得到狀態、旗標與精靈進度：特店編號、金鑰狀態、
  負責人、電話與每張試開發票要 `einvoice:manage`（裁定 T8-c2，`MANAGE_ONLY`）。七步（`STEP_KEYS`）：
  - `seller`：賣方名稱、地址、負責人、電話都有值；
  - `apply_tracks`、`contract`：使用者在精靈勾選「已向國稅局申請」「已與綠界簽約」
    （`wizard_acks`，系統無法代辦也無法查證）；
  - `credentials`：測試環境的特店編號與金鑰已設定，而且測試連線成功過；
  - `tracks`：本期已有能開立的字軌（`einvoice_track`，Task 9 同步；`entity.track_usable`：只算使用中
    的，大平台已授權但還沒在加值中心設定或啟用的不算）；
  - `trial`：至少有一張已作廢的 B2C 試開發票與一張已作廢的 B2B 試開發票（§5.4「開一張 B2C 與一張
    B2B，再作廢」）；作廢不了的舊試開（例如換過測試特店）不擋啟用，`all_voided` 只當畫面提示；
  - `live`：已啟用。
- `update`：修改賣方資料、預設值、`auto_issue`、`wizard_acks`（`If-Match-Record`）。格式不對
  422 `payload_invalid`，訊息不帶輸入值。`auto_issue` 由 false 改成 true 時，因關閉自動開立而
  暫停（`paused`）的發票依新設定排入送出。稽核記下改了哪些欄位；負責人與電話是個資，只記
  「已變更」。
- `put_credentials`：特店編號存在設定列，HashKey 與 HashIV 存進憑證保管庫；換了金鑰，該環境的
  連線測試結果清掉（要再測一次）。測試金鑰存好且狀態是 `not_configured` → `testing`。稽核只記
  `{"changed": true}`。
- `prepare_connection`／`record_connection`：連線測試以 `list_tracks(本期)` 探測。呼叫加值中心在
  取得公司寫入鎖之前（命令管線的 `before_lock`，用自己的唯讀交易讀設定與金鑰，呼叫期間不占
  資料庫連線）；失敗 502 `provider_error`，訊息是轉接器的白話訊息（已遮蔽金鑰）再遮蔽一次設定中
  的密鑰。成功時在鎖內寫 `test_ok_at`／`live_ok_at`；這中間金鑰被換掉時 409 `credential_changed`。
- `activate`：缺任何前置 → 409 `einvoice_not_ready`，`detail.missing` 是 `[{key, step, label}]`
  （依步驟順序；`step` 是精靈步驟鍵，Task 13 附錄 9）：賣方四欄（`seller`）、正式環境的特店編號與
  金鑰且正式連線測試成功（`live_credentials`，步驟 `credentials`）、B2C 與 B2B 各有一張已作廢的
  試開（`trial`）、`confirm: true`（`confirm`，步驟 `live`）。啟用後不自動送出累積的發票，由使用者在
  累積待送清單選擇（§5.4）。
- `suspend`／`resume`：暫停時還沒送出的發票一併暫停（`suspended`）；恢復時這些發票依設定排入。
  恢復與啟用一樣要正式環境可用（特店編號、金鑰、`live_ok_at`；暫停期間換過金鑰就要再測一次），
  否則 409 `einvoice_not_ready`、`detail.missing = [{key: "live_credentials", step: "credentials",
  label}]`。
- `setup_progress`：精靈各步驟是否完成（`{key: done}`），給新手引導判定用（Task 15）。
- `settings_out` 另有 `status_label`、`steps[].label` 與 `actions: {activate, suspend, resume}`
  （依狀態與權限，Task 13 附錄 10、11）。
"""

import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Engine, func
from sqlmodel import Session, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice import backlog
from src.modules.einvoice.entity import (
    LIVE,
    NOT_CONFIGURED,
    SUSPENDED,
    TESTING,
    EinvoiceSettingRow,
    EinvoiceTrackRow,
    EinvoiceTrialRow,
    track_usable_clause,
)
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.modules.einvoice.providers import factory
from src.modules.einvoice.providers.base import EInvoiceProvider, ProviderError
from src.modules.einvoice.providers.ecpay.provider import CREDENTIAL_KINDS
from src.modules.erp.common import routes
from src.modules.erp.einvoice_labels import (
    CARRIER_POLICY_LABELS,
    CUSTOMS_MARK_LABELS,
    ZERO_TAX_REASON_LABELS,
)
from src.platform import audit, credentials, permissions, redact
from src.platform.context import CommandContext
from src.platform.records import parse_record_version

Environment = Literal["test", "live"]
ENVIRONMENTS: tuple[Environment, ...] = ("test", "live")
ENV_LABELS = {"test": "測試環境", "live": "正式環境"}
STEP_KEYS = ("seller", "apply_tracks", "contract", "credentials", "tracks", "trial", "live")
STEP_LABELS = {
    "seller": "填寫賣方資料",
    "apply_tracks": "向國稅局申請使用電子發票",
    "contract": "與綠界簽約",
    "credentials": "填入測試環境金鑰並測試連線",
    "tracks": "同步字軌",
    "trial": "試開一張 B2C 與一張 B2B 再作廢",
    "live": "啟用電子發票",
}
TEST_CREDENTIALS = "test_credentials"
LIVE_CREDENTIALS = "live_credentials"
# 啟用與恢復缺的項目：鍵 → （精靈步驟鍵, 說明）。正式金鑰的表單在「啟用」那一步（T13 M-8）
MISSING: dict[str, tuple[str, str]] = {
    "seller": ("seller", "賣方名稱、地址、負責人與電話"),
    TEST_CREDENTIALS: ("credentials", "測試環境的特店編號與金鑰，並完成測試環境連線測試"),
    LIVE_CREDENTIALS: ("live", "正式環境的特店編號與金鑰，並完成正式環境連線測試"),
    "trial": ("trial", "B2C 與 B2B 各試開一張並作廢"),
    "confirm": ("live", "勾選確認啟用"),
}
SETTING_STATUS_LABELS = {
    NOT_CONFIGURED: "尚未設定",
    TESTING: "設定中",
    LIVE: "已啟用",
    SUSPENDED: "暫停中",
}
ACTIVATE_ACTION = "einvoice.setting.activate"
SUSPEND_ACTION = "einvoice.setting.suspend"
RESUME_ACTION = "einvoice.setting.resume"
ACK_KEYS = ("apply_tracks", "contract")
# 賣方資料：欄位 → (白話名稱, 長度上限)；上限取 MIG 4.1 的欄位長度
SELLER_FIELDS: dict[str, tuple[str, int]] = {
    "seller_name": ("賣方名稱", 60),
    "seller_address": ("賣方地址", 100),
    "person_in_charge": ("負責人", 30),
    "phone": ("電話", 26),
}
PERSONAL_FIELDS = frozenset({"person_in_charge", "phone"})
MANAGE = "einvoice:manage"
# 只有 `einvoice:manage` 看得到的欄位（裁定 T8-c2）；`trial.items` 另外拿掉
MANAGE_ONLY = frozenset(
    {"merchant_id_test", "merchant_id_live", "credentials", "person_in_charge", "phone"}
)
EDITABLE = frozenset(
    {
        *SELLER_FIELDS,
        "default_carrier_policy",
        "auto_issue",
        "default_zero_tax_reason",
        "default_customs_clearance_mark",
        "wizard_acks",
    }
)
CARRIER_POLICIES = tuple(CARRIER_POLICY_LABELS)
ZERO_TAX_REASONS = tuple(ZERO_TAX_REASON_LABELS)
CLEARANCE_MARKS = tuple(CUSTOMS_MARK_LABELS)
TRIAL_STATUS_LABELS = {"issued": "已開立", "voided": "已作廢", "failed": "試開失敗"}
TRIAL_VOID = "einvoice.trial.void"
MERCHANT_ID_MAX = 20
REASON_MAX = 200

MSG_MISSING_KEYS = "尚未填寫{environment}的特店編號與金鑰，請先到「填入金鑰」設定。"
MSG_CHANGED = "金鑰剛被更新，請再測試一次連線。"
MSG_NOT_READY = "還有步驟沒有完成，完成後才能啟用電子發票。"
MSG_ACTIVE = "電子發票已經啟用。"
MSG_USE_RESUME = "電子發票目前暫停中，請改用「恢復」。"
MSG_NOT_LIVE = "電子發票目前不是啟用中，不能暫停。"
MSG_NOT_SUSPENDED = "電子發票目前沒有暫停。"
MSG_RESUME_KEYS = (
    "正式環境的特店編號或金鑰還沒設定、或換過金鑰還沒測試連線；請先測試正式環境的連線再恢復。"
)


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _iso(value: datetime | None) -> str | None:
    return clock.iso(value) if value is not None else None


def get_setting(db: Session, company_id: uuid.UUID) -> EinvoiceSettingRow:
    row = db.get(EinvoiceSettingRow, company_id)
    if row is None:
        raise RuntimeError("公司沒有電子發票設定（einvoice_setting）")
    return row


def lock_setting(ctx: CommandContext) -> EinvoiceSettingRow:
    company_id = ctx.require_workspace().id
    row = ctx.db.get(EinvoiceSettingRow, company_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise RuntimeError("公司沒有電子發票設定（einvoice_setting）")
    return row


def _check_version(row: EinvoiceSettingRow, header: str | None) -> None:
    version = parse_record_version(header)
    if row.row_version != version:
        raise Problem(
            409,
            "record_stale",
            "這筆資料剛被別人修改，請重新整理後再改",
            detail={"current_version": row.row_version},
        )


def _touch(ctx: CommandContext, row: EinvoiceSettingRow) -> None:
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()


# --- 讀取 ---------------------------------------------------------------------------------


def credential_status(
    db: Session, company_id: uuid.UUID, environment: Environment
) -> dict[str, Any]:
    status = credentials.status(db, company_id, CREDENTIAL_KINDS[environment])
    return {
        "configured": status.configured,
        "last4": status.last4,
        "updated_at": _iso(status.updated_at),
    }


def trial_summary(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    """試開摘要：`b2c_issued`／`b2b_issued`（試開成功過，含已作廢）、`b2c_voided`／`b2b_voided`
    （各有一張已作廢，`trial` 步驟以這兩個判斷）、`all_voided`（至少試開過一張，而且都已作廢；
    畫面提示用）與每張試開發票（作廢時要用它的 id）。"""
    rows = list(
        db.execute(
            select(EinvoiceTrialRow)
            .where(EinvoiceTrialRow.company_id == company_id)
            .order_by(EinvoiceTrialRow.created_at, EinvoiceTrialRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    opened = [r for r in rows if r.status in ("issued", "voided")]
    return {
        "b2c_issued": any(r.kind == "b2c" for r in opened),
        "b2b_issued": any(r.kind == "b2b" for r in opened),
        "b2c_voided": any(r.kind == "b2c" and r.status == "voided" for r in rows),
        "b2b_voided": any(r.kind == "b2b" and r.status == "voided" for r in rows),
        "all_voided": bool(opened) and all(r.status == "voided" for r in opened),
        "items": [
            {
                "id": str(r.id),
                "kind": r.kind,
                "number": r.number,
                "issued_at": _iso(r.issued_at),
                "status": r.status,
            }
            for r in rows
        ],
    }


def seller_done(row: EinvoiceSettingRow) -> bool:
    return all(getattr(row, name) for name in SELLER_FIELDS)


def _env_ready(db: Session, row: EinvoiceSettingRow, environment: Environment) -> bool:
    merchant = row.merchant_id_test if environment == "test" else row.merchant_id_live
    ok_at = row.test_ok_at if environment == "test" else row.live_ok_at
    configured = credentials.status(db, row.company_id, CREDENTIAL_KINDS[environment]).configured
    return bool(merchant) and configured and ok_at is not None


def _trial_done(trial: dict[str, Any]) -> bool:
    return bool(trial["b2c_voided"] and trial["b2b_voided"])


def _has_tracks(db: Session, company_id: uuid.UUID, now: datetime) -> bool:
    period = invoice_period(taipei_date(now))
    count = db.execute(
        select(func.count())
        .select_from(EinvoiceTrackRow)
        .where(
            EinvoiceTrackRow.company_id == company_id,
            EinvoiceTrackRow.period == period,
            track_usable_clause(),
        )
    ).scalar_one()
    return bool(count)


def steps(
    db: Session, row: EinvoiceSettingRow, trial: dict[str, Any], now: datetime
) -> list[dict[str, Any]]:
    acks = row.wizard_acks or {}
    done = {
        "seller": seller_done(row),
        "apply_tracks": acks.get("apply_tracks") is True,
        "contract": acks.get("contract") is True,
        "credentials": _env_ready(db, row, "test"),
        "tracks": _has_tracks(db, row.company_id, now),
        "trial": _trial_done(trial),
        "live": row.status == LIVE,
    }
    return [{"key": key, "label": STEP_LABELS[key], "done": done[key]} for key in STEP_KEYS]


def setup_progress(db: Session, company_id: uuid.UUID, now: datetime) -> dict[str, bool] | None:
    """設定精靈各步驟是否完成（與 `settings_out` 的 `steps[].done` 相同；新手引導的「開通電子
    發票」流程用，Task 15）。公司沒有電子發票設定時回 None。"""
    row = db.get(EinvoiceSettingRow, company_id)
    if row is None:
        return None
    trial = trial_summary(db, company_id)
    return {s["key"]: s["done"] for s in steps(db, row, trial, now)}


def settings_out(ctx: CommandContext) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    row = get_setting(ctx.db, company_id)
    trial = trial_summary(ctx.db, company_id)
    out = {
        "provider": row.provider,
        "status": row.status,
        "status_label": SETTING_STATUS_LABELS.get(row.status, row.status),
        "actions": {
            "activate": routes.may_run(ctx, ACTIVATE_ACTION)
            and row.status in (NOT_CONFIGURED, TESTING),
            "suspend": routes.may_run(ctx, SUSPEND_ACTION) and row.status == LIVE,
            "resume": routes.may_run(ctx, RESUME_ACTION) and row.status == SUSPENDED,
        },
        **{name: getattr(row, name) for name in SELLER_FIELDS},
        "default_carrier_policy": row.default_carrier_policy,
        "auto_issue": row.auto_issue,
        "default_zero_tax_reason": row.default_zero_tax_reason,
        "default_customs_clearance_mark": row.default_customs_clearance_mark,
        "wizard_acks": {key: (row.wizard_acks or {}).get(key) is True for key in ACK_KEYS},
        "merchant_id_test": row.merchant_id_test,
        "merchant_id_live": row.merchant_id_live,
        "credentials": {env: credential_status(ctx.db, company_id, env) for env in ENVIRONMENTS},
        "test_ok_at": _iso(row.test_ok_at),
        "live_ok_at": _iso(row.live_ok_at),
        "activated_at": _iso(row.activated_at),
        "suspended_reason": row.suspended_reason,
        "trial": trial,
        "steps": steps(ctx.db, row, trial, ctx.now),
        "stub": bool(ctx.settings.einvoice.ecpay_base_url_override),
        "row_version": row.row_version,
    }
    if permissions.has(ctx.roles, MANAGE):
        may_void = routes.may_run(ctx, TRIAL_VOID)
        out["trial"] = {
            **trial,
            "items": [
                {
                    **item,
                    "status_label": TRIAL_STATUS_LABELS.get(item["status"], item["status"]),
                    "actions": {"void": may_void and item["status"] == "issued"},
                }
                for item in trial["items"]
            ],
        }
        return out
    out["trial"] = {k: v for k, v in trial.items() if k != "items"}
    return {k: v for k, v in out.items() if k not in MANAGE_ONLY}


# --- 修改設定 -----------------------------------------------------------------------------


def _text(name: str, value: object) -> str | None:
    """賣方資料的一欄：null 或空白表示清掉；格式不對 422（訊息不帶輸入值）。"""
    label, limit = SELLER_FIELDS[name]
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(f"{label}的格式不正確")
    # 空白（含換行、定位字元）折成一個空白；其他控制字元（Unicode 類別 C*）不接受
    text = " ".join(value.split())
    if not text:
        return None
    if any(unicodedata.category(ch).startswith("C") for ch in text):
        raise _invalid(f"{label}不能有控制字元")
    if len(text) > limit:
        raise _invalid(f"{label}請填 {limit} 個字以內")
    return text


def _choice(value: object, allowed: tuple[str, ...], message: str) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise _invalid(message)
    return str(value)


def _acks(current: dict[str, Any], value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value) <= set(ACK_KEYS):
        raise _invalid("精靈的確認項目不正確")
    if any(not isinstance(v, bool) for v in value.values()):
        raise _invalid("精靈的確認項目只能是勾選或取消")
    return {**current, **value}


def _parse_update(row: EinvoiceSettingRow, body: dict[str, Any]) -> dict[str, Any]:
    if not body or not set(body) <= EDITABLE:
        raise _invalid(
            "參數不符：只能修改賣方資料、預設的載具方式、出貨時自動開立、零稅率的預設值與精靈確認項目"
        )
    out: dict[str, Any] = {}
    for name in SELLER_FIELDS:
        if name in body:
            out[name] = _text(name, body[name])
    if "default_carrier_policy" in body:
        policy = body["default_carrier_policy"]
        if policy not in CARRIER_POLICIES:
            raise _invalid("預設的載具方式只能選加值中心會員載具或列印")
        out["default_carrier_policy"] = policy
    if "auto_issue" in body:
        if not isinstance(body["auto_issue"], bool):
            raise _invalid("出貨時自動開立只能選是或否")
        out["auto_issue"] = body["auto_issue"]
    if "default_zero_tax_reason" in body:
        out["default_zero_tax_reason"] = _choice(
            body["default_zero_tax_reason"], ZERO_TAX_REASONS, "零稅率原因要是 71 到 79"
        )
    if "default_customs_clearance_mark" in body:
        out["default_customs_clearance_mark"] = _choice(
            body["default_customs_clearance_mark"],
            CLEARANCE_MARKS,
            "通關註記只能選非經海關出口（1）或經海關出口（2）",
        )
    if "wizard_acks" in body:
        out["wizard_acks"] = _acks(dict(row.wizard_acks or {}), body["wizard_acks"])
    return out


def update(ctx: CommandContext, body: dict[str, Any], record_version: str | None) -> str:
    row = lock_setting(ctx)
    values = _parse_update(row, body)
    _check_version(row, record_version)
    before = {name: getattr(row, name) for name in values}
    resume_paused = values.get("auto_issue") is True and not row.auto_issue
    for name, value in values.items():
        setattr(row, name, value)
    _touch(ctx, row)
    changes = audit.diff(before, values, PERSONAL_FIELDS)
    audit.note(
        ctx,
        target_kind="einvoice_setting",
        target_id=str(row.company_id),
        changes=changes or None,
    )
    if resume_paused:
        backlog.requeue(ctx, row, ("paused",))
    return str(row.company_id)


# --- 金鑰 ---------------------------------------------------------------------------------


def environment_of(value: str) -> Environment:
    if value not in ENVIRONMENTS:
        raise Problem(404, "not_found", "找不到這個環境（只有 test 與 live）")
    return value  # type: ignore[return-value]


def _merchant_id(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise Problem(422, "credential_invalid", "缺少特店編號")
    if len(text) > MERCHANT_ID_MAX or not text.isascii() or not text.isalnum():
        raise Problem(
            422,
            "credential_invalid",
            f"特店編號格式不符（英文字母與數字，{MERCHANT_ID_MAX} 字以內）",
        )
    return text


def put_credentials(
    ctx: CommandContext, environment: Environment, body: dict[str, Any]
) -> dict[str, Any]:
    if not set(body) <= {"merchant_id", "hash_key", "hash_iv"}:
        raise Problem(422, "credential_invalid", "憑證欄位不正確")
    merchant = _merchant_id(body.get("merchant_id"))
    row = lock_setting(ctx)
    keys = {name: body.get(name) for name in ("hash_key", "hash_iv")}
    credential_id = credentials.put(ctx, CREDENTIAL_KINDS[environment], keys)  # type: ignore[arg-type]
    if environment == "test":
        row.merchant_id_test = merchant
        row.credential_test_id = credential_id
        row.test_ok_at = None
        if row.status == NOT_CONFIGURED:
            row.status = TESTING
    else:
        row.merchant_id_live = merchant
        row.credential_live_id = credential_id
        row.live_ok_at = None
    _touch(ctx, row)
    audit.note(
        ctx,
        target_kind="einvoice_setting",
        target_id=str(row.company_id),
        changes={"changed": True},
    )
    return credential_status(ctx.db, row.company_id, environment)


# --- 連線測試 -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Fingerprint:
    """連線測試時用的特店編號與金鑰版本：寫入結果前比對，這中間換過金鑰就不算數。"""

    merchant_id: str | None
    credential_updated_at: datetime | None


def fingerprint(db: Session, row: EinvoiceSettingRow, environment: Environment) -> Fingerprint:
    merchant = row.merchant_id_test if environment == "test" else row.merchant_id_live
    status = credentials.status(db, row.company_id, CREDENTIAL_KINDS[environment])
    return Fingerprint(merchant, status.updated_at)


def open_provider(
    engine: Engine, settings: Settings, company_id: uuid.UUID, environment: Environment
) -> tuple[EInvoiceProvider, Fingerprint]:
    """以自己的唯讀交易讀設定與金鑰、建立轉接器；回傳前結束交易（呼叫加值中心時不占連線）。
    還沒填特店編號或金鑰 409 `credential_missing`。"""
    with Session(engine) as db:
        try:
            row = get_setting(db, company_id)
            print_ = fingerprint(db, row, environment)
            try:
                provider = factory.get_provider(settings, db, company_id, environment=environment)
            except RuntimeError:
                raise Problem(
                    409,
                    "credential_missing",
                    MSG_MISSING_KEYS.format(environment=ENV_LABELS[environment]),
                ) from None
        finally:
            db.rollback()
    return provider, print_


def provider_problem(settings: Settings, err: ProviderError) -> Problem:
    message = redact.redact(err.message, redact.settings_secrets(settings))[: redact.ERROR_MAX]
    return Problem(502, "provider_error", message)


@dataclass(frozen=True)
class ConnectionCheck:
    environment: Environment
    fingerprint: Fingerprint


def parse_connection_body(body: dict[str, Any]) -> Environment:
    if set(body) != {"environment"} or body["environment"] not in ENVIRONMENTS:
        raise _invalid("請選擇要測試的環境（test 或 live）")
    return body["environment"]  # type: ignore[no-any-return]


def prepare_connection(
    engine: Engine, settings: Settings, company_id: uuid.UUID, environment: Environment
) -> ConnectionCheck:
    """`before_lock`：呼叫加值中心查本期字軌（不寫入）；失敗 502 `provider_error`。"""
    provider, print_ = open_provider(engine, settings, company_id, environment)
    try:
        provider.list_tracks(invoice_period(taipei_date(clock.utcnow())))
    except ProviderError as err:
        raise provider_problem(settings, err) from None
    return ConnectionCheck(environment, print_)


def record_connection(ctx: CommandContext, check: ConnectionCheck) -> str:
    row = lock_setting(ctx)
    if fingerprint(ctx.db, row, check.environment) != check.fingerprint:
        raise Problem(409, "credential_changed", MSG_CHANGED)
    if check.environment == "test":
        row.test_ok_at = ctx.now
    else:
        row.live_ok_at = ctx.now
    _touch(ctx, row)
    audit.note(
        ctx,
        target_kind="einvoice_setting",
        target_id=str(row.company_id),
        changes={"environment": check.environment, "ok": True},
    )
    return str(row.company_id)


# --- 啟用、暫停與恢復 ---------------------------------------------------------------------


def _missing(key: str) -> dict[str, str]:
    step, label = MISSING[key]
    return {"key": key, "step": step, "label": label}


def missing_steps(
    ctx: CommandContext, row: EinvoiceSettingRow, confirm: bool
) -> list[dict[str, str]]:
    """啟用前缺的項目 `[{key, step, label}]`（依步驟順序）：`step` 是精靈的步驟鍵（同 `steps[]`），
    `key` 是缺的那一項；測試金鑰（`test_credentials`）與正式金鑰（`live_credentials`）不共用鍵。"""
    trial = trial_summary(ctx.db, row.company_id)
    checks: dict[str, Callable[[], bool]] = {
        "seller": lambda: seller_done(row),
        LIVE_CREDENTIALS: lambda: _env_ready(ctx.db, row, "live"),
        "trial": lambda: _trial_done(trial),
        "confirm": lambda: confirm,
    }
    return [_missing(key) for key in checks if not checks[key]()]


def _status_note(ctx: CommandContext, row: EinvoiceSettingRow, before: str, **extra: Any) -> None:
    audit.note(
        ctx,
        target_kind="einvoice_setting",
        target_id=str(row.company_id),
        changes={"status": {"from": before, "to": row.status}, **extra},
    )


def activate(ctx: CommandContext, body: dict[str, Any]) -> str:
    if not set(body) <= {"confirm"}:
        raise _invalid("欄位不正確")
    row = lock_setting(ctx)
    if row.status == LIVE:
        raise Problem(409, "einvoice_status", MSG_ACTIVE)
    if row.status == SUSPENDED:
        raise Problem(409, "einvoice_status", MSG_USE_RESUME)
    missing = missing_steps(ctx, row, body.get("confirm") is True)
    if missing:
        raise Problem(409, "einvoice_not_ready", MSG_NOT_READY, detail={"missing": missing})
    before = row.status
    row.status = LIVE
    row.activated_at = ctx.now
    row.activated_by = ctx.account.id if ctx.account is not None else None
    _touch(ctx, row)
    _status_note(ctx, row, before)
    return str(row.company_id)


def _reason(body: dict[str, Any]) -> str:
    if not set(body) <= {"reason"}:
        raise _invalid("欄位不正確")
    value = body.get("reason")
    reason = " ".join(value.split()) if isinstance(value, str) else ""
    if not reason or len(reason) > REASON_MAX:
        raise Problem(422, "reason_required", f"請填寫原因（{REASON_MAX} 字以內）")
    return reason


def suspend(ctx: CommandContext, body: dict[str, Any]) -> str:
    reason = _reason(body)
    row = lock_setting(ctx)
    if row.status != LIVE:
        raise Problem(409, "einvoice_status", MSG_NOT_LIVE)
    row.status = SUSPENDED
    row.suspended_reason = reason
    _touch(ctx, row)
    held = backlog.hold_queued(ctx, "suspended")
    _status_note(ctx, row, LIVE, reason=reason, held=held)
    return str(row.company_id)


def resume(ctx: CommandContext, body: dict[str, Any]) -> str:
    if body:
        raise _invalid("欄位不正確")
    row = lock_setting(ctx)
    if row.status != SUSPENDED:
        raise Problem(409, "einvoice_status", MSG_NOT_SUSPENDED)
    if not _env_ready(ctx.db, row, "live"):
        raise Problem(
            409,
            "einvoice_not_ready",
            MSG_RESUME_KEYS,
            detail={"missing": [_missing(LIVE_CREDENTIALS)]},
        )
    row.status = LIVE
    row.suspended_reason = None
    _touch(ctx, row)
    released = backlog.requeue(ctx, row, ("suspended",))
    _status_note(ctx, row, SUSPENDED, released=released)
    return str(row.company_id)
