#!/bin/sh

set -e

# 雲端版：啟動時直接套用資料庫更新（migrate.sh up）。
# 自架版（APP__DEPLOYMENT=self_hosted）：不自動套用。有尚未套用的 migration 時拒絕啟動，
# 請維運人員執行升級命令（先備份、確認備份可讀，再套用並驗證，src/modules/ops/upgrade.py）。
# 只有升級命令本身（python -m src.cli upgrade …）、唯讀的資料驗證（verify）與診斷包（diagnose），
# 以及不連資料庫的備份解密（backup decrypt，用備份還原時需要）不受限制；其他命令（建立帳號、
# 背景工作、備份與還原演練…）都要等資料庫更新完成。
if [ "${APP__DEPLOYMENT:-cloud}" = "self_hosted" ]; then
    if [ "$1" = "python" ] && [ "$2" = "-m" ] && [ "$3" = "src.cli" ]; then
        case "${4:-}" in
            upgrade | verify | diagnose) exec "$@" ;;
            backup)
                if [ "${5:-}" = "decrypt" ]; then
                    exec "$@"
                fi
                ;;
        esac
    fi
    # goose status 把每個 migration 列成「Applied At」或「Pending」；連不上資料庫、密碼錯誤等
    # 錯誤時印出 goose 的訊息再結束（驅動程式的錯誤訊息不含密碼）。連線逾時 10 秒，連不上時
    # 不會一直卡住
    export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"
    if ! status=$(./scripts/migrate.sh status 2>&1); then
        printf '%s\n' "$status" >&2
        echo "無法讀取資料庫更新狀態，請確認資料庫已啟動且 DATABASE__* 設定正確" >&2
        exit 1
    fi
    if printf '%s\n' "$status" | grep -q -- "Pending"; then
        echo "有尚未套用的資料庫更新，請先執行：docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli upgrade"
        exit 1
    fi
else
    ./scripts/migrate.sh up
fi

exec "$@"
