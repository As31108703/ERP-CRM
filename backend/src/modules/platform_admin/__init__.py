"""平台管理後台（子專案 6 §5.5.7）：營運人員的帳號與兩步驟登入、公司清單、方案與帳單操作、
營運人員管理、方案設定與平台健康。

- 只在雲端正式模式掛載（`/api/v1/platform/`），每個路由先經過 `guard.platform_guard`
  （網域與 IP 白名單，不符一律 404 `not_found`）；
- 營運人員（`platform_operator`）與一般帳號完全分開，cookie 是 `erpcrm_platform`
  （Path=`/api/v1/platform`），一般帳號的 `erpcrm_auth` 對這些路由無效；
- 不屬於任何公司，不走命令管線：寫入在單一交易內完成並寫一筆平台稽核紀錄（`platform_audit`），
  讀取也寫；
- 只查平台層資料表與聚合計數，不 import 任何業務模組（`tests/launch/test_platform_imports.py`
  以 import 圖檢查）。
"""
