// verify.js 的型別（給前端的測試與型別檢查用；文件頁顯示的是 verify.js 原文）。
export function verifyErpSignature(header: string, secret: string, rawBody: string, nowSeconds: number, toleranceSeconds?: number): boolean;
