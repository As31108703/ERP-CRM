import { describe, expect, it } from "vitest";
import { ApiError } from "../src/api/client";
import { erpErrorMessage } from "../src/modules/shared/production/errors";

describe("erpErrorMessage", () => {
  it("keeps the backend message and adds the wait time", () => {
    const err = new ApiError(429, "rate_limit", "操作太頻繁（後端訊息）", 3000);
    expect(erpErrorMessage(err)).toBe("操作太頻繁（後端訊息）（約 3 秒後再試）");
  });

  it("shows only the backend message without retry information", () => {
    expect(erpErrorMessage(new ApiError(409, "tax_id_invalid", "後端訊息"))).toBe("後端訊息");
  });
});
