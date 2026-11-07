"""命令執行後的整體一致性檢查：依 SPEC_ORDER 執行各模組註冊的 invariants，
再依 FINAL_ORDER 執行最終檢查（跨模組預留量、工作區大小）。"""

from src.platform import registry
from src.platform.context import CommandContext

# 正式模式略過的最終檢查：工作區大小（模擬工作區 100 萬字元的上限）
PRODUCTION_SKIPPED_FINALS = ("workspace_limit",)


def check_all(ctx: CommandContext) -> None:
    """沒有工作區時不檢查；任一檢查拋出 Problem 時，由命令管線整筆回滾。"""
    if ctx.workspace is None:
        return
    # 讓檢查查詢看得到 handler 尚未寫出的變更
    ctx.db.flush()
    workspace_id = str(ctx.workspace.id)
    production = ctx.mode == "production"
    enabled = set(ctx.workspace.modules)
    for spec in registry.all_specs(ctx.mode):
        # 正式模式的公司只啟用 production_ready 的模組，其他模組沒有資料也沒有種子
        # （例如系統錢包），只檢查已啟用的模組
        if production and spec.name not in enabled:
            continue
        for check in spec.invariants:
            check(ctx.db, workspace_id)
    # 正式模式沒有工作區大小上限；集合筆數上限由 records.record_limit 依模式決定
    exclude = PRODUCTION_SKIPPED_FINALS if production else ()
    for check in registry.final_invariants(exclude):
        check(ctx.db, workspace_id)
