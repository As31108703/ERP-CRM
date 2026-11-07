"""單據的提醒（warning）：可以繼續、但要讓使用者知道的情況。

每則提醒是 `{code, label, detail?}`：`code` 給程式判斷，`label` 是白話說明（前端直接顯示，
不在前端另存對照表）。提醒的代碼與說明只定義在這裡。

- 單據輸出的 `warnings`（例如進貨單超過採購量）；
- 成本結算預覽每項商品的 `warning`（沒有成本資料、平均成本為負數）；
- 命令執行中以 `add(ctx, ...)` 加入的提醒，會放在寫入回應的 `warnings`（例如補登過去月份的出庫，
  單據月份的月底庫存變成負數）。
"""

from typing import Any

from src.modules.erp.common.qty import format_qty
from src.platform.context import CommandContext

OVER_RECEIPT = "over_receipt"
MONTH_END_NEGATIVE = "month_end_negative"
NO_COST_DATA = "no_cost_data"
NEGATIVE_AVG_COST = "negative_avg_cost"
OVER_COMPLETION = "over_completion"

LABELS: dict[str, str] = {
    OVER_RECEIPT: "這次進貨的數量超過採購量，仍可過帳。",
    MONTH_END_NEGATIVE: "單據月份的月底庫存會變成負數，成本結算前請處理。",
    OVER_COMPLETION: "累計完工數量超過工單的計畫數量，仍可入庫。",
    NO_COST_DATA: "沒有成本資料：這個月有出庫，但從來沒有進貨或期初成本，出庫成本會是 0。",
    NEGATIVE_AVG_COST: (
        "平均成本是負數：月初存貨加上本月進貨的金額小於 0（常見於進貨退出的金額大於剩下的存貨），"
        "請檢查進貨與進貨退出的單價後再結算。"
    ),
}


def warning(code: str, label: str | None = None, **detail: Any) -> dict[str, Any]:
    """一則提醒；`label` 沒給時用 `LABELS` 的說明。"""
    out: dict[str, Any] = {"code": code, "label": label if label is not None else LABELS[code]}
    if detail:
        out["detail"] = detail
    return out


def add(ctx: CommandContext, item: dict[str, Any]) -> None:
    """加入寫入回應的提醒（同一則只加一次）。"""
    if item not in ctx.warnings:
        ctx.warnings.append(item)


def month_end_negative(
    *,
    month: int,
    yyyymm: str,
    item_id: str,
    item_name: str,
    unit: str,
    warehouse_id: str,
    warehouse_name: str,
    lot_no: str | None,
    qty: Any,
) -> dict[str, Any]:
    """補登過去月份的出庫後，單據月份月底的在庫數量小於 0。"""
    lot = f"（批號 {lot_no}）" if lot_no else ""
    have = format_qty(qty)
    label = (
        f"{warehouse_name}的『{item_name}』{lot}在 {month} 月底的庫存會是 {have} {unit}。"
        f"單據日期在之前的月份，這之後才進的貨補不到 {month} 月，{month} 月的成本會算錯。"
        f"請在結算 {month} 月成本前作廢這張單據，或把補貨的進貨單日期改到這張單據之前"
        "（已過帳的進貨單請作廢後重開）"
    )
    return warning(
        MONTH_END_NEGATIVE,
        label,
        yyyymm=yyyymm,
        item_id=item_id,
        item_name=item_name,
        warehouse_id=warehouse_id,
        warehouse_name=warehouse_name,
        lot_no=lot_no,
        qty=have,
    )
