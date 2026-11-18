"""發票請求的回呼（子專案 2 §5.12）：子專案 4 開出發票、作廢或折讓後，以系統身分
（`JobContext.run_system`／`events.run_system`）執行命令 `sales.invoice_issued`、
`sales.invoice_voided`、`sales.invoice_adjusted`，handler 是本模組的同名函式
（payload 形狀見各函式）；`sales.api` 的同名函式給已在命令交易內的呼叫方。

- `issued`：`sale` 請求寫回出貨單的 `invoice_no`、`invoice_date`（清掉 `invoice_voided_at`）；
  `deposit` 請求寫回訂金並寫 `sales.deposit_invoiced`
  `{schema: 1, order_id, customer_id, request_id, invoice_no, invoice_date, net, tax, total}`
  （`occurred_on` 為發票日期）；同一請求再呼叫時以最新號碼為準，`deposit` 先寫一筆
  `sales.deposit_invoice_voided` 沖掉前一張再寫新的；`platform_periodic`（通路彙總發票）沒有
  單據要回填；請求 `status = done` 並記下號碼。
- `voided`：`deposit` 寫 `sales.deposit_invoice_voided`（`reverses_event_id` 指回尚未沖回的
  `sales.deposit_invoiced`，payload 同開立、`invoice_no` 是被作廢的號碼）並清除訂金的發票號碼、
  狀態回到 `requested`；`sale` 只在出貨單記 `invoice_voided_at`，不寫事件。作廢的號碼不是目前的
  號碼（例如註銷重開後才收到舊號碼的作廢）時不做任何事；`platform_periodic` 在號碼相同時清掉請求的
  號碼與日期、狀態回到 `accepted`。作廢事件的 `occurred_on` 是作廢當天
  （台北日期）。
- `adjusted`：寫回退回單的 `adjustment_result`（`voided|allowance`）、號碼與日期；請求
  `status = done`。
發票號碼一律經 `purchasing.receipts.invoice_no` 正規化（NFKC、去空白、轉大寫，`[A-Z]{2}\\d{8}`）。
"""

from datetime import date
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp import invoice_requests
from src.modules.erp.common import docs, master, routes
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.modules.erp.purchasing.receipts import invoice_no as normalize_invoice_no
from src.modules.erp.sales import deposits
from src.modules.erp.sales.entity import DepositRow, SalesOrderRow
from src.modules.erp.sales.shipment_entity import ReturnRow, ShipmentRow
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

DEPOSIT_INVOICED = "sales.deposit_invoiced"
DEPOSIT_VOIDED = "sales.deposit_invoice_voided"
RESULTS = ("voided", "allowance")
NUMBER_MAX = 40


def _request(ctx: CommandContext, request_id: int) -> InvoiceRequestRow:
    return invoice_requests.get(ctx.db, ctx.require_workspace().id, request_id)


def _wrong_kind() -> Problem:
    return Problem(422, "payload_invalid", "這筆發票請求不能回填這個結果")


def _shipment(ctx: CommandContext, request: InvoiceRequestRow) -> ShipmentRow:
    row = ctx.db.execute(
        select(ShipmentRow).where(
            ShipmentRow.workspace_id == request.company_id,
            ShipmentRow.sale_request_id == request.id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise docs.doc_missing()
    return row


def _deposit(ctx: CommandContext, request: InvoiceRequestRow) -> tuple[DepositRow, SalesOrderRow]:
    row = ctx.db.execute(
        select(DepositRow).where(
            DepositRow.workspace_id == request.company_id, DepositRow.request_id == request.id
        )
    ).scalar_one_or_none()
    if row is None:
        raise docs.doc_missing()
    return row, docs.load(ctx, SalesOrderRow, row.order_id)


def _deposit_payload(
    order: SalesOrderRow, dep: DepositRow, number: str, day: date | None
) -> dict[str, Any]:
    return {
        "schema": 1,
        "order_id": str(order.id),
        "customer_id": str(order.customer_id) if order.customer_id else None,
        "request_id": dep.request_id,
        "invoice_no": number,
        "invoice_date": day.isoformat() if day else None,
        "net": dep.net,
        "tax": dep.tax,
        "total": dep.total,
    }


def _open_invoiced_event(
    ctx: CommandContext, order: SalesOrderRow, request_id: int
) -> BusinessEventRow | None:
    """這筆訂金請求最近一筆還沒被沖回的 `sales.deposit_invoiced`。"""
    company = ctx.require_workspace()
    rows = list(
        ctx.db.execute(
            select(BusinessEventRow)
            .where(BusinessEventRow.company_id == company.id)
            .where(BusinessEventRow.event_type.in_([DEPOSIT_INVOICED, DEPOSIT_VOIDED]))  # type: ignore[attr-defined]
            .where(BusinessEventRow.doc_id == order.id)
            .order_by(BusinessEventRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    reversed_ids = {r.reverses_event_id for r in rows if r.event_type == DEPOSIT_VOIDED}
    for row in reversed(rows):
        if (
            row.event_type == DEPOSIT_INVOICED
            and row.payload.get("request_id") == request_id
            and row.id not in reversed_ids
        ):
            return row
    return None


def _void_deposit_invoice(
    ctx: CommandContext, dep: DepositRow, order: SalesOrderRow, number: str
) -> None:
    original = _open_invoiced_event(ctx, order, dep.request_id)
    events.emit(
        ctx,
        DEPOSIT_VOIDED,
        dl.doc_ref(order),
        _deposit_payload(order, dep, number, dep.invoice_date),
        reverses_event_id=original.id if original is not None else None,
        occurred_on=dl.today(ctx),
    )


def _finish(request: InvoiceRequestRow, number: str | None, day: date | None) -> None:
    request.status = "done"
    request.invoice_no = number
    request.invoice_date = day


def issued(ctx: CommandContext, request_id: int, invoice_no: str, invoice_date: date) -> str:
    """回填發票號碼；回傳寫回的單據 id。"""
    number = normalize_invoice_no(invoice_no)
    request = _request(ctx, request_id)
    if request.kind == "sale":
        shipment = _shipment(ctx, request)
        shipment.invoice_no, shipment.invoice_date = number, invoice_date
        shipment.invoice_voided_at = None
        docs.touch(ctx, shipment)
        target = ("shipment", shipment.id)
    elif request.kind == "deposit":
        dep, order = _deposit(ctx, request)
        if dep.invoice_no is not None:
            _void_deposit_invoice(ctx, dep, order, dep.invoice_no)
        dep.invoice_no, dep.invoice_date = number, invoice_date
        dep.status = deposits.ISSUED
        ctx.db.add(dep)
        events.emit(
            ctx,
            DEPOSIT_INVOICED,
            dl.doc_ref(order),
            _deposit_payload(order, dep, number, invoice_date),
            occurred_on=invoice_date,
        )
        target = ("sales_order", order.id)
    elif request.kind == "platform_periodic":
        # 通路彙總發票（子專案 4 Task 7）：沒有子專案 2 的單據要回填，只記下請求的號碼與日期
        # （子專案 3 的營業稅差異說明以它判斷已開給平台）
        target = ("channel_settlement", request.source_id)
    else:
        raise _wrong_kind()
    _finish(request, number, invoice_date)
    ctx.db.add(request)
    ctx.db.flush()
    audit.note(ctx, target_kind=target[0], target_id=str(target[1]))
    return str(target[1])


def voided(ctx: CommandContext, request_id: int, invoice_no: str) -> str:
    """回填發票作廢；回傳寫回的單據 id。"""
    number = normalize_invoice_no(invoice_no)
    request = _request(ctx, request_id)
    if request.kind == "sale":
        shipment = _shipment(ctx, request)
        if shipment.invoice_no == number:
            shipment.invoice_voided_at = ctx.now
            docs.touch(ctx, shipment)
        target = ("shipment", shipment.id)
    elif request.kind == "deposit":
        dep, order = _deposit(ctx, request)
        if dep.invoice_no == number:
            _void_deposit_invoice(ctx, dep, order, number)
            dep.invoice_no, dep.invoice_date = None, None
            dep.status = deposits.REQUESTED
            ctx.db.add(dep)
        target = ("sales_order", order.id)
    elif request.kind == "platform_periodic":
        # 通路彙總發票作廢（子專案 4 Task 7，裁定 T7-c3）：號碼仍是被作廢的那張時才清掉，
        # 註銷重開後才到的舊號碼作廢不會蓋掉新號碼；請求回到已接手（還沒有有效發票）
        if request.invoice_no == number:
            request.status = "accepted"
            request.invoice_no, request.invoice_date = None, None
            ctx.db.add(request)
        target = ("channel_settlement", request.source_id)
    else:
        raise _wrong_kind()
    ctx.db.flush()
    audit.note(ctx, target_kind=target[0], target_id=str(target[1]))
    return str(target[1])


def adjusted(ctx: CommandContext, request_id: int, result: str, number: str, day: date) -> str:
    """回填折讓或作廢的結果；回傳退回單 id。"""
    if result not in RESULTS:
        raise Problem(422, "payload_invalid", "結果只能是 voided 或 allowance")
    text = master.text_value(number, field="number", max_len=NUMBER_MAX, required=True)
    request = _request(ctx, request_id)
    if request.kind != "adjustment":
        raise _wrong_kind()
    row = ctx.db.execute(
        select(ReturnRow).where(
            ReturnRow.workspace_id == request.company_id,
            ReturnRow.adjustment_request_id == request.id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise docs.doc_missing()
    row.adjustment_result, row.adjustment_no, row.adjustment_date = result, text, day
    docs.touch(ctx, row)
    _finish(request, text, day)
    ctx.db.add(request)
    ctx.db.flush()
    audit.note(ctx, target_kind="sales_return", target_id=str(row.id))
    return str(row.id)


# --- 命令 handler（系統身分）---------------------------------------------------------------


def _request_id(payload: dict[str, Any]) -> int:
    return master.int_value(payload.get("request_id"), "request_id", min_=1, max_=2**63 - 1)


def _day(value: object) -> date:
    return routes.parse_date(value, "date_invalid", "日期格式不正確")


def invoice_issued(ctx: CommandContext, payload: dict[str, Any]) -> str:
    """`{request_id, invoice_no, invoice_date}`"""
    dl.only_keys(payload, {"request_id", "invoice_no", "invoice_date"})
    return issued(
        ctx,
        _request_id(payload),
        payload.get("invoice_no"),
        _day(payload.get("invoice_date")),  # type: ignore[arg-type]
    )


def invoice_voided(ctx: CommandContext, payload: dict[str, Any]) -> str:
    """`{request_id, invoice_no}`"""
    dl.only_keys(payload, {"request_id", "invoice_no"})
    return voided(ctx, _request_id(payload), payload.get("invoice_no"))  # type: ignore[arg-type]


def invoice_adjusted(ctx: CommandContext, payload: dict[str, Any]) -> str:
    """`{request_id, result, number, date}`"""
    dl.only_keys(payload, {"request_id", "result", "number", "date"})
    return adjusted(
        ctx,
        _request_id(payload),
        str(payload.get("result")),
        payload.get("number"),  # type: ignore[arg-type]
        _day(payload.get("date")),
    )
