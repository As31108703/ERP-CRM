# 自架版安裝與升級

自架版是單一公司、正式模式的星軌 ERP-CRM，裝在公司自己的主機上。這份說明使用 repo 根目錄的
`docker-compose.selfhosted.yaml`：

| 服務 | 用途 |
|---|---|
| `db-self` | PostgreSQL 16，資料在 `./data/selfhosted/postgres`，不對主機開放連接埠 |
| `backend-self` | 後端（`APP__MODE=production`、`APP__DEPLOYMENT=self_hosted`） |
| `worker-self` | 背景工作程序（排程、電子發票、通路同步） |
| `frontend-self` | 網頁，預設 `http://localhost:18082`（`FRONTEND_SELF_PORT`） |

這份 compose 有自己的專案名稱（`erpcrm-selfhosted`）、資料庫、網路與資料目錄，可以和模擬模式、
雲端正式模式的 compose 並存，不共用也不刪除任何資料庫。

## 1. 準備設定

在 repo 根目錄的 `.env`（或主機的環境變數）設定：

```dotenv
# 至少 32 字元的隨機字串，例如 openssl rand -base64 48 的結果；設定後不要再改
SELF_SECRET_KEY=
# db-self 的資料庫密碼：第一次啟動時寫進資料庫，之後不要改
SELF_DB_PASSWORD=
# 使用者實際開啟的網址（信件與命令列印出的連結以它開頭）
SELF_PUBLIC_URL=https://erp.example.com
```

`.env` 不進版控，也不會打包進映像。

## 2. 第一次安裝

```sh
docker compose -f docker-compose.selfhosted.yaml build
docker compose -f docker-compose.selfhosted.yaml up -d db-self
# 建立資料庫結構（新安裝沒有資料需要備份）
docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli upgrade --yes
# 建立老闆帳號與公司（密碼從標準輸入詢問，不會留在 shell 歷史）
docker compose -f docker-compose.selfhosted.yaml run --rm backend-self \
    python -m src.cli create-owner --email boss@example.com --name 老闆 --company 公司名稱 --tax-id 12345675
docker compose -f docker-compose.selfhosted.yaml up -d
```

沒有授權檔時可以試用 14 天。收到授權檔後，存成 `./data/selfhosted/license/erpcrm.license`
（容器內唯讀掛在 `/license`），或由老闆在網頁的「系統授權」頁上傳。

這份 compose 沒有設定 `restart`：要開機自動啟動，請在主機上以 systemd 或排程執行
`docker compose -f docker-compose.selfhosted.yaml up -d`。

## 3. 對外連線（TLS）

`frontend-self` 只提供 http。對外開放時請在前面加上 TLS 反向代理，例如
`deploy/selfhosted/Caddyfile.example`（Caddy 會自動申請憑證），並把 `FRONTEND_SELF_PORT` 設成
`127.0.0.1:18082`，讓外部只能經由反向代理連線。

## 4. 升級

自架版的後端啟動時**不會**自動套用資料庫更新。換上新版本的映像後，有尚未套用的更新時
`backend-self` 與 `worker-self` 會拒絕啟動，並提示執行升級命令：

```sh
docker compose -f docker-compose.selfhosted.yaml stop backend-self worker-self
docker compose -f docker-compose.selfhosted.yaml build
docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli upgrade
docker compose -f docker-compose.selfhosted.yaml up -d
```

`upgrade` 依序：

1. 前置檢查：資料庫是正式模式、讀出目前的版本、這一版的發行日期在授權的可升級期限內
   （超過時印出「您的授權包含 YYYY/MM/DD 以前發行的版本」）、備份目錄的剩餘空間至少是資料庫的
   2 倍。不通過時什麼都不做（結束碼 2）。
2. 備份整個資料庫到 `./data/selfhosted/backups/erpcrm-<舊版本>-to-<新版本>-<時間>.dump`。
3. 確認備份檔讀得出來；讀不出來就停止，資料庫沒有變更（結束碼 1）。
4. 套用資料庫更新。
5. 驗證資料：庫存餘額與異動、已過帳傳票的借貸、稽核與「只能新增」的資料表保護、是否還有沒套用
   的更新。只記錄代碼與計數。
6. 記一筆升級紀錄。成功時結束碼 0。

不加 `--yes` 時會先詢問確認。

## 5. 升級失敗時

第 4、5 步失敗時，`upgrade` 會印出還原指令（含備份檔的實際路徑），系統在還原或標記之前拒絕
啟動（「上一次升級沒有完成…」）。用 compose 時：

```sh
docker compose -f docker-compose.selfhosted.yaml stop backend-self worker-self
docker compose -f docker-compose.selfhosted.yaml exec db-self \
    pg_restore --clean --if-exists --create -U erpcrm -d postgres /backups/<備份檔名>
docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli upgrade --mark-restored
```

`--create` 會先刪除再重建 `erpcrm_self`，還原成升級前的狀態（升級時新增的資料表不在備份裡，
只用 `--clean` 會留下它們，下一次升級會失敗）。還原之後請先換回舊版本的映像再啟動，並把升級時
印出的訊息與診斷包交給我們。

## 6. 其他命令

都以 `docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli <命令>`
執行：

| 命令 | 用途 |
|---|---|
| `verify` | 只做資料驗證，印出每一項的代碼與計數 |
| `reset-password EMAIL` | 沒有寄信設定時，印出一次性重設密碼連結 |
| `invite-link EMAIL --role R` | 沒有寄信設定時，印出加入公司的邀請連結 |
| `license reset-clock` | 伺服器時鐘曾被調到未來又改回來，系統因此顯示「伺服器時間異常」並變成唯讀時，把看過的最晚時間重設為現在（只能在主機上執行，沒有網頁或 API） |
