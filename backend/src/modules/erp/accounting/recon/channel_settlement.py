"""通路結算單據（藍圖 #41，子專案 3 §5.10「通路結算單據」）：開給平台的彙總發票請求。

- `from_statement(ctx, statement, channel, lines)`：`monthly_settlement` 確認入帳後建立
  `acc_channel_settlement`（月份是期間結束日的月份；這個通路帳號這個月已經有一份時不再建立，
  例如重做入帳），`invoice_split` 取自撥款資料（空的時視為單一 `system` 項目「代收金額」，金額是
  訂單與退款列的訂單金額合計），`statement_key` 是撥款資料的撥款編號。
- `request_monthly(ctx, body)`（`channel_settlement.request_monthly {channel_account_id, yyyymm}`，
  「產生上月彙總發票請求」）：沒有撥款資料時，金額取這個通路帳號這個月出貨產生的應收項目含稅合計
  （出貨單 `sal_shipment` 的應收，扣掉同月出貨沖回的部分），`statement_key` 是
  `monthly:{channel_account_id}:{yyyymm}`。月份要已經結束；同一個通路帳號同一個月只能一份
  （409 `settlement_exists`）。
- 兩者都以 `erp.invoice_requests.create(ctx, kind="platform_periodic",
  source_kind="channel_settlement", …)` 寫入發票請求；`content.lines` 只放 `issue_via == "system"`
  的項目（含稅金額以 `split_inclusive` 拆出未稅與稅額），`net`、`tax`、`total` 是它們的合計。
  這張發票不產生傳票（收入已在出貨時認列）。
- `get`、`newer_statement(db, row)`、`refresh(ctx, row, statement)`（子專案 4 Task 7，
  裁定 R-34）：月結對帳單重做或與出貨資料不同（`outdated` 不是 None）時，子專案 4 的
  「依最新撥款資料更新彙總發票草稿」以 `newer_statement` 找到這個月最新確認入帳的月結對帳單，
  `refresh` 依它更新結算單據（合計、拆分、對帳號碼、撥款資料 id），回傳新的發票請求內容
  （形狀同 `content`）。發票請求本身只能新增、不改；草稿已經開出時改由子專案 4 開折讓或作廢。
- `PLATFORM_TAX_IDS`：平台的統一編號（產品常數；來源細部設計 §10 待查證 8，其他平台待查證，
  未知時為 None）。
"""

import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem
from src.core.tax import split_inclusive
from src.modules.erp import invoice_requests
from src.modules.erp.accounting.recon import payouts
from src.modules.erp.accounting.recon.entity import (
    ChannelSettlementRow,
    PayoutLineRow,
    PayoutMatchRow,
    PayoutStatementRow,
)
from src.modules.erp.accounting.voucher import open_items
from src.modules.erp.accounting.voucher.entity import OpenItemRow
from src.modules.erp.common import docs
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.platform.context import CommandContext

PLATFORM_TAX_IDS: dict[str, str] = {"shopee": "56801904"}
COLLECTED_LABEL = "代收金額"
SYSTEM = "system"
SHIPMENT_KIND = "sal_shipment"
MONTHLY_SETTLEMENT = "monthly_settlement"
_YYYYMM = re.compile(r"[0-9]{4}(0[1-9]|1[0-2])", re.ASCII)


def _signed_split(amount: int) -> tuple[int, int]:
    net, tax, _ = split_inclusive(abs(amount), "taxable")
    return (net, tax) if amount >= 0 else (-net, -tax)


def content(
    ctx: CommandContext,
    channel: ChannelAccountRow,
    splits: list[dict[str, Any]],
    statement_key: str,
) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    for split in splits:
        if split["issue_via"] != SYSTEM:
            continue
        net, tax = _signed_split(int(split["amount"]))
        lines.append(
            {
                "description": split["label"],
                "qty": "1",
                "tax_type": "taxable",
                "amount": int(split["amount"]),
                "net": net,
                "tax": tax,
            }
        )
    return {
        "channel_account_id": str(channel.id),
        "occurred_at": clock.iso(ctx.now),
        "buyer_tax_id": PLATFORM_TAX_IDS.get(channel.kind),
        "invoice_split": splits,
        "statement_key": statement_key,
        "lines": lines,
        "price_includes_tax": True,
        "net": sum(line["net"] for line in lines),
        "tax": sum(line["tax"] for line in lines),
        "total": sum(line["amount"] for line in lines),
    }


def _lock_channel(ctx: CommandContext, channel: ChannelAccountRow) -> None:
    """鎖住通路帳號列（`FOR NO KEY UPDATE`）：同一個通路帳號的「有沒有這個月的結算單據」檢查與
    建立依序進行（其他表指到它的外鍵只要 KEY SHARE，不會被擋）。"""
    ctx.db.execute(
        select(ChannelAccountRow.id)
        .where(
            ChannelAccountRow.company_id == channel.company_id,
            ChannelAccountRow.id == channel.id,
        )
        .with_for_update(key_share=True)
    )


def find(
    db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, yyyymm: str
) -> ChannelSettlementRow | None:
    stmt = select(ChannelSettlementRow).where(
        ChannelSettlementRow.company_id == company_id,
        ChannelSettlementRow.channel_account_id == channel_id,
        ChannelSettlementRow.yyyymm == yyyymm,
    )
    return db.execute(stmt).scalars().first()


def _exists(ctx: CommandContext, channel_id: uuid.UUID, yyyymm: str) -> bool:
    return find(ctx.db, ctx.require_workspace().id, channel_id, yyyymm) is not None


def _taken(channel: ChannelAccountRow, yyyymm: str) -> Problem:
    return Problem(
        409,
        "settlement_exists",
        f"{channel.display_name} {yyyymm[:4]} 年 {int(yyyymm[4:])} 月的彙總發票請求已經產生過了",
    )


def _create(
    ctx: CommandContext,
    channel: ChannelAccountRow,
    yyyymm: str,
    total: int,
    splits: list[dict[str, Any]],
    statement_key: str,
    payout_statement_id: uuid.UUID | None,
) -> ChannelSettlementRow:
    row = ChannelSettlementRow(
        company_id=channel.company_id,
        id=uuid.uuid4(),
        channel_account_id=channel.id,
        yyyymm=yyyymm,
        total=total,
        invoice_split=splits,
        statement_key=statement_key,
        payout_statement_id=payout_statement_id,
        created_by=ctx.account.id if ctx.account is not None else None,
        created_at=ctx.now,
    )
    try:
        with ctx.db.begin_nested():
            ctx.db.add(row)
            ctx.db.flush()
    except IntegrityError:
        raise _taken(channel, yyyymm) from None
    request = invoice_requests.create(
        ctx,
        kind="platform_periodic",
        source_kind="channel_settlement",
        source_id=row.id,
        source_doc_no=f"{channel.display_name} {yyyymm[:4]}/{yyyymm[4:]} 月結",
        content=content(ctx, channel, splits, statement_key),
    )
    row.request_id = request.id
    ctx.db.add(row)
    ctx.db.flush()
    return row


def _single(total: int) -> list[dict[str, Any]]:
    return [{"label": COLLECTED_LABEL, "amount": total, "issue_via": SYSTEM}]


def month_of(statement: PayoutStatementRow) -> str:
    return statement.period_to.strftime("%Y%m")


def expected(
    statement: PayoutStatementRow, lines: list[PayoutLineRow]
) -> tuple[int, list[dict[str, Any]]]:
    """這份月結對帳單應該產生的（合計, 發票拆分）。"""
    splits = [
        {"label": s["label"], "amount": int(s["amount"]), "issue_via": s["issue_via"]}
        for s in statement.invoice_split
    ]
    if splits:
        return sum(s["amount"] for s in splits), splits
    total = sum(line.gross for line in lines if line.line_kind in ("order", "refund"))
    return total, _single(total)


def outdated(
    db: Session,
    statement: PayoutStatementRow,
    lines: list[PayoutLineRow],
    older_ids: set[uuid.UUID],
) -> str | None:
    """這個月已有的結算單據不是依這一版產生、而且是依舊版產生或內容和這一版不同（只提醒；
    更正發票請求由子專案 4 處理）。回傳 `older`（依舊版產生）、`shipments`（依「產生上月彙總
    發票請求」的出貨應收產生，和這一版不同）、`differs`（其他撥款資料產生、內容不同）或 None。"""
    found = find(db, statement.company_id, statement.channel_account_id, month_of(statement))
    if found is None or found.payout_statement_id == statement.id:
        return None
    if found.payout_statement_id in older_ids:
        return "older"
    total, splits = expected(statement, lines)
    if (found.total, found.invoice_split, found.statement_key) == (
        total,
        splits,
        statement.statement_key,
    ):
        return None
    return "shipments" if found.payout_statement_id is None else "differs"


def from_statement(
    ctx: CommandContext,
    statement: PayoutStatementRow,
    channel: ChannelAccountRow,
    lines: list[PayoutLineRow],
) -> ChannelSettlementRow | None:
    """這個月已經有結算單據（例如重做入帳、或先產生過上月彙總發票請求）時不再建立；撥款明細頁
    以 `outdated` 提醒。"""
    yyyymm = month_of(statement)
    _lock_channel(ctx, channel)
    if _exists(ctx, channel.id, yyyymm):
        return None
    total, splits = expected(statement, lines)
    return _create(ctx, channel, yyyymm, total, splits, statement.statement_key, statement.id)


def shipped_total(ctx: CommandContext, channel_id: uuid.UUID, yyyymm: str) -> int:
    """這個通路帳號這個月出貨產生的應收含稅合計（借方項目減去同月出貨沖回的貸方項目）。"""
    start, end = docs.month_range(yyyymm)
    rows = ctx.db.execute(
        select(OpenItemRow.dc, func.coalesce(func.sum(OpenItemRow.original_amount), 0))
        .where(
            OpenItemRow.company_id == ctx.require_workspace().id,
            OpenItemRow.side == open_items.RECEIVABLE,
            OpenItemRow.party_kind == "channel",
            OpenItemRow.party_id == channel_id,
            OpenItemRow.doc_kind == SHIPMENT_KIND,
            OpenItemRow.doc_date >= start,
            OpenItemRow.doc_date < end,
        )
        .group_by(OpenItemRow.dc)
    ).all()
    sums = {dc: int(total) for dc, total in rows}
    return sums.get("debit", 0) - sums.get("credit", 0)


def request_monthly(ctx: CommandContext, body: dict[str, Any]) -> str:
    if set(body) != {"channel_account_id", "yyyymm"}:
        raise payouts.invalid("請送出通路帳號與月份（yyyymm）")
    yyyymm = body["yyyymm"]
    if not isinstance(yyyymm, str) or _YYYYMM.fullmatch(yyyymm) is None:
        raise payouts.invalid("月份格式要是 YYYYMM")
    today = ctx.now.astimezone(clock.TAIPEI).date()
    if yyyymm >= today.strftime("%Y%m"):
        raise payouts.invalid("這個月還沒結束，月底過後才能產生彙總發票請求")
    company_id = ctx.require_workspace().id
    channel = payouts.channel_of(ctx.db, company_id, body["channel_account_id"])
    _lock_channel(ctx, channel)
    if _exists(ctx, channel.id, yyyymm):
        raise _taken(channel, yyyymm)
    total = shipped_total(ctx, channel.id, yyyymm)
    row = _create(
        ctx, channel, yyyymm, total, _single(total), f"monthly:{channel.id}:{yyyymm}", None
    )
    return str(row.id)


# --- 更正尚未開出的彙總發票草稿（子專案 4 Task 7，裁定 R-34）----------------------------


def get(
    db: Session, company_id: uuid.UUID, settlement_id: uuid.UUID
) -> ChannelSettlementRow | None:
    return db.get(ChannelSettlementRow, {"company_id": company_id, "id": settlement_id})


def newer_statement(db: Session, row: ChannelSettlementRow) -> PayoutStatementRow | None:
    """結算單據所屬月份最新確認入帳（入帳沒有被重做沖回）的月結對帳單；`outdated` 認為結算單據
    不是依它產生、而且需要更正時回傳它，否則 None。"""
    start, end = docs.month_range(row.yyyymm)
    latest = (
        db.execute(
            select(PayoutStatementRow)
            .join(
                PayoutMatchRow,
                (PayoutMatchRow.company_id == PayoutStatementRow.company_id)  # type: ignore[arg-type]
                & (PayoutMatchRow.statement_id == PayoutStatementRow.id)
                & PayoutMatchRow.reversed_at.is_(None),  # type: ignore[union-attr]
            )
            .where(
                PayoutStatementRow.company_id == row.company_id,
                PayoutStatementRow.channel_account_id == row.channel_account_id,
                PayoutStatementRow.kind == MONTHLY_SETTLEMENT,
                PayoutStatementRow.period_to >= start,
                PayoutStatementRow.period_to < end,
            )
            .order_by(
                PayoutMatchRow.confirmed_at.desc(),  # type: ignore[attr-defined]
                PayoutStatementRow.id.desc(),  # type: ignore[attr-defined]
            )
            .limit(1)
        )
        .scalars()
        .first()
    )
    if latest is None:
        return None
    older = {v.id for v in payouts.chain(db, row.company_id, latest) if v.version < latest.version}
    lines = payouts.lines_of(db, row.company_id, latest.id)
    return latest if outdated(db, latest, lines, older) is not None else None


def refresh(
    ctx: CommandContext, row: ChannelSettlementRow, statement: PayoutStatementRow
) -> dict[str, Any]:
    """依 `statement` 更新結算單據（鎖住這一列），回傳新的發票請求內容（不寫入發票請求）。"""
    company_id = ctx.require_workspace().id
    locked = ctx.db.execute(
        select(ChannelSettlementRow)
        .where(ChannelSettlementRow.company_id == company_id, ChannelSettlementRow.id == row.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if (statement.company_id, statement.channel_account_id, month_of(statement)) != (
        company_id,
        locked.channel_account_id,
        locked.yyyymm,
    ):
        raise ValueError("撥款資料不屬於這份結算單據的通路帳號與月份")
    channel = payouts.channel_of(ctx.db, company_id, locked.channel_account_id)
    total, splits = expected(statement, payouts.lines_of(ctx.db, company_id, statement.id))
    locked.total = total
    locked.invoice_split = splits
    locked.statement_key = statement.statement_key
    locked.payout_statement_id = statement.id
    ctx.db.add(locked)
    ctx.db.flush()
    return content(ctx, channel, splits, statement.statement_key)
