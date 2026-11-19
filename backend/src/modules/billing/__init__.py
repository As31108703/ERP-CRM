"""雲端版的方案、訂閱、試用與提醒信（子專案 6 §5.5）。

平台功能（沒有 ModuleSpec，不需要啟用；裁定 R-2），router 只在雲端正式模式掛上，自架版的
`/api/v1/billing` 一律 404。只有設定了 `APP__BILLING__OPERATOR_COMPANY_ID` 才啟用（preflight R-6）。
"""
