import { describe, expect, it } from "vitest";

import { formatCents, formatTwd } from "../src/lib/twd";

// 數值與後端 backend/tests/test_twd_tax.py 的 format_twd 相同，結果必須一致
describe("formatTwd", () => {
  it("以元顯示並加千分位", () => {
    expect(formatTwd(1234567)).toBe("NT$ 1,234,567");
    expect(formatTwd(1234)).toBe("NT$ 1,234");
    expect(formatTwd(0)).toBe("NT$ 0");
  });

  it("負數前面加負號", () => {
    expect(formatTwd(-1234)).toBe("-NT$ 1,234");
    expect(formatTwd(-1234567)).toBe("-NT$ 1,234,567");
    expect(formatTwd(-1)).toBe("-NT$ 1");
  });
});

describe("formatCents", () => {
  it("以分為單位、顯示到兩位小數", () => {
    expect(formatCents(1250)).toBe("NT$ 12.50");
    expect(formatCents(123456789)).toBe("NT$ 1,234,567.89");
    expect(formatCents(5)).toBe("NT$ 0.05");
    expect(formatCents(0)).toBe("NT$ 0.00");
  });

  it("負數前面加負號", () => {
    expect(formatCents(-1250)).toBe("-NT$ 12.50");
    expect(formatCents(-5)).toBe("-NT$ 0.05");
    expect(formatCents(-123456789)).toBe("-NT$ 1,234,567.89");
  });
});

describe("非安全整數直接拒絕，不默默顯示成 0", () => {
  it.each([Number.NaN, 12.5, 2 ** 53])("formatTwd(%s) 丟出 RangeError", (n) => {
    expect(() => formatTwd(n)).toThrow(RangeError);
  });

  it.each([Number.NaN, 12.5, 2 ** 53])("formatCents(%s) 丟出 RangeError", (n) => {
    expect(() => formatCents(n)).toThrow(RangeError);
  });
});
