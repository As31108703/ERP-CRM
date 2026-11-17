"""月結第 4、5 步（`closing.month.register_step`，都是提醒，不擋結帳）。

- 第 4 步「平台撥款」（`payout`，公司有未封存的通路帳號才出現）：只有通路帳號本月（期間與本月
  重疊）沒有任何撥款資料時提醒；摘要列出各通路待撥款細項的月底餘額與「已出貨未撥款」（月底
  之前產生、還沒沖的通路應收）合計，只供參考，不互相比較（錢包餘額與未撥款是不同的東西）。
- 第 5 步「進項憑證」（`input_docs`）：本月還沒有供應商發票的進貨單
  （`vat.input_docs.missing_supplier_invoices`）與還沒連結平台發票的手續費進項
  （`acc_fee_input_pending.input_doc_id` 為空、傳票在月底之前）筆數；
  有通路帳號或有任何一項時才出現。
"""

import uuid
from datetime import date

from sqlalchemy import func, select
from sqlmodel import Session

from src.modules.erp.accounting.closing import month
from src.modules.erp.accounting.closing.checks import Reason
from src.modules.erp.accounting.ledger import common as ledger_common
from src.modules.erp.accounting.recon import fees
from src.modules.erp.accounting.recon.entity import FeeInputPendingRow, PayoutStatementRow
from src.modules.erp.accounting.recon.reconciliation import month_end
from src.modules.erp.accounting.vat import input_docs
from src.modules.erp.accounting.vat import periods as vat_periods
from src.modules.erp.accounting.voucher import open_items
from src.modules.erp.accounting.voucher.entity import OpenItemRow, VoucherRow
from src.modules.erp.accounting.voucher.messages import month_label, yuan
from src.modules.erp.sales.channel_entity import ChannelAccountRow

PAYOUT_STEP = "payout"
INPUT_STEP = "input_docs"
PAYOUTS_PATH = "/erp/accounting/payouts"
INPUT_DOCS_PATH = "/erp/accounting/input-docs"


def _channels(db: Session, company_id: uuid.UUID) -> list[ChannelAccountRow]:
    stmt = (
        select(ChannelAccountRow)
        .where(
            ChannelAccountRow.company_id == company_id,
            ChannelAccountRow.archived_at.is_(None),  # type: ignore[union-attr]
        )
        .order_by(ChannelAccountRow.seq)  # type: ignore[arg-type]
    )
    return list(db.execute(stmt).scalars())


def _statements(
    db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, start: date, end: date
) -> list[PayoutStatementRow]:
    stmt = select(PayoutStatementRow).where(
        PayoutStatementRow.company_id == company_id,
        PayoutStatementRow.channel_account_id == channel_id,
        PayoutStatementRow.period_from <= end,
        PayoutStatementRow.period_to >= start,
    )
    return list(db.execute(stmt).scalars())


def _unpaid(db: Session, company_id: uuid.UUID, channel_id: uuid.UUID, end: date) -> int:
    """這個通路月底之前產生、還沒沖的應收（已出貨、平台還沒撥款）。"""
    value = db.execute(
        select(
            func.coalesce(
                func.sum(OpenItemRow.amount - OpenItemRow.settled_amount).filter(
                    OpenItemRow.dc == "debit"
                ),
                0,
            )
            - func.coalesce(
                func.sum(OpenItemRow.amount - OpenItemRow.settled_amount).filter(
                    OpenItemRow.dc == "credit"
                ),
                0,
            )
        ).where(
            OpenItemRow.company_id == company_id,
            OpenItemRow.side == open_items.RECEIVABLE,
            OpenItemRow.party_kind == "channel",
            OpenItemRow.party_id == channel_id,
            OpenItemRow.status == open_items.OPEN,
            OpenItemRow.doc_date <= end,
        )
    ).scalar_one()
    return int(value)


def _payout_step(db: Session, company_id: uuid.UUID, period: str) -> month.StepView | None:
    if ledger_common.is_adjustment(period):
        return None
    channels = _channels(db, company_id)
    if not channels:
        return None
    end = month_end(period)
    start = end.replace(day=1)
    reasons: list[Reason] = []
    figures: list[str] = []
    for channel in channels:
        rows = _statements(db, company_id, channel.id, start, end)
        if not rows:
            reasons.append(
                Reason(
                    f"「{channel.display_name}」{month_label(period)}還沒有寫入撥款資料",
                    PAYOUTS_PATH,
                    required=False,
                    fix="去撥款對帳",
                )
            )
        clearing = fees.find_clearing(db, company_id, channel.id)
        held = fees.balance(db, company_id, clearing.id, period) if clearing is not None else 0
        unpaid = _unpaid(db, company_id, channel.id, end)
        figures.append(
            f"「{fees.clearing_name(channel)}」月底 {yuan(held)} 元、已出貨未撥款 {yuan(unpaid)} 元"
        )
    view = month.step_view(
        PAYOUT_STEP,
        4,
        "平台撥款",
        "平台撥款要對到出貨時記的應收，手續費才會入帳、平台錢包裡的錢才對得起來",
        reasons,
        required=False,
        summaries={
            month.BLOCKED: "",
            month.WARN: "有提醒，請看看是否需要處理",
            month.DONE: "每個通路本月都有撥款資料",
        },
    )
    view.summary = f"{view.summary}（{'；'.join(figures)}）"
    return view


def _input_step(db: Session, company_id: uuid.UUID, period: str) -> month.StepView | None:
    if ledger_common.is_adjustment(period):
        return None
    missing = len(input_docs.missing_supplier_invoices(db, company_id, period))
    pending = int(
        db.execute(
            select(func.count())
            .select_from(FeeInputPendingRow)
            .join(
                VoucherRow,
                (VoucherRow.company_id == FeeInputPendingRow.company_id)
                & (VoucherRow.id == FeeInputPendingRow.voucher_id),
            )
            .where(
                FeeInputPendingRow.company_id == company_id,
                FeeInputPendingRow.input_doc_id.is_(None),  # type: ignore[union-attr]
                VoucherRow.voucher_date <= month_end(period),
            )
        ).scalar_one()
    )
    if not missing and not pending and not _channels(db, company_id):
        return None
    # 「去處理」直接開這個月所屬的營業稅期（進項發票頁預設是最近一期，不一定是這個月）
    link = (
        f"{INPUT_DOCS_PATH}?vat_period="
        f"{vat_periods.period_of(month_end(period), input_docs.cycle_of(db, company_id))}"
    )
    reasons: list[Reason] = []
    if missing:
        reasons.append(
            Reason(
                f"{month_label(period)}還有 {missing} 張進貨單沒有供應商發票",
                link,
                required=False,
                fix="去進項憑證",
            )
        )
    if pending:
        reasons.append(
            Reason(
                f"還有 {pending} 筆平台手續費等平台開的發票（進項）連結",
                link,
                required=False,
                fix="去進項憑證",
            )
        )
    return month.step_view(
        INPUT_STEP,
        5,
        "進項憑證",
        "進項稅額要有發票才能扣抵；供應商與平台的發票都收齊，營業稅才不會多繳",
        reasons,
        required=False,
        summaries={
            month.BLOCKED: "",
            month.WARN: "有發票還沒收齊，請看看是否需要處理",
            month.DONE: "本月的進貨與平台手續費都有發票",
        },
    )


month.register_step(PAYOUT_STEP, 4, _payout_step)
month.register_step(INPUT_STEP, 5, _input_step)
