#!/bin/sh

set -e

# 雲端版：啟動時直接套用資料庫更新（migrate.sh up）。
# 自架版（APP__DEPLOYMENT=self_hosted）：不自動套用。有尚未套用的 migration 時拒絕啟動，
# 請維運人員執行升級命令（先備份、確認備份可讀，再套用並驗證，src/modules/ops/upgrade.py）。
# 命令列工具（python -m src.cli …，包括 upgrade 本身）不受限制。
if [ "${APP__DEPLOYMENT:-cloud}" = "self_hosted" ]; then
    if [ "$1" = "python" ] && [ "$2" = "-m" ] && [ "$3" = "src.cli" ]; then
        exec "$@"
    fi
    # goose status 把每個 migration 列成「Applied At」或「Pending」
    status=$(./scripts/migrate.sh status 2>&1)
    if printf '%s\n' "$status" | grep -q -- "Pending"; then
        echo "有尚未套用的資料庫更新，請先執行：docker compose -f docker-compose.selfhosted.yaml run --rm backend-self python -m src.cli upgrade"
        exit 1
    fi
else
    ./scripts/migrate.sh up
fi

exec "$@"
