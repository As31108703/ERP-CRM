"""建立公司之後啟用模組（SP6 使用者決定 (c)）。

建立公司時，模組由產業範本決定（`catalog.templates.resolve_modules`）；之後老闆可以在「公司資料」
再啟用其他模組。清單、名稱、說明、相依與方案限制都沿用既有的來源，不另外維護：

- 可以啟用的模組：`registry.production_ready_modules()`（正式版開放的模組，依 `PRODUCTION_MODULES`
  的順序）；名稱與說明是各模組 `ModuleSpec.label`、`description`；
- 相依：`registry.PRODUCTION_MODULE_DEPENDENCIES`（與建立公司相同）；
- 方案或授權：`limits.for_company(ctx).modules`（雲端是方案、自架是授權檔；沒有來源時全部開放），
  不含時的訊息與管線的 403 `plan_module` 相同；
- 模組自己的處理：`company.hooks.register_enable(module, EnableSpec)`（例如會計補上設定與科目表、
  從開帳日起補傳票；電子發票補上設定）。

`catalog(ctx)` → `GET /api/v1/company/modules`（`company:read`）：
`{items: [{key, label, description, enabled, status_label, can_enable, reason, notice, confirm,
next}]}`。
- `can_enable`：還沒啟用、相依的模組都已啟用、方案開放，而且目前的人有 `company:manage`；
- `reason`：不能啟用的原因（白話；已啟用或可以啟用時 None）；
- `notice`：模組登記的啟用前說明（例如會計從哪一天開始記帳），還沒啟用時才有；
- `confirm`：確定啟用旁邊的提醒（啟用後不能關閉），可以啟用時才有；
- `next`：已啟用、還沒完成的下一步 `{label, to, explanation}`（例如期初餘額）。

`locked(ctx, module)` → `(說明, {label, to} | None)`：別的功能因為模組還沒啟用而鎖住時，給畫面
照登的說明與「前往啟用模組」連結（例如搬遷精靈的 `locked_reason`、`locked_link`）。

`enable(ctx, body {module})`（`company.module_enable`，`company:manage`，transition「啟用模組」）：
不認得或不是正式版開放的模組 422 `module_invalid`；已啟用 409 `module_enabled`；相依的模組沒有
啟用 409 `module_dependency`；方案不含 403 `plan_module`。`company.modules` 加入模組（依
`PRODUCTION_MODULES` 的順序）後執行 `EnableSpec.apply`。稽核目標 `company_module`（模組鍵），
變動是啟用前後的模組。
"""

from typing import Any

from src.core.problem import Problem
from src.modules.company import hooks
from src.platform import audit, limits, permissions, registry
from src.platform.context import CommandContext

MANAGE = "company:manage"
MSG_PERMISSION = "只有老闆可以啟用模組"
MSG_INVALID = "沒有這個模組，或這個模組還不能在正式版使用"
MSG_ENABLED = "這個模組已經啟用了"
STATUS_LABELS = {True: "已啟用", False: "還沒啟用"}
MSG_CONFIRM = "啟用後不能關閉，確定要啟用嗎？"
# 「公司資料」頁（模組區塊在這一頁）與連結的文字
SECTION_PATH = "/company"
LINK_LABEL = "前往啟用模組"

audit.register_target("company_module", "模組")


def _label(module: str) -> str:
    spec = registry.get_spec(module, registry.PRODUCTION)
    return spec.label if spec is not None and spec.label else module


def _missing_dependencies(module: str, enabled: list[str]) -> list[str]:
    return [m for m in registry.PRODUCTION_MODULE_DEPENDENCIES.get(module, []) if m not in enabled]


def _dependency_message(missing: list[str]) -> str:
    return f"要先啟用{'、'.join(_label(m) for m in missing)}模組"


def _plan_problem(ctx: CommandContext, module: str) -> Problem | None:
    if module in limits.for_company(ctx).modules:
        return None
    return Problem(
        403,
        "plan_module",
        limits.plan_module_message(ctx.db, ctx.settings, module),
        detail={"module": module},
    )


def _blocker(ctx: CommandContext, module: str, enabled: list[str]) -> Problem | None:
    """還沒啟用的模組不能啟用的原因（相依優先於方案）；可以啟用時 None。"""
    missing = _missing_dependencies(module, enabled)
    if missing:
        return Problem(
            409,
            "module_dependency",
            _dependency_message(missing),
            detail={"missing": missing},
        )
    return _plan_problem(ctx, module)


def locked(ctx: CommandContext, module: str) -> tuple[str, dict[str, str] | None]:
    """別的功能因為 `module` 還沒啟用而鎖住時的說明與連結（例如搬遷精靈鎖住的步驟）：
    `(說明, {label, to} | None)`。說明是「啟用『X』模組後開放」，不能直接啟用時接著寫原因
    （相依、方案、權限，與 `catalog` 的 `reason` 同一個來源）；目前的人可以到「公司資料」的
    模組區塊啟用時（或先啟用相依的模組）才給連結。"""
    head = f"啟用「{_label(module)}」模組後開放"
    if module not in registry.production_ready_modules():
        return f"{head}（{MSG_INVALID}）", None
    link = {"label": LINK_LABEL, "to": SECTION_PATH}
    may_manage = permissions.has(ctx.roles, MANAGE)
    blocker = _blocker(ctx, module, list(ctx.require_workspace().modules))
    if blocker is not None:
        usable = may_manage and blocker.code == "module_dependency"
        return f"{head}：{blocker.message}", link if usable else None
    if not may_manage:
        return f"{head}；{MSG_PERMISSION}", None
    return head, link


def catalog(ctx: CommandContext) -> dict[str, Any]:
    company = ctx.require_workspace()
    enabled = list(company.modules)
    may_manage = permissions.has(ctx.roles, MANAGE)
    items: list[dict[str, Any]] = []
    for module in registry.production_ready_modules():
        spec = registry.get_spec(module, registry.PRODUCTION)
        enable = hooks.enable_spec(module)
        on = module in enabled
        reason: str | None = None
        if not on:
            blocker = _blocker(ctx, module, enabled)
            if blocker is not None:
                reason = blocker.message
            elif not may_manage:
                reason = MSG_PERMISSION
        notice = (
            enable.notice(ctx.db, company.id)
            if not on and enable is not None and enable.notice is not None
            else None
        )
        next_step = (
            enable.setup(ctx.db, company.id)
            if on and enable is not None and enable.setup is not None
            else None
        )
        items.append(
            {
                "key": module,
                "label": _label(module),
                "description": spec.description if spec is not None else "",
                "enabled": on,
                "status_label": STATUS_LABELS[on],
                "can_enable": not on and reason is None,
                "reason": reason,
                "notice": notice,
                "confirm": MSG_CONFIRM if not on and reason is None else None,
                "next": next_step,
            }
        )
    return {"items": items}


def _ordered(modules: list[str]) -> list[str]:
    rank = {m: i for i, m in enumerate(registry.PRODUCTION_MODULES)}
    return sorted(modules, key=lambda m: rank.get(m, len(rank)))


def enable(ctx: CommandContext, body: dict[str, Any]) -> str:
    if set(body) != {"module"}:
        raise Problem(422, "payload_invalid", "請指定要啟用的模組")
    module = body["module"]
    if not isinstance(module, str) or module not in registry.production_ready_modules():
        raise Problem(422, "module_invalid", MSG_INVALID)
    company = ctx.require_workspace()
    before = list(company.modules)
    if module in before:
        raise Problem(409, "module_enabled", MSG_ENABLED)
    blocker = _blocker(ctx, module, before)
    if blocker is not None:
        raise blocker
    # 重新指定整個串列，ARRAY 欄位才會被標記為已變更
    company.modules = _ordered([*before, module])
    ctx.db.add(company)
    ctx.db.flush()
    spec = hooks.enable_spec(module)
    if spec is not None and spec.apply is not None:
        spec.apply(ctx.db, company, ctx.now)
        ctx.db.flush()
    audit.note(
        ctx,
        target_kind="company_module",
        target_id=module,
        changes={"modules": {"from": before, "to": list(company.modules)}},
    )
    return module
