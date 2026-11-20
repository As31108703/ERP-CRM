#!/usr/bin/env bash
# 子專案 6 端對端測試的專用環境（production-launch.spec.ts、selfhosted.spec.ts，裁定 R-38）。
#
# 全部在主機上執行、連全新的資料庫，不碰你平常使用的 docker compose 環境
# （18080、18081、8025、5436 那一套）：
#
#   scripts/e2e_launch.sh up        # 建立資料庫、啟動 Mailpit、後端、背景工作程序與前端
#   . "$E2E_LAUNCH_DIR/e2e.env"     # 匯出端對端測試要用的環境變數
#   cd frontend && npx playwright test --project production e2e/production-launch.spec.ts
#   cd frontend && npx playwright test --project selfhosted
#   scripts/e2e_launch.sh down      # 停止本腳本啟動的程序與 Mailpit（不刪資料庫）
#
#   scripts/e2e_launch.sh cli prod|self <src.cli 的參數>   # 以 e2e 後端的設定執行命令列工具
#   scripts/e2e_launch.sh tool <tests.launch.e2e_tool 的參數>  # 測試輔助（試用到期等）
#
# - 雲端版：後端 127.0.0.1:18383、前端 http://localhost:18382（一般使用者）與
#   http://127.0.0.1:18382/platform/（平台管理後台：APP__PLATFORM__ALLOWED_HOSTS 只接受這個網域，
#   和一般使用者的網域不同）。營運公司由測試輔助先建立，再以它的 id 啟動後端。
# - 自架版：後端 127.0.0.1:18385、前端 http://localhost:18384；開發用的授權公鑰（後端目錄的
#   `.dev-image` 標記檔加上 LICENSE_TEST_PUBLIC_KEYS，裁定 R-34），老闆帳號由 `create-owner` 建立，
#   測試用的授權檔先簽好放在狀態目錄。
# - Mailpit：docker-compose.launch-e2e.yaml（自己的 compose project），127.0.0.1:18325（網頁與 API）、
#   18326（SMTP）。
# - 資料庫：E2E_LAUNCH_PG（預設快速測試資料庫 postgresql://erpcrm:erpcrm@localhost:5437）上每次
#   `up` 建立兩個新的資料庫 erpcrm_e2e_launch_<時間>、erpcrm_e2e_launch_self_<時間>；已存在就拒絕。
#   本腳本不刪除任何資料庫，用完請自行移除。
# - 狀態目錄 E2E_LAUNCH_DIR（預設 ${TMPDIR:-/tmp}/erpcrm-launch-e2e）放金鑰、日誌、程序編號與
#   e2e.env；權限 700。`up` 時記下這份程式碼的目錄（root 檔），另一個 checkout（worktree）的
#   `up`、`down` 會拒絕，不會停掉或清掉別人的環境；`down` 完成後移除記錄。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"
DIR="${E2E_LAUNCH_DIR:-${TMPDIR:-/tmp}/erpcrm-launch-e2e}"
PG="${E2E_LAUNCH_PG:-postgresql://erpcrm:erpcrm@localhost:5437}"
COMPOSE=(docker compose -f "$ROOT/docker-compose.launch-e2e.yaml")

APP_PORT=18382
API_PORT=18383
SELF_APP_PORT=18384
SELF_API_PORT=18385
# 與 docker-compose.launch-e2e.yaml 的埠相同（要改時兩邊一起改）
MAILPIT_PORT=18325
SMTP_PORT=18326

die() {
  echo "錯誤：$*" >&2
  exit 1
}

# 只能用 e2e 自己的埠與資料庫伺服器（避開你平常使用的環境）
case "$PG" in
  *:5436* | *:5436/*) die "E2E_LAUNCH_PG 不能指向 5436（你平常使用的資料庫）" ;;
esac

pg_url() { # 資料庫名稱 → 連線字串
  printf '%s/%s' "${PG%/}" "$1"
}

pg_part() { # 從 E2E_LAUNCH_PG 取出主機、埠、帳號、密碼
  python3 - "$PG" "$1" <<'EOF'
import sys
from urllib.parse import unquote, urlsplit
u = urlsplit(sys.argv[1])
print({"host": u.hostname or "localhost", "port": u.port or 5432,
       "user": unquote(u.username or ""), "password": unquote(u.password or "")}[sys.argv[2]])
EOF
}

kv() { # kv 名稱 值：環境變數檔的一行（值加上 shell 引號，含空白或中文也能以 `.` 讀入）
  printf '%s=%q\n' "$1" "$2"
}

common_env() { # 兩個後端共用的環境變數（資料庫以外）
  kv DATABASE__HOST "$(pg_part host)"
  kv DATABASE__PORT "$(pg_part port)"
  kv DATABASE__USER "$(pg_part user)"
  kv DATABASE__PASSWORD "$(pg_part password)"
  kv APP__MODE production
  kv APP__SECRET_KEY "$(cat "$DIR/secret_key")"
  kv APP__PUBLIC_DEMO false
  kv APP__AUTO_SETUP false
  kv APP__ALLOWED_ORIGINS "[]"
}

write_envs() { # 雲端版與自架版後端的環境變數檔
  local operator="${1:-}"
  {
    common_env
    kv DATABASE__NAME "$(cat "$DIR/db_cloud")"
    kv APP__DEPLOYMENT cloud
    kv APP__PUBLIC_URL "http://localhost:$APP_PORT"
    kv APP__PLATFORM__ALLOWED_HOSTS "[\"127.0.0.1:$APP_PORT\"]"
    kv APP__BILLING__OPERATOR_COMPANY_ID "$operator"
    kv APP__BILLING__BANK_INSTRUCTIONS "e2e 測試銀行（代號 000）帳號 0000-0000-0000"
    kv APP__STORAGE_DIR "$DIR/storage-cloud"
    kv APP__LOG_DIR "$DIR/logs-cloud"
    kv MAIL__BACKEND smtp
    kv MAIL__HOST 127.0.0.1
    kv MAIL__PORT "$SMTP_PORT"
    kv MAIL__TLS none
    kv MAIL__USER ""
    kv MAIL__PASSWORD ""
    kv MAIL__SENDER "ERP-CRM e2e <noreply@erpcrm.localhost>"
  } >"$DIR/cloud.env"
  {
    common_env
    kv DATABASE__NAME "$(cat "$DIR/db_self")"
    kv APP__DEPLOYMENT self_hosted
    kv APP__PUBLIC_URL "http://localhost:$SELF_APP_PORT"
    kv APP__STORAGE_DIR "$DIR/storage-self"
    kv APP__LOG_DIR "$DIR/logs-self"
    kv MAIL__BACKEND disabled
    kv LICENSE_TEST_PUBLIC_KEYS "e2e-test:$(tr -d '\n' <"$DIR/license/e2e-test.pub")"
  } >"$DIR/self.env"
  chmod 600 "$DIR/cloud.env" "$DIR/self.env"
}

with_env() { # with_env cloud|self <命令…>：在後端目錄以那個環境執行
  local which="$1"
  shift
  [ -f "$DIR/$which.env" ] || die "還沒有 $which 的環境，請先執行 $0 up"
  (
    cd "$BACKEND"
    set -a
    # shellcheck disable=SC1090
    . "$DIR/$which.env"
    set +a
    "$@"
  )
}

owned_pid() { # owned_pid 名稱 程序編號：確認程序仍是本腳本啟動的那一個（命令列與工作目錄都對）
  local name="$1" pid="$2" pattern dir cmdline cwd
  case "$name" in
    backend-*) pattern="uvicorn main:app" dir="$BACKEND" ;;
    worker-*) pattern="src.worker" dir="$BACKEND" ;;
    frontend-*) pattern="vite preview" dir="$FRONTEND" ;;
    *) return 1 ;;
  esac
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  [ -r "/proc/$pid/cmdline" ] || return 1
  cmdline="$(tr '\0' ' ' <"/proc/$pid/cmdline")"
  cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
  [[ "$cmdline" == *"$pattern"* ]] && [ "$cwd" = "$dir" ]
}

stop_bg() {
  local name="$1" pid
  [ -f "$DIR/$name.pid" ] || return 0
  pid="$(cat "$DIR/$name.pid")"
  # 程序編號可能已被系統重複使用：不是本腳本啟動的程序就不送訊號。
  # 程序編號檔只在程序已結束（或內容不是程序編號）時移除；程序還在、但不是這份程式碼啟動的，
  # 保留檔案，讓啟動它的那一份還找得到
  if ! owned_pid "$name" "$pid"; then
    if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      rm -f "$DIR/$name.pid"
      echo "略過 $name（程序編號檔的內容不對，已移除）" >&2
    elif [ -e "/proc/$pid" ]; then
      echo "略過 $name（程序 $pid 不是本腳本啟動的，保留程序編號檔）" >&2
    else
      rm -f "$DIR/$name.pid"
      echo "略過 $name（程序 $pid 已結束）" >&2
    fi
    return 0
  fi
  rm -f "$DIR/$name.pid"
  # setsid 讓每個程序自成一個程序群組，連同子程序一起結束
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -KILL -- "-$pid" 2>/dev/null || true
}

# 狀態目錄記下啟動它的程式碼目錄（ROOT）：另一個 checkout（worktree）不能動到這套環境
claim_dir() { # up 開始時：狀態目錄沒有主人（或就是這份）才繼續，並記下 ROOT
  local owner=""
  [ -f "$DIR/root" ] && owner="$(cat "$DIR/root")"
  if [ -n "$owner" ] && [ "$owner" != "$ROOT" ]; then
    die "狀態目錄 $DIR 屬於另一份程式碼（$owner），請先在那裡執行 down，或另設 E2E_LAUNCH_DIR"
  fi
  printf '%s\n' "$ROOT" >"$DIR/root"
}

check_owner() { # down 之前：狀態目錄是別的 checkout 啟動的就拒絕（沒有記錄時照舊處理）
  local owner=""
  [ -f "$DIR/root" ] && owner="$(cat "$DIR/root")"
  if [ -n "$owner" ] && [ "$owner" != "$ROOT" ]; then
    die "這套 e2e 環境是 $owner 啟動的，請在那裡執行 down（或另設 E2E_LAUNCH_DIR）"
  fi
}

wait_http() { # wait_http 網址 說明
  for _ in $(seq 1 120); do
    if curl -fs -o /dev/null "$1"; then return 0; fi
    sleep 1
  done
  die "$2 沒有回應（$1），請看 $DIR 的日誌"
}

backend_up() { # backend_up cloud|self 埠
  local which="$1" port="$2"
  with_env "$which" true
  (
    cd "$BACKEND"
    set -a
    # shellcheck disable=SC1090
    . "$DIR/$which.env"
    set +a
    # vite preview 會原樣轉送 X-Forwarded-For；不信任它（用戶端就是 127.0.0.1）
    setsid uv run uvicorn main:app --host 127.0.0.1 --port "$port" --no-proxy-headers --no-access-log \
      >"$DIR/backend-$which.log" 2>&1 &
    echo $! >"$DIR/backend-$which.pid"
    setsid uv run python -m src.worker >"$DIR/worker-$which.log" 2>&1 &
    echo $! >"$DIR/worker-$which.pid"
  )
  wait_http "http://127.0.0.1:$port/api/health" "$which 後端"
}

frontend_up() { # frontend_up 名稱 前端埠 後端埠
  local name="$1" port="$2" api="$3"
  (
    cd "$FRONTEND"
    E2E_PREVIEW_BACKEND="http://127.0.0.1:$api" setsid npx vite preview --config e2e/vite.preview.config.ts \
      --port "$port" >"$DIR/frontend-$name.log" 2>&1 &
    echo $! >"$DIR/frontend-$name.pid"
  )
  wait_http "http://127.0.0.1:$port/" "$name 前端"
}

valid_tax_id() { # 依財政部規則產生一個檢查碼正確的統一編號（7 的特例不用）
  python3 - <<'EOF'
import random
w = [1, 2, 1, 2, 1, 2, 4, 1]
while True:
    d = [random.randint(0, 9) for _ in range(8)]
    if d[6] == 7:
        continue
    s = sum((x * y) // 10 + (x * y) % 10 for x, y in zip(d, w))
    if s % 5 == 0:
        print("".join(map(str, d)))
        break
EOF
}

cmd_up() {
  for port in $APP_PORT $API_PORT $SELF_APP_PORT $SELF_API_PORT $MAILPIT_PORT $SMTP_PORT; do
    if ss -ltn "sport = :$port" | grep -q LISTEN; then die "連接埠 $port 已被使用（先執行 $0 down？）"; fi
  done
  mkdir -p "$DIR"
  chmod 700 "$DIR"
  # 狀態目錄屬於另一個 checkout 時不開始（這裡失敗也不清理：那是另一套環境）
  claim_dir
  # 埠都空著才開始（上面失敗時不清理：可能是另一套正在使用的 e2e 環境）
  # 中途失敗：停掉已啟動的程序與 Mailpit、移除本腳本建立的標記檔（資料庫保留）
  trap 'rc=$?; if [ "$rc" -ne 0 ]; then echo "啟動失敗，清理已啟動的部分…" >&2; cmd_down || true; fi' EXIT
  [ -f "$DIR/secret_key" ] || (umask 077 && python3 -c 'import secrets; print(secrets.token_urlsafe(48))' >"$DIR/secret_key")
  local stamp
  stamp="$(date +%Y%m%d%H%M%S)"
  echo "erpcrm_e2e_launch_$stamp" >"$DIR/db_cloud"
  echo "erpcrm_e2e_launch_self_$stamp" >"$DIR/db_self"
  for db in "$(cat "$DIR/db_cloud")" "$(cat "$DIR/db_self")"; do
    if psql "$(pg_url postgres)" -tAc "SELECT 1 FROM pg_database WHERE datname = '$db'" | grep -q 1; then
      die "資料庫 $db 已存在"
    fi
    psql "$(pg_url postgres)" -qc "CREATE DATABASE $db"
    (cd "$BACKEND" && goose -dir migrations postgres "$(pg_url "$db")" up >"$DIR/migrate-$db.log" 2>&1) ||
      die "migration 失敗，請看 $DIR/migrate-$db.log"
  done

  # 自架版的測試授權金鑰（只在這個狀態目錄；後端以 .dev-image 標記讀 LICENSE_TEST_PUBLIC_KEYS）
  if [ ! -f "$DIR/license/e2e-test.pub" ]; then
    (cd "$BACKEND" && uv run python ../scripts/license/gen_keypair.py --key-id e2e-test --out-dir "$DIR/license" >/dev/null)
  fi
  # 標記檔只在本腳本建立時才由 down 移除（你自己放的標記檔不動）
  if [ ! -e "$BACKEND/.dev-image" ]; then
    touch "$BACKEND/.dev-image"
    touch "$DIR/dev_image_created"
  fi
  write_envs ""

  "${COMPOSE[@]}" up -d
  wait_http "http://127.0.0.1:$MAILPIT_PORT/api/v1/info" "Mailpit"

  # 營運公司：先以沒有營運公司的設定寫入模式標記並建立，再帶著它的 id 啟動後端
  local password="e2e-營運公司-密碼-長度足夠"
  backend_up cloud $API_PORT
  stop_bg backend-cloud
  stop_bg worker-cloud
  local operator
  local operator_email="operator-$stamp@e2e.erpcrm.localhost"
  operator="$(printf '%s\n' "$password" | with_env cloud uv run python -m tests.launch.e2e_tool operator-company \
    --email "$operator_email" --name 營運公司 --company "星軌營運公司 $stamp" --tax-id "$(valid_tax_id)" | tail -1)"
  write_envs "$operator"
  backend_up cloud $API_PORT

  # 自架版：老闆帳號與公司、簽好的授權檔
  backend_up self $SELF_API_PORT
  local self_tax self_email="owner-$stamp@e2e-self.erpcrm.localhost" self_password="e2e-自架版-密碼-長度足夠"
  self_tax="$(valid_tax_id)"
  printf '%s\n' "$self_password" | with_env self uv run python -m src.cli create-owner \
    --email "$self_email" --name 自架老闆 --company "自架測試公司 $stamp" --tax-id "$self_tax" >/dev/null
  (cd "$BACKEND" && uv run python ../scripts/license/issue_license.py --private-key "$DIR/license/e2e-test.key" \
    --key-id e2e-test --licensee-name "自架測試公司 $stamp" --tax-id "$self_tax" --plan 標準方案 --seats 10 \
    --modules inventory,purchasing,sales,retail,crm,accounting --expires "$(date -d '+1 year' +%F)") >"$DIR/license.txt"

  (cd "$FRONTEND" && npm run build >"$DIR/frontend-build.log" 2>&1) || die "前端建置失敗，請看 $DIR/frontend-build.log"
  frontend_up cloud $APP_PORT $API_PORT
  frontend_up self $SELF_APP_PORT $SELF_API_PORT

  local self_q
  self_q="$(printf '%q' "$ROOT/scripts/e2e_launch.sh")"
  cat >"$DIR/e2e.env" <<EOF
export E2E_PROD_BASE_URL=http://localhost:$APP_PORT
export E2E_PLATFORM_BASE_URL=http://127.0.0.1:$APP_PORT
export E2E_MAILPIT_URL=http://127.0.0.1:$MAILPIT_PORT
export E2E_PROD_CLI="$self_q cli prod"
export E2E_PROD_TOOL="$self_q tool"
export E2E_OPERATOR_EMAIL=$operator_email
export E2E_OPERATOR_PASSWORD=$(printf '%q' "$password")
export E2E_SELF_BASE_URL=http://localhost:$SELF_APP_PORT
export E2E_SELF_OWNER_EMAIL=$self_email
export E2E_SELF_OWNER_PASSWORD=$self_password
export E2E_SELF_LICENSE_FILE=$DIR/license.txt
export E2E_LAUNCH_DIR=$DIR
EOF
  chmod 600 "$DIR/e2e.env"
  trap - EXIT
  echo "e2e 環境已啟動。執行端對端測試前：. $DIR/e2e.env"
}

cmd_down() {
  check_owner
  for name in frontend-cloud frontend-self backend-cloud worker-cloud backend-self worker-self; do
    stop_bg "$name"
  done
  "${COMPOSE[@]}" down || true
  if [ -f "$DIR/dev_image_created" ]; then
    rm -f "$BACKEND/.dev-image" "$DIR/dev_image_created"
  fi
  # 還有程序編號檔（程序還在、但不是本腳本啟動的）時保留主人記錄
  if ! compgen -G "$DIR/*.pid" >/dev/null; then rm -f "$DIR/root"; fi
  echo "已停止。資料庫 $(cat "$DIR/db_cloud" 2>/dev/null || echo '-')、$(cat "$DIR/db_self" 2>/dev/null || echo '-') 保留，用完請自行移除。"
}

case "${1:-}" in
  up) cmd_up ;;
  down) cmd_down ;;
  cli)
    which="${2:-}"
    shift 2 || die "用法：$0 cli prod|self <參數…>"
    case "$which" in
      prod) with_env cloud uv run python -m src.cli "$@" ;;
      self) with_env self uv run python -m src.cli "$@" ;;
      *) die "用法：$0 cli prod|self <參數…>" ;;
    esac
    ;;
  tool)
    shift
    with_env cloud uv run python -m tests.launch.e2e_tool "$@"
    ;;
  *) die "用法：$0 up|down|cli prod|self …|tool …" ;;
esac
