# 星軌 ERP-CRM

星軌 ERP-CRM 是一套「SIM 模擬」用的 ERP／CRM 工作台，介面採科幻艦橋風格。商品、訂單、錢包、客戶、報價、製造工單與行政排班都可以實際操作，資料也會照規則串在一起。但所有金額都是 SIM 測試幣，所有人物與公司都是假資料，用途是練習與展示業務流程。

另有開發中的「正式模式」（`APP__MODE=production`）：真實帳號、公司、成員權限、記帳事務所與操作紀錄，幣別為新臺幣，目前只開放客戶管理，見[正式模式](#正式模式)。以下沒有特別註明的內容都是模擬模式。

後端使用 Python 3.12＋FastAPI＋PostgreSQL，前端使用 Vue 3＋TypeScript＋Vite，兩者放在不同資料夾，用 docker compose 一鍵啟動。

## SIM 模擬的限制（請先讀）

- **只有 SIM 測試幣**：幣別固定為 `SIM`，金額以整數最小單位儲存（100 minor = 1 SIM），單一數值上限 1,000,000,000。不連接任何銀行、金流、物流或電子發票。
- **不是會計或稅務系統**：沒有真實稅額、發票、會計科目或財務報表。「模擬報表」只是依工作區紀錄即時計算的練習數字。錢包流水採雙分錄，總和恆為 0，用來練習核對，不能當作帳務依據。
- **行政工作台只用合成資料**：排班、出勤、申請與設備借用都只是練習，不能當作薪資、准假、採購或付款的依據。
- **沒有帳號與權限**：每個瀏覽器以 `erpcrm_session` cookie（HttpOnly、SameSite=Strict）對應一個工作區。沒有登入、角色或權限控管。清除 cookie 或換一個瀏覽器，就會拿到新的空白工作區。
- **資料保留**：公開試用模式（`APP__PUBLIC_DEMO=true`）下，工作區 72 小時沒有存取就會整筆自動刪除。後端每 10 分鐘清理一次，cookie 的 Max-Age 為 259200 秒。自架模式（預設）的資料永久保留，cookie 的 Max-Age 為 31536000 秒（365 天）。兩種模式都會清掉從未寫入（版本 0、沒有工作區）且 24 小時沒有存取的 session。
- **筆數與大小上限**：
  - 每個集合（商品、訂單、客戶等）最多 500 筆，超過時回 `record_limit`。操作歷史不計入這個上限。
  - 每筆命令的明細（`lines`）為 1 到 50 行；客戶等 CRM 紀錄的文字內容合計最多 4000 字。
  - 每個工作區每分鐘最多 120 個請求，GET 也計入，超過時回 429 `rate_limit` 並附 `Retry-After`。
  - 一般寫入的 body 上限 32,768 bytes，備份匯入上限 3 MiB。
  - 整個工作區（含操作歷史）序列化成 JSON 後最多 1,000,000 個字元，超過時命令與匯入都回 422 `workspace_limit`。這個上限保證合法工作區匯出的備份一定能在 3 MiB 內匯入。
  - 冪等收據最多 500 筆。超過時只允許建立、清除與匯入三種操作，這三種操作會把收據修剪到最近 100 筆。
- **禁止輸入真實金融資訊**：欄位名稱含 bank、payer、finance、legal、payment_url 的資料一律拒收（`simulation_required`）。

## 功能總覽

### 共用工作台

- **快速上手（建置精靈）**：三步完成。先填店名、選產業範本，再確認推薦模組，最後建立工作區或下載本機啟動包。草稿暫存在 sessionStorage。
- **自訂建置**：自己勾選模組。啟用某個流程模組時，會自動補上它相依的模組。
- **工作總覽**：新手引導模式下是引導首頁（見下方「新手引導」）；完整模式有首次使用導覽、指標、待辦工作佇列、角色中心、釘選紀錄、全域搜尋（Ctrl K，先做全形轉半形等 NFKC 正規化再比對）、快速新增八種紀錄。
- **沉浸教學**：用自己的工作區實際操作三條流程，每一步都會留下操作證據與前後讀值。三條流程如下：
  - 銷售：8 步，從顧客到出貨。
  - 製造：6 步，從 BOM 到完工入庫。
  - 服務：12 步，從案件、報價到驗收收款。
- **功能地圖、系統藍圖**：列出已啟用的能力、模組相依與資料流向。
- **模擬報表**：依目前資料即時計算銷售額、退款、銷貨成本、毛利、庫存價值與服務收款；啟用行政工作台時另有行政指標。
- **設定與資料**：匯出或匯入 SIM JSON 備份、切換產業範本、清除測試資料，並查看模擬操作歷史。
- **主題圖庫**：六套原創主題，可以先試看再套用。試看期間所有資料操作都會暫停。另有「跟隨系統／日間艦橋／夜間」三種明暗模式，以及「舒適／緊湊」兩種密度。

| 主題 | 英文名稱 | 風格 |
| --- | --- | --- |
| 深空艦橋 | Deep Space Bridge | 冷青色儀表光暈配琥珀警示 |
| 霓虹都會 | Neon Arcology | 洋紅與電光青交錯的夜市招牌色 |
| 軌道站 | Orbital Station | 磷光綠讀數搭配鋼藍 |
| 量子實驗室 | Quantum Lab | 薄荷青與干涉紫 |
| 星際鑄造廠 | Star Foundry | 熔爐橘與高溫金黃壓在煤灰底色上 |
| 星雲航道 | Nebula Lane | 紫羅蘭星雲帶一點玫瑰粉 |

### 新手引導

新建立的工作區預設進入「新手引導」模式。引導期間左側欄上方是依序排列的步驟清單（目前步驟以 `aria-current="step"` 標示），其他功能收在下方淡化的「其他功能」裡，仍可點選；全站搜尋與沉浸教學入口暫時隱藏。工作總覽換成引導首頁，一次只顯示眼前這一步。每一步都在一般的操作頁面上自己填表單完成，頁面上方的提示列會顯示「第 N 步／共 M 步：步驟名稱」，完成後出現「前往下一步」，離開步驟頁時則可「回到第 N 步」。

引導分成兩段：

1. **開店設定**：第 1 步「建立工作區」在建置時就已完成，接著依範本補齊需要的設定。
2. **跑一次業務流程**：開店設定完成後，只有一條可用流程時直接開始；有多條時先在引導首頁選一條。兩段都走完後自動解鎖完整模式，不必再按按鈕：工作總覽顯示一次「你完成了一筆完整交易」完成卡片，可以「查看模擬報表」或關閉；若是在操作頁面上完成最後一步，提示列會改為完成訊息並連到工作總覽。沒有任何可用流程的工作區，開店設定完成就自動解鎖（完成卡片顯示「開店設定完成」）。

各範本的步驟由已啟用的模組決定：

| 範本 | 開店設定（建立工作區之後） | 業務流程 |
| --- | --- | --- |
| `retail`、`wholesale`、`ecommerce` | 補充營運測試幣 → 進貨 → 建立買家錢包 → 補充買家測試幣 | 完成一筆銷售：建立訂單 → 收款（付清） → 出貨（全部出貨） |
| `service`、`projects` | 建立客戶 → 建立買家錢包 → 補充買家測試幣 → 建立案件 | 完成一件服務案：建立報價 → 發出報價 → 確認報價 → 建立服務 → 確認服務 → 提交交付 → 驗收 → 收款（付清） |
| `restaurant`、`manufacturing` | 補充營運測試幣 → 進貨 → 建立買家錢包 → 補充買家測試幣 → 建立 BOM | 二選一：完成一筆銷售，或完成一張工單（建立工單 → 備料 → 開工 → 完工入庫） |
| `general` | 上述七項設定全部 | 三條流程任選一條 |

完成判定只看引導開始（或重新開啟）之後的操作歷史，以及那筆紀錄目前的狀態；範本預先建立的示範資料不會讓步驟自動完成。名稱、金額與數量都可以自己決定，多做的操作（例如多建一張訂單）不會讓進度倒退。

- **跳過**：引導首頁與建置頁都有「跳過引導，直接使用完整功能」，立即回到完整模式。
- **重新開啟**：在「設定與資料」按「重新開啟引導」，會從開店設定重新開始，先前的資料不會讓步驟自動打勾。
- **匯入的工作區**：從 SIM JSON 備份還原的工作區一律是完整模式，不會進入引導；需要時可以再手動重新開啟。
- **API**：`GET /api/v1/guide` 讀取引導狀態；`POST /api/v1/guide/skip`、`/restart`、`/flow`（body `{"flow": "sales"}`）、`/finish` 切換模式。這些都是偏好寫入：檢查 Origin 與 CSRF，但不增加工作區版本、不寫操作歷史。資料存在 `guide_state` 表（migration `20261102000010_create_guide.sql`）。

### 字級調整

右上角「外觀」面板的「字級」可以選「小／標準／大／特大」，根字級倍率依序是 0.9、1、1.12、1.25，預設為「標準」。整個介面（包含左側欄寬度）會一起縮放，設定存在瀏覽器的 `erpcrm.font-scale.v1`，重新整理後仍保留；讀不到時回到「標準」。

### 業務模組

| 模組（代號） | 畫面名稱 | 功能 |
| --- | --- | --- |
| `inventory` | 商品庫存 | 商品目錄、採購入庫、FIFO 成本批次；可用量 = 現有 − 已保留 |
| `sales` | 模擬訂單 | 多品項接單、部分付款、全額付清後分批出貨、部分退貨與取消；需要 inventory、wallets |
| `wallets` | 測試幣流水 | 商家、供應商與買家的 SIM 錢包，入金與移轉都寫雙分錄 |
| `crm` | 客戶與商機 | 客戶、聯絡人、商機與跟進、案件、報價版本（發出、確認） |
| `services` | 報價與服務 | 服務確認、提交交付版本、驗收或要求補件，驗收後分次收款；需要 crm、wallets |
| `projects` | 任務與里程碑 | 任務與里程碑的狀態與到期時間，逾期會標示 |
| `manufacturing` | BOM 與製造 | 版本化 BOM（建立後不可改，改版產生新版）；工單備料、開工、完工入庫，材料成本以 FIFO 轉入成品；需要 inventory、wallets |
| `administration` | 行政工作台 | 組織、假員工、週班表（台北週一為週首，可複製一週）、手動出勤與更正差異、申請流程（準備、送出、退回、撤回）、設備借用、公告；可一鍵建立合成示範，並匯出 CSV 或列印目前範圍 |

### 產業範本

建置時可以從八種範本中挑一種。範本決定預設模組、稱呼與示範商品：

| 代號 | 名稱 | 用途 |
| --- | --- | --- |
| `retail` | 零售商店 | 練習店內銷售、庫存預留與退貨 |
| `wholesale` | 批發商 | 練習箱裝進貨、批發客戶與出貨追蹤 |
| `service` | 服務工作室 | 練習客戶、報價、交付、驗收與測試幣付款 |
| `restaurant` | 餐飲店 | 以配方 BOM 練習食材預留、餐點製作與模擬銷售 |
| `manufacturing` | 製造工廠 | 練習版本化 BOM、原料 FIFO、開工及完工成本轉移 |
| `ecommerce` | 電商 | 練習品牌商品、顧客、模擬付款與分批出貨 |
| `projects` | 專案公司 | 練習案件、待辦、里程碑與交付 |
| `general` | 一般企業 | 啟用全部模組，作為自訂起點 |

### 資料安全機制

- 每個寫入請求都必須帶 `x-csrf-token`、`Idempotency-Key` 與 `If-Match-Version`，Origin 也必須通過檢查。
- 同一版本只能有一筆寫入成功，另一筆回 412 `version_stale`，資料不會只寫一半。
- 重送相同的 `Idempotency-Key` 會回傳原本的結果，不會重複執行；同一個鍵配上不同內容則回 409 `idempotency_conflict`。
- 每次寫入後都會做一致性檢查（例如錢包總和為 0、庫存批次與帳本相符），不通過就整筆回滾。
- 錯誤一律用 `{"error": {"code", "message", "retry_after_ms"?}}` 格式回傳，訊息為繁體中文。

## 架構

```
        瀏覽器（Vue 3 SPA，hash 路由）
                 │  http://localhost:8080
                 ▼
┌─────────────────────────────────────────┐
│ frontend（nginx 1.27）                  │
│  ・靜態檔 /usr/share/nginx/html          │
│  ・/api/ 反向代理 → backend:8000        │
│  ・client_max_body_size 4m              │
└─────────────────────────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────────┐
│ backend（FastAPI，uvicorn :8000）       │
│  middleware：錯誤格式、session cookie   │
│  platform：命令管線（寫入請求）         │
│    速率限制 → Origin → CSRF → 冪等鍵    │
│    → 版本標頭 → body 上限 → JSON        │
│    → 重播 → 版本鎖 → 收據上限 → 工作區  │
│    → 模組閘 → handler → 一致性檢查      │
│    → 版本 +1 → 歷史 → 收據              │
│  modules：inventory sales wallets crm   │
│    services projects manufacturing      │
│    administration learning guide backup │
│    reports workbench workspace catalog  │
│  APScheduler：每 10 分鐘清理 session    │
└─────────────────────────────────────────┘
                 │  psycopg 3／SQLAlchemy 2
                 ▼
┌─────────────────────────────────────────┐
│ db（postgres:16-alpine）                │
│  資料在 ./data/postgres                 │
│  主機埠 127.0.0.1:5436                  │
│  schema 由 goose migration 管理         │
└─────────────────────────────────────────┘
```

每個寫入請求先鎖住所屬 session 列，再依序經過命令管線（`backend/src/platform/pipeline.py`）：速率限制 → Origin → CSRF → `Idempotency-Key` 格式 → `If-Match-Version` 格式 → body 大小上限 → JSON 解析 → 同一識別的重播 → 版本鎖 → 收據上限 → 工作區是否存在 → 模組閘 → 模組 handler → 版本號 +1 → 寫入 history → 一致性檢查（各模組檢查，最後是預留量與工作區大小的最終檢查）→ 寫入收據。速率計數在 SAVEPOINT 之外先寫入；之後任何一步失敗都只回滾 SAVEPOINT，業務資料、版本號、history 與收據完全不變。

待辦、提示、搜尋、教學證據、報表與 CSV 等衍生資料都由後端計算，前端只負責呈現，並透過型別化的 API client 呼叫後端。

## 目錄結構

```
ERP-CRM/
├── .env.example              # 環境變數範本
├── docker-compose.yaml       # db、backend、frontend 三個服務
├── LICENSE
├── README.md
├── scripts/
│   └── check_repo_text.py    # 名稱與簡體字檢查
├── backend/
│   ├── Dockerfile  docker-entrypoint.sh  Makefile  main.py
│   ├── pyproject.toml  uv.lock
│   ├── migrations/           # goose SQL migration，依時間戳排序
│   ├── scripts/migrate.sh    # migration 包裝腳本
│   ├── src/
│   │   ├── app.py            # create_app()
│   │   ├── config/           # pydantic-settings 設定
│   │   ├── core/             # 錯誤、資料庫、時間、金額等共用元件
│   │   ├── middleware/       # 錯誤處理、session
│   │   ├── platform/         # 命令管線、速率限制、收據、模組登錄、一致性檢查
│   │   └── modules/          # 各業務模組（entity、schema、service、router）
│   └── tests/                # pytest
└── frontend/
    ├── Dockerfile  nginx.conf  index.html
    ├── package.json  vite.config.ts  tsconfig.json
    ├── playwright.config.ts  # 轉接 e2e/playwright.config.ts
    ├── src/
    │   ├── api/              # 型別化 client、待確認操作
    │   ├── lib/  stores/     # 工具函式、Pinia store
    │   ├── themes/           # 主題 token 與六套主題
    │   ├── ui/               # 科幻元件
    │   ├── modules/          # 各頁面
    │   └── views/
    ├── tests/                # Vitest
    └── e2e/                  # Playwright 端對端煙霧測試
```

## 快速開始

需要 Docker（支援 `docker compose`）。

```sh
cp .env.example .env && docker compose up -d --build
```

啟動後開啟 <http://localhost:8080>。backend 容器啟動時會先執行 `./scripts/migrate.sh up` 套用 migration，再啟動 API。健康檢查：

```sh
curl http://localhost:8080/api/health
# {"name":"erpcrm","version":"0.1.0","simulation":true,"real_finance":false,"currency":"SIM"}
```

連接埠：前端 8080 對所有網路介面開放；後端 API 8000 與 PostgreSQL 5436 只綁 `127.0.0.1`，供本機除錯與測試使用，區網其他機器連不到，對外一律經由前端的 nginx。前端埠被占用時，在 `.env` 設定 `FRONTEND_PORT=18080` 之類的值後重新 `docker compose up -d`，再改開 `http://localhost:18080`；其他連接埠請修改 `docker-compose.yaml` 的 `ports`。

要在前面再加一層 HTTPS 反向代理時，請讓它設定 `X-Forwarded-Proto` 與 `X-Forwarded-Host`。前端 nginx 會原樣轉給後端（標頭不存在時才用自己的 scheme 與 Host），後端據此比對寫入請求的 Origin，並在 https 下替 cookie 加上 `Secure`。前端頁面另帶 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY` 與 `Content-Security-Policy: frame-ancestors 'none'`。

## 環境變數

設定以 pydantic-settings 讀取，巢狀欄位用雙底線（`APP__…`、`DATABASE__…`）分隔。docker compose 的 db 與 backend 會讀取根目錄的 `.env`；frontend 不讀 `.env`，避免把資料庫帳密帶進容器。

| 變數 | `.env.example` 的值 | 程式預設值 | 說明 |
| --- | --- | --- | --- |
| `DATABASE__HOST` | `db` | `localhost` | 資料庫主機。compose 內固定覆寫為 `db` |
| `DATABASE__PORT` | `5432` | `5432` | 資料庫埠。compose 內固定覆寫為 `5432` |
| `DATABASE__USER` | `erpcrm` | `erpcrm` | 資料庫帳號，也是 db 容器初始化的帳號 |
| `DATABASE__PASSWORD` | `erpcrm` | 空字串 | 資料庫密碼。只檢查型別，不做強度規則 |
| `DATABASE__NAME` | `erpcrm` | `erpcrm` | 資料庫名稱 |
| `APP__PUBLIC_DEMO` | `false` | `false` | `true` 為公開試用模式，差異見下節 |
| `APP__AUTO_SETUP` | `false` | `false` | 自架模式下，新的 session 第一次進站時自動以預設值建立工作區 |
| `APP__ALLOWED_ORIGINS` | `[]` | `[]` | 寫入請求允許的 Origin，JSON 陣列，例如 `["https://erp.example.com"]`。空陣列時改與 `X-Forwarded-Proto`／`X-Forwarded-Host`（沒有則用 `Host`）組出的 origin 比對 |
| `APP__DEFAULT_INDUSTRY` | （未列） | `retail` | 預設產業範本代號 |
| `APP__DEFAULT_COMPANY` | （未列） | `星軌示範商店` | 預設公司名稱。只在自架模式下預先填入建置精靈 |
| `APP__DEFAULT_MODULES` | （未列） | 未設定 | 預設啟用的模組，JSON 陣列。未設定時沿用範本的推薦模組 |

正式模式另有 `APP__MODE`、`APP__DEPLOYMENT`、`APP__SECRET_KEY`、`APP__PUBLIC_URL`、`MAIL__*` 等設定，見[正式模式的環境變數](#環境變數正式模式)。

後三項通常由本機啟動包寫入。自架模式開啟 `APP__AUTO_SETUP` 時，後端啟動會以啟動包相同的規則檢查這三項（產業須為已知範本、公司名稱 1 到 100 字且不含控制字元、模組非空且相依齊全），不合法就直接啟動失敗，日誌只列出錯誤原因，不印出設定值。

## 公開試用與自架模式

| 項目 | 公開試用（`APP__PUBLIC_DEMO=true`） | 自架（`APP__PUBLIC_DEMO=false`，預設） |
| --- | --- | --- |
| 資料保留 | 72 小時沒有存取就整筆刪除，持續使用會自動延後 | 永久保留 |
| 自動清理 | 每 10 分鐘清理：72 小時沒有存取的工作區，以及從未寫入且 24 小時沒有存取的 session | 每 10 分鐘只清理從未寫入（版本 0、沒有工作區）且 24 小時沒有存取的 session |
| 清理排程 | APScheduler；多個實例時以 advisory lock 確保只有一個執行 | 同左 |
| cookie Max-Age | 259200（72 小時） | 31536000（365 天） |
| `APP__AUTO_SETUP` | 一律忽略，每位訪客都從建置精靈開始 | 可開啟：第一次進站就以 `APP__DEFAULT_*` 自動建立工作區 |
| 建置精靈的公司名稱 | 不預填 | 預填 `APP__DEFAULT_COMPANY` |
| 畫面提示 | 顯示預計清除時間 | 提醒定期匯出備份 |

### 本機啟動包

在建置精靈第 3 步選「下載本機啟動包」，或在自訂建置頁下載，會呼叫 `GET /api/v1/backup/launch-kit`，取得 `erpcrm-launch-kit.zip`。內容如下：

- `.env`：自架模式，`APP__AUTO_SETUP=true`，並帶入所選的產業、公司名稱與模組；資料庫帳密為 `erpcrm`，`FRONTEND_PORT=8080`。
- `start.sh`、`start.cmd`：執行 `docker compose up -d --build`。
- `README.txt`：使用步驟。

把這四個檔案解壓縮到專案根目錄（與 `docker-compose.yaml` 同一層；原有的 `.env` 會被覆蓋），執行 `./start.sh`（Windows 用 `start.cmd`），再開啟 <http://localhost:8080>。第一次進站就會依設定自動建立工作區。

PostgreSQL 只在 `./data/postgres` 第一次建立時設定密碼，之後一律沿用。原本的 `.env` 若改過 `DATABASE__PASSWORD`（或 `FRONTEND_PORT`），請把同樣的值填回新的 `.env`，否則後端會連不上資料庫。啟動包的 `README.txt` 也有同樣的提醒。

## 正式模式

正式模式（`APP__MODE=production`）有真實的帳號、公司、成員、記帳事務所與操作紀錄，幣別是新臺幣（`/api/health` 回 `"simulation":false,"currency":"TWD"`，並多了 `mode` 與 `deployment`）。前端依 `/api/health` 切換畫面：頂列固定顯示紅色的「正式環境」標籤與色帶，模擬模式的 SIM 標示不會出現。模擬模式的行為、畫面與資料格式都不受影響。

正式模式目前開放客戶管理（crm 的「客戶」與「聯絡人」，子專案 1）、進銷存與零售（子專案 2A，見下方「進銷存與零售」）以及製造（子專案 2B，見下方「製造」）。其他模組在正式模式回 404 `not_available_in_production`，之後的子專案再逐一開放。

資料庫需要 **PostgreSQL 15 以上**：去除重複用的唯一索引使用 `NULLS NOT DISTINCT`（例如背景工作的 `bg_job (company_id, dedup_key)`，平台層工作的公司欄位是空的，也要彼此不重複），15 以前的版本建立 migration 時會失敗。docker compose 使用的是 `postgres:16-alpine`。

### 兩種模式必須使用不同的資料庫

- 資料庫有模式標記（`app_instance` 資料表，只有一列）。後端啟動時比對：
  - 沒有標記、也沒有任何工作區：寫入目前的 `APP__MODE`；
  - 沒有標記、但已有工作區：視為模擬模式；
  - 標記與 `APP__MODE` 不符：拒絕啟動，訊息為「此資料庫屬於 X 模式，與 APP__MODE=Y 不符」。
- 兩種模式共用同一組 migration，但一個資料庫只能屬於一種模式。本機的正式模式使用同一個 postgres 容器裡的 `erpcrm_prod`，模擬模式維持 `erpcrm`。
- 後端測試同樣分成兩個資料庫：`TEST_DATABASE_URL`（模擬）與 `TEST_PROD_DATABASE_URL`（正式，預設 `erpcrm_test_prod`），兩者相同時測試直接中止。

### 環境變數（正式模式）

| 變數 | 預設值 | 說明 |
| --- | --- | --- |
| `APP__MODE` | `simulation` | `production` 為正式模式 |
| `APP__DEPLOYMENT` | `cloud` | `cloud`（雲端版，開放註冊、有記帳事務所）或 `self_hosted`（自架版，見下方） |
| `APP__SECRET_KEY` | 未設定 | 正式模式必填，至少 32 字元。用來加密兩步驟驗證的金鑰與簽署權杖，設定後不要更換 |
| `APP__PUBLIC_URL` | 未設定 | 對外網址，例如 `https://erp.example.com`。信件與命令列印出的連結以它開頭；寄信（`MAIL__BACKEND=smtp`）時必填。不從請求的 Host 推得，避免連結被指到別的網站 |
| `APP__RATE_LIMIT_PER_MINUTE` | `600` | 每個帳號每分鐘的請求上限 |
| `APP__RECORD_LIMIT` | 不限制 | 每類資料的筆數上限（模擬模式固定 500 筆，不讀這個設定） |
| `MAIL__BACKEND` | `disabled` | `smtp` 或 `disabled`。雲端版必須是 `smtp`（註冊驗證、重設密碼與邀請都靠寄信） |
| `MAIL__HOST`、`MAIL__PORT` | 空字串、`587` | SMTP 伺服器 |
| `MAIL__USER`、`MAIL__PASSWORD` | 空字串 | SMTP 帳密；帳號留空時不登入 |
| `MAIL__SENDER` | 空字串 | 寄件者，例如 `ERP-CRM <noreply@example.com>` |
| `MAIL__TLS` | `starttls` | `starttls`（伺服器必須支援，不會退回明文）、`ssl`（直接以 TLS 連線，通常是 465 埠）或 `none`（不加密，雲端版只允許主機是 `localhost` 或 `mailpit`） |

以下情況後端拒絕啟動，錯誤訊息只說明原因，不印出設定值：

- 正式模式開啟 `APP__PUBLIC_DEMO` 或 `APP__AUTO_SETUP`；
- 缺少 `APP__SECRET_KEY`，或長度不足 32 字元；
- 雲端版的 `MAIL__BACKEND=disabled`；
- 寄信卻沒有設定 `APP__PUBLIC_URL`；
- 雲端版的 `MAIL__TLS=none`，但主機不是 `localhost` 或 `mailpit`。

`docker-compose.production.yaml` 另外讀取兩個 compose 變數（寫在根目錄 `.env`）：

| 變數 | 預設值 | 說明 |
| --- | --- | --- |
| `PROD_SECRET_KEY` | 無，必填 | 交給 backend-prod 的 `APP__SECRET_KEY`。沒有設定時 compose 會直接報錯 |
| `FRONTEND_PROD_PORT` | `18081` | 正式模式前端的主機連接埠；`APP__PUBLIC_URL` 也跟著用這個埠 |

### 本機啟動（雲端版＋Mailpit）

`docker-compose.production.yaml` 是覆寫檔，和模擬模式並排執行，共用既有的 `db` 容器。

> 請在主 repo 的資料夾執行 compose 指令。在 git worktree 內執行時，`./data/postgres` 會指到 worktree 裡的空目錄，`db` 會以空的資料庫重新啟動。只需要重建正式模式的前後端時（例如在 worktree 測試修改），加上 `-p erp-crm` 與 `--no-deps backend-prod worker-prod frontend-prod`，不要動到 `db`。


| 服務 | 內容 |
| --- | --- |
| `prod-db-init` | 一次性工作：`erpcrm_prod` 不存在才建立，不會刪除任何資料庫 |
| `backend-prod` | 正式模式的雲端版後端，資料庫 `erpcrm_prod`，寄信到 Mailpit |
| `worker-prod` | 正式模式的背景工作程序（同一個映像檔，見下方「背景工作程序」），環境變數與 backend-prod 相同 |
| `frontend-prod` | 正式模式前端，<http://localhost:18081> |
| `mailpit` | 本機收信，所有信件都留在這裡，不會寄到外部。網頁介面 <http://localhost:8025>（只綁 `127.0.0.1`） |

```sh
# 第一次：產生正式模式的金鑰，寫進根目錄 .env（不要提交 .env）
echo "PROD_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> .env

docker compose -f docker-compose.yaml -f docker-compose.production.yaml up -d --build
curl http://localhost:18081/api/health
# {"name":"erpcrm","version":"0.1.0","simulation":false,"real_finance":false,"currency":"TWD","mode":"production","deployment":"cloud","worker_ok":true}
```

`worker_ok` 是背景工作程序最近一次心跳是否在時限內；worker-prod 沒有啟動時是 `false`，匯入門市銷售、成本結算等頁面上方會出現「背景作業暫停中」的提示。

開啟 <http://localhost:18081> 註冊帳號，到 <http://localhost:8025> 點驗證信中的連結，登入後建立公司。模擬模式仍在 `FRONTEND_PORT`（預設 8080）照常運作。

- 只想啟動正式模式的服務時，在指令最後加上 `prod-db-init mailpit backend-prod worker-prod frontend-prod`；只停止正式模式時用 `stop backend-prod worker-prod frontend-prod mailpit`。不要執行 `down -v`，那會刪掉資料。
- 正式模式的前端與後端在獨立的 `prod` 網路，那裡的後端別名也是 `backend`，所以兩邊共用同一份 `frontend/nginx.conf`。
- backend-prod 以 uvicorn 的 `--proxy-headers` 執行，只信任 frontend-prod（固定 IP `172.31.181.10`）送來的 `X-Forwarded-For`，登入節流與操作紀錄才會記到真正的用戶端 IP。backend-prod 不對主機開放連接埠，只能經由 frontend-prod 進入。這個網段（`172.31.181.0/24`）和其他 docker 網路衝突時，請把覆寫檔中的網段與兩處 IP 一起改掉。
- 這份覆寫檔只用於本機驗證：Mailpit 不加密，對外網址是 `http://localhost`。真正上線時請改用有 TLS 的寄信服務、`https` 的 `APP__PUBLIC_URL`，並在前面加一層 HTTPS 反向代理。

### 進銷存與零售（子專案 2A）

建立公司時依產業範本開啟模組：零售範本是「庫存、採購、銷售、零售、客戶管理」，製造範本是「庫存、採購、銷售、製造、客戶管理」（製造見下方「製造」）。左側選單的「庫存」「採購」「銷售」「零售」「製造」「成本」各組只列出有權限的頁面。

- **開帳日**：建立公司當月的 1 號。開帳日之前的交易請留在舊系統；期初庫存用「期初開帳」單據補進來。第一張單據過帳或確認後（包含確認採購單或訂單，報價單不算），開帳日就不能再改。
- **主檔**：商品（編號不填由系統產生，可以有條碼、稅別、售價、採購單位換算、批號與效期、組合商品）、倉庫（建立公司時就有「總倉」，可以再加門市與委外廠）、供應商與客戶的交易資料（統一編號、付款條件、銀行帳號）。資料不會刪除，不再使用時封存。
- **單據**：期初開帳、調撥、庫存調整、盤點；採購單、進貨、進貨退出、補貨建議；報價單、訂單（含訂金）、出貨、銷貨退回；門市銷售。單據有草稿、過帳（或確認）、作廢；已過帳的單據不能修改，要更正就作廢或開退回單。採購單「轉進貨」、報價「轉訂單」、訂單「轉出貨」都會帶入還沒處理的數量，可以分次進行。
- **數量與金額**：數量最多 4 位小數（商品要允許小數才可以填小數），單價與成本以「分」計，單據合計與稅額以「元」計。同一張單據重複送出（例如連按兩次「過帳」）只會過帳一次。
- **盤點**：建立盤點單時記下當時的帳面數量，手機上逐項輸入實際數量，過帳後差異記為盤盈或盤虧。
- **成本**：月加權平均。每月在「成本結算」精靈依序「檢查 → 試算預覽 → 確認結算」；預覽可以點數字看是哪幾張單據組成的。結算後這個月會影響庫存的單據會鎖住，要補單據得先請會計「重新開啟」；訂單不寫庫存也不寫會計，已結算的月份仍可建立、確認與作廢。存貨明細帳可以匯出 Excel。
- **補登過去月份的出庫**：目前的庫存夠就可以過帳，但如果單據月份的月底庫存因此變成負數（例如月底前賣出、下個月才補進貨），過帳後會出現「月底庫存會變成負數」的提醒。負數會讓那個月的平均成本算錯，請在結算那個月的成本前處理：作廢這張出庫單，或把補貨的進貨單日期改到出庫之前（已過帳的進貨單作廢後重開）。
- **會計事件**：進貨、出貨、退回、門市銷售、盤點與調整、成本結算都會寫一筆會計事件（「成本」組的「會計事件」頁），之後的會計子專案依這些事件產生傳票。

**檔案匯入（門市銷售）**

- 「匯入門市銷售」接受收銀機匯出的 CSV（UTF-8 或 Big5）或 Excel（`.xlsx`），單一檔案最多 20 MB。頁面上可以下載範例檔，範例檔用公司自己的商品條碼產生，照這個格式整理就不用再指定欄位。
- 第一次匯入某種格式時，在每個欄位標題下選「這一欄是…」，付款方式的每種寫法也選好各算哪一種；設定會記住，下次同樣格式的檔案自動套用。
- 確認前一定先預檢：找不到的條碼、格式不對的日期或金額都會列出「哪一列、哪一欄、怎麼改」。找不到商品的列旁邊可以直接「建立商品」，建立後自動重新預檢；也可以略過這一列。門市庫存不足只是提醒，不擋匯入。
- 以發票號碼或交易序號防止重複匯入；檔案沒有這兩欄時，只能防止同一份檔案重複匯入，畫面會提醒。匯入批次保留 7 天後自動清除。

**背景工作程序（worker）**

`python -m src.worker`（compose 的 `worker`、`worker-prod`，與後端同一個映像檔，不跑 migration）。它負責：

- 每日排程（台北時間）：03:00 庫存餘額與異動的一致性檢查、03:30 清除過期的匯入批次；
- 每 30 秒寫一次心跳，`/api/health` 的 `worker_ok` 依此判斷。

子專案 2A 還沒有事件讀取方：會計事件與庫存可賣量的事件先寫進資料庫，由之後的子專案（例如會計）登記讀取方來處理；登記之後，worker 收到資料庫通知時立即處理，另有每 5 秒的保底輪詢。模擬模式的 worker（compose 的 `worker`）沒有要執行的工作，只寫心跳。

可以同時開多個 worker（工作以 `FOR UPDATE SKIP LOCKED` 分配，排程只有一個實例負責）。收到停止訊號時會做完目前的工作再結束。

**新手引導（正式模式）**

建立公司後首頁會出現新手引導。第一段「開店設定」：填寫公司資料、邀請一位同仁、建立第一位客戶、建立第一項商品（勞務不算）、建立第一家供應商。製造範本的商品步驟改為「建立原料與成品」（未封存的原物料與製成品都要有），並在供應商之後多一步「建立並啟用一個 BOM」（有使用中的 BOM 才算完成）。完成後選一條業務流程跟著做一次：

| 流程 | 適用範本 | 步驟（完成條件） |
| --- | --- | --- |
| 完成一次進貨與門市銷售 | 零售 | 開採購單（已確認）→ 進貨（已過帳）→ 匯入門市銷售（已過帳，步驟附範例檔下載） |
| 完成一張公司客戶訂單 | 零售、製造 | 送出報價單 → 確認訂單 → 出貨（已過帳，而且訂單全部出貨） |
| 完成一張工單 | 製造 | 下達一張工單（已下達以後、沒有作廢）→ 進貨原料（已過帳，至少一列是原物料）→ 完工入庫（已過帳，而且工單已完工或已結案；部分完工不算） |

完成與否直接看單據目前的狀態：單據作廢後，那一步會回到未完成。每一步都連到對應的頁面，提示列會顯示目前在第幾步。開帳當月過完、還沒結算時，首頁另外提醒「月底到了，跟著步驟完成第一次成本結算」，這只是提示，不算在引導步驟裡。隨時可以按「先略過，直接使用」。

### 製造（子專案 2B）

製造範本的公司多一個「製造」選單：BOM、BOM 展開、工單、領料單、退料單、完工入庫、物料需求規劃與生產日報表；「成本」組多一頁「在製品明細帳」。商品種類多了「半成品」與「製成品」（只有啟用製造的公司看得到），原物料、半成品、製成品都有庫存。

- **BOM**：一個主件（半成品或製成品）可以有多個版本，同時只有一個「使用中」。每一列是元件、用量（相對於基準量）、損耗率（0 到未滿 100%）與是否倒扣。草稿可以修改；啟用過的版本不能改，要「複製成新版本」改好再啟用，新版本啟用時舊版本自動停用。BOM 形成循環（A 用 B、B 又用 A）時會列出整個循環擋下來。「BOM 展開」頁輸入數量後列出每一層要多少（可收合），以及最底層材料的合計；有成本權限時另外顯示估計成本。
- **用量計算**：`產出數量 × 用量 ÷ 基準量 × (1 + 損耗率)`。商品允許小數時四捨五入到 4 位，不允許小數（例如螺絲）時無條件進位到整數。工單應領量、倒扣料、物料需求規劃與 BOM 展開都用同一個算法。
- **工單**：草稿 → 已下達 → 生產中（第一次領料或完工入庫）→ 已完工（完工數量累計達計畫數量）→ 已結案，另有作廢。建立時從主件的使用中 BOM 複製用料，之後 BOM 改版不影響已開的工單；沒有使用中 BOM 時要自己填用料。只有還沒有任何已過帳的領料、退料、完工入庫或委外發料時才能作廢，否則請按「結案」；作廢或結案時，還沒過帳的領料、退料、完工入庫草稿一併作廢。工單本身不寫庫存與會計，建立、修改、作廢只檢查開帳日，成本已結算月份的工單草稿也能作廢；完工日與結案日會影響成本，不能落在已結算的月份。完工數量不足計畫數量時要按「工單完工」提前完工，須填原因。
- **領料與退料**：從工單按「領料」或「退料」建立，帶入還沒領的數量（領料）或已領未退的數量（退料）。超過應領量時要填超領原因（例如報廢或試做）。批號材料依先到期先出（FEFO）挑批號，退料只能退回這張工單領過的批號。退回的倒扣料沒有被耗用，之後的完工入庫會依累計完工量把它扣回。已過帳的完工入庫用到某張領料單的材料時，要先作廢完工入庫單才能作廢那張領料單。
- **完工入庫與倒扣料**：完工入庫填完工數量、工時（最多兩位小數，成本結算依工時分攤工費）與批號。過帳時，勾選「倒扣」的材料依「累計完工數量的應用量 − 已經領過或扣過的數量」自動扣庫存：每件用 0.5 個螺絲、分三次各完工 1 件時，三次分別扣 1、0、1 個，累計 2 個；已經手動領足的材料不會重複扣。庫存不足時整張不過帳。完工數量超過計畫數量時只提醒。作廢完工入庫單會回復工單的完工數量與狀態。
- **委外加工（精簡版）**：工單勾選「委外」並選委外供應商與加工單價。下達時自動建立這家供應商的協力廠倉「{供應商}（委外）」（不列入可用量與物料需求規劃）。在工單按「發料到協力廠」把材料從自家倉庫移到協力廠倉（發料倉不能是協力廠倉）；協力廠交貨時做完工入庫，倒扣料從協力廠倉扣，並填加工費（元，未稅）、稅別與供應商發票，過帳時寫入 `purchasing.subcontract_fee_posted` 會計事件。加工費是應付帳款的來源，要有 `purchasing:write` 才能填；沒有權限的人照常完工入庫，過帳後由有權限的人按「填寫委外加工費」補填。還沒填加工費的委外完工入庫會擋住當月的成本結算；加工費 0 元視為已填，但不寫會計事件。委外工單不能退料：協力廠的剩料（含實際用得比 BOM 少而交回的差額）一律用調撥單從「{供應商}（委外）」倉移回。
  - 子專案 2B 之前手動建立、種類為「委外廠」的倉庫沒有連到任何供應商。這家供應商的委外工單第一次下達時，系統會另外建立「{供應商}（委外）」倉，舊倉庫的庫存不會自動搬過去；請用調撥單移到新的協力廠倉，再封存舊倉庫。
- **物料需求規劃（MRP）**：按「計算」才算一次。依已確認訂單、已下達工單的用料、庫存（只算可用的倉庫）、在途採購與工單、安全存量，由成品往下逐層展開，分成「要買什麼」與「要做什麼」（自製與委外），每一列有白話說明、建議下單日（需要日減前置天數）與「已落後」標示。草稿單據不計入，只提示。勾選後「一鍵轉單」建立採購單或工單草稿（採購單用商品的預設供應商，沒有設定時列出要補設定的商品）。同一列不能轉兩次；計算後訂單、工單、庫存或商品有變動時，舊的結果不能再轉單，請重新計算。
- **成本結算**：製造公司的精靈多一步「工費」：輸入本月的直接人工與製造費用（元）。結算依低階碼由原料往成品逐層計算；工費依每張完工入庫的工時分攤，本月沒有工時時改依各工單的材料成本比例分攤（畫面會說明）。有工費卻沒有任何工單有完工入庫或領料時不能結算。預覽列出每張工單的期初、本月投入（料、工、費、委外）、轉出、生產損失與期末，點一列看組成的單據。月底還沒完工的工單留在在製品，結轉到下個月。
  - 材料成本比例分攤的權重用本月不含工費的材料成本（多階時是近似值：半成品的權重不含本月分到的工費），只有一階的工單不受影響。
  - 已完工或結案的工單本月沒有完工入庫時，剩下的在製成本轉為生產損失。某一欄的可用金額為負（例如退料以較高的當月平均成本入帳）時不轉進完工入庫成本，以負數計入生產損失沖減，期末在製品每一欄都不小於 0。
- **在製品明細帳與生產日報表**：在製品明細帳列出已結算月份每張工單的在製成本（期初、投入、轉出、損失、期末）；生產日報表依日期列出每張工單的領料（含倒扣）、發料到協力廠、退料、完工數量與工時（一次最多 92 天）。兩者都可以匯出 Excel 與列印。生產日報表的欄位依一般實務設計，法定格式未查到明確規定。
- **會計事件**：工單本身不寫會計；領料、退料、完工入庫只記數量，金額在成本結算時算出，記在 `cost.period_closed`（含領料、完工入庫、委外加工費、生產損失、期初與期末在製品、人工與製造費用）。委外加工費另有 `purchasing.subcontract_fee_posted`。

### 帳號、公司與事務所

**帳號**

- 雲端版任何人都能註冊：填 email、名稱與密碼後寄出驗證信，驗證完成才能建立公司或事務所。email 不分大小寫，一個 email 一個帳號。
- 密碼至少 12 個字元，不限制字元種類，以 argon2id 雜湊。可以啟用兩步驟驗證（TOTP），啟用時給 10 組只顯示一次的備用碼。
- 工作階段 cookie 為 `erpcrm_auth`（HttpOnly、SameSite=Strict，https 時加上 Secure），閒置 12 小時或登入滿 7 天後失效。改密碼會登出其他裝置。
- 登入失敗時一律回「帳號或密碼錯誤」，不透露帳號是否存在。同一 email 加同一 IP 連續失敗 5 次後，等待時間依次加倍，最長 15 分鐘；每個 email 每小時另有總上限。
- 忘記密碼時寄出重設連結（1 小時內有效），重設後所有裝置都會登出。
- 帳號設定頁可以修改顯示名稱（`PATCH /api/v1/auth/me {display_name}`，1 到 100 個字元），操作紀錄只記「已變更」。

**公司與成員**

- 建立公司時填名稱、統一編號（8 碼，依財政部規則檢查碼，全平台唯一）與產業範本（零售或製造），不會產生任何示範資料。建立的人就是老闆。
- 一個帳號可以屬於多家公司，從頂列的公司切換器切換。每個請求都帶 `X-Company-Id`，不是成員的公司一律回 404 `company_missing`，不透露公司是否存在。
- 老闆在「成員與權限」輸入 email 與角色寄出邀請（7 天內有效）。對方必須用同一個 email 登入，或點信中連結直接設定密碼建立帳號。一個人可以兼任多個角色；每家公司至少要留一位老闆（409 `last_owner`）。
- 同一筆資料兩個人同時修改時，後送出的人收到 409 `record_stale`，畫面說明「這筆資料剛被某人修改了，請重新整理後再改」。
- 資料不會刪除，客戶與聯絡人不再往來時改為封存。
- 客戶與聯絡人清單依「最後修改時間」由新到舊分頁（`GET /api/v1/crm/records` 的 `next_cursor`）。翻頁期間有人修改了某一筆，那一筆會移到清單最前面：已經翻過的頁面不會再出現它，要重新整理才看得到。

**記帳事務所（只在雲端版）**

- 任何已驗證的帳號都能建立事務所，成為負責人（`firm_owner`），再邀請同仁（`firm_staff`）。同仁要先註冊並驗證，登入後點邀請信的連結加入。
- 委任可以雙向發起：公司的老闆或會計輸入事務所負責人的 email，或事務所負責人輸入公司老闆的 email。回應一律是「邀請已送出」，對方接受之前，發起方看不到對方是誰，也不知道對方有沒有帳號。對方在自己的委任清單接受或拒絕。
- 負責人可以進入所有委任中的公司，同仁只能進入被指派的公司。進入客戶公司後的角色是「記帳士」（`bookkeeper`），只能查看資料與操作紀錄。同仁被移出事務所、任一方結束委任後，下一個請求就失去存取權。
- 每個帳號每小時最多寄出 20 封邀請（公司成員邀請、委任邀請與同仁邀請合計）。委任與同仁邀請超過時回應不變，但不會寄出；公司成員邀請超過時直接告知「請稍候再試」（429 `rate_limit`）。
- 每個收件 email 每小時最多收到同一家公司或事務所寄的 5 封邀請信，所有寄件方合計最多 30 封；超過時不寄出，回應不變。

**操作紀錄**

所有寫入、登入與登出（包括「登出其他裝置」與修改顯示名稱）都記在只能新增的操作紀錄裡，包含人、時間、IP、改了哪些欄位的前後值。電話、email、地址、身分證字號、聯絡人姓名只記「已變更」。記帳士的操作會標示「代表 某某記帳事務所」。可以依人員、動作與日期篩選。

### 權限表

角色與權限的對應定義在 `backend/src/platform/permissions.py`：

| 權限 | 老闆 `owner` | 會計 `accountant` | 業務 `sales` | 倉管 `warehouse` | 記帳士 `bookkeeper` |
| --- | :-: | :-: | :-: | :-: | :-: |
| `crm:read` 查看客戶與聯絡人 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `crm:write` 新增、修改、封存客戶與聯絡人 | ✓ | ✓ | ✓ | | |
| `company:read` 查看公司資料與成員名單 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `company:manage` 修改公司資料與模組 | ✓ | | | | |
| `company:manage_members` 邀請、調整角色、移出成員 | ✓ | | | | |
| `company:manage_engagements` 委任記帳事務所 | ✓ | ✓ | | | |
| `audit:read` 查看操作紀錄 | ✓ | ✓ | | | ✓ |
| `guide:write` 新手引導 | ✓ | ✓ | ✓ | ✓ | |
| `inventory:read` 查看商品、倉庫、庫存與庫存單據 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `inventory:write` 商品、調撥、盤點 | ✓ | | | ✓ | |
| `inventory:manage` 倉庫、期初開帳、庫存調整 | ✓ | ✓ | | | |
| `purchasing:read` 查看供應商、採購與進貨 | ✓ | ✓ | | ✓ | ✓ |
| `purchasing:write` 供應商、採購單、進貨、進貨退出 | ✓ | ✓ | | ✓ | |
| `sales:read` 查看報價、訂單、出貨與退回 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `sales:write` 報價單、訂單、銷貨退回、通路帳號 | ✓ | ✓ | ✓ | | |
| `sales:ship` 出貨過帳 | ✓ | | ✓ | ✓ | |
| `retail:read` 查看門市銷售、會員、價格規則 | ✓ | ✓ | ✓ | ✓ | ✓ |
| `retail:write` 匯入門市銷售、會員、價格規則 | ✓ | ✓ | ✓ | | |
| `manufacturing:read` 查看 BOM、工單、領退料、完工入庫、物料需求規劃與生產日報表 | ✓ | ✓ | | ✓ | ✓ |
| `manufacturing:write` BOM、工單、領料、退料、完工入庫、物料需求規劃的計算與轉單 | ✓ | | | ✓ | |
| `cost:read` 查看成本、毛利、存貨金額與會計事件 | ✓ | ✓ | | | ✓ |
| `cost:close` 成本結算與重新開啟 | ✓ | ✓ | | | ✓ |

- 沒有 `cost:read` 的人在所有畫面都看不到成本、毛利與存貨金額（包括 BOM 展開的估計成本與在製品明細帳），後端回應直接不帶這些欄位。
- 委外加工費要 `purchasing:write`（應付帳款的來源）；只有 `manufacturing:write` 的人可以做委外完工入庫，但加工費欄位留空，過帳後再由有權限的人補填。
- 沒有權限時回 403 `permission_denied`，畫面上也不顯示對應的入口。
- 雲端版的記帳士只能經由委任取得；自架版沒有事務所，記帳士是公司內可以直接指派的角色。
- 事務所內的操作（邀請同仁、委任、指派）只看事務所的身分：負責人全部可以，同仁只能查看客戶清單。

### 正式模式關閉的功能

以下功能只在模擬模式提供。正式模式的畫面上沒有入口，直接呼叫 API 也回 404 `not_available_in_production`：

- 錢包與補測試幣；
- 清除工作區、SIM JSON 備份匯出與匯入、本機啟動包；
- 行政工作台的合成示範資料、流程教學；
- 公開試用、自動建立工作區、工作區大小與每類 500 筆的上限。

正式模式不會自動刪除任何公司資料，只清除過期的工作階段、一次性權杖與節流計數。

### 自架版（`APP__DEPLOYMENT=self_hosted`）

單一公司自行架設時使用。與雲端版的差異：

- 不開放註冊：`POST /api/v1/auth/register` 回 404，註冊頁改為說明「請向公司負責人索取邀請」。成員只能經由邀請加入。
- 只能有一家公司，建立第二家時回 409 `single_company`。
- 沒有記帳事務所，事務所與委任的路由一律回 404 `not_available_in_production`；記帳士改為公司內直接指派的角色。
- 可以不設定寄信（`MAIL__BACKEND=disabled`），驗證、重設密碼與邀請改由命令列工具印出連結。有設定寄信時同樣需要 `APP__PUBLIC_URL`。

本機的覆寫檔執行的是雲端版。要改跑自架版，把 backend-prod 的 `APP__DEPLOYMENT` 改成 `self_hosted`，並建議換一個新的資料庫名稱，不要和雲端版的資料混在一起。

**命令列工具**（`python -m src.cli`，只在正式模式可用，在後端容器內執行）：

```sh
# 第一次啟動：建立老闆帳號與公司。密碼從標準輸入讀取（終端機會以不回顯的方式詢問），不接受命令列參數
docker compose exec backend python -m src.cli create-owner \
  --email owner@example.com --name 王老闆 --company 晨光商行 --tax-id 統一編號 --industry retail

# 沒有寄信設定時：印出一次性重設密碼連結（1 小時內有效）
docker compose exec backend python -m src.cli reset-password someone@example.com

# 沒有寄信設定時：印出加入公司的邀請連結（7 天內有效），角色可重複指定
docker compose exec backend python -m src.cli invite-link staff@example.com --role sales --role warehouse
```

- `create-owner` 建立的帳號直接視為已驗證。統一編號已被使用時回 `tax_id_taken`。
- 連結以 `APP__PUBLIC_URL` 開頭；沒有設定時只印出路徑（例如 `/accept-invite#token=…`），請自行加上網址。連結只印到標準輸出，不寫進日誌，請直接交給本人。
- 受邀的人打開邀請連結後設定名字與密碼，就會建立帳號並加入公司。
- 在本機的覆寫檔中執行時，把 `docker compose exec backend` 換成 `docker compose -f docker-compose.yaml -f docker-compose.production.yaml exec backend-prod`。

## 本機開發

### 後端（uv）

需要 Python 3.12、[uv](https://docs.astral.sh/uv/) 與 [goose](https://github.com/pressly/goose)。先只啟動資料庫：

```sh
docker compose up -d db
cd backend
uv sync
# backend/.env：複製根目錄 .env，並把資料庫改連主機埠
#   DATABASE__HOST=localhost
#   DATABASE__PORT=5436
./scripts/migrate.sh up
uv run python main.py        # http://localhost:8000，等同 make run
```

程式碼檢查與格式化：

```sh
uv run ruff check . && uv run ruff format --check .   # 等同 make lint
make format
```

### 前端（npm）

需要 Node 22。

```sh
cd frontend
npm ci
npm run dev        # Vite 開發伺服器，/api 代理到 http://localhost:8000
npm run build      # vue-tsc 型別檢查 + 正式建置
```

## Migration

migration 是 `backend/migrations/` 底下的 goose SQL 檔。`backend/scripts/migrate.sh` 會讀取 `backend/.env`（沒有時用現有環境變數）組出連線字串，請在 `backend/` 目錄執行：

```sh
cd backend
./scripts/migrate.sh up                     # 套用全部未執行的 migration
./scripts/migrate.sh down                   # 回復最近一個 migration
./scripts/migrate.sh create add_something sql   # 新增一個 SQL migration 檔
./scripts/migrate.sh status                 # 其他 goose 指令也可以照用
```

也可以在容器內執行：`docker compose exec backend ./scripts/migrate.sh status`。

目前共有 34 個 migration，最新的是 `20261104000107_mfg_fk_indexes.sql`（製造明細參照欄位的索引）。`20261103…` 系列是正式模式的平台資料表（模式標記、帳號、公司與成員、紀錄版本、操作紀錄、事務所），`20261104000001`–`000010` 是進銷存與零售（子專案 2A），`20261104000101` 起是製造（子專案 2B）。模擬與正式模式套用同一組 migration。

## 測試

```sh
# 後端：pytest（需要資料庫與 goose）。測試會先刪除再重建 TEST_DATABASE_URL 指定的資料庫並套用 migration
docker compose up -d db
cd backend
TEST_DATABASE_URL=postgresql://erpcrm:erpcrm@localhost:5436/erpcrm_test uv run pytest -q
uv run ruff check . && uv run ruff format --check .

# 前端：Vitest 單元測試（只收 tests/**/*.spec.ts）
cd frontend
npx vitest run

# 端對端：Playwright，對 docker compose 起來的完整系統執行
docker compose up -d --build
cd frontend
npx playwright install chromium   # 第一次執行前
npx playwright test               # 預設 http://localhost:8080
E2E_BASE_URL=http://localhost:18080 npx playwright test   # 前端改用其他埠時

# 正式模式的端對端測試：先啟動正式模式的覆寫檔（含 worker-prod，見「正式模式」），兩種模式一起跑
docker compose -f docker-compose.yaml -f docker-compose.production.yaml up -d --build
cd frontend
E2E_BASE_URL=http://localhost:18080 E2E_PROD_BASE_URL=http://localhost:18081 npx playwright test
npx playwright test --project production   # 只跑正式模式（預設 http://localhost:18081）
# 正式模式包含情境一（production-retail.spec.ts，零售公司一個月的進銷存）與
# 情境二（production-manufacturing.spec.ts，製造公司：兩階 BOM、MRP 轉單、工單、委外、出貨、含工費的成本結算）

# 全庫文字檢查：參考專案名稱與簡體字
uv run --with opencc-python-reimplemented python scripts/check_repo_text.py
```

`TEST_DATABASE_URL` 未設定時，預設為 `postgresql://erpcrm:erpcrm@localhost:5436/erpcrm_test`；正式模式的測試另用 `TEST_PROD_DATABASE_URL`（預設 `erpcrm_test_prod`），兩者不能相同。測試會刪除並重建這兩個資料庫，請勿指向任何有資料的資料庫。

Playwright 測試位於 `frontend/e2e/`。每個測試都使用全新的瀏覽器 context，會各自建立新的工作區，涵蓋以下流程：

- 建置精靈
- 銷售教學 8 步
- 行政合成示範與 CSV 匯出
- 備份匯出後再還原
- 主題試看時停用快速新增
- 手機寬度下教學操作列貼齊視窗底部
- 新手引導：零售範本從開店設定一路完成銷售流程後自動解鎖並顯示完成卡片、直接跳過引導再重新開啟（引導首頁與建置精靈頁都能跳過）、390px 手機寬度下的引導首頁與提示列
- 字級選「特大」後重新整理仍保留

原有的煙霧測試針對完整模式，建置工作區後會先跳過引導（共用的 `e2e/workspace.ts`）。

正式模式的測試在 `frontend/e2e/production*.spec.ts`（Playwright 專案 `production`），透過 Mailpit search API（`http://localhost:8025/api/v1/search`，以 `E2E_MAILPIT_URL` 指定）收驗證信與邀請信；寄信前先記下收件人既有的信件，只認新寄來的那封，不比較時間：

- 註冊、驗證信箱、建立公司、邀請業務，業務點邀請連結設定密碼後加入
- 兩位員工各用自己的瀏覽器修改同一位客戶，後送出的人看到「剛被某人修改」的提示，重新整理後可以再改
- 公司邀請事務所、事務所邀請公司兩個方向的委任，負責人指派同仁，同仁（記帳士）從客戶清單切換兩家公司
- 操作紀錄顯示新增客戶，以及記帳士「（代表 事務所）進入了這家公司」，並可依動作篩選
- 畫面上沒有補測試幣、清除工作區、匯入與流程教學的入口，直接呼叫這些 API 回 404 `not_available_in_production`
- 390px 手機寬度下登入、客戶清單、搜尋與新增客戶都能使用，畫面不會左右捲動
- 帶偽造的 `X-Forwarded-For` 登入，操作紀錄記下的 IP 不是偽造的值

進銷存的情境一在 `frontend/e2e/production-retail.spec.ts`（需要 worker-prod 也在執行），八個步驟依序共用同一家零售公司：

1. 以介面新增 3 項商品（含條碼、稅別、售價，其中一項要管理批號），確認已有「總倉」，新增門市「中山店」，新增供應商並填統一編號
2. 開採購單並確認，分兩次「轉進貨」並過帳，第二次填批號與有效期限
3. 從總倉調撥到中山店
4. 上傳含不存在條碼 `4710000000000` 的門市銷售檔：第一次點選欄位與付款方式，預檢列出「條碼 4710000000000 找不到商品」，在問題旁「建立商品」後重新預檢，確認匯入；庫存頁的中山店數量減少
5. 替公司客戶開報價、送出、接受、轉訂單、確認，分兩次出貨，再開一張銷貨退回單並過帳
6. 390px 手機寬度建立中山店的盤點單、輸入實盤（盤虧 2 件）、過帳，庫存與帳面一致，畫面不會左右捲動
7. 成本結算精靈完成本月結算，預覽看得到每項商品的平均成本、出庫成本與期末金額
8. 「會計事件」頁看得到進貨、出貨、退回、門市銷售、盤點、成本結算的事件與金額

每次執行都用新的 email、公司名稱與統一編號，可以重複執行。註冊、驗證、登入、以邀請建立帳號這類沒有工作階段的請求，每個 IP 每分鐘最多 30 次；一次完整執行約 23 次，後五個測試共用同一組帳號。短時間內連續重跑碰到這種 429（`rate_limit`）時，測試的 API 步驟會依 `Retry-After` 等待後重試，其他 429 直接讓測試失敗；若仍被擋，等一分鐘再跑即可。要在本機立刻清掉節流計數，可以刪除正式模式資料庫中的計數（只限本機的 `erpcrm_prod`，不要對真正上線的資料庫這樣做）：

```sh
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d erpcrm_prod -c "DELETE FROM login_attempt"'
```

## 備份與還原

### 單一工作區：SIM JSON

- **匯出**：在「設定與資料」頁按「匯出 SIM JSON」，或呼叫 `GET /api/v1/backup/export`，會下載 `erpcrm-sim-backup.json`。格式為 `{"format": "erpcrm-sim-backup", "format_version": 1, ...}`，包含所有業務集合與操作歷史。
- **還原**：按「匯入 SIM JSON」選擇檔案。瀏覽器先檢查格式並顯示摘要，確認後上傳（檔案上限 8 MiB，精簡後內容上限 3 MiB），再由伺服器完整驗證。
  - 驗證通過後，會以備份內容建立新的資料世代，取代目前的工作區。教學進度與釘選不會帶過去。
  - 備份若被竄改（例如錢包總和不為 0，或帳本金額不符），會回 422，現有資料完全保留。

### 整個資料庫

compose 的資料庫存放在 `./data/postgres`。

```sh
# 備份
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > erpcrm.dump
# 還原（會覆蓋同名物件）
docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < erpcrm.dump
```

## 已知限制

- 只做 SIM 模擬：沒有真實金流、稅務、發票、會計、物流或薪資，也不提供任何串接。正式模式目前也只有客戶管理，其他模組在後續子專案開放。
- 模擬模式沒有使用者帳號、角色與權限（這些只在正式模式提供）。工作區綁在瀏覽器 cookie 上，換瀏覽器或清除 cookie 就無法回到原工作區，請用 SIM JSON 備份搬移資料。
- 公開試用模式下，資料 72 小時沒有存取會自動刪除，無法復原。
- 每個集合最多 500 筆、每個工作區每分鐘最多 120 個請求、備份最大 3 MiB，不適合當作大量資料或正式營運使用。
- 時間以 Asia/Taipei 顯示與計算週次（週一為一週的第一天），不支援其他時區設定。
- 介面與錯誤訊息只有繁體中文。

## 授權

授權：MIT，見 LICENSE
