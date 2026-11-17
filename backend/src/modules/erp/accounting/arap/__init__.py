"""應收應付（子專案 3 Task 9）。

- `entity`：收款單、付款單、沖帳單與支票的資料列；
- `common`：共用的檢查、讀取與作廢（取消配對＋沖回傳票）；
- `cashdoc`：收款單與付款單共用的流程；`receipts`（`RC`）、`payments`（`PM`）；
- `checks`：支票的兌現與退票；
- `settlements`（`ST`）：未沖項目互抵；`bad_debt`：沖銷呆帳；
- `suggest`：未沖項目清單與自動勾選建議；
- `reports`：帳齡、應付預測、對帳單與往來餘額；
- `router`：`/api/v1/accounting/receipts|payments|settlements|checks|open-items|…`。
"""
