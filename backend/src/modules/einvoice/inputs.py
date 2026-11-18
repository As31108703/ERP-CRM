"""電子發票兩支路由（`router`、`settings_router`）與設定命令共用的輸入檢查（SP4 最終審查 M-4，
原本各寫一份、正規化方式不同）。

- `require_company(ctx)`：目前的公司（工作區）而且啟用了 einvoice 模組，否則 403 `module_disabled`。
- `reason_text(value)`：使用者填的原因：連續空白收成一格、去掉頭尾空白；空白或超過 `REASON_MAX`
  字 422 `reason_required`。
"""

import uuid

from src.core.problem import Problem, ensure
from src.platform.context import CommandContext

MODULE = "einvoice"
REASON_MAX = 200


def require_company(ctx: CommandContext) -> uuid.UUID:
    company = ctx.require_workspace()
    ensure(MODULE in company.modules, 403, "module_disabled", "模組未啟用")
    return company.id


def reason_text(value: object) -> str:
    reason = " ".join(value.split()) if isinstance(value, str) else ""
    if not reason or len(reason) > REASON_MAX:
        raise Problem(422, "reason_required", f"請填寫原因（{REASON_MAX} 字以內）")
    return reason
