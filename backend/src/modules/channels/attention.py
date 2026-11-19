"""平台訂單「待處理」的白話說明（細部設計 §5.7、§5.20）：每一項都是「問題 → 原因 → 怎麼修」。

`explain(code, params, adapter, *, platform=None) -> AttentionText`：
- `platform` 是句子裡的平台名稱（呼叫端以 `einvoice.platforms.platform_name(kind, 顯示名稱)`
  取得，裁定 R-9）；沒給時以轉接器的 kind 推得。
- 貨號的修正說明取自轉接器的 `sku_fix_hint`（平台後台哪裡改）；沒有轉接器時用通用句子。
- 待處理代碼（`attention`）：`sku_missing`、`sku_unknown`、`amount_mismatch`、
  `amount_changed_after_accept`、`stock_insufficient`、`cancelled_after_shipped`、
  `return_requested`、`unknown_status`、`amount_not_integer`、`sync_failed`（`params` 只有錯誤碼與
  步驟名稱）、`invoice_hint_invalid`、`so_not_open`。不認得的代碼回通用說明。
"""

from dataclasses import asdict, dataclass
from typing import Any

from src.modules.channels.adapters.base import ChannelAdapter
from src.modules.einvoice.platforms import platform_name

# 外部條件修好之後按「重新比對」（或「重試」）就會成功的待處理；其他的需要人判斷，只能
# 「標記已處理」。`resolve` 對任何待處理都可以（例如贈品不出貨）
# 內容沒變也會在下次同步自動重試的待處理（細部設計 §5.7「下次同步時自動重試」）：外部條件
# （商品編號、庫存、關帳、倉庫）可能已經修好。`ingest` 也用這一份
RETRYABLE = frozenset({"sku_missing", "sku_unknown", "stock_insufficient", "sync_failed"})
REMATCHABLE = RETRYABLE | {"amount_mismatch"}
ACTION_LABELS: dict[str, str] = {"rematch": "重新比對", "resolve": "標記已處理"}

SKU_REASON = "系統用貨號（＝本系統的商品編號）對商品，不用品名猜。"
RETRY = "按『重新比對』"


# 需要人判斷、重新比對不會改變結果的待處理（說明的「怎麼修」都是按『標記已處理』）
_JUDGEMENT = frozenset(
    {
        "amount_changed_after_accept",
        "cancelled_after_shipped",
        "return_requested",
        "unknown_status",
        "amount_not_integer",
        "invoice_hint_invalid",
        "so_not_open",
    }
)


@dataclass(frozen=True)
class AttentionText:
    problem: str
    reason: str
    fix: str

    def out(self) -> dict[str, str]:
        return asdict(self)


def actions(code: str | None) -> list[dict[str, str]]:
    """待處理可以按的動作 `[{code, label}]`：`rematch` 只給重跑會有結果的代碼（不認得的代碼也給，
    與通用說明一致），`resolve` 一律可以；沒有待處理時是空清單。"""
    if code is None:
        return []
    known = code in REMATCHABLE or code in _JUDGEMENT
    codes = ["rematch", "resolve"] if code in REMATCHABLE or not known else ["resolve"]
    return [{"code": c, "label": ACTION_LABELS[c]} for c in codes]


# 待處理旁邊要顯示的輔助工具：`item_search`（用品名搜尋本系統商品，找出該填的貨號）
_ITEM_SEARCH = frozenset({"sku_missing", "sku_unknown"})


def helpers(code: str | None) -> list[str]:
    """這項待處理旁邊要顯示的輔助工具（畫面照這份清單顯示，不依代碼推論）。"""
    return ["item_search"] if code in _ITEM_SEARCH else []


def _hint(adapter: ChannelAdapter | None, platform: str) -> str:
    hint = adapter.sku_fix_hint if adapter is not None else ""
    return hint or f"請到{platform}後台，把商品的貨號填成本系統的商品編號"


def _money(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)


def explain(
    code: str,
    params: dict[str, Any],
    adapter: ChannelAdapter | None,
    *,
    platform: str | None = None,
) -> AttentionText:
    """待處理代碼的三段說明；`params` 是存在訂單上的 `attention_params`。"""
    name = platform or platform_name(adapter.kind if adapter is not None else None, None)
    p = params or {}
    if code == "sku_missing":
        return AttentionText(
            f"{name}商品『{p.get('name', '')}』沒有填貨號。",
            SKU_REASON,
            f"{_hint(adapter, name)}，再重新匯入或{RETRY}。",
        )
    if code == "sku_unknown":
        return AttentionText(
            f"{name}商品『{p.get('name', '')}』的貨號「{p.get('sku', '')}」在本系統找不到商品。",
            SKU_REASON + "找不到時可能是貨號打錯、本系統還沒有這項商品，或商品已封存。",
            f"{_hint(adapter, name)}；本系統還沒有這項商品時，請先新增商品編號為"
            f"「{p.get('sku', '')}」的商品，再{RETRY}。",
        )
    if code == "amount_mismatch":
        return AttentionText(
            f"訂單金額對不上：系統依明細算出 {_money(p.get('computed'))} 元，"
            f"{name}的訂單金額是 {_money(p.get('order_total'))} 元。",
            "系統以「商品小計＋運費－折扣」驗算平台的訂單金額，對不上時不建立銷售訂單，避免金額記錯。",
            f"請到{name}後台核對這張訂單的商品單價、折扣與運費，確認後重新匯入，或{RETRY}。",
        )
    if code == "amount_changed_after_accept":
        return AttentionText(
            f"{name}在接單之後改了這張訂單的金額或品項。",
            "銷售訂單已經依原本的內容建立，系統不會自動修改已確認訂單的金額。",
            "請到銷售訂單核對差異，需要時手動調整（例如補開或作廢重建），完成後按『標記已處理』。",
        )
    if code == "stock_insufficient":
        house = p.get("warehouse_name") or "出貨倉"
        item = p.get("item_name")
        lacking = f"『{item}』" if item else "商品"
        return AttentionText(
            f"{name}已出貨，但{house}的{lacking}庫存不夠，系統沒辦法自動建立出貨單。",
            "平台出貨表示貨已經離開倉庫，系統要從通路帳號的預設倉扣庫存；庫存不足時不會讓庫存變成負數。",
            f"請補進貨或調撥到{house}後按『重試』",
        )
    if code == "cancelled_after_shipped":
        return AttentionText(
            f"{name}已取消這張訂單，但本系統已經出貨。",
            "已出貨的訂單不能直接作廢，系統不會自動處理。",
            "請確認貨物是否退回，退回時到銷貨退回頁開立銷貨退回單，完成後按『標記已處理』。",
        )
    if code == "return_requested":
        return AttentionText(
            f"買家在{name}申請退貨。",
            "退貨要等實際收回商品才能入庫與沖銷，系統不會自動處理。",
            "收到退貨後，請到銷貨退回頁依這張銷售訂單開立銷貨退回單，完成後按『標記已處理』。",
        )
    if code == "unknown_status":
        return AttentionText(
            f"{name}的訂單狀態「{p.get('status_raw') or '（空白）'}」系統認不得。",
            "系統只依認得的狀態建立、取消或出貨，認不得時先不動作，避免做錯。",
            f"請到{name}後台確認這張訂單目前的狀態並手動處理，完成後按『標記已處理』。",
        )
    if code == "amount_not_integer":
        return AttentionText(
            f"{name}報表上這張訂單的金額「{p.get('value', '')}」不是整數元。",
            "單據金額以新臺幣整數元記錄，系統不自行四捨五入。",
            f"請到{name}後台確認這張訂單的金額，重新下載報表後再匯入。",
        )
    if code == "sync_failed":
        return AttentionText(
            f"{name}訂單在「{p.get('label', '同步')}」時被系統擋下"
            f"（錯誤代碼 {p.get('code', '')}）。",
            "平台訂單已經收下，但銷售訂單這一步沒有完成；系統不會自己猜怎麼改。",
            f"請依錯誤代碼檢查設定（例如倉庫是否封存、月份是否已關帳），修好後{RETRY}。",
        )
    if code == "invoice_hint_invalid":
        return AttentionText(
            f"{name}訂單的買方發票資訊不正確（錯誤代碼 {p.get('code', '')}），"
            "系統已建立銷售訂單，但沒有帶入統編與載具。",
            "統編或載具不合法時開不出發票；為了不擋住出貨，先不帶這些資訊。",
            "請向買家確認統編或載具，到銷售訂單補上正確的發票資訊，完成後按『標記已處理』。",
        )
    if code == "so_not_open":
        state = "作廢" if p.get("so_status") == "voided" else "結案"
        return AttentionText(
            f"{name}已出貨，但本系統的銷售訂單已經{state}，沒有建立出貨單。",
            "已作廢或已結案的銷售訂單不能再出貨，系統不會自動處理。",
            "請確認這張訂單實際是否出貨，需要時重新建立訂單並出貨，完成後按『標記已處理』。",
        )
    return AttentionText(
        "這張平台訂單需要處理。",
        "系統沒辦法自動完成這張訂單的後續動作。",
        f"請確認訂單內容後{RETRY}，或處理完按『標記已處理』。",
    )
