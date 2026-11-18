"""電子發票的選項名稱（子專案 4 Task 13）：`/erp/options` 與電子發票模組共用同一份定義。

放在 `erp` 底下，讓選項清單不必 import 電子發票模組（電子發票相依 `erp`，不能反過來）。
- `EXTERNAL_KIND_LABELS`：外部登錄的發票種類（401 依它分列）。
- `CARRIER_POLICY_LABELS`：B2C 沒有載具也不捐贈時的預設（細部設計 §5.5）。
- `ZERO_TAX_REASON_LABELS`：零稅率原因代碼 71–79（MIG 4.1，依營業稅法第 7 條第 1–9 款）。
- `CUSTOMS_MARK_LABELS`：通關方式（MIG 的 CustomsClearanceMark）。
"""

EXTERNAL_KIND_LABELS: dict[str, str] = {
    "e_invoice": "電子發票",
    "triplicate": "三聯式手開",
    "computer": "電子計算機發票",
    "cash_register_triplicate": "三聯式收銀機",
    "cash_register_duplicate": "二聯式收銀機",
}
CARRIER_POLICY_LABELS: dict[str, str] = {
    "vendor_member_carrier": "存入加值中心會員載具",
    "print": "列印紙本證明聯",
}
ZERO_TAX_REASON_LABELS: dict[str, str] = {
    "71": "外銷貨物（營業稅法第 7 條第 1 款）",
    "72": "與外銷有關之勞務，或在國內提供而在國外使用之勞務（第 7 條第 2 款）",
    "73": "依法設立之免稅商店銷售與過境或出境旅客之貨物（第 7 條第 3 款）",
    "74": "銷售與保稅區營業人供營運之貨物或勞務（第 7 條第 4 款）",
    "75": "國際間之運輸（第 7 條第 5 款）",
    "76": "國際運輸用之船舶、航空器及遠洋漁船（第 7 條第 6 款）",
    "77": "銷售與國際運輸用之船舶、航空器及遠洋漁船所使用之貨物或修繕勞務（第 7 條第 7 款）",
    "78": "保稅區營業人銷售與課稅區營業人未輸往課稅區而直接出口之貨物（第 7 條第 8 款）",
    "79": (
        "保稅區營業人銷售與課稅區營業人存入自貿港區事業或海關管理之保稅倉庫、物流中心"
        "以供外銷之貨物（第 7 條第 9 款）"
    ),
}
CUSTOMS_MARK_LABELS: dict[str, str] = {"1": "非經海關出口", "2": "經海關出口"}
