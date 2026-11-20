"""搬遷種類的問題代碼 → 白話說明（細部設計 §5.3.5 的寫法：哪一欄、看到什麼、為什麼不行、怎麼改）。

這是唯一來源（裁定 R-15）：每個搬遷種類以 `ImportKind.messages` 帶這一份，框架用它產生批次輸出
每一列的 `message` 與問題清單下載的「問題說明」；前端不另存範本。句子**不帶**「第 N 列」：
列號由畫面與問題清單自己顯示。範本以 `str.format_map` 套用參數（框架的 `field_label`、`value`，
種類自己的 `item_code`、`warehouses`、`other_row` 等）；框架代碼（例如 `number_invalid`）在這裡
有句子時以這裡為準。

Task 4–6 的種類把自己的代碼加進 `MESSAGES`（主檔種類共用同一份，參數由種類帶入）。
"""

MESSAGES: dict[str, str] = {
    # 框架代碼的搬遷版句子
    "number_invalid": "『{field_label}』是『{value}』，這裡要填數字，例如 12 或 12.5。",
    # 共同
    "duplicate_in_file": "『{field_label}』{value} 和第 {other_row} 列重複，請刪掉其中一列",
    "money_precision": "『{field_label}』是『{value}』，金額最多到小數第 2 位（角、分）",
    "money_integer": "『{field_label}』是『{value}』，這裡要填整數元，不能有小數",
    # 細部設計 §5.3.5 的原句
    "tax_id_checksum": (
        "『統一編號』{value} 的檢查碼不對，請對照發票或經濟部商工登記資料再填一次。"
    ),
    "lot_required": (
        "商品 {item_code} 有批號管理，但『批號』是空的。"
        "請填批號；如果這批貨沒有批號，可以填『期初』。"
    ),
    "warehouse_missing": "『倉庫代號』{value} 不存在。目前的倉庫有：{warehouses}。",
    # 細部設計 §1 的條碼重複句
    "barcode_duplicate_in_file": (
        "條碼 {value} 和第 {other_row} 列重複。一個條碼只能對應一項商品，"
        "請刪掉其中一列，或把其中一列的條碼清空"
    ),
    # --- 主檔（Task 4）：共同 ---
    "code_taken": "{field_label} {value} 已經在系統裡，會依匯入選項「略過」或「用檔案內容更新」",
    "archived_taken": (
        "『{field_label}』{value} 屬於已封存的資料。請先到原本的頁面還原它，或改用其他編號"
    ),
    "text_too_long": "『{field_label}』太長了，最多 {max} 個字",
    "money_invalid": "『{field_label}』是『{value}』，金額要是 0 以上的數字",
    "number_negative": "『{field_label}』是『{value}』，不能是負數",
    "qty_format": "『{field_label}』是『{value}』，要填 0 以上的數字，最多 4 位小數",
    "module_off": "要先啟用『{module_label}』模組，才能匯入{kind_label}",
    # 倉庫
    "warehouse_kind_locked": (
        "倉庫 {value} 在系統裡是『{current_label}』，檔案是『{kind_label}』。"
        "倉庫類型建立後不能改，請把『倉庫類型』改成『{current_label}』"
    ),
    # 商品
    "barcode_invalid": "『條碼』{value} 不正確：條碼只能是數字，最多 32 碼",
    "barcode_taken_in_system": (
        "條碼 {value} 已經屬於商品 {other_code}。一個條碼只能對應一項商品，"
        "請清空這一列的條碼，或先修改商品 {other_code} 的條碼"
    ),
    "purchase_factor_invalid": "『採購單位換算』是『{value}』，要填正整數，例如 24",
    "unit_price_zero": "『零售含稅價』是 0，這項商品會以 0 元賣出；如果不是贈品，請填售價",
    "bundle_lot_invalid": "{item_type_label}不能做批號管理，請把『批號管理』改成「否」",
    "shelf_life_invalid": "『保存天數』是『{value}』，要填 1 到 36500 的整數",
    "shelf_life_without_lot": (
        "只有批號管理的商品可以填『保存天數』，請把『批號管理』改成「是」，或清空保存天數"
    ),
    "item_type_manufacturing": (
        "『商品型態』是『{item_type_label}』，要先啟用製造模組才能使用；請改成一般商品或原物料"
    ),
    "item_type_locked": (
        "商品 {value} 在系統裡是『{current_label}』，檔案是『{item_type_label}』。"
        "商品型態建立後不能改"
    ),
    "bundle_lines_pending": (
        "組合商品 {value} 匯入後還沒有組成，請接著用『組合商品組成』範本匯入它的單品；"
        "設定組成之前不能開單據"
    ),
    # 組合商品組成
    "bundle_missing": (
        "『組合商品編號』{value} 不是系統裡的組合商品。請先在商品範本把它的『商品型態』"
        "填成組合商品並確認匯入"
    ),
    "component_missing": "『單品編號』{value} 不在系統裡，請先匯入這項商品",
    "component_invalid": (
        "單品 {value} 是『{item_type_label}』，不能當組成：組成只能是有庫存的單品"
    ),
    "bundle_mixed_tax": (
        "單品 {value} 的稅別是『{component_tax}』，和組合商品 {bundle_code} 的『{bundle_tax}』"
        "不同。組合商品的組成必須是同一種稅別"
    ),
    "qty_invalid": "『{field_label}』是『{value}』，要大於 0，最多 4 位小數",
    "quantity_fraction": "商品 {item_code} 的數量不能有小數，『{field_label}』是『{value}』",
    "bundle_too_many_lines": "組合商品 {value} 的組成超過 {max} 個單品",
    "bundle_lines_exist": (
        "組合商品 {value} 已經有組成，會依匯入選項「略過」或「用檔案內容整份取代」"
    ),
    "bundle_group_invalid": (
        "組合商品 {value} 的第 {other_row} 列有問題。同一個組合商品的組成要一起匯入，請先修正那一列"
    ),
    # 客戶、供應商
    "tax_id_invalid": "『統一編號』{value} 不是 8 位數字，請對照發票或經濟部商工登記資料再填一次。",
    "tax_id_duplicate_in_file": (
        "『統一編號』{value} 和第 {other_row} 列重複。一個統一編號只能對應一個{party_label}，"
        "請刪掉其中一列"
    ),
    "tax_id_taken": (
        "『統一編號』{value} 已經屬於{party_label} {other_code}。如果是同一個{party_label}，"
        "請把『{code_label}』改成 {other_code}"
    ),
    "possible_duplicate": (
        "可能和{party_label} {other_codes} 是同一位（電子郵件或電話相同）。"
        "系統不會合併，確認是不同的對象就可以匯入"
    ),
    "bank_account_invalid": (
        "『銀行代號』要 3 位數字、『銀行帳號』要 6 到 16 位數字，兩個要一起填"
    ),
    "bank_account_taken": (
        "這個銀行帳號已經登記在供應商 {other_code}，同一個帳號只能屬於一個往來對象"
    ),
    "bank_account_duplicate_in_file": (
        "這個銀行帳號和第 {other_row} 列相同，同一個帳號只能屬於一個往來對象"
    ),
    "terms_days_invalid": "『月結天數』是『{value}』，要填 0 到 180 的整數",
    "payment_terms_invalid": "條件是現結時不能填月結天數；要月結請把條件改成「月結」",
    # 會員（手機是個資：句子不帶手機號碼）
    "phone_invalid": "『手機』要有數字",
    "email_invalid": "『電子郵件』格式不正確，要有 @",
    "phone_duplicate_in_file": (
        "『手機』和第 {other_row} 列相同。一支手機只能登記給一位會員，請刪掉其中一列"
    ),
    "phone_taken": "『手機』已經登記給會員 {other_no}{hint}",
    # --- 期初庫存（Task 5） ---
    "item_missing": "『商品編號』{value} 不在系統裡，請先匯入這項商品",
    "item_not_committed": (
        "商品 {value} 在還沒確認匯入的商品檔裡。請先確認匯入商品，再上傳期初庫存"
    ),
    "item_archived": "商品 {value} 已封存，不能放進期初庫存。請先到商品頁還原它",
    "bundle_in_opening": "商品 {value} 是組合商品。組合商品沒有自己的庫存，請改填組成的單品",
    "service_in_opening": "商品 {value} 是勞務，勞務沒有庫存，請刪掉這一列",
    "lot_not_tracked": "商品 {item_code} 沒有批號管理，『批號』{value} 不會匯入",
    "cost_rounded": "『單位成本』{value} 元超過 2 位小數，會四捨五入成 {rounded} 元",
    "lot_expiry_conflict": (
        "商品 {item_code} 批號 {lot_no} 的『有效期限』是 {value}，和{source}的 {kept} 不同。"
        "同一個批號只能有一個有效期限{hint}"
    ),
    "unit_cost_zero": "『單位成本』是 0，這批庫存會以 0 元入帳；如果不是贈品，請填成本",
    "expiry_past": "『有效期限』{value} 早於開帳日 {opening_date}，這批貨在開帳時已經過期",
    "opening_exists": "{target} 已經有期初資料。{hint}",
    # --- 期初應收應付（Task 5） ---
    "party_missing": "『{field_label}』{value} 不在系統裡，請先匯入{party_label}",
    "amount_invalid": (
        "『{open_label}』是 {open_amount}、『原金額』是 {original_amount}："
        "未結清的金額要大於 0，而且不能超過原金額"
    ),
    "doc_after_opening": (
        "單據日期 {value} 不在開帳日 {opening_date} 之前；開帳日當天起的交易請在新系統做"
    ),
    "due_before_doc": "『到期日』{value} 早於單據日期 {doc_date}，請對照原單據再填一次",
    # --- 新增科目（Task 6） ---
    "account_exists": "『科目代碼』{value} 已經在科目表裡（{name}），請換一個代碼，或刪掉這一列",
    "parent_missing": (
        "『上層科目代碼』{value} 不在公司的科目表，也不是這個檔案裡其他列新增的科目。"
        "請對照科目表再填一次"
    ),
    "parent_archived": "上層科目 {value} {name} 已經封存，不能在底下新增科目",
    "parent_has_entries": "上層科目 {value} {name} 已經有傳票，不能再分細項；請改在同一層新增科目",
    "parent_linked": (
        "上層科目 {value} {name} 是銀行帳戶或通路帳號專用的科目，不能再分細項，否則收付款會記不進去"
    ),
    "parent_has_open_items": (
        "上層科目 {value} {name} 已經有期初未沖項目，不能再分細項，否則這些項目會留在不能記帳的"
        "科目上。請先匯入新增科目、再匯入期初應收應付，或到『期初餘額』移除這些項目後再分"
    ),
    "parent_roles_move": (
        "上層科目 {value} {name} 有了子科目後會變成不能直接記帳的彙總科目，"
        "它的系統用途（{roles}）會移到新的科目 {child}"
    ),
    # --- 科目期初餘額（Task 6） ---
    "account_missing": (
        "『科目代碼』{value} 不在公司的科目表。請先到會計的科目表新增，或用『新增科目』範本一起匯入"
    ),
    "account_not_postable": "科目 {value} {name}{why}，請改填可以記帳的科目",
    "party_required": "{message}",
    "too_many_accounts": "科目期初餘額最多 {max} 個科目，這一列超過了，請合併或刪掉不需要的科目",
    "opening_posted": (
        "開帳傳票已經過帳，不能再匯入科目期初餘額。要修改請先到『期初餘額』沖回開帳傳票"
    ),
    "both_sides": "『借方餘額』和『貸方餘額』都有填，一個科目只能填其中一邊",
    "amount_missing": (
        "『借方餘額』和『貸方餘額』都是空的，請填其中一邊；餘額是 0 的科目可以刪掉這一列"
    ),
    "control_mismatch": (
        "{label}：您填 {user}，{detail_label}合計 {detail}，差 {diff}。"
        "請檢查是否漏了某張{doc_label}"
    ),
}

# `account_not_postable` 的原因
NOT_POSTABLE_ARCHIVED = "已經封存"
NOT_POSTABLE_PARENT = "底下還有細項"

# 應收、應付與存貨以外的統制角色（例如預付、預收）的單據名稱
OTHER_DOC_LABEL = "單據"

# `control_mismatch` 的明細名稱與單據名稱，依統制科目的明細來源分類（不是角色清單）：
# 應收、應付（`accounting.opening.SIDE_ROLES`）與存貨角色（庫存期初開帳單）；其他記未沖項目的
# 角色由角色名稱推得（`accounts.control_labels`）
CONTROL_DETAIL_LABELS: dict[str, tuple[str, str]] = {
    "receivable": ("期初應收明細", "發票"),
    "payable": ("期初應付明細", "發票"),
    "inventory": ("期初庫存明細", "期初開帳單"),
}

# `opening_exists` 的後半句：期初庫存（作廢期初開帳單後重新匯入）與期初應收應付（SP3 的期初餘額頁）
OPENING_EXISTS_STOCK = "期初單據要改請作廢重匯"
OPENING_EXISTS_ITEM = "要改請到『期初餘額』修改或移除這筆期初未沖項目"

# `lot_expiry_conflict` 的來源與後半句：系統裡已有的批號（建立後不能改有效期限）或檔案裡另一列
LOT_EXPIRY_SYSTEM = "系統裡已有的批號"
LOT_EXPIRY_SYSTEM_HINT = (
    "，批號建立後不能改有效期限。請把這一列的有效期限改成 {kept} 或清空，或改用其他批號"
)
LOT_EXPIRY_ROW = "第 {other_row} 列"
LOT_EXPIRY_ROW_HINT = "，請把兩列改成一致"
NO_EXPIRY = "（空白）"

# `phone_taken` 的後半句：已存在（以手機比對到同一位會員）或錯誤（會員編號不同）
PHONE_TAKEN_EXISTING = "，視為同一位會員，會依匯入選項「略過」或「用檔案內容更新」"
PHONE_TAKEN_ERROR = (
    "。如果是同一位，請把『會員編號』改成 {other_no} 或清空；不是同一位的話請清空手機"
)


def warehouses_text(rows: list[tuple[str, str]]) -> str:
    """`warehouse_missing` 的 `warehouses` 參數：「W1 總倉、W2 中山店」。"""
    return "、".join(f"{code} {name}" for code, name in rows)
