#!/usr/bin/env bash
# 快速開始：沙盒 → 第一張訂單 → 收 webhook → 換正式金鑰。
#
# 先在模擬環境建立工作區，到「開發者」頁建立一把 erp_test_ 開頭的金鑰，然後設定：
#   export ERP_BASE="<模擬環境的網址，例如 http://localhost:5173>"
#   export ERP_API_KEY="erp_test_..."
# 換成正式環境時，只要把 ERP_BASE 換成正式網址、ERP_API_KEY 換成 erp_live_ 開頭的金鑰，其他完全相同。
set -euo pipefail
API="$ERP_BASE/api/open/v1"

# 1. 查商品編號（訂單的品項以商品編號 code 指定）
curl -sS "$API/products" -H "Authorization: Bearer $ERP_API_KEY"

# 2. 建立第一張訂單。external_order_id 是官網自己的訂單編號（權威鍵，1–64 個可見 ASCII 字元）；
#    寫入請求一定要帶 Idempotency-Key，網路逾時重送時用同一把，就不會重複建立。
#    lines[].code 換成第 1 步查到的商品編號（下面的 A001 只是範例）；quantity 用整數或
#    十進位字串（例如 "1.5"），不要用浮點數。
#    金額單位：unit_price_cents 是「分」，amounts 是「元」；品項小計 + 運費 - 折扣 = 訂單總額。
#    payment.status 只能是 paid（已收款）或 cod（貨到付款、超商取貨付款）。
#    buyer 可以省略；超商取貨用 "fulfillment": { "kind": "seller_cvs" }，收件人改填
#    "cvs": { "brand": "7-11", "store_id": "123456", "store_name": "測試門市" }，不填 address。
curl -sS -X POST "$API/orders" \
  -H "Authorization: Bearer $ERP_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-W1001-1" \
  -d '{
    "external_order_id": "W1001",
    "placed_at": "2026-11-18T10:00:00+08:00",
    "payment": { "status": "paid", "paid_at": "2026-11-18T10:01:00+08:00", "method_note": "信用卡" },
    "buyer": { "name": "測試買家", "phone": "0912345678", "email": "buyer@example.com" },
    "recipient": { "name": "測試收件人", "phone": "0912345678", "address": "臺北市中正區測試路 1 號" },
    "fulfillment": { "kind": "seller_home" },
    "lines": [ { "code": "A001", "quantity": 2, "unit_price_cents": 15000 } ],
    "amounts": { "items_total": 300, "shipping_fee_buyer": 60, "order_total": 360 }
  }'

# 3. 查訂單（出貨、物流單號、發票號碼與 version）
curl -sS "$API/orders/W1001" -H "Authorization: Bearer $ERP_API_KEY"

# 4. 沙盒限定：不必等真的出貨，模擬出貨（之後還可以 delivered、returned、invoice_issued），
#    設定好的 webhook 端點會收到 order.shipped
curl -sS -X POST "$API/sandbox/orders/W1001/simulate" \
  -H "Authorization: Bearer $ERP_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: simulate-W1001-shipped" \
  -d '{ "event": "shipped" }'

# 5. 漏收 webhook 時補查事件（與 webhook 內容相同，最近 30 天）
curl -sS "$API/events?since=2026-11-18T00:00:00%2B08:00" -H "Authorization: Bearer $ERP_API_KEY"

# 6. 在命令列驗證 webhook 簽章（openssl）：
#    把收到的原始本文存成 body.json，Erp-Signature 標頭裡的 t 與 v1 填進來。
#    算出來的值等於任一個 v1，而且 t 與現在相差不超過 5 分鐘，才算通過。
#    僅供命令列手動除錯：這裡的比較不是常數時間，密鑰也會出現在程序清單（ps）裡；
#    伺服器端請用 PHP／Node.js／Python 的函式（常數時間比較）。
verify_signature() {
  local t="$1" v1="$2" body_file="$3"
  local expected
  expected=$( { printf '%s.' "$t"; cat "$body_file"; } | openssl dgst -sha256 -hmac "$ERP_WEBHOOK_SECRET" -r | cut -d' ' -f1)
  local now
  now=$(date +%s)
  if [ "$expected" = "$v1" ] && [ $((now - t)) -le 300 ] && [ $((t - now)) -le 300 ]; then
    echo "簽章正確"
  else
    echo "簽章不符或已逾時" >&2
    return 1
  fi
}
# 用法：ERP_WEBHOOK_SECRET=whsec_... verify_signature 1793679776 <v1 的值> body.json
