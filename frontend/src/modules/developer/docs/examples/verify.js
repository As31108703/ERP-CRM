// 驗證 ERP webhook 簽章（Node.js 18 以上，只用內建的 node:crypto）。
//
// Erp-Signature 標頭的格式是 `t=<unix 秒>,v1=<hex>[,v1=<hex>]`；
// v1 = HMAC-SHA256(密鑰, `${t}.${原始本文}`) 的十六進位小寫。
// 輪換密鑰後 24 小時內會有兩個 v1，任一個對就算通過。
// 請用「收到的原始本文」驗證，不要先 JSON.parse 再 JSON.stringify（順序與空白會變）。
import { createHmac, timingSafeEqual } from "node:crypto";

/**
 * @param {string} header Erp-Signature 標頭
 * @param {string} secret webhook 密鑰（whsec_ 開頭）
 * @param {string} rawBody 收到的原始本文（UTF-8 字串）
 * @param {number} nowSeconds 現在的 unix 秒，例如 Math.floor(Date.now() / 1000)
 * @param {number} [toleranceSeconds=300] 允許的時間差（秒），預設 5 分鐘
 * @returns {boolean}
 */
export function verifyErpSignature(header, secret, rawBody, nowSeconds, toleranceSeconds = 300) {
  let t = null;
  const signatures = [];
  for (const part of String(header).split(",")) {
    const i = part.indexOf("=");
    if (i < 0) continue;
    const key = part.slice(0, i).trim();
    const value = part.slice(i + 1).trim();
    if (key === "t" && /^\d+$/.test(value)) t = Number(value);
    else if (key === "v1" && /^[0-9a-f]{64}$/.test(value)) signatures.push(Buffer.from(value, "hex"));
  }
  if (t === null || signatures.length === 0) return false;
  // 拒絕與現在相差超過 5 分鐘的請求（防重放）
  if (Math.abs(nowSeconds - t) > toleranceSeconds) return false;
  const expected = createHmac("sha256", secret).update(`${t}.`, "utf8").update(rawBody, "utf8").digest();
  // 常數時間比較；每個 v1 都比過，不提早結束
  let ok = false;
  for (const sig of signatures) {
    if (sig.length === expected.length && timingSafeEqual(sig, expected)) ok = true;
  }
  return ok;
}

// 用法（Express）：
//   app.post("/erp-webhook", express.raw({ type: "application/json" }), (req, res) => {
//     const raw = req.body.toString("utf8");
//     const ok = verifyErpSignature(req.get("Erp-Signature") ?? "", process.env.ERP_WEBHOOK_SECRET, raw, Math.floor(Date.now() / 1000));
//     if (!ok) return res.status(400).end();
//     // 以 Erp-Event-Id 去重；以 data.order.version 丟棄較舊的事件
//     res.status(200).end();
//   });
