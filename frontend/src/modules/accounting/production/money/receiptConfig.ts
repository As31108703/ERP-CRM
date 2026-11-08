import type { CashDocConfig } from "./moneyApi";
import { MONEY_API } from "./moneyApi";

/** 收款單（`acc_receipt`）：收客戶的錢，抵還沒收的出貨。 */
export const RECEIPT_CFG: CashDocConfig = {
  base: MONEY_API.receipts,
  kind: "acc_receipt",
  path: "/erp/money/receipts",
  code: "RC",
  title: "收款",
  lead: "選客戶、填收到多少，系統會從最舊的一筆開始自動勾選；勾選的單據就算收到錢了。",
  side: "receivable",
  partyKinds: [{ value: "customer", label: "客戶" }],
  partyLabel: "客戶",
  amountLabel: "收到的金額（元）",
  feeLabel: "對方少匯的匯費（元）",
  feeCounts: true,
  allocTitle: "這次收的錢抵哪幾筆",
  excessText: (n) => `多收的 ${n} 元會記為預收，下次出貨時可以抵`,
  testid: "receipt",
};

/** 付款單（`acc_payment`）：付供應商（或沒有指定對象）的錢，抵還沒付的進貨或費用。 */
export const PAYMENT_CFG: CashDocConfig = {
  base: MONEY_API.payments,
  kind: "acc_payment",
  path: "/erp/money/payments",
  code: "PM",
  title: "付款",
  lead: "選供應商、填付了多少，系統會從最舊的一筆開始自動勾選；勾選的單據就算付清了。",
  side: "payable",
  partyKinds: [
    { value: "supplier", label: "供應商" },
    { value: "none", label: "其他（沒有指定對象）" },
  ],
  partyLabel: "付給誰",
  amountLabel: "付出的金額（元）",
  feeLabel: "我們付的匯費（元）",
  feeCounts: false,
  allocTitle: "這次付的錢抵哪幾筆",
  excessText: (n) => `多付的 ${n} 元會記為預付，下次進貨時可以抵`,
  testid: "payment",
};
