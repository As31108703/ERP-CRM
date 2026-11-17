"""寬鬆完成判定：只看引導開始之後的 history，以及 result 所指紀錄的目前狀態。

1. 取 `version > started_version` 且 action 相同的 history；
2. 以 result 在工作區快照的集合中找到紀錄（識別碼在整個工作區唯一）；
3. 任何一列的 `step.done(world, record)` 為真，這一步就算完成；
4. 依序判定：第一個未完成的步驟之後，全部視為未完成。

有 `state_done` 的步驟（一次性的設定事實，例如會計的銀行帳戶與期初餘額）不看 history，只看 world
裡呼叫端查好的目前狀態。

可用流程、第一段步驟與目前段落都由 `flows` 的資料（module、setup）推導。
"""

from typing import Any

from src.modules.guide.entity import GUIDED, GuideStateRow
from src.modules.guide.flows import (
    FLOWS,
    PRODUCTION_FLOWS,
    PRODUCTION_SETUP_STEPS,
    PRODUCTION_SETUP_VARIANTS,
    SETUP_STEPS,
    GuideFlow,
    GuideStep,
)

WORKSPACE_STEP = {
    "id": "workspace",
    "stage": "setup",
    "title": "建立工作區",
    "body": "已選好產業範本並填好公司名稱，接著依範本補齊開店需要的設定。",
    "module": None,
    "kind": None,
    "done": True,
}

# 正式模式的第一步：建立公司（id 與模擬模式相同，前端以 id 判斷）
PRODUCTION_WORKSPACE_STEP = WORKSPACE_STEP | {
    "title": "建立公司",
    "body": "已填好統一編號、公司名稱與產業，接著完成開店設定。",
}


def available_flows(
    modules: list[str], flows: dict[str, GuideFlow] | None = None
) -> list[GuideFlow]:
    """需要的模組全部已啟用的流程（依 `flows` 的順序；預設為模擬模式的 FLOWS）。"""
    table = FLOWS if flows is None else flows
    return [f for f in table.values() if all(m in modules for m in f.modules)]


def _flows_out(flows: list[GuideFlow]) -> list[dict[str, Any]]:
    return [{"id": f.id, "title": f.title, "modules": list(f.modules)} for f in flows]


def _records(world: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """快照中各集合的紀錄，以 id 為鍵（history 除外）。"""
    out: dict[str, dict[str, Any]] = {}
    for key, value in world.items():
        if key == "history" or not isinstance(value, list):
            continue
        for row in value:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                out[row["id"]] = row
    return out


def _step_done(
    step: GuideStep,
    world: dict[str, Any],
    records: dict[str, dict[str, Any]],
    history: list[dict[str, Any]],
) -> bool:
    if step.state_done is not None:
        return step.state_done(world)
    for h in history:
        if h["action"] != step.action:
            continue
        record = records.get(h["result"]) if isinstance(h["result"], str) else None
        if record is not None and step.done(world, record):
            return True
    return False


def _full(flows: list[GuideFlow]) -> dict[str, Any]:
    return {
        "mode": "full",
        "stage": "done",
        "flow": None,
        "available_flows": _flows_out(flows),
        "steps": [],
        "current": None,
        "setup_total": 0,
        "setup_done": 0,
        "flow_total": 0,
        "flow_done": 0,
    }


def full_view(modules: list[str], flows: dict[str, GuideFlow] | None = None) -> dict[str, Any]:
    """完整模式的內容：只依已啟用模組列出可用流程，不需要工作區快照。"""
    return _full(available_flows(list(modules), flows))


def selected_flow(state: GuideStateRow, flows: list[GuideFlow]) -> GuideFlow | None:
    """已選定的流程；只有一條可用流程時自動視為選定。"""
    for f in flows:
        if f.id == state.flow:
            return f
    return flows[0] if len(flows) == 1 else None


def evaluate(world: dict[str, Any], state: GuideStateRow | None) -> dict[str, Any]:
    """`GET /api/v1/guide` 的內容。沒有引導狀態的工作區一律視為完整模式。"""
    modules = list(world["modules"])
    if state is None or state.mode != GUIDED:
        return full_view(modules)
    flows = available_flows(modules)
    needed = {sid for f in flows for sid in f.setup}
    setup = [s for s in SETUP_STEPS if s.id in needed and s.module in modules]
    history = [h for h in world["history"] if h["version"] > state.started_version]
    return _assemble(state, flows, setup, WORKSPACE_STEP, world, _records(world), history)


def evaluate_production(
    modules: list[str],
    state: GuideStateRow | None,
    records: dict[str, dict[str, Any]],
    history: list[dict[str, Any]],
    platform_modules: tuple[str, ...],
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """正式模式的判定：不建整份快照，由呼叫端直接查詢 history（`version` 為 seq）與
    result 所指的紀錄（單據帶目前狀態）。可用流程是 PRODUCTION_FLOWS 中模組全部已啟用的流程；
    第一段是 PRODUCTION_SETUP_STEPS 中模組已啟用（或屬於平台功能，例如公司）的步驟，
    其中被流程引用的設定步驟（例如 `item`、`supplier`）只在有可用流程需要時出現；
    已啟用模組在 PRODUCTION_SETUP_VARIANTS 有同 id 的版本時改用該版本（例如製造公司的 `item`）。
    完成條件收到的 world 是 `{"records": records}`（例如出貨單要找所屬訂單），再加上呼叫端查好的
    `facts`（例如期初餘額目前的狀態 `acc_opening`）；有 `state_done` 的步驟只看這些目前狀態。"""
    if state is None or state.mode != GUIDED:
        return full_view(modules, PRODUCTION_FLOWS)
    flows = available_flows(modules, PRODUCTION_FLOWS)
    enabled = set(modules) | set(platform_modules)
    referenced = {sid for f in PRODUCTION_FLOWS.values() for sid in f.setup}
    needed = {sid for f in flows for sid in f.setup}
    setup = [
        production_variant(s, modules)
        for s in PRODUCTION_SETUP_STEPS
        if s.module in enabled and (s.id not in referenced or s.id in needed)
    ]
    history = [h for h in history if h["version"] > state.started_version]
    world = {**(facts or {}), "records": records}
    return _assemble(state, flows, setup, PRODUCTION_WORKSPACE_STEP, world, records, history)


def production_variant(step: GuideStep, modules: list[str]) -> GuideStep:
    """已啟用模組（依 `modules` 的順序）宣告的同 id 版本；沒有時是原本的步驟。"""
    for module in modules:
        variant = PRODUCTION_SETUP_VARIANTS.get(module, {}).get(step.id)
        if variant is not None:
            return variant
    return step


def _assemble(
    state: GuideStateRow,
    flows: list[GuideFlow],
    setup: list[GuideStep],
    first_step: dict[str, Any],
    world: dict[str, Any],
    records: dict[str, dict[str, Any]],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    flow = selected_flow(state, flows)
    flow_steps = list(flow.steps) if flow is not None else []
    steps: list[dict[str, Any]] = [dict(first_step)]
    blocked = False
    for stage, step in [("setup", s) for s in setup] + [("flow", s) for s in flow_steps]:
        done = not blocked and _step_done(step, world, records, history)
        blocked = blocked or not done
        row: dict[str, Any] = {
            "id": step.id,
            "stage": stage,
            "title": step.title,
            "body": step.body,
            "module": step.module,
            "kind": step.kind,
            "done": done,
        }
        if step.sample is not None:
            row["sample"] = step.sample
        steps.append(row)

    setup_rows = [s for s in steps if s["stage"] == "setup"]
    flow_rows = [s for s in steps if s["stage"] == "flow"]
    setup_done = sum(1 for s in setup_rows if s["done"])
    flow_done = sum(1 for s in flow_rows if s["done"])
    if setup_done < len(setup_rows):
        stage = "setup"
    elif not flows:
        stage = "done"
    elif flow is None:
        stage = "choose"
    elif flow_done < len(flow_rows):
        stage = "flow"
    else:
        stage = "done"
    current = next((s["id"] for s in steps if not s["done"]), None)
    return {
        "mode": GUIDED,
        "stage": stage,
        "flow": flow.id if flow is not None else None,
        "available_flows": _flows_out(flows),
        "steps": steps,
        "current": current,
        "setup_total": len(setup_rows),
        "setup_done": setup_done,
        "flow_total": len(flow_rows),
        "flow_done": flow_done,
    }
