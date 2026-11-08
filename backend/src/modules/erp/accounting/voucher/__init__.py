"""傳票核心（細部設計 §5.3、§5.6、§5.7、§5.9）。

- `entity`：期間、傳票與明細、科目餘額、未沖項目與沖帳配對的資料列；
- `service`：建立、修改、過帳、作廢草稿（`LineIn`、`VoucherIn`）；
- `corrections`：沖回與調整；
- `balance`：科目餘額（並登記科目表的掛鉤）；
- `periods`：總帳期間與鎖定檢查；
- `open_items`：未沖項目與沖帳配對、`arap.*` 事件；
- `display`：收入／支出／轉帳與「錢的流向」；
- `messages`：白話名稱、提醒與期間鎖定的訊息；
- `router`：`/api/v1/accounting/vouchers…`。
"""
