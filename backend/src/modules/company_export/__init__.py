"""完整資料匯出包（子專案 6 Task 10，細部設計 §5.5.6）：資料可攜與停用時交還資料。

平台功能（preflight R-2）：沒有 ModuleSpec、不在 `workspace.modules`、不受方案模組限制，唯讀時
也可以申請。`builder.py` 產生 zip（背景工作 `company_export.build`），`router.py` 是申請、清單與
下載的 HTTP（只有 owner，`company:export`）。
"""
