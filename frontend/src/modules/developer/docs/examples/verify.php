<?php
// 驗證 ERP webhook 簽章（PHP 7.4 以上，只用內建函式）。
//
// Erp-Signature 標頭的格式是 `t=<unix 秒>,v1=<hex>[,v1=<hex>]`；
// v1 = HMAC-SHA256(密鑰, "{t}.{原始本文}") 的十六進位小寫。
// 輪換密鑰後 24 小時內會有兩個 v1，任一個對就算通過。
// 請用 file_get_contents('php://input') 取得原始本文，不要用 json_decode 後再 json_encode。
//
// 用法：
//   $ok = verify_erp_signature($_SERVER['HTTP_ERP_SIGNATURE'] ?? '', getenv('ERP_WEBHOOK_SECRET'), file_get_contents('php://input'), time());
//   if (!$ok) { http_response_code(400); exit; }
//   // 以 Erp-Event-Id 去重；以 data.order.version 丟棄較舊的事件
//   http_response_code(200);

function verify_erp_signature(string $header, string $secret, string $rawBody, int $now, int $tolerance = 300): bool
{
    $t = null;
    $signatures = [];
    foreach (explode(',', $header) as $part) {
        $pair = explode('=', $part, 2);
        if (count($pair) !== 2) {
            continue;
        }
        $key = trim($pair[0]);
        $value = trim($pair[1]);
        if ($key === 't' && ctype_digit($value)) {
            $t = (int) $value;
        } elseif ($key === 'v1' && preg_match('/^[0-9a-f]{64}$/', $value) === 1) {
            $signatures[] = $value;
        }
    }
    if ($t === null || count($signatures) === 0) {
        return false;
    }
    // 拒絕與現在相差超過 5 分鐘的請求（防重放）
    if (abs($now - $t) > $tolerance) {
        return false;
    }
    $expected = hash_hmac('sha256', $t . '.' . $rawBody, $secret);
    // 常數時間比較；每個 v1 都比過，不提早結束
    $ok = false;
    foreach ($signatures as $sig) {
        if (hash_equals($expected, $sig)) {
            $ok = true;
        }
    }
    return $ok;
}
