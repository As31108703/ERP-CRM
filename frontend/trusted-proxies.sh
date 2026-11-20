#!/bin/sh
# 依環境變數 TRUSTED_PROXIES 產生 nginx 的「可信任的前一層代理」設定（子專案 6 Task 16）。
#
# nginx 映像啟動時執行 /docker-entrypoint.d/ 裡的腳本，這支在 nginx 啟動前寫出
# /etc/nginx/trusted_proxies.conf（default.conf 在 http 區塊開頭 include 它）：
#
# - TRUSTED_PROXIES：前面那一層反向代理（例如同一台主機上的 Caddy、雲端的負載平衡器）連進來的
#   IP 或網段，以逗號或空白分隔。預設空白＝不信任任何一層，只認連線來源。
# - 連線來源在清單內時，nginx 以 X-Forwarded-For 由右往左第一個不在清單內的位址當作用戶端
#   （realip 模組），並接受它送來的 X-Forwarded-Proto／X-Forwarded-Host（`$from_trusted_proxy`）；
#   不在清單內時這些標頭一律不採用，避免任何人偽造來源 IP 或網址。
# - 後端（uvicorn --forwarded-allow-ips）只信任這個 nginx 一層，收到的 X-Forwarded-For 最右邊
#   就是 nginx 判斷出的用戶端。
#
# 只接受 IPv4／IPv6 位址或網段；不接受 `*`、`0.0.0.0/0`、`::/0` 這類「全部信任」的寫法，
# 格式不對時結束碼 1（nginx 不啟動），訊息只列出不合格的那一項。

set -eu

out="${TRUSTED_PROXIES_CONF:-/etc/nginx/trusted_proxies.conf}"
list=$(printf '%s' "${TRUSTED_PROXIES:-}" | tr ',;' '  ')

for entry in $list; do
    case "$entry" in
        *[!0-9A-Fa-f:./]* | */ | /* | */*/* | */0)
            echo "TRUSTED_PROXIES 只能列 IP 位址或網段（不能信任全部位址）：$entry" >&2
            exit 1
            ;;
    esac
    case "$entry" in
        *[0-9A-Fa-f]*) ;;
        *)
            echo "TRUSTED_PROXIES 只能列 IP 位址或網段：$entry" >&2
            exit 1
            ;;
    esac
done

tmp="$out.tmp"
{
    echo "# 由 trusted-proxies.sh 依 TRUSTED_PROXIES 產生，請勿手動修改"
    echo "real_ip_header X-Forwarded-For;"
    echo "real_ip_recursive on;"
    for entry in $list; do
        echo "set_real_ip_from $entry;"
    done
    echo "geo \$realip_remote_addr \$from_trusted_proxy {"
    echo "    default 0;"
    for entry in $list; do
        echo "    $entry 1;"
    done
    echo "}"
} > "$tmp"
mv "$tmp" "$out"
