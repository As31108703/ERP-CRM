"""寬鬆完成判定：只看引導開始之後的 history，以及 result 所指紀錄的目前狀態。

1. 取 `version > started_version` 且 action 相同的 history；
2. 以 result 在工作區快照的集合中找到紀錄（識別碼在整個工作區唯一）；
3. 任何一列的 `step.done(world, record)` 為真，這一步就算完成；
4. 依序判定：第一個未完成的步驟之後，全部視為未完成。

可用流程、第一段步驟與目前段落都由 `flows` 的資料（module、setup）推導。
"""

from typing import Any

from src.modules.guide.entity import GUIDED, GuideStateRow
from src.modules.guide.flows import FLOWS, SETUP_STEPS, GuideFlow, GuideStep

WORKSPACE_STEP = {
    "id": "workspace",
    "stage": "setup",
    "title": "建立工作區",
    "body": "已選好產業範本並填好公司名稱，接著依範本補齊開店需要的設定。",
    "module": None,
    "kind": None,
    "done": True,
}


def available_flows(modules: list[str]) -> list[GuideFlow]:
    """需要的模組全部已啟用的流程（依 FLOWS 的順序）。"""
    return [f for f in FLOWS.values() if all(m in modules for m in f.modules)]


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


def full_view(modules: list[str]) -> dict[str, Any]:
    """完整模式的內容：只依已啟用模組列出可用流程，不需要工作區快照。"""
    return _full(available_flows(list(modules)))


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
    flow = selected_flow(state, flows)
    flow_steps = list(flow.steps) if flow is not None else []

    records = _records(world)
    history = [h for h in world["history"] if h["version"] > state.started_version]
    steps: list[dict[str, Any]] = [dict(WORKSPACE_STEP)]
    blocked = False
    for stage, step in [("setup", s) for s in setup] + [("flow", s) for s in flow_steps]:
        done = not blocked and _step_done(step, world, records, history)
        blocked = blocked or not done
        steps.append(
            {
                "id": step.id,
                "stage": stage,
                "title": step.title,
                "body": step.body,
                "module": step.module,
                "kind": step.kind,
                "done": done,
            }
        )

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
