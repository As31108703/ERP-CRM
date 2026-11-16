"""記帳士工作畫面（子專案 3 Task 20）。

- `pending_summary`：一家公司的會計待辦摘要（`PendingSummary`，藍圖 #15）、`extra` 計數的登記、
  公司首頁的提醒；匯入時登記記帳士客戶清單的掛鉤與排序（`firm.client_hooks`）；
- `review`：傳票確認（依來源分組、警示排在最前面、整批確認 `voucher.review`）；
- `questions`：詢問客戶（`voucher.question`）與回覆記帳士（`question.reply`），`acc_question`
  只能新增；
- `exports`：傳票明細 CSV 與科目餘額表 Excel；
- `router`：HTTP 路由。
"""
