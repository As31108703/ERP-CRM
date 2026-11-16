"""系統角色（產品規則，細部設計 §5.2）：自動傳票要記在哪個科目，由科目身上的角色決定。

角色不是使用者維護的對照表：清單與「哪個事件動到哪些角色」都寫在程式裡；建立公司時每個角色
依範本落在官方代碼上（`templates.*.ROLE_CODES`），使用者唯一能做的是把角色移到同類別的
其他科目（例如自己建的細項）。一個角色同一時間只在一個科目上；一個科目可以有多個角色。

- `parent=True`：角色所在的科目是「母科目」，底下的細項由系統自動建立（銀行帳戶、通路帳號），
  所以角色本身不要求可入帳。
- `requires_party=True`：記到這個角色的科目時必須帶往來對象（客戶、供應商、通路帳號）。
- `open_items=True`：過帳時逐筆建立未沖項目（應收、應付等），給帳齡與沖帳使用。
- `debit_phrase`／`credit_phrase`：「錢的流向」白話句型，`{party}`、`{amount}`、`{account}`
  由呼叫端代入。沒有角色的科目依類別使用 `CATEGORY_PHRASES`。
"""

from dataclasses import dataclass
from typing import Literal

Side = Literal["debit", "credit"]

ASSET = "asset"
LIABILITY = "liability"
EQUITY = "equity"
REVENUE = "revenue"
COST = "cost"
EXPENSE = "expense"
NON_OPERATING = "non_operating"
INCOME_TAX = "income_tax"

# 科目類別與白話名稱（由官方表一級代碼決定，見 `templates.category_of`）
CATEGORY_LABELS: dict[str, str] = {
    ASSET: "資產",
    LIABILITY: "負債",
    EQUITY: "權益",
    REVENUE: "營業收入",
    COST: "營業成本",
    EXPENSE: "營業費用",
    NON_OPERATING: "營業外收益及費損",
    INCOME_TAX: "所得稅",
}

# 各類別正常餘額的方向（範本可對個別科目另外標記，例如備抵、累計折舊、銷貨退回）
CATEGORY_SIDES: dict[str, Side] = {
    ASSET: "debit",
    LIABILITY: "credit",
    EQUITY: "credit",
    REVENUE: "credit",
    COST: "debit",
    EXPENSE: "debit",
    NON_OPERATING: "debit",
    INCOME_TAX: "debit",
}

# 正常餘額方向的白話名稱（科目表的 `normal_side_label`、`GET /erp/options` 的 `normal_sides`）
NORMAL_SIDE_LABELS: dict[str, str] = {"debit": "借方", "credit": "貸方"}

# 沒有角色的科目使用的通用句型（依類別）
CATEGORY_PHRASES: dict[str, tuple[str, str]] = {
    ASSET: ("{account}增加 {amount} 元", "{account}減少 {amount} 元"),
    LIABILITY: ("{account}減少 {amount} 元", "{account}增加 {amount} 元"),
    EQUITY: ("{account}減少 {amount} 元", "{account}增加 {amount} 元"),
    REVENUE: ("{account}減少 {amount} 元", "{account}收入 {amount} 元"),
    COST: ("{account}成本 {amount} 元", "{account}成本減少 {amount} 元"),
    EXPENSE: ("花在{account} {amount} 元", "{account}減少 {amount} 元"),
    NON_OPERATING: ("{account} {amount} 元", "{account} {amount} 元"),
    INCOME_TAX: ("所得稅 {amount} 元", "所得稅減少 {amount} 元"),
}


@dataclass(frozen=True)
class RoleDef:
    key: str
    label: str
    category: str
    normal_side: Side
    requires_party: bool
    parent: bool
    open_items: bool
    explanation: str
    debit_phrase: str
    credit_phrase: str


def _role(
    key: str,
    label: str,
    category: str,
    explanation: str,
    debit_phrase: str,
    credit_phrase: str,
    *,
    side: Side | None = None,
    requires_party: bool = False,
    parent: bool = False,
    open_items: bool = False,
) -> RoleDef:
    return RoleDef(
        key=key,
        label=label,
        category=category,
        normal_side=side or CATEGORY_SIDES[category],
        requires_party=requires_party,
        parent=parent,
        open_items=open_items,
        explanation=explanation,
        debit_phrase=debit_phrase,
        credit_phrase=credit_phrase,
    )


_ALL = (
    _role(
        "cash",
        "現金",
        ASSET,
        "門市收銀與零用金收付的現金。",
        "收到現金 {amount} 元",
        "付出現金 {amount} 元",
    ),
    _role(
        "bank",
        "銀行存款",
        ASSET,
        "每個銀行帳戶在這個科目下各有一個細項，新增銀行帳戶時自動建立。",
        "錢進了{account} {amount} 元",
        "從{account}付出 {amount} 元",
        parent=True,
    ),
    _role(
        "notes_receivable",
        "應收票據",
        ASSET,
        "客戶開給我們、還沒到期兌現的支票。",
        "收到{party}的票據 {amount} 元",
        "{party}的票據兌現或退回 {amount} 元",
        requires_party=True,
    ),
    _role(
        "ar",
        "應收帳款",
        ASSET,
        "賣了貨還沒收到的錢，依客戶逐筆記錄。",
        "{party}欠我們 {amount} 元",
        "{party}付了 {amount} 元",
        requires_party=True,
        open_items=True,
    ),
    _role(
        "ar_allowance",
        "備抵呆帳",
        ASSET,
        "預估收不回來的應收帳款；正常餘額在貸方。",
        "沖銷收不回來的帳 {amount} 元",
        "提列可能收不回來的帳 {amount} 元",
        side="credit",
    ),
    _role(
        "card_receivable",
        "信用卡待撥款",
        ASSET,
        "客人刷卡、收單銀行還沒撥進帳戶的錢。預設放在「在途現金」（約當現金）；要列為應收款時可以把角色移到其他應收款的細項。",
        "刷卡收款、等銀行撥款 {amount} 元",
        "銀行撥入刷卡款 {amount} 元",
    ),
    _role(
        "platform_clearing",
        "平台待撥款",
        ASSET,
        "電商平台錢包裡還沒提領的錢；每個通路帳號在這個科目下各有一個細項，由系統自動建立。",
        "{account}增加 {amount} 元",
        "{account}撥款或提領 {amount} 元",
        parent=True,
    ),
    _role(
        "inventory_goods",
        "商品存貨",
        ASSET,
        "買進來準備直接賣的商品。",
        "商品存貨增加 {amount} 元",
        "商品存貨減少 {amount} 元",
    ),
    _role(
        "inventory_material",
        "原料存貨",
        ASSET,
        "生產用的原料。",
        "原料增加 {amount} 元",
        "原料減少 {amount} 元",
    ),
    _role(
        "inventory_semi",
        "半成品存貨",
        ASSET,
        "生產到一半、之後還要再加工的半成品。",
        "半成品增加 {amount} 元",
        "半成品減少 {amount} 元",
    ),
    _role(
        "inventory_finished",
        "製成品存貨",
        ASSET,
        "自己生產完成、可以出售的成品。",
        "製成品增加 {amount} 元",
        "製成品減少 {amount} 元",
    ),
    _role(
        "wip",
        "在製品",
        ASSET,
        "已經投入生產、還沒完工的料工費。",
        "投入生產 {amount} 元",
        "完工轉出 {amount} 元",
    ),
    _role(
        "subcontract_wip",
        "委外加工",
        ASSET,
        "送到外面加工、還沒收回的料與加工費。",
        "送外加工 {amount} 元",
        "委外加工完成轉出 {amount} 元",
    ),
    _role(
        "prepaid_purchase",
        "預付貨款",
        ASSET,
        "貨還沒到就先付給供應商的錢，依供應商逐筆記錄。",
        "先付給{party} {amount} 元（貨還沒到）",
        "用預付款抵{party}的貨款 {amount} 元",
        requires_party=True,
        open_items=True,
    ),
    _role(
        "input_vat",
        "進項稅額",
        ASSET,
        "買東西時付的營業稅，申報時可以扣抵。",
        "買東西付的營業稅 {amount} 元",
        "進項稅額扣抵或轉出 {amount} 元",
    ),
    _role(
        "vat_carryforward",
        "留抵稅額",
        ASSET,
        "營業稅溢付、留到下一期扣抵的金額。",
        "營業稅溢付、留到下期抵 {amount} 元",
        "用留抵稅額抵繳 {amount} 元",
    ),
    _role(
        "vat_refund_receivable",
        "應收退稅款",
        ASSET,
        "營業稅申報後國稅局要退還的稅款（零稅率銷售或買固定資產溢付的稅額）。",
        "營業稅應退稅款 {amount} 元",
        "收到營業稅退稅 {amount} 元",
    ),
    _role(
        "notes_payable",
        "應付票據",
        LIABILITY,
        "我們開給供應商、還沒兌現的支票。",
        "開給{party}的票據兌現 {amount} 元",
        "開票給{party} {amount} 元",
        requires_party=True,
    ),
    _role(
        "ap",
        "應付帳款",
        LIABILITY,
        "進了貨還沒付的錢，依供應商逐筆記錄。",
        "付給{party} {amount} 元",
        "我們欠{party} {amount} 元",
        requires_party=True,
        open_items=True,
    ),
    _role(
        "other_payable",
        "其他應付款",
        LIABILITY,
        "費用已經發生、錢還沒付（例如收到帳單還沒繳）；可以沒有往來對象。",
        "付掉還沒付的費用 {amount} 元",
        "費用還沒付 {amount} 元",
        open_items=True,
    ),
    _role(
        "advance_receipts",
        "預收貨款",
        LIABILITY,
        "客戶先付、貨還沒出的錢，依客戶逐筆記錄。",
        "預收款抵{party}的貨款 {amount} 元",
        "{party}先付了 {amount} 元（貨還沒出）",
        requires_party=True,
        open_items=True,
    ),
    _role(
        "output_vat",
        "銷項稅額",
        LIABILITY,
        "賣東西時向客人代收的營業稅。",
        "代收的營業稅減少（退回或折讓）{amount} 元",
        "代收營業稅 {amount} 元",
    ),
    _role(
        "vat_payable",
        "應付營業稅",
        LIABILITY,
        "申報後這一期要繳的營業稅。",
        "繳納營業稅 {amount} 元",
        "這一期應繳營業稅 {amount} 元",
    ),
    _role(
        "opening_suspense",
        "期初待確認",
        LIABILITY,
        "期初餘額借貸不平衡、使用者選擇先記下來待確認的差額。月結會提醒這個科目有餘額，所以其他暫收款請另開細項，不要記在這裡。",
        "期初差額待確認 {amount} 元",
        "期初差額待確認 {amount} 元",
    ),
    _role(
        "retained_earnings",
        "累積盈虧",
        EQUITY,
        "以前年度賺或賠累積下來的金額，年結時轉入。",
        "累積虧損增加 {amount} 元",
        "累積盈餘增加 {amount} 元",
    ),
    _role(
        "current_pl",
        "本期損益",
        EQUITY,
        "今年度到目前為止賺或賠的金額。",
        "本期虧損 {amount} 元",
        "本期賺了 {amount} 元",
    ),
    _role(
        "sales_revenue",
        "銷貨收入",
        REVENUE,
        "賣商品的收入（不含營業稅）。",
        "銷貨收入減少 {amount} 元",
        "賣了貨 {amount} 元",
    ),
    _role(
        "sales_return",
        "銷貨退回",
        REVENUE,
        "客人退貨減少的收入；正常餘額在借方。",
        "客人退貨 {amount} 元",
        "銷貨退回減少 {amount} 元",
        side="debit",
    ),
    _role(
        "sales_allowance",
        "銷貨折讓",
        REVENUE,
        "賣出後給客人的折讓或平台補貼；正常餘額在借方。",
        "給客人折讓 {amount} 元",
        "銷貨折讓減少 {amount} 元",
        side="debit",
    ),
    _role(
        "sales_discount",
        "銷貨折扣",
        REVENUE,
        "收款時給客人的折扣或尾數優惠；正常餘額在借方。",
        "收款時給客人折扣 {amount} 元",
        "銷貨折扣減少 {amount} 元",
        side="debit",
    ),
    _role(
        "other_income",
        "其他收入",
        REVENUE,
        "不是一般銷貨的其他營業收入，例如平台撥了錢、卻找不到對應訂單的款項（先記在這裡，查明後再更正）。",
        "其他收入減少 {amount} 元",
        "其他收入 {amount} 元",
    ),
    _role(
        "cogs",
        "銷貨成本",
        COST,
        "賣出去的貨原本的成本。",
        "賣出貨品的成本 {amount} 元",
        "銷貨成本減少 {amount} 元",
    ),
    _role(
        "purchase_expense",
        "進貨費用",
        COST,
        "進貨時附帶的運費、服務費等費用。",
        "進貨的運費等費用 {amount} 元",
        "進貨費用減少 {amount} 元",
    ),
    _role(
        "inventory_gain_loss",
        "存貨盤盈虧",
        COST,
        "盤點、報廢、樣品等存貨數量差異的金額。",
        "存貨盤虧或報廢 {amount} 元",
        "存貨盤盈 {amount} 元",
    ),
    _role(
        "production_loss",
        "生產損失",
        COST,
        "成本結算時無法轉入成品的生產損失。",
        "生產損失 {amount} 元",
        "生產損失減少 {amount} 元",
    ),
    _role(
        "bank_fee",
        "銀行手續費",
        NON_OPERATING,
        "匯款、轉帳時銀行收的手續費。",
        "付銀行手續費 {amount} 元",
        "銀行手續費退回 {amount} 元",
    ),
    _role(
        "platform_fee",
        "平台手續費",
        NON_OPERATING,
        "電商平台收的成交、金流等手續費。",
        "付平台手續費 {amount} 元",
        "平台手續費退回 {amount} 元",
    ),
    _role(
        "shipping_expense",
        "運費",
        EXPENSE,
        "出貨的運費。",
        "付運費 {amount} 元",
        "運費退回 {amount} 元",
    ),
    _role(
        "ad_expense",
        "廣告費",
        EXPENSE,
        "廣告與行銷的費用。",
        "付廣告費 {amount} 元",
        "廣告費退回 {amount} 元",
    ),
    _role(
        "other_expense",
        "其他費用",
        EXPENSE,
        "不屬於其他類別的營業費用，例如平台罰款。",
        "其他費用 {amount} 元",
        "其他費用退回 {amount} 元",
    ),
    _role(
        "bad_debt_expense",
        "呆帳損失",
        EXPENSE,
        "確定收不回來的應收帳款。",
        "認列收不回來的帳 {amount} 元",
        "呆帳損失減少 {amount} 元",
    ),
    _role(
        "depreciation",
        "折舊",
        EXPENSE,
        "設備、裝修等固定資產每年分攤的成本；年結時提醒這個年度有沒有記。",
        "提列折舊 {amount} 元",
        "折舊減少 {amount} 元",
    ),
    _role(
        "bad_debt_recovery",
        "呆帳轉回",
        NON_OPERATING,
        "已經認列呆帳、後來又收回來的錢。",
        "呆帳轉回減少 {amount} 元",
        "收回以前認列的呆帳 {amount} 元",
        side="credit",
    ),
    _role(
        "interest_income",
        "利息收入",
        NON_OPERATING,
        "銀行存款等的利息。",
        "利息收入減少 {amount} 元",
        "收到利息 {amount} 元",
        side="credit",
    ),
    _role(
        "rounding",
        "尾差",
        EXPENSE,
        "分換算成元、四捨五入產生的差額。屬於營業費用類，只能移到同類的科目。",
        "四捨五入尾差 {amount} 元",
        "四捨五入尾差 {amount} 元",
    ),
)

ROLES: dict[str, RoleDef] = {r.key: r for r in _ALL}


def label(role: str) -> str:
    return ROLES[role].label


def options() -> list[dict[str, str]]:
    """`GET /erp/options` 的 `account_roles`：`[{value, label}]`，依角色宣告的順序。"""
    return [{"value": r.key, "label": r.label} for r in _ALL]


def ordered(roles: list[str] | set[str]) -> list[str]:
    """依角色宣告的順序排列（輸出與 `moved_roles` 用同一個順序）。"""
    return [key for key in ROLES if key in roles]
