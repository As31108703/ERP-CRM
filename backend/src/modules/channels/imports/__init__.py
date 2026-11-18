"""平台報表的檔案匯入（子專案 5 Task 7，細部設計 §5.6「檔案匯入的兩段式流程」）。

- `detect`：只看表頭辨識是哪個平台的哪種報表，決定是哪個賣場；
- `kinds`：每個轉接器的訂單報表登記一個檔案匯入框架的匯入種類（預檢、確認、摘要）；
- `commit_job`：確認後的背景寫入（每批 50 張、每張一個 `channels.ingest_order` 命令）；
- `router`：`POST /api/v1/channels/imports` 與預檢摘要。
"""
