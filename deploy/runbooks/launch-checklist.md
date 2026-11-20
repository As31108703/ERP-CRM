# 上市檢查清單與維運手冊（正式版）

> 每一項都是可以勾選的一行，上線前逐項確認並在旁邊記下負責人與日期。
> 這份清單不含任何金鑰或密碼；文中提到的變數請照 README「正式模式」與 `.env.example` 設定，
> 實際的值只放在部署環境，不要寫進 git。雲端部署的平台（地點、叢集設定）還沒決定，這裡只寫
> 部署環境必須做到的事，不綁定任何平台的設定檔。

相關文件：

- README「正式模式」：所有環境變數、命令列工具與功能說明。
- `deploy/selfhosted/README.md`：自架版的安裝、升級、還原與命令。
- `deploy/runbooks/privacy-incident.md`：個資事故處理手冊（草稿，待確認）。

命令以 `python -m src.cli <命令>` 表示，在後端容器內執行：本機的覆寫檔是
`docker compose -f docker-compose.yaml -f docker-compose.production.yaml exec backend-prod python -m src.cli …`，
自架版是 `docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli …`。

---

## 1. 部署環境必須提供

- [ ] 全站 HTTPS：一般使用者的網域與平台管理後台的網域都有有效憑證，`APP__PUBLIC_URL` 是 `https://` 開頭。
- [ ] HTTPS 反向代理後面有設定可信任的代理：前端容器的 `TRUSTED_PROXIES`（compose 是 `PROD_TRUSTED_PROXIES`、`SELF_TRUSTED_PROXIES`）列出代理連進前端的 IP 或網段；在容器平台上要列出代理所在的 pod 網段。沒設定時寫入請求的 Origin 比對與 `Secure` cookie 會以 http 判斷，登入節流、稽核與平台白名單看到的 IP 也會是代理的 IP。
- [ ] 資料庫是 PostgreSQL 15 以上，資料庫磁碟加密（雲端主機的磁碟加密或檔案系統加密）。
- [ ] 備份加密：`APP__BACKUP__ENCRYPTION_KEY`（至少 32 字元，隨機產生）已設定，`/api/ready` 的 `backup_encrypted` 是 1。
- [ ] 異地每日備份：每日備份複製到另一個地點（另一個區域或另一家服務），每日備份保留 35 天、每月 1 號的備份保留 12 份（`APP__BACKUP__RETENTION_DAYS`、`APP__BACKUP__MONTHLY_KEEP`）。
- [ ] RPO ≤ 15 分鐘：資料庫有 WAL 封存或主機商的時間點還原（每日備份只能做到 RPO 24 小時，不能取代這一項）。
- [ ] RTO ≤ 4 小時：寫下從零還原的步驟（新主機、還原資料庫、啟動同版本映像、切 DNS），並估過每一步的時間。
- [ ] 每季做一次人工完整還原：在另一台主機從異地備份還原到可以登入，量測實際花的時間並記錄（每日自動演練只檢查備份可還原，不量測 RTO）。
- [ ] 告警：5xx 比例（`/api/metrics` 的 `erpcrm_http_requests_total` 依 status 計算，或平台健康頁的 `error_rate_5m`）。
- [ ] 告警：`/api/ready` 回 503，或任一項持續 `warn`（`worker`、`jobs_oldest_age`、`consumer_lag`、`consumer_failures`、`billing_operator`、`restore_drill`、`backup_encrypted`）。
- [ ] 告警：還原演練失敗或 48 小時內沒有成功的演練（`restore_drill` 為 `warn`、`erpcrm_restore_drill_last_success_timestamp_seconds`）。
- [ ] 告警：發票存證即將逾時（`erpcrm_einvoice_storage_overdue` 大於 0：開立超過 48 小時還沒存證）。
- [ ] 告警：平台管理後台登入失敗（`erpcrm_login_failures_total` 與平台稽核的登入失敗紀錄）。
- [ ] 告警：單一帳號大量匯出（操作紀錄的「下載匯出檔」與完整資料匯出包的申請次數，依帳號計算）。
- [ ] 平台管理後台用獨立的子網域（例如 `admin.example.com/platform/`），設在 `APP__PLATFORM__ALLOWED_HOSTS`，而且和一般使用者的網域不同（支援人員「進入」開在 `APP__PUBLIC_URL`，同一個網域無法隔離兩邊的工作階段）；這個網域不要加進 `APP__ALLOWED_ORIGINS`。
- [ ] 平台管理後台的 IP 白名單 `APP__PLATFORM__ALLOWED_CIDRS`（辦公室或 VPN 的出口）。只設網域時，知道營運人員 email 的人可以一直輸錯密碼把他鎖住；設了 IP 白名單，白名單外的請求在節流之前就是 404。
- [ ] 寄信服務走 TLS（`MAIL__TLS=starttls` 或 `ssl`），寄件網域設好 SPF、DKIM、DMARC。
- [ ] 主機與資料庫主機開啟 NTP 校時。
- [ ] 固定對外 IP（`INTEGRATIONS__EGRESS_IP`），momo、PChome 與物流商的白名單要用。
- [ ] 前一層代理（TLS 終端、負載平衡器、CDN）的存取日誌不記下列網址的查詢字串，或整個不記查詢字串：
  - `/api/v1/privacy/`（個資請求；查找已改用 POST，舊用戶端或手動呼叫仍可能帶查詢字串）；
  - 客戶的重複檢查 `/api/v1/crm/customers/duplicates?email=…&phone=…`（新增客戶時的重複提示）；
  - 會員搜尋 `/api/v1/retail/members?q=…`（可能是手機或姓名）；
  - `/api/v1/ops/diagnostics/{代碼}`、`support_token=`、當事人資料檔的下載代碼。

  隨附的 `frontend/nginx.conf` **只**遮蔽最後這一行的幾種（加上 `/api/v1/privacy/` 網址裡的 `key_value=`）；**客戶重複檢查與會員搜尋的查詢字串它照原樣記錄**，所以前端容器（雲端版與自架版都一樣）自己的存取日誌就含客戶的 email、手機。前一層代理一定不能記這兩種網址的查詢字串；前端容器的存取日誌也要當作含個資的資料看待（限制誰能讀、保留期間不要比錯誤日誌長）。

## 2. 上線前要設定

- [ ] `APP__SECRET_KEY`：至少 32 字元的隨機字串，只放在部署環境的機密設定。金鑰沒有手動版本號（備用碼以金鑰的指紋判斷），換金鑰照第 5 節「金鑰輪換」。
- [ ] `APP__METRICS_TOKEN`：隨機字串；監控（Prometheus 等）以 `Authorization: Bearer` 帶這個值抓 `/api/metrics`。沒設定時 `/api/metrics` 一律 404。
- [ ] 營運公司：我們自己的公司在雲端版建立（統一編號、名稱），電子發票正式上線（字軌、綠界正式環境金鑰），再把它的公司 id 設在 `APP__BILLING__OPERATOR_COMPANY_ID`。沒設定時訂閱與帳單整個不啟用，`/api/ready` 的 `billing_operator` 是 `warn`：雲端版上線這一項是**必要**的。
- [ ] 方案價格：在平台後台「方案設定」把試用、標準、進階方案的月繳、年繳價格與加購人數單價填上（種子資料的價格是 0，價格 0 不能開帳單），人數、筆數上限與 API 金鑰數依決定的方案調整。
- [ ] 帳單匯款資訊 `APP__BILLING__BANK_INSTRUCTIONS`：帳單與帳單信上原樣印出的匯款帳戶或虛擬帳號說明。
- [ ] 先設定平台後台的網域與 IP 白名單（第 1 節），**再**建立第一位平台管理員：`python -m src.cli platform-operator create --email … --name …`（密碼從標準輸入讀取；印出的兩步驟驗證網址只顯示一次，掃描後不要截圖保存）。其他營運人員由管理員在平台後台邀請。
- [ ] 條款三份發布：服務條款、隱私權政策、個資委託處理條款，在平台後台「條款」發布第 1 版（發布後不能修改，只能發布新版本；重大變更要填變更摘要）。
- [ ] 授權簽章金鑰（自架版）：在離線環境以 `scripts/license/gen_keypair.py` 產生，私鑰只留在離線環境並另外備份；公鑰（`<key_id>.pub`）放進 `backend/src/modules/license/public_keys/` 後建置映像。決定 `key_id` 命名與換鑰時程。
- [ ] 發行映像不帶開發標記：建置時不要加 `DEV_IMAGE=1`（開發映像會讀 `LICENSE_TEST_PUBLIC_KEYS` 的測試公鑰）。確認方式：映像內沒有 `/workdir/.dev-image`。
- [ ] 發行的 migration 凍結：在 `backend/` 執行 `uv run python ../scripts/release_migrations.py freeze`，把子專案 6 的 migration 加進 `backend/migrations/RELEASED.sha256`（同時更新 `tests/launch/test_migrations_frozen.py` 釘住的清單雜湊），`uv run python ../scripts/release_migrations.py check` 通過，再打發行 tag（`v…`）。之後這些 migration 不能再修改，修正一律新增 migration。
- [ ] 保存升級夾具：以 `scripts/make_upgrade_fixture.py --commit <發行 tag> --until <最後一個 migration 版本>` 產生這一版的升級夾具並留存（`backend/tests/launch/upgrade_fixtures/`），下一版的升級測試才有「舊版資料」可以驗證。
- [ ] 備份加密金鑰另外保存（密碼管理器或離線保管），**不要**只放在備份所在的主機。換金鑰時把舊金鑰放進 `APP__BACKUP__PREVIOUS_KEYS`（JSON 陣列），直到用舊金鑰加密的每日與每月備份都過了保留期限（每月備份保留 12 份，約一年）才移除；遺失金鑰的備份無法還原。
- [ ] 還原演練用的資料庫帳號要能建立資料庫（`CREATEDB`；預設的 postgres 超級使用者可以）。演練會建立並刪除「主資料庫名稱＋`_restore_drill`」這一個資料庫。
- [ ] 排定每日備份與還原演練：
  - docker compose：`docker compose --profile ops -f docker-compose.yaml -f docker-compose.production.yaml up -d`（`backup` 每天 02:30、`restore-drill` 每天 04:00，台北時間）；
  - 自架版：compose 沒有排程服務，用主機的排程（例如 cron）每天執行 `backup run`，演練可以每天或每週執行 `backup drill`；
  - 容器平台：以排程工作（例如 CronJob）執行同樣兩個命令，掛同一個備份目錄與 `APP__BACKUP__*`；
  - 沒有排程演練時，`/api/ready` 的 `restore_drill` 永遠是 `warn`（不是錯誤，是提醒你沒有演練）。
- [ ] 錯誤日誌目錄 `APP__LOG_DIR`：每個程序寫 `errors-{程序}-YYYY-MM-DD.jsonl`（ERROR 以上，保留 7 天；compose 掛在主機的 `./data/logs`）。日誌已去個資，但仍要限制存取，並納入診斷時的收集範圍。
- [ ] 容器平台的 readiness probe 指向 `/api/ready` 時要知道：只有 `fail`（資料庫連不上、還有沒套用的 migration）回 503；`warn` 仍是 200，不會把服務移出負載平衡。liveness 用 `/api/health`。
- [ ] `/api/metrics` 的計數是每個程序各自的：HTTP 與命令計數、`error_rate_5m` 只算回應這次抓取的那個程序；背景工作程序執行的系統命令不在 `/api/metrics` 裡。目前每個後端容器只跑一個 uvicorn 程序，所以數字正確；改成 `--workers N` 或多個副本時，要逐一抓每個副本，或改用 Prometheus 的多程序模式。
- [ ] 測試用變數都沒有設定：`INTEGRATIONS__WEBHOOK_STUB_HOST`、`INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE`、`EINVOICE__ECPAY_BASE_URL_OVERRIDE`、`LICENSE_TEST_PUBLIC_KEYS`；雲端版沒有開 `APP__WEBHOOK_ALLOW_PRIVATE`。

## 3. 法規與文件待確認

- [ ] V2 會計憑證的稅法保存年限與起算點（憑證辦法第 27 條原文、發票存根與電子發票資料的年限）；結果決定帳務單據個資的清除日（目前一律「保留至第 10 年的隔年 1 月 1 日」）。
- [ ] V3 訂閱費發票的開立時點（勞務預收年費是否收款時開立）、是否必須使用電子發票、營運公司申請字軌的流程。
- [ ] V4 個資法修正條文的施行日期與子法（通報門檻、72 小時起算、通報對象、受託者的通報義務），上線前再查一次。
- [ ] V5 數位經濟相關產業個人資料檔案安全維護管理辦法是否適用於我們（附表一行業清單）；適用時上線前完成安全維護計畫，並確認作為受託者的事故通報分工。
- [ ] V6 當事人請求的法定處理期限（系統暫定 30 天）。
- [ ] V7 法律意見：帳務單據保留個資到期滿是否符合第 11 條第 3 項但書、停用後由公司自行保存帳簿而我們刪除是否妥當、個資委託處理條款的必要內容、服務條款與隱私權政策的內容。
- [ ] V8 個資法第 8 條告知事項與第 21 條國際傳輸的現行條文（部署地點在境外時才影響）。
- [ ] `deploy/runbooks/privacy-incident.md` 由你與法律顧問確認（分級門檻、通報對象與時限、通知信範本），把狀態從「草稿」改掉。
- [ ] 服務條款、隱私權政策、個資委託處理條款的內容定稿（第 2 節發布的就是這三份）；個資請求「處理結果說明」的範本文字定稿。
- [ ] 條款中的資料所在地與國際傳輸說明，和實際的雲端部署地點一致。

### 上線前要你決定的事項

- [ ] 統一編號爭議的線下核對方式（要求哪些文件）；已付費公司的爭議怎麼處理（目前系統只允許釋出未付費公司的統一編號）。
- [ ] 事務所上限 3 家、試用公司上限 3 家是否合適。
- [ ] 模擬模式「下載成正式版搬遷範本」延後（計畫裁定 1）是否接受。
- [ ] 開帳不支援期初在製品（B 計畫裁定、計畫裁定 13）是否接受。
- [ ] 鼎新實際匯出檔樣本（V1）：取得後再評估要不要附「鼎新常見報表」的預設匯入格式。

## 4. 上線當天驗證

- [ ] `GET /api/ready` 的 `status` 是 `ok`（逐項看 `checks`，`warn` 都要有原因；雲端版的 `billing_operator` 必須是 1）。
- [ ] 以 `--profile ops`（或部署環境的排程）成功跑過一次備份與還原演練：`python -m src.cli backup run`，接著 `python -m src.cli backup drill`，結束碼 0，平台健康頁的還原演練顯示成功、備份加密。
- [ ] 以一家測試公司走完一次搬遷：設開帳日、下載範本、匯入商品與期初資料、核對、完成開帳。
- [ ] 以同一家測試公司走完一次帳單：平台後台改方案 → 營運公司開出帳單、出貨單與發票 → 收到帳單信 → 登記收款 → 公司恢復可寫。測試完到平台後台把測試公司停權，並作廢測試發票（或依營運公司的會計流程處理）。
- [ ] `python -m src.cli rotate-secret --dry-run`：每個加密欄位都數得到筆數、沒有「無法解開」。
- [ ] `python -m src.cli verify` 全部通過。
- [ ] 從白名單外的網路呼叫平台 API（`/api/v1/platform/…`）是 404；從一般使用者的網域呼叫也是 404。
- [ ] 以一般帳號註冊時必須勾選條款；Mailpit 以外的真實信箱收得到驗證信，信中連結是 `https://` 正式網址。

---

## 5. 維運手冊

### 金鑰輪換（`APP__SECRET_KEY`）

- [ ] 新金鑰設為 `APP__SECRET_KEY`，舊的放進 `APP__SECRET_KEYS_PREVIOUS`，重新啟動後端與背景工作程序。
- [ ] 執行 `python -m src.cli rotate-secret`。輸出最後一行是「還有 N 筆用舊金鑰，請再執行一次」（結束碼 2）時就再執行，**一直到出現「可以移除舊金鑰」**為止。輪換期間仍有寫入時，最後一次檢查之前讀到、之後才寫回的舊密文可能留下，所以要在離峰時間做，移除舊金鑰前再執行一次確認。
- [ ] 有「無法解開」（結束碼 1）時先停下來查明，不要移除舊金鑰。
- [ ] 通知輸出列出的「仍以舊金鑰驗證備用碼」的帳號重新啟用兩步驟驗證，帳號數是 0（或已確認可以讓舊備用碼失效）之後才移除 `APP__SECRET_KEYS_PREVIOUS` 並重新啟動。

### 自架版授權

- [ ] 伺服器時鐘曾被調到未來又改回來，系統因此唯讀（訊息帶「伺服器時間異常」）時，由主機上的維運人員執行 `python -m src.cli license reset-clock`（只有命令列，沒有網頁或 API；會寫平台稽核）。
- [ ] 安裝時主機時鐘落後很多（例如主機板時鐘錯誤），之後 NTP 把時間校正，14 天試用會提早結束：`reset-clock` 不會改試用的起算點，請直接上傳授權檔。安裝前先確認主機時間正確。

### 自架版升級失敗與還原

- [ ] 升級前 `upgrade` 會自動備份；失敗時照輸出的還原命令（`pg_restore --clean --if-exists --create …`）還原。
- [ ] 還原後資料庫回到舊版本的結構，**要改回舊版本的映像**再啟動：新映像的啟動檢查看到還沒套用的 migration 會拒絕啟動。
- [ ] 還原後執行 `python -m src.cli upgrade --mark-restored`，並保留診斷包（`python -m src.cli diagnose --out …`）給我們查原因。

### 平台管理後台

- [ ] 平台後台與一般使用者前端是不同的網域（不同 origin），不要共用網域或互相加進 `APP__ALLOWED_ORIGINS`。
- [ ] 營運人員遺失驗證器時無法自行重設：由另一位管理員邀請新帳號，再停用原本的帳號。至少保持兩位有效的管理員。

### 監控與日誌

- [ ] 監控用 `APP__METRICS_TOKEN` 抓 `/api/metrics`；`/api/ready` 不需要權杖，只有代碼與數字。
- [ ] 錯誤日誌在 `APP__LOG_DIR`（compose 是主機的 `./data/logs`），自架版的診斷包會收最近 7 天的錯誤日誌（再遮蔽一次）。
- [ ] `/api/ready` 的 `warn` 不會讓服務下線；只有 `fail` 是 503（見第 2 節）。

### 備份

- [ ] 每天確認平台健康頁的還原演練與 `/api/ready` 的 `restore_drill`、`backup_encrypted`。
- [ ] 換備份加密金鑰時把舊金鑰留在 `APP__BACKUP__PREVIOUS_KEYS`，直到舊備份全部過期；解密與演練依備份檔頭的金鑰指紋自動找對應的金鑰。
- [ ] 需要手動檢查還原內容時用 `python -m src.cli backup drill --keep` 加 `python -m src.cli verify --database restore_drill`，檢查完再跑一次不加 `--keep` 的演練把演練資料庫刪掉（它是明文的資料副本）。

---

## 6. 發行說明要寫進去的變更

- [ ] 通路訂單明細：有 `channels:write` 的角色（老闆、業務、倉管）看到的是完整的收件人資料，不遮罩（出貨作業需要）。
- [ ] 通路帳號的賣場編號（店鋪編號）改為**每家公司各自唯一**：不同公司可以登記同一個編號；同一家公司（含已封存的帳號）仍不能重複。
- [ ] 綠界電子發票送出失敗：第一次失敗就列在「需要處理」，可以在清單按「重試」（以前要等重試用完才出現）。
- [ ] 作廢「自動開立的折讓單」要先確認提醒（庫存與銷貨不會自動調整）；API 也一樣，沒有帶 `acknowledge_warning` 時回 409。
- [ ] 貨態用詞依配送方式：超商取貨顯示「已取貨」，宅配顯示「已送達」；webhook 與開放 API 回傳的狀態文字也跟著配送方式（`order.delivered` 事件名稱不變）。撥款清單的「還沒入帳」改為「待比對」。
- [ ] 檔案匯入的選項對應：檔案裡的文字和選項名稱完全相同時，直接採用那個選項，優先於公司之前存過的對應；部署當下還沒確認的匯入批次，確認時會收到一次「批次已變更」，重新檢查即可。

## 7. 上線後追蹤（不擋上線）

- [ ] 背景寫入的匯入批次檢查「還有沒有在跑的工作」時，以 `bg_job.payload ->> 'batch_id'` 比對，沒有索引（任務 2 n-1）：每 10 分鐘一次、只看寫入中的批次，目前成本很低，但會隨背景工作的歷史筆數變慢。`bg_job` 累積到數十萬筆以上時再處理；最省的做法是改用既有的唯一索引比對 `dedup_key = 'commit:' || 批次 id`（不必新增索引），其次是加一個運算式索引或定期清理已完成的工作。
- [ ] U-1：唯讀期間正式模式的按鈕沒有停用。正式模式的頁面都沒有用到共用的表單元件，快速新增也不會出現，所以實際上**所有**按鈕都仍可按：按下寫入時由後端回 403 `read_only`，頁面顯示原因，資料不會寫入。上線後逐頁改成停用並在滑過時說明原因。
