"""標記 401 已申報（營業稅結轉傳票）與重新開啟營業稅期（細部設計 §5.13 第 7 步）。

**`mark_filed(ctx, period, *, filed_on, filing_ref) -> 傳票 id | None`**（`vat_period.mark_filed`，
`accounting:close`）：
- 狀態要是 `prepared`（`open` 409 `vat_not_ready`、已申報 409 `vat_period_filed`）；準備之後
  有變動（`vat_periods.stale_reasons`）時 409 `vat_not_ready`，要先重新準備；上一期（第一期
  除外）要已申報；
- 申報日不能早於期末的次日、不能是未來的日期；
- 寫 `filed`、申報日、收執編號；之後這一期的進項憑證不能再改（`input_docs` 各寫入路徑檢查）；
- `mixed_exempt` 為 false 時產生 `kind = "vat_settlement"` 的傳票（日期＝申報日，以 401 的數字，
  見 `settlement_lines`）：借 `output_vat` 101、貸 `input_vat` 107、借 `vat_refund_receivable`
  114（應退稅額）、`vat_carryforward` 依 115 − 108 增減（結轉後留抵稅額科目餘額＝115）、貸
  `vat_payable` 111。金額是 0 的列不寫；整張都是 0 時不產生傳票。`mixed_exempt` 為 true 時不產生
  傳票、回 None（畫面提示請以手動傳票記錄）。
- 同一個交易存下進銷項媒體檔（`media_snapshot`；資料寫不進格式時 409 `vat_file_invalid`）。
- 銷項來源提供 `filing_warnings`（`output_sources`）時，標記當下再檢查一次：有句子就放進寫入回應
  的 `warnings`（`{code: "vat_filing_uncertain", label}`），只提醒、不擋（準備之後才出現的
  「還沒確定是否已開出」也看得到；子專案 4 Task 13 c3）。

**`reopen(ctx, period, reason)`**（`vat_period.reopen`，`accounting:reopen`）：狀態要是 `filed`；
下一期已申報時 409 `vat_period_filed`（要先重開下一期）；沖回這一期還沒沖回的營業稅結轉傳票
（含調整過的更正傳票），狀態回 `prepared`，清掉申報資料。

加鎖順序依期別由小到大（上一期共享鎖 → 這一期 → 下一期），與「準備完成」相同；傳票在同一個交易、
同一個 session 內產生，不另開連線。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.coa.service import RoleAccounts
from src.modules.erp.accounting.vat import files as vat_files
from src.modules.erp.accounting.vat import output_sources, periods, vat_periods
from src.modules.erp.accounting.vat.vat_periods import FILED, OPEN, PREPARED
from src.modules.erp.accounting.voucher import corrections, messages
from src.modules.erp.accounting.voucher import service as voucher_service
from src.modules.erp.accounting.voucher.entity import VoucherRow
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.accounting.voucher.service import LineIn, VoucherIn
from src.modules.erp.common import master, routes
from src.platform import audit
from src.platform.context import CommandContext

SOURCE_KIND = "vat_period"
FILING_REF_MAX = 60


def settlement_lines(roles: RoleAccounts, result: Any) -> list[LineIn]:
    """營業稅結轉傳票的分錄（401 的 101、107、108、111、114、115）。

    借 `output_vat` 101、貸 `input_vat` 107、借 `vat_refund_receivable` 114（應退稅額）、
    `vat_carryforward` 的變動 ＝ 115 − 108（增加借、減少貸）、貸 `vat_payable` 111。
    401 的 `111 − 112 = 101 − 107 − 108`、`115 = 112 − 114`，所以借貸一定相等。"""
    output, deductible = int(result.output["total_tax"]), int(result.input["deductible_tax"])
    change = int(result.carry_forward_out) - int(result.carry_forward_in)
    refund = int(getattr(result, "refund", 0))
    lines: list[tuple[str, int, int, str]] = [
        ("output_vat", output, 0, "本期銷項稅額"),
        ("input_vat", 0, deductible, "本期得扣抵進項稅額"),
        ("vat_refund_receivable", refund, 0, "本期應退稅額"),
        (
            "vat_carryforward",
            max(change, 0),
            max(-change, 0),
            "本期新增留抵稅額" if change > 0 else "扣抵上期累積留抵稅額",
        ),
        ("vat_payable", 0, int(result.payable), "本期應繳營業稅"),
    ]
    out = [
        LineIn(account_id=roles.get(role), debit=debit, credit=credit, memo=memo)
        for role, debit, credit, memo in lines
        if debit or credit
    ]
    assert sum(x.debit for x in out) == sum(x.credit for x in out), "營業稅結轉傳票借貸不平"
    return out


def _summary(label: str, result: Any) -> str:
    if result.payable:
        tail = f"本期應繳 {yuan(result.payable)} 元"
    elif result.refund:
        tail = f"本期應退 {yuan(result.refund)} 元"
    elif result.carry_forward_out:
        tail = f"累積留抵 {yuan(result.carry_forward_out)} 元"
    else:
        tail = "本期不用繳稅"
    return f"{label}營業稅結轉（401 已申報）：{tail}"


def _filed_on(value: object) -> date:
    if value in (None, ""):
        raise Problem(422, "payload_invalid", "請填申報日")
    return routes.parse_date(value, "payload_invalid", "申報日的格式不正確")


def _filing_ref(value: object) -> str | None:
    if value is not None and (not isinstance(value, str) or len(value.strip()) > FILING_REF_MAX):
        raise Problem(422, "payload_invalid", f"收執編號請填 {FILING_REF_MAX} 字以內")
    return master.text_value(
        value, field="filing_ref", max_len=FILING_REF_MAX, code="payload_invalid"
    )


def _reason(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > messages.REASON_MAX:
        raise Problem(
            422, "reason_required", f"請填寫重新開啟的原因（{messages.REASON_MAX} 字以內）"
        )
    return text


def mark_filed(
    ctx: CommandContext, period: str, *, filed_on: date, filing_ref: str | None
) -> uuid.UUID | None:
    company_id = ctx.require_workspace().id
    cycle = vat_periods.cycle_of(ctx.db, company_id)
    label = periods.label(period, cycle)
    first = period == periods.first_period(ctx.db, company_id, cycle)
    previous = periods.previous_period(period, cycle)
    # 上一期只要確認已申報、而且在這個交易期間不被重新開啟：共享鎖就夠（Task 19 R1-m1）。
    # 用 FOR UPDATE 會和「持有這一期共享鎖、再要上一期共享鎖」的進項憑證寫入互相等待
    before = None if first else vat_periods.row_of(ctx.db, company_id, previous, share=True)
    row = vat_periods.row_of(ctx.db, company_id, period, lock=True)
    status = vat_periods.status_of(row)
    if status == FILED:
        raise Problem(409, "vat_period_filed", f"{label}的營業稅已經標記申報過了")
    if status == OPEN or row is None:
        raise Problem(409, "vat_not_ready", f"{label}還沒準備完成，請先按「準備完成」")
    stale = vat_periods.stale_reasons(ctx.db, company_id, period)
    if stale:
        raise Problem(
            409,
            "vat_not_ready",
            f"{label}準備之後有變動，請先重新準備再標記已申報：{'；'.join(stale)}",
            detail={"reasons": [{"text": s, "link": None} for s in stale]},
        )
    if not first and vat_periods.status_of(before) != FILED:
        raise Problem(
            409,
            "vat_not_ready",
            f"上一期（{periods.label(previous, cycle)}）還沒標記已申報，請先標記上一期",
        )
    _start, end = periods.bounds(period, cycle)
    if filed_on <= end:
        raise Problem(422, "payload_invalid", f"申報日要在這一期結束之後（{end.isoformat()} 以後）")
    if filed_on > ctx.now.astimezone(clock.TAIPEI).date():
        raise Problem(422, "payload_invalid", "申報日不能是未來的日期")
    result = vat_periods.result_of(row)
    # 申報的媒體檔存下來（已申報的期別下載這一份）；資料寫不進格式時不能標記已申報
    try:
        snapshot = vat_files.media_content(ctx, period, cycle)
    except ValueError as exc:
        raise Problem(409, "vat_file_invalid", str(exc)) from None
    voucher_id: uuid.UUID | None = None
    if not result.mixed_exempt:
        lines = settlement_lines(RoleAccounts(ctx.db, company_id), result)
        if lines:
            voucher_id = voucher_service.create_and_post(
                ctx,
                VoucherIn(
                    voucher_date=filed_on,
                    summary=_summary(label, result),
                    lines=lines,
                    kind=messages.VAT_SETTLEMENT,
                    source_kind=SOURCE_KIND,
                    source_id=period,
                    source_seq=corrections.next_seq(ctx.db, company_id, SOURCE_KIND, period),
                ),
            )
    row.status = FILED
    row.filed_on = filed_on
    row.filed_at = ctx.now
    row.filed_by = ctx.account.id if ctx.account is not None else None
    row.filing_ref = filing_ref
    row.settlement_voucher_id = voucher_id
    row.media_snapshot = snapshot
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=vat_periods.TARGET,
        target_id=period,
        changes={
            "status": {"from": PREPARED, "to": FILED},
            "filed_on": {"from": None, "to": filed_on.isoformat()},
            "filing_ref": {"from": None, "to": filing_ref},
            "settlement_voucher_id": {
                "from": None,
                "to": str(voucher_id) if voucher_id is not None else None,
            },
        },
    )
    return voucher_id


def _open_settlements(ctx: CommandContext, company_id: uuid.UUID, period: str) -> list[VoucherRow]:
    """這一期還沒沖回的營業稅結轉傳票（調整過的話是更正後的那張）。"""
    return list(
        ctx.db.execute(
            select(VoucherRow)
            .where(
                VoucherRow.company_id == company_id,
                VoucherRow.kind == messages.VAT_SETTLEMENT,
                VoucherRow.source_kind == SOURCE_KIND,
                VoucherRow.source_id == period,
                VoucherRow.status == messages.POSTED,
                VoucherRow.reversed_by_voucher_id.is_(None),  # type: ignore[union-attr]
            )
            .order_by(VoucherRow.source_seq)
        ).scalars()
    )


def reopen(ctx: CommandContext, period: str, reason: object) -> None:
    company_id = ctx.require_workspace().id
    cycle = vat_periods.cycle_of(ctx.db, company_id)
    label = periods.label(period, cycle)
    why = _reason(reason)
    row = vat_periods.row_of(ctx.db, company_id, period, lock=True)
    following = periods.next_period(period, cycle)
    nxt = vat_periods.row_of(ctx.db, company_id, following, lock=True)
    if row is None or row.status != FILED:
        raise Problem(409, "doc_status", f"{label}的營業稅還沒標記已申報，不用重新開啟")
    if nxt is not None and nxt.status == FILED:
        raise Problem(
            409,
            "vat_period_filed",
            f"下一期（{periods.label(following, cycle)}）已經申報，請先重新開啟下一期",
        )
    reversed_ids: list[str] = []
    for voucher in _open_settlements(ctx, company_id, period):
        reversal = corrections.reverse(
            ctx,
            voucher.id,
            reason=f"重新開啟{label}營業稅：{why}"[: messages.REASON_MAX],
            source_kind=SOURCE_KIND,
            source_id=period,
        )
        reversed_ids.append(str(reversal))
    before = {
        "status": FILED,
        "filed_on": row.filed_on.isoformat() if row.filed_on else None,
        "filing_ref": row.filing_ref,
    }
    row.status = PREPARED
    row.filed_on = None
    row.filed_at = None
    row.filed_by = None
    row.filing_ref = None
    row.settlement_voucher_id = None
    row.media_snapshot = None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=vat_periods.TARGET,
        target_id=period,
        changes={
            "status": {"from": before["status"], "to": PREPARED},
            "filed_on": {"from": before["filed_on"], "to": None},
            "filing_ref": {"from": before["filing_ref"], "to": None},
            "reason": {"from": None, "to": why},
            "reversal_voucher_ids": {"from": None, "to": reversed_ids},
        },
    )


# --- 命令 -------------------------------------------------------------------------------------


def mark_filed_command(ctx: CommandContext, body: dict[str, Any], period_value: str) -> str:
    master.require_module(ctx, "accounting")
    if not set(body) <= {"filed_on", "filing_ref"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    company_id = ctx.require_workspace().id
    period = vat_periods.resolve(ctx.db, company_id, period_value)
    filed_on = _filed_on(body.get("filed_on"))
    filing_ref = _filing_ref(body.get("filing_ref"))
    mark_filed(ctx, period, filed_on=filed_on, filing_ref=filing_ref)
    _filing_warnings(ctx, company_id, period)
    return period


FILING_UNCERTAIN = "vat_filing_uncertain"


def _filing_warnings(ctx: CommandContext, company_id: uuid.UUID, period: str) -> None:
    """標記已申報時再檢查一次銷項來源的提醒（只提醒，不擋）。"""
    source = output_sources.for_company(ctx.db, company_id)
    check = getattr(source, "filing_warnings", None) if source is not None else None
    if check is None:
        return
    for sentence in check(ctx.db, company_id, period):
        ctx.warnings.append({"code": FILING_UNCERTAIN, "label": sentence})


def reopen_command(ctx: CommandContext, body: dict[str, Any], period_value: str) -> str:
    master.require_module(ctx, "accounting")
    if not set(body) <= {"reason"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    company_id = ctx.require_workspace().id
    period = vat_periods.resolve(ctx.db, company_id, period_value)
    reopen(ctx, period, body.get("reason"))
    return period
