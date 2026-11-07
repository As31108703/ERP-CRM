"""檔案匯入框架（子專案 2 §5.18 第 4 項）。

各匯入種類只寫欄位定義與寫入命令（`kinds.register_kind`）；讀檔與編碼判斷（`reader`）、
表頭辨識（`header`）、值的通用正規化（`values`）、匯入格式、兩段式預檢與確認（`service`）
與 HTTP（`router`，掛在 `/api/v1/imports/`）由框架提供。
"""
