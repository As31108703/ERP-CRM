"""自架版的限制來源登記：`limits.register_source("self_hosted", …)` 與 `/api/v1/limits` 的說明
（preflight R-8、R-42）。

匯入時登記（`bootstrap.load()` 匯入所有模組）。自架版不登記方案查詢：雲端版的方案名稱不會出現在
自架版的 `plan_module` 訊息（`limits` 依部署取查詢，自架版的訊息改說授權）。
"""

from src.modules.license import state
from src.platform import limits


def install() -> None:
    limits.register_source("self_hosted", state.limits_for)
    limits.register_describer("self_hosted", state.describe)


install()
