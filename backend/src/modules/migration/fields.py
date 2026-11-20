"""搬遷的欄位定義表（細部設計 §5.3.2、§5.3.3）：每種搬遷資料一張，範本、說明頁、預檢與前端的
欄位選單都由它產生，是唯一來源。

這是產品規則，不是別名表：每個欄位只有一個顯示名稱（`FieldDef.label`）與一個內部鍵
（`FieldDef.key`）；列舉欄位的 `enum_values` 是內部值、`enum_labels` 直接取自主檔自己的白話名稱
（`ITEM_TYPE_LABELS`、`TAX_TYPE_LABELS`、`warehouses.KIND_LABELS`、`parties.PAYMENT_TERMS_LABELS`；
裁定 R-14），是／否欄位共用 `YES_NO`。檔案寫的是內部值或那一個名稱都直接採用（框架的機械規則）。

- `KINDS`：種類 → `KindDef`，宣告順序就是精靈的步驟順序（`order` 是細部設計表格的編號）。
- `template_id(kind)`：範本隱藏頁 `_fields` A2 的範本種類（`migration.item@1`）。
- 欄位鍵只增不改（舊版範本仍可上傳）：退役的鍵記在 `RETIRED_KEYS`，框架讀到不認得的鍵時視為
  「不匯入」。
- `total_row(kind)`：合計列的判斷（權威鍵欄位空白、但有數字欄有值）。
"""

import dataclasses
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from src.core.tax import TAX_TYPE_LABELS
from src.modules.erp.inventory.items import ITEM_TYPE_LABELS
from src.modules.erp.inventory.warehouses import KIND_LABELS as WAREHOUSE_KIND_LABELS
from src.modules.erp.parties.service import PAYMENT_TERMS_LABELS
from src.platform.fileimport.kinds import FieldDef, FieldType, NormalizedRow

# 是／否欄位（批號管理、可輸入小數）：內部值 true／false（Excel 的布林儲存格也是 TRUE／FALSE）
YES_NO: dict[str, str] = {"true": "是", "false": "否"}

# 期初庫存的單位成本：不擋小數位數，寫入時 `round_half_up(元 × 100)` 分（任務 5 簡報）
UNIT_COST_FORMAT = "金額，元；超過 2 位小數會四捨五入到分"

# 單批列數上限（細部設計 §5.3.5；單檔 20 MiB 沿用框架）
MAX_ROWS = 50000

Money = Literal["minor", "dollar"]
Existing = Literal["policy", "error", "none"]


@dataclass(frozen=True)
class MigrationField:
    """一個欄位：框架的 `FieldDef` 加上說明頁的內容。`money="minor"` 是以元輸入、最多 2 位小數、
    寫入時轉成分；`"dollar"` 是整數元。`allowed` 是非列舉欄位的允許值說明（列舉欄位由
    `enum_labels` 產生）。"""

    field: FieldDef
    help: str
    example: str
    allowed: str = ""
    money: Money | None = None
    # 說明頁「格式」欄的特別寫法（例如期初庫存的單位成本會四捨五入到分）；空字串用一般寫法
    format: str = ""

    @property
    def key(self) -> str:
        return self.field.key

    @property
    def label(self) -> str:
        return self.field.label

    @property
    def required(self) -> bool:
        return self.field.required

    def shown(self) -> tuple[str, ...]:
        """列舉欄位的顯示字（下拉選單、說明頁的允許值）；其他欄位為空。"""
        return self.field.enum_labels or self.field.enum_values

    def allowed_text(self) -> str:
        if self.field.type == "enum":
            return "／".join(self.shown())
        return self.allowed

    def format_text(self) -> str:
        """說明頁的「格式」欄。"""
        if self.format:
            return self.format
        if self.money == "minor":
            return "金額，元，最多 2 位小數"
        if self.money == "dollar":
            return "金額，整數元"
        return _FORMATS[self.field.type]


_FORMATS: dict[FieldType, str] = {
    "text": "文字",
    "number": "數字",
    "date": "日期，例如 2027/01/01",
    "enum": "從下拉選單選一個",
}


@dataclass(frozen=True)
class KindDef:
    """一種搬遷資料。`permission` 是上傳與確認的權限；`existing`：主檔的「已存在」由使用者選
    略過或更新（`policy`）、期初資料已存在一律是錯誤（`error`）、沒有已存在的概念（`none`）。
    `allow_partial=False` 時不能只匯入沒有問題的列。`requires_module` 是這一步要啟用的模組
    （會計步驟在會計模組未啟用時鎖住）。`samples` 是範例頁的三列（欄位鍵 → 顯示的值）。"""

    kind: str
    label: str
    order: str
    version: int
    fields: tuple[MigrationField, ...]
    permission: str
    existing: Existing
    allow_partial: bool
    max_rows: int = MAX_ROWS
    requires_module: str | None = None
    samples: tuple[Mapping[str, str], ...] = ()

    def field_defs(self) -> tuple[FieldDef, ...]:
        return tuple(f.field for f in self.fields)

    def field(self, key: str) -> MigrationField:
        return next(f for f in self.fields if f.key == key)


def _f(
    key: str,
    label: str,
    required: bool,
    type_: FieldType,
    help: str,
    example: str,
    *,
    allowed: str = "",
    money: Money | None = None,
    enum: Mapping[str, str] | None = None,
) -> MigrationField:
    values = tuple(enum or ())
    labels = tuple((enum or {}).values())
    return MigrationField(
        FieldDef(key, label, required, type_, values, labels), help, example, allowed, money
    )


def _text(
    key: str, label: str, help: str, example: str, *, required: bool = False, allowed: str = ""
) -> MigrationField:
    return _f(key, label, required, "text", help, example, allowed=allowed)


def _number(
    key: str, label: str, help: str, example: str, *, required: bool = False, allowed: str = ""
) -> MigrationField:
    return _f(key, label, required, "number", help, example, allowed=allowed)


def _money(
    key: str, label: str, help: str, example: str, money: Money, *, required: bool = False
) -> MigrationField:
    return _f(key, label, required, "number", help, example, money=money)


def _date(
    key: str, label: str, help: str, example: str, *, required: bool = False
) -> MigrationField:
    return _f(key, label, required, "date", help, example)


def _enum(key: str, label: str, help: str, example: str, enum: Mapping[str, str]) -> MigrationField:
    return _f(key, label, False, "enum", help, example, enum=enum)


_TAX_ID = _text(
    "tax_id",
    "統一編號",
    "8 位數字；有填時公司內不能重複，會檢查檢查碼",
    "12345675",
    allowed="8 位數字",
)
_INVOICE_TITLE = _text("invoice_title", "發票抬頭", "開發票時的買受人名稱", "好客商行股份有限公司")
_PHONE = _text("phone", "電話", "市話或手機，只留數字比對", "0912-345-678")
_EMAIL = _text("email", "電子郵件", "", "service@example.com")
_TERMS_DAYS = _number(
    "terms_days", "月結天數", "月結時幾天後收付款，0 到 180", "30", allowed="0 到 180 的整數"
)
_NOTES = _text("notes", "備註", "", "")


def _payment_terms(label: str) -> MigrationField:
    return _enum("payment_terms", label, "不填為現結", "月結", PAYMENT_TERMS_LABELS)


def _open_item_fields(party: str, open_label: str) -> tuple[MigrationField, ...]:
    return (
        _text(
            "party_code",
            f"{party}編號",
            f"{party}在系統裡的編號（先匯入{party}）",
            "C-OLD-17",
            required=True,
        ),
        _text(
            "doc_no",
            "原單據號碼",
            "舊系統的發票或單據號碼；只知道總額時填 OPENING",
            "AB12345678",
            required=True,
        ),
        _date("doc_date", "單據日期", "必須在開帳日之前", "2026/11/20", required=True),
        _date("due_date", "到期日", "沒有到期日可以不填", "2026/12/31"),
        _money("original_amount", "原金額", "單據的含稅總額", "52500", "dollar", required=True),
        _money(
            "open_amount",
            open_label,
            "開帳日前一天還沒結清的金額",
            "31500",
            "dollar",
            required=True,
        ),
        _text("invoice_no", "發票號碼", "有開發票時填", "AB12345678"),
    )


WAREHOUSE = KindDef(
    kind="migration.warehouse",
    label="倉庫",
    order="1",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    fields=(
        _text("code", "倉庫代號", "公司內不重複的代號", "W2", required=True),
        _text("name", "倉庫名稱", "顯示在單據與報表上的倉庫名稱", "中山店", required=True),
        _enum("kind", "倉庫類型", "不填為一般倉庫", "門市", WAREHOUSE_KIND_LABELS),
    ),
    samples=(
        {"code": "W2", "name": "中山店", "kind": "門市"},
        {"code": "W3", "name": "內湖倉", "kind": "一般倉庫"},
        {"code": "W4", "name": "大同加工廠", "kind": "委外加工廠"},
    ),
)

ITEM = KindDef(
    kind="migration.item",
    label="商品",
    order="2",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    fields=(
        _text("code", "商品編號", "公司內不重複的編號", "A-1001", required=True),
        _text(
            "name", "品名", "顯示在單據、發票與報表上的商品名稱", "有機紅茶 500ml", required=True
        ),
        _text("spec", "規格", "", "24 入／箱"),
        _text("barcode", "條碼", "有填時一個條碼只能對應一項商品", "4710000000000"),
        _text("category", "分類", "", "飲料"),
        _enum("item_type", "商品型態", "不填為一般商品", "一般商品", ITEM_TYPE_LABELS),
        _text("stock_unit", "庫存單位", "庫存與銷售的單位", "瓶", required=True),
        _text("purchase_unit", "採購單位", "不填時與庫存單位相同", "箱"),
        _number(
            "purchase_factor",
            "採購單位換算",
            "1 個採購單位等於幾個庫存單位",
            "24",
            allowed="正整數",
        ),
        _enum("allow_fraction", "可輸入小數", "數量可不可以有小數，不填為否", "否", YES_NO),
        _enum("tax_type", "稅別", "不填為應稅", "應稅", TAX_TYPE_LABELS),
        _money("sale_price", "零售含稅價", "", "45", "minor"),
        _money("wholesale_price", "批發價", "", "38.5", "minor"),
        _money("purchase_price", "最近進價", "", "30", "minor"),
        _enum("lot_tracked", "批號管理", "要不要記錄批號與有效期限，不填為否", "否", YES_NO),
        _number("shelf_life_days", "保存天數", "有批號管理時的保存天數", "365", allowed="正整數"),
        _number("safety_stock", "安全存量", "", "48"),
        _number("reorder_point", "再訂購點", "", "96"),
    ),
    samples=(
        {
            "code": "A-1001",
            "name": "有機紅茶 500ml",
            "barcode": "4710000000000",
            "item_type": "一般商品",
            "stock_unit": "瓶",
            "purchase_unit": "箱",
            "purchase_factor": "24",
            "tax_type": "應稅",
            "sale_price": "45",
            "purchase_price": "30",
            "lot_tracked": "是",
            "shelf_life_days": "365",
        },
        {
            "code": "B-2001",
            "name": "手工皂",
            "item_type": "一般商品",
            "stock_unit": "個",
            "tax_type": "應稅",
            "sale_price": "120",
            "purchase_price": "60",
        },
        {
            "code": "SET-1",
            "name": "紅茶禮盒",
            "item_type": "組合商品",
            "stock_unit": "組",
            "tax_type": "應稅",
            "sale_price": "500",
        },
    ),
)

BUNDLE_LINE = KindDef(
    kind="migration.bundle_line",
    label="組合商品組成",
    order="2a",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    fields=(
        _text(
            "bundle_code", "組合商品編號", "商品型態是組合商品的商品編號", "SET-1", required=True
        ),
        _text(
            "component_code",
            "單品編號",
            "組成的單品（不能是組合商品或勞務）",
            "A-1001",
            required=True,
        ),
        _number("qty", "每組數量", "一組裡有幾個這個單品", "6", required=True),
    ),
    samples=(
        {"bundle_code": "SET-1", "component_code": "A-1001", "qty": "6"},
        {"bundle_code": "SET-1", "component_code": "B-2001", "qty": "1"},
        {"bundle_code": "SET-2", "component_code": "A-1001", "qty": "12"},
    ),
)

CUSTOMER = KindDef(
    kind="migration.customer",
    label="客戶",
    order="3",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    fields=(
        _text("code", "客戶編號", "舊系統的客戶編號，公司內不重複", "C-OLD-17", required=True),
        _text("name", "客戶名稱", "顯示在單據與報表上的客戶名稱", "好客商行", required=True),
        _TAX_ID,
        _INVOICE_TITLE,
        _PHONE,
        _EMAIL,
        _text("billing_address", "帳單地址", "", "臺北市中山區南京東路一段 1 號"),
        _text("shipping_address", "送貨地址", "", "臺北市中山區南京東路一段 1 號"),
        _payment_terms("收款條件"),
        _TERMS_DAYS,
        _NOTES,
    ),
    samples=(
        {
            "code": "C-OLD-17",
            "name": "好客商行",
            "tax_id": "12345675",
            "invoice_title": "好客商行股份有限公司",
            "phone": "02-2511-0000",
            "payment_terms": "月結",
            "terms_days": "30",
        },
        {"code": "C-OLD-18", "name": "王小明", "phone": "0912-345-678", "payment_terms": "現結"},
        {"code": "C-OLD-19", "name": "大同餐廳", "email": "order@example.com"},
    ),
)

SUPPLIER = KindDef(
    kind="migration.supplier",
    label="供應商",
    order="4",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    fields=(
        _text("code", "供應商編號", "舊系統的供應商編號，公司內不重複", "S-OLD-3", required=True),
        _text("name", "供應商名稱", "顯示在單據與報表上的供應商名稱", "茶葉行", required=True),
        _TAX_ID,
        _INVOICE_TITLE,
        _PHONE,
        _EMAIL,
        _text("billing_address", "地址", "", "新北市板橋區文化路一段 1 號"),
        _payment_terms("付款條件"),
        _TERMS_DAYS,
        _text("bank_code", "銀行代號", "匯款的銀行代號（3 碼）", "812", allowed="3 位數字"),
        _text(
            "bank_account",
            "銀行帳號",
            "匯款帳號，橫線會自動去掉",
            "1234-5678-90",
            allowed="6 到 16 位數字",
        ),
        _NOTES,
    ),
    samples=(
        {
            "code": "S-OLD-3",
            "name": "茶葉行",
            "tax_id": "12345675",
            "payment_terms": "月結",
            "terms_days": "60",
            "bank_code": "812",
            "bank_account": "1234-5678-90",
        },
        {"code": "S-OLD-4", "name": "包材公司", "payment_terms": "現結"},
        {"code": "S-OLD-5", "name": "物流公司", "phone": "02-2222-3333"},
    ),
)

MEMBER = KindDef(
    kind="migration.member",
    label="會員",
    order="4a",
    version=1,
    permission="migration:master",
    existing="policy",
    allow_partial=True,
    # 會員是門市模組的資料：沒有啟用門市時步驟鎖住（預檢另以 `module_off` 擋下）
    requires_module="retail",
    fields=(
        _text("member_no", "會員編號", "不填時以手機比對；兩個都沒有視為新會員", "M0001"),
        _text("name", "姓名", "會員的姓名（不用來比對會員）", "陳美玲", required=True),
        _text("phone", "手機", "只留數字比對，有填時不能重複", "0912-345-678"),
        _EMAIL,
        _date("birthday", "生日", "", "1990/05/20"),
        _date("joined_on", "入會日", "", "2025/03/01"),
        _NOTES,
    ),
    samples=(
        {
            "member_no": "M0001",
            "name": "陳美玲",
            "phone": "0912-345-678",
            "joined_on": "2025/03/01",
        },
        {"member_no": "M0002", "name": "林志明", "phone": "0922-000-111"},
        {"name": "張小華", "phone": "0933-222-444", "birthday": "1990/05/20"},
    ),
)

OPENING_STOCK = KindDef(
    kind="migration.opening_stock",
    label="期初庫存",
    order="5",
    version=1,
    permission="migration:inventory",
    existing="error",
    allow_partial=True,
    fields=(
        _text("warehouse_code", "倉庫代號", "空白為總倉；從下拉選單選公司的倉庫", "WH01"),
        _text(
            "item_code", "商品編號", "先匯入商品；組合商品與勞務沒有庫存", "A-1001", required=True
        ),
        _text("lot_no", "批號", "批號管理的商品必填；沒有批號可以填「期初」", "期初"),
        _date("expiry_date", "有效期限", "", "2027/06/30"),
        _number("qty", "數量", "開帳日前一天結束時的在庫數量", "120", required=True),
        dataclasses.replace(
            _money(
                "unit_cost",
                "單位成本",
                "每個庫存單位的成本；超過 2 位小數時四捨五入到分（預檢會提醒）",
                "12.5",
                "minor",
                required=True,
            ),
            format=UNIT_COST_FORMAT,
        ),
    ),
    samples=(
        {
            "warehouse_code": "WH01",
            "item_code": "A-1001",
            "lot_no": "期初",
            "expiry_date": "2027/06/30",
            "qty": "120",
            "unit_cost": "30",
        },
        {"warehouse_code": "WH01", "item_code": "B-2001", "qty": "50", "unit_cost": "12.5"},
        {"warehouse_code": "W2", "item_code": "B-2001", "qty": "20", "unit_cost": "13"},
    ),
)

RECEIVABLE = KindDef(
    kind="migration.receivable",
    label="期初應收",
    order="6",
    version=1,
    permission="migration:finance",
    existing="error",
    allow_partial=False,
    requires_module="accounting",
    fields=_open_item_fields("客戶", "未收金額"),
    samples=(
        {
            "party_code": "C-OLD-17",
            "doc_no": "AB12345678",
            "doc_date": "2026/11/20",
            "due_date": "2026/12/31",
            "original_amount": "52500",
            "open_amount": "31500",
            "invoice_no": "AB12345678",
        },
        {
            "party_code": "C-OLD-17",
            "doc_no": "AB12345679",
            "doc_date": "2026/12/05",
            "original_amount": "8400",
            "open_amount": "8400",
        },
        {
            "party_code": "C-OLD-19",
            "doc_no": "OPENING",
            "doc_date": "2026/12/31",
            "original_amount": "12000",
            "open_amount": "12000",
        },
    ),
)

PAYABLE = KindDef(
    kind="migration.payable",
    label="期初應付",
    order="7",
    version=1,
    permission="migration:finance",
    existing="error",
    allow_partial=False,
    requires_module="accounting",
    fields=_open_item_fields("供應商", "未付金額"),
    samples=(
        {
            "party_code": "S-OLD-3",
            "doc_no": "CD23456789",
            "doc_date": "2026/12/10",
            "due_date": "2027/02/10",
            "original_amount": "15750",
            "open_amount": "15750",
            "invoice_no": "CD23456789",
        },
        {
            "party_code": "S-OLD-4",
            "doc_no": "P-1203",
            "doc_date": "2026/12/03",
            "original_amount": "6000",
            "open_amount": "2000",
        },
        {
            "party_code": "S-OLD-5",
            "doc_no": "OPENING",
            "doc_date": "2026/12/31",
            "original_amount": "3300",
            "open_amount": "3300",
        },
    ),
)

ACCOUNT = KindDef(
    kind="migration.account",
    label="新增科目",
    order="8a",
    version=1,
    permission="migration:finance",
    existing="error",
    allow_partial=False,
    requires_module="accounting",
    fields=(
        _text("code", "科目代碼", "新的子科目代碼，不能與既有科目重複", "1191-01", required=True),
        _text(
            "name", "科目名稱", "顯示在傳票與報表上的科目名稱", "應收帳款－關係人", required=True
        ),
        _text(
            "parent_code",
            "上層科目代碼",
            "公司科目表裡的科目，或同一個檔案前面新增的科目",
            "1191",
            required=True,
        ),
    ),
    samples=(
        {"code": "1191-01", "name": "應收帳款－關係人", "parent_code": "1191"},
        {"code": "1191-01-01", "name": "應收帳款－關係人甲", "parent_code": "1191-01"},
        {"code": "6125-01", "name": "文具用品", "parent_code": "6125"},
    ),
)

ACCOUNT_BALANCE = KindDef(
    kind="migration.account_balance",
    label="科目期初餘額",
    order="8",
    version=1,
    permission="migration:finance",
    existing="none",
    allow_partial=False,
    requires_module="accounting",
    fields=(
        _text("code", "科目代碼", "公司科目表裡可以入帳的科目", "1111", required=True),
        _money("debit", "借方餘額", "借方或貸方擇一填寫", "120000", "dollar"),
        _money("credit", "貸方餘額", "借方或貸方擇一填寫", "", "dollar"),
    ),
    samples=(
        {"code": "1111", "debit": "120000"},
        {"code": "2171", "credit": "15750"},
        {"code": "3351", "credit": "104250"},
    ),
)

# 宣告順序就是精靈的步驟順序（新增科目在科目期初餘額之前）
KINDS: dict[str, KindDef] = {
    k.kind: k
    for k in (
        WAREHOUSE,
        ITEM,
        BUNDLE_LINE,
        CUSTOMER,
        SUPPLIER,
        MEMBER,
        OPENING_STOCK,
        RECEIVABLE,
        PAYABLE,
        ACCOUNT,
        ACCOUNT_BALANCE,
    )
}

# 種類 → 退役的欄位鍵（舊版範本的這些欄視為「不匯入」）；第 1 版沒有
RETIRED_KEYS: dict[str, frozenset[str]] = {}


def get(kind: str) -> KindDef | None:
    return KINDS.get(kind)


def template_id(kind: str) -> str:
    """範本隱藏頁 `_fields` A2 的範本種類，例如 `migration.item@1`。"""
    return f"{kind}@{KINDS[kind].version}"


def template_prefix(kind: str) -> str:
    """這個種類各版本範本共同的開頭（框架的 `template_id_prefix`）。"""
    return f"{kind}@"


def authority_key(kind: str) -> str:
    """權威鍵欄位：第一個必填的文字欄。"""
    return next(f.key for f in KINDS[kind].fields if f.required and f.field.type == "text")


def total_row(kind: str) -> Callable[[NormalizedRow], bool] | None:
    """合計列：權威鍵欄位空白、而且有任何數字欄有值。沒有數字欄的種類沒有合計列（None）。"""
    key = authority_key(kind)
    numbers = tuple(f.key for f in KINDS[kind].fields if f.field.type == "number")
    if not numbers:
        return None

    def check(row: NormalizedRow) -> bool:
        return row.values.get(key) is None and any(row.values.get(n) is not None for n in numbers)

    return check
