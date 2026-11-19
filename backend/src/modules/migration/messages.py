"""搬遷種類的問題代碼 → 白話說明（細部設計 §5.3.5 的寫法：哪一欄、看到什麼、為什麼不行、怎麼改）。

這是唯一來源（裁定 R-15）：每個搬遷種類以 `ImportKind.messages` 帶這一份，框架用它產生批次輸出
每一列的 `message` 與問題清單下載的「問題說明」；前端不另存範本。句子**不帶**「第 N 列」：
列號由畫面與問題清單自己顯示。範本以 `str.format_map` 套用參數（框架的 `field_label`、`value`，
種類自己的 `item_code`、`warehouses`、`other_row` 等）；框架代碼（例如 `number_invalid`）在這裡
有句子時以這裡為準。

Task 4–6 的種類把自己的代碼加進 `MESSAGES`。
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
}


def warehouses_text(rows: list[tuple[str, str]]) -> str:
    """`warehouse_missing` 的 `warehouses` 參數：「W1 總倉、W2 中山店」。"""
    return "、".join(f"{code} {name}" for code, name in rows)
