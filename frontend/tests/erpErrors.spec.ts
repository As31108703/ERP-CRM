import { describe, expect, it } from "vitest";
import { ApiError } from "../src/api/client";
import { erpErrorMessage, GENERIC_ERROR, UNEXPECTED_ERROR } from "../src/modules/shared/production/errors";

describe("erpErrorMessage", () => {
  it("keeps the backend message and adds the wait time", () => {
    const err = new ApiError(429, "rate_limit", "操作太頻繁（後端訊息）", 3000);
    expect(erpErrorMessage(err)).toBe("操作太頻繁（後端訊息）（約 3 秒後再試）");
  });

  it("shows only the backend message without retry information", () => {
    expect(erpErrorMessage(new ApiError(409, "tax_id_invalid", "後端訊息"))).toBe("後端訊息");
  });

  it("does not repeat the wait time the backend already wrote", () => {
    const err = new ApiError(429, "rate_limit", "操作太頻繁，請等 3 秒後再試。", 3000);
    expect(erpErrorMessage(err)).toBe("操作太頻繁，請等 3 秒後再試。");
  });

  it("uses one generic sentence when the backend message is empty", () => {
    // 不依錯誤碼查前端的訊息表（例如 tax_id_invalid）
    expect(erpErrorMessage(new ApiError(422, "tax_id_invalid", ""))).toBe(GENERIC_ERROR);
    expect(erpErrorMessage(new ApiError(429, "rate_limit", "", 2000))).toBe(`${GENERIC_ERROR}（約 2 秒後再試）`);
    expect(erpErrorMessage(new Error("x"))).toBe(UNEXPECTED_ERROR);
  });
});
