"""雲端版的限制來源登記：`limits.register_source("cloud", …)`、方案查詢與
`/api/v1/limits` 的說明。

匯入時登記（`bootstrap.load()` 匯入所有模組）；沒有啟用訂閱（preflight R-6）時來源回 None，
管線沿用地基的設定值。
"""

from src.modules.billing import plans, subscription
from src.platform import limits


def install() -> None:
    limits.register_source("cloud", subscription.limits_for)
    limits.register_plan_lookup(plans.plan_for_module, "cloud")
    limits.register_describer("cloud", subscription.describe)


install()
