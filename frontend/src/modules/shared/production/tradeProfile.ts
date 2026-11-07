import type { TradeProfile } from "../../../api/types";

/** 客戶與供應商共用的「交易資料」表單值與送出內容。 */
export interface ProfileForm {
  code: string;
  tax_id: string;
  invoice_title: string;
  billing_address: string;
  shipping_address: string;
  payment_terms: "cash" | "monthly";
  terms_days: string;
  price_includes_tax: boolean;
  banks: { bank_code: string; account_no: string }[];
}

export function emptyProfileForm(): ProfileForm {
  return { code: "", tax_id: "", invoice_title: "", billing_address: "", shipping_address: "", payment_terms: "cash", terms_days: "0", price_includes_tax: true, banks: [] };
}

export function profileToForm(p: TradeProfile | null): ProfileForm {
  if (!p) return emptyProfileForm();
  return {
    code: p.code,
    tax_id: p.tax_id ?? "",
    invoice_title: p.invoice_title ?? "",
    billing_address: p.billing_address ?? "",
    shipping_address: p.shipping_address ?? "",
    payment_terms: p.payment_terms,
    terms_days: String(p.terms_days),
    price_includes_tax: p.price_includes_tax,
    banks: p.bank_accounts.map((b) => ({ ...b })),
  };
}

/** 回傳 PATCH／POST 的 profile 內容；格式不對時回傳白話說明。`banks`：是否包含銀行帳號。 */
export function profileBody(f: ProfileForm, opts: { banks: boolean; code: boolean }): Record<string, unknown> | string {
  const days = f.payment_terms === "monthly" ? f.terms_days.trim() : "0";
  if (!/^\d{1,3}$/.test(days) || Number(days) > 180) return "帳期天數請填 0 到 180 的整數。";
  const text = (s: string) => s.trim() || null;
  const body: Record<string, unknown> = {
    tax_id: text(f.tax_id),
    invoice_title: text(f.invoice_title),
    billing_address: text(f.billing_address),
    shipping_address: text(f.shipping_address),
    payment_terms: f.payment_terms,
    terms_days: Number(days),
    price_includes_tax: f.price_includes_tax,
  };
  if (opts.code && f.code.trim()) body.code = f.code.trim();
  if (opts.banks) {
    const rows = f.banks.filter((b) => b.bank_code.trim() || b.account_no.trim());
    body.bank_accounts = rows.map((b) => ({ bank_code: b.bank_code.trim(), account_no: b.account_no.trim() }));
  }
  return body;
}
