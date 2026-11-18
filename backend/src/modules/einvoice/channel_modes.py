"""通路的發票責任（細部設計 §5.8；Task 9）。

**產品規則，不是別名表**：每種通路（子專案 2 `sal_channel_account.kind`）有哪些發票模式、每種模式
由誰開發票給消費者。新增通路種類時在 `MODES` 與 `DEFAULT_MODE` 加一種情況並寫測試（平台名稱
在 `platforms.PLATFORM_NAMES`，裁定 R-38）。

- `Responsibility`：值與子專案 2 `orders.INVOICE_BY` 相同 —— `merchant` 商家逐筆開立；
  `platform` 平台開給消費者、本系統不開這筆訂單的發票；`platform_periodic` 平台開給消費者、
  商家定期（例如每月）開一張給平台，由「通路結算」觸發。
- `einvoice_channel_mode` 只能新增（trigger）。`mode_at` 取 `effective_from <= at` 中最新的一列，
  沒有任何一列時用該通路種類的預設模式；改設定以生效時間區分訂單，不回溯。同一個生效時間以
  最後設定的（`created_at`）為準；`created_at` 也相同時（固定時鐘、時鐘倒退）三處查詢
  （`_mode_for`、`upcoming`、`listing`）都再依 `id` 排序，選到同一列（SP4 最終審查 M-3）。
- `update`（`einvoice.channel_mode.update`）：只新增一列。通路帳號不屬於本公司 404
  `record_missing`；模式不屬於該通路種類 422 `channel_mode_invalid`；生效時間早於現在 5 分鐘以上
  422 `channel_mode_invalid`；沒給生效時間時是現在。
- `listing`：每個未封存的通路帳號目前的模式、下一次會改變模式的排定（`upcoming`）、可選的模式與設定
  紀錄（新的在前，含尚未生效的）。新設定生效後還有排定的變更時，寫入回應帶提醒
  `channel_mode_scheduled`（修正回合 1 M-3）。
- 不帶時區的時間一律視為臺灣時間（`periods.as_taipei`，HTTP 與 Python 介面共用）。公司沒有啟用
  電子發票模組時 `responsibility` 一律 `merchant`（裁定 T9-c8）。
- `issuer_label`：`platform`、`platform_periodic` 為「由{平台}開立，不需要你開」，
  `merchant` 為 None。
"""

import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlmodel import Session, select

from src.core import clock
from src.core.problem import Problem
from src.modules.einvoice.entity import EinvoiceChannelModeRow
from src.modules.einvoice.periods import TAIPEI, as_taipei
from src.modules.einvoice.platforms import platform_name
from src.modules.erp.common import routes
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.channels import KIND_LABELS
from src.platform import audit
from src.platform.context import CommandContext

Responsibility = Literal["merchant", "platform", "platform_periodic"]

MODES: dict[str, dict[str, Responsibility]] = {
    "shopee": {"self_issue": "merchant", "shopee_collect_and_remit": "platform_periodic"},
    "momo_store": {"momo_issue": "platform_periodic", "self_issue": "merchant"},
    "momo_supplier": {"platform_supplier": "platform"},
    "pchome_24h": {"platform_supplier": "platform"},
    "website": {"self_issue": "merchant"},
}
DEFAULT_MODE: dict[str, str] = {
    "shopee": "self_issue",
    "momo_store": "momo_issue",
    "momo_supplier": "platform_supplier",
    "pchome_24h": "platform_supplier",
    "website": "self_issue",
}
MODE_LABELS: dict[str, str] = {
    "self_issue": "自行開立（每筆訂單由你開發票給買家）",
    "shopee_collect_and_remit": "蝦皮代收轉付（蝦皮開給買家，你每月開一張給蝦皮）",
    "momo_issue": "momo 代開（momo 開給買家，你每月依對帳單開發票給 momo）",
    "platform_supplier": "平台開給消費者（你是平台的供應商，對平台的發票依合約另開）",
}
RESPONSIBILITY_LABELS: dict[str, str] = {
    "merchant": "由你開立",
    "platform": "由平台開立",
    "platform_periodic": "由平台開立，你定期開一張給平台",
}
MODULE = "einvoice"
UPDATE = "einvoice.channel_mode.update"
TARGET = "einvoice_channel_mode"
# 生效時間可以比現在早一點（畫面送出前的時間差），超過就是回溯
BACKDATE_TOLERANCE = timedelta(minutes=5)
MSG_NOT_RETROACTIVE = "生效時間不能早於現在，之前的訂單不回溯"
MSG_MODE = "這個通路沒有這種發票模式"
MSG_MISSING = "找不到這個通路帳號"
BODY_KEYS = frozenset({"channel_account_id", "invoice_mode", "effective_from"})

audit.register_target(TARGET, "通路發票模式")


def issuer_label(responsibility: str, platform: str) -> str | None:
    if responsibility == "merchant":
        return None
    return f"由{platform}開立，不需要你開"


def channel_account(
    db: Session, company_id: uuid.UUID, channel_account_id: uuid.UUID
) -> ChannelAccountRow | None:
    return db.execute(
        select(ChannelAccountRow).where(
            ChannelAccountRow.company_id == company_id,
            ChannelAccountRow.id == channel_account_id,
        )
    ).scalar_one_or_none()


def _require_account(
    db: Session, company_id: uuid.UUID, channel_account_id: uuid.UUID
) -> ChannelAccountRow:
    row = channel_account(db, company_id, channel_account_id)
    if row is None:
        raise Problem(404, "record_missing", MSG_MISSING)
    return row


def _mode_for(db: Session, account: ChannelAccountRow, at: datetime) -> str:
    at = as_taipei(at)
    mode = db.execute(
        select(EinvoiceChannelModeRow.invoice_mode)
        .where(
            EinvoiceChannelModeRow.company_id == account.company_id,
            EinvoiceChannelModeRow.channel_account_id == account.id,
            EinvoiceChannelModeRow.effective_from <= at,  # type: ignore[operator]
        )
        .order_by(
            EinvoiceChannelModeRow.effective_from.desc(),  # type: ignore[attr-defined]
            EinvoiceChannelModeRow.created_at.desc(),  # type: ignore[attr-defined]
            EinvoiceChannelModeRow.id.desc(),  # type: ignore[attr-defined]
        )
        .limit(1)
    ).scalar_one_or_none()
    return mode if mode is not None else DEFAULT_MODE[account.kind]


def upcoming(
    db: Session, account: ChannelAccountRow, after: datetime
) -> EinvoiceChannelModeRow | None:
    """`after` 之後下一次真的換模式的設定列：依生效時間排序（同一個生效時間以最後設定的為準），
    略過模式和它前一刻生效的模式相同的列（例如以同一個生效時間設定目前的模式來取消排定的變更，
    那一列不會改變任何事；T14 re-review N-1）。"""
    rows = db.execute(
        select(EinvoiceChannelModeRow)
        .where(
            EinvoiceChannelModeRow.company_id == account.company_id,
            EinvoiceChannelModeRow.channel_account_id == account.id,
            EinvoiceChannelModeRow.effective_from > as_taipei(after),  # type: ignore[operator]
        )
        .order_by(
            EinvoiceChannelModeRow.effective_from,  # type: ignore[arg-type]
            EinvoiceChannelModeRow.created_at.desc(),  # type: ignore[attr-defined]
            EinvoiceChannelModeRow.id.desc(),  # type: ignore[attr-defined]
        )
    ).scalars()
    current = _mode_for(db, account, after)
    seen: datetime | None = None
    for row in rows:
        if row.effective_from == seen:
            # 同一個生效時間較早的設定，已被最後設定的那一列取代
            continue
        seen = row.effective_from
        if row.invoice_mode != current:
            return row
    return None


def _upcoming_out(row: EinvoiceChannelModeRow | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "mode": row.invoice_mode,
        "mode_label": MODE_LABELS.get(row.invoice_mode, row.invoice_mode),
        "effective_from": clock.iso(row.effective_from),
    }


def mode_at(db: Session, company_id: uuid.UUID, channel_account_id: uuid.UUID, at: datetime) -> str:
    """`at` 當時生效的發票模式；通路帳號不屬於這家公司時拋出 LookupError。"""
    account = channel_account(db, company_id, channel_account_id)
    if account is None:
        raise LookupError("通路帳號不屬於這家公司")
    return _mode_for(db, account, at)


def responsibility_of(kind: str, mode: str) -> Responsibility:
    return MODES[kind][mode]


def responsibility(
    db: Session,
    company_id: uuid.UUID,
    channel_account_id: uuid.UUID,
    at: datetime,
    *,
    einvoice_enabled: bool = True,
) -> Responsibility:
    """`api.responsibility` 的實作；通路帳號不屬於本公司 404 `record_missing`。公司沒有啟用
    電子發票模組時一律 `merchant`（§5.8；裁定 T9-c8），不看模式設定。"""
    account = _require_account(db, company_id, channel_account_id)
    if not einvoice_enabled:
        return "merchant"
    return responsibility_of(account.kind, _mode_for(db, account, at))


def responsibility_out(
    db: Session, company_id: uuid.UUID, channel_account_id: uuid.UUID, at: datetime
) -> dict[str, Any]:
    account = _require_account(db, company_id, channel_account_id)
    value = responsibility_of(account.kind, _mode_for(db, account, at))
    return {
        "responsibility": value,
        "responsibility_label": RESPONSIBILITY_LABELS[value],
        "issuer_label": issuer_label(value, platform_name(account.kind, account.display_name)),
    }


# --- 設定 -----------------------------------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _effective_from(value: object, now: datetime) -> datetime:
    if value is None:
        return now
    if not isinstance(value, str) or len(value) > 40:
        raise _invalid("生效時間格式不正確")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _invalid("生效時間格式不正確") from None
    parsed = as_taipei(parsed)
    if parsed < now - BACKDATE_TOLERANCE:
        raise Problem(422, "channel_mode_invalid", MSG_NOT_RETROACTIVE)
    return parsed


def update(ctx: CommandContext, body: dict[str, Any]) -> str:
    """只新增一列，回傳新列的 id。"""
    company_id = ctx.require_workspace().id
    if not set(body) <= BODY_KEYS or not {"channel_account_id", "invoice_mode"} <= set(body):
        raise _invalid("請選擇通路帳號與發票模式")
    raw_id = body["channel_account_id"]
    try:
        account_id = uuid.UUID(raw_id) if isinstance(raw_id, str) else None
    except ValueError:
        account_id = None
    if account_id is None:
        raise Problem(404, "record_missing", MSG_MISSING)
    account = _require_account(ctx.db, company_id, account_id)
    mode = body["invoice_mode"]
    if not isinstance(mode, str) or mode not in MODES[account.kind]:
        raise Problem(422, "channel_mode_invalid", MSG_MODE)
    effective = _effective_from(body.get("effective_from"), ctx.now)
    row = EinvoiceChannelModeRow(
        company_id=company_id,
        channel_account_id=account.id,
        invoice_mode=mode,
        effective_from=effective,
        set_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    # 新設定寫入後才找下一次排定的變更：和新模式相同的排定不會改變任何事，不提醒
    scheduled = upcoming(ctx.db, account, max(effective, ctx.now))
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=str(account.id),
        changes={
            "channel_account_id": str(account.id),
            "invoice_mode": mode,
            "effective_from": clock.iso(effective),
        },
    )
    if scheduled is not None:
        # 新設定生效後還有一個已排定的變更（§5.8：以生效時間最新且不晚於訂單時間的一列為準），
        # 那個時間起仍會換成排定的模式（修正回合 1 M-3）
        when = scheduled.effective_from.astimezone(TAIPEI)
        ctx.warnings.append(
            {
                "code": "channel_mode_scheduled",
                "label": f"已排定 {when:%Y-%m-%d %H:%M} 起改為「"
                f"{MODE_LABELS.get(scheduled.invoice_mode, scheduled.invoice_mode)}」，"
                "那時仍會切換；要取消已排定的變更，請以同一個生效時間設定一次",
                "upcoming": _upcoming_out(scheduled),
            }
        )
    return str(row.id)


# --- 讀取 -----------------------------------------------------------------------------------


def _names(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = db.execute(
        text("SELECT id, display_name FROM account WHERE id = ANY(:ids)"), {"ids": list(ids)}
    ).all()
    return {r.id: r.display_name for r in rows}


def listing(ctx: CommandContext) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    accounts = list(
        ctx.db.execute(
            select(ChannelAccountRow)
            .where(
                ChannelAccountRow.company_id == company_id,
                ChannelAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
            )
            .order_by(ChannelAccountRow.created_at, ChannelAccountRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    history = list(
        ctx.db.execute(
            select(EinvoiceChannelModeRow)
            .where(EinvoiceChannelModeRow.company_id == company_id)
            .order_by(
                EinvoiceChannelModeRow.effective_from.desc(),  # type: ignore[attr-defined]
                EinvoiceChannelModeRow.created_at.desc(),  # type: ignore[attr-defined]
                EinvoiceChannelModeRow.id.desc(),  # type: ignore[attr-defined]
            )
        ).scalars()
    )
    names = _names(ctx.db, {h.set_by for h in history if h.set_by is not None})
    may_update = routes.may_run(ctx, UPDATE)
    items = []
    for account in accounts:
        mode = _mode_for(ctx.db, account, ctx.now)
        value = responsibility_of(account.kind, mode)
        items.append(
            {
                "channel_account_id": str(account.id),
                "name": account.display_name,
                "kind": account.kind,
                "kind_label": KIND_LABELS.get(account.kind, account.kind),
                "mode": mode,
                "mode_label": MODE_LABELS[mode],
                "responsibility": value,
                "responsibility_label": RESPONSIBILITY_LABELS[value],
                "issuer_label": issuer_label(
                    value, platform_name(account.kind, account.display_name)
                ),
                "upcoming": _upcoming_out(upcoming(ctx.db, account, ctx.now)),
                "options": [{"mode": m, "label": MODE_LABELS[m]} for m in MODES[account.kind]],
                "history": [
                    {
                        "mode": h.invoice_mode,
                        "mode_label": MODE_LABELS.get(h.invoice_mode, h.invoice_mode),
                        "effective_from": clock.iso(h.effective_from),
                        "pending": h.effective_from > ctx.now,
                        "set_by_name": names.get(h.set_by) if h.set_by is not None else None,
                    }
                    for h in history
                    if h.channel_account_id == account.id
                ],
                "actions": {"update": may_update and len(MODES[account.kind]) > 1},
            }
        )
    return {"items": items}
