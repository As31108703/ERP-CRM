"""新手引導的服務層：讀取引導狀態並判定，以及四個偏好寫入（skip、restart、flow、finish）。

偏好寫入走 `CommandPipeline.preference()`：檢查 Origin、CSRF 與 body，
不增加工作區版本，也不寫 history 與收據。
"""

from typing import Any

from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.guide import production
from src.modules.guide.entity import FULL, GUIDED, GuideStateRow, add_state, current_version
from src.modules.guide.evaluate import evaluate, full_view
from src.modules.workspace.service import snapshot
from src.platform.context import CommandContext, WorkspaceRow


def load_state(db: Session, workspace: WorkspaceRow) -> GuideStateRow | None:
    return db.get(GuideStateRow, workspace.id)


def view(ctx: CommandContext) -> dict[str, Any]:
    """`GET /api/v1/guide`：沒有工作區時 409 workspace_missing。

    先讀引導狀態：沒有狀態或不在引導中時只依已啟用模組回傳完整模式，不建整份快照。
    """
    workspace = ctx.require_workspace()
    if ctx.mode == "production":
        return production.view(ctx.db, workspace)
    state = load_state(ctx.db, workspace)
    if state is None or state.mode != GUIDED:
        return full_view(workspace.modules)
    world = snapshot(ctx.db, workspace, ctx.session_row.version)
    return evaluate(world, state)


def _empty_body(body: dict[str, Any]) -> None:
    ensure(not body, 422, "payload_invalid", "參數不符")


def _state(ctx: CommandContext) -> GuideStateRow:
    """目前工作區的引導狀態；舊工作區沒有這一列時以完整模式建立。"""
    return load_state(ctx.db, ctx.require_workspace()) or add_state(ctx, FULL)


def _touch(ctx: CommandContext, state: GuideStateRow, **values: Any) -> None:
    for key, value in values.items():
        setattr(state, key, value)
    state.updated_at = ctx.now
    ctx.db.flush()


def _save(ctx: CommandContext, state: GuideStateRow, **values: Any) -> dict[str, Any]:
    _touch(ctx, state, **values)
    return view(ctx)


def skip(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """跳過引導，進入完整模式。"""
    _empty_body(body)
    return _save(ctx, _state(ctx), mode=FULL)


def restart(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """從第一段重新開始；判定只看目前版本之後的資料。"""
    _empty_body(body)
    return _save(ctx, _state(ctx), mode=GUIDED, flow=None, started_version=current_version(ctx))


def choose_flow(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """`{flow}`：flow 須為字串（否則 422 payload_invalid）；只能在 stage 為 choose 時
    選擇可用流程，否則 409 guide_flow_invalid。"""
    ensure(
        set(body) == {"flow"} and isinstance(body["flow"], str),
        422,
        "payload_invalid",
        "參數不符",
    )
    workspace = ctx.require_workspace()
    if ctx.mode == "production":
        # 正式模式目前沒有可跑的業務流程（stage 不會是 choose）；判定方式同 view
        current = production.view(ctx.db, workspace)
        state = load_state(ctx.db, workspace)
        if state is None or current["stage"] != "choose":
            raise Problem(409, "guide_flow_invalid", "目前不能選擇這條流程")
        if body["flow"] not in [f["id"] for f in current["available_flows"]]:
            raise Problem(409, "guide_flow_invalid", "目前不能選擇這條流程")
        _touch(ctx, state, flow=body["flow"])
        return production.view(ctx.db, workspace)
    world = snapshot(ctx.db, workspace, ctx.session_row.version)
    state = load_state(ctx.db, workspace)
    current = evaluate(world, state)
    available = [f["id"] for f in current["available_flows"]]
    # stage 為 choose 表示正在引導中，一定有引導狀態
    if state is None or current["stage"] != "choose" or body["flow"] not in available:
        raise Problem(409, "guide_flow_invalid", "目前不能選擇這條流程")
    _touch(ctx, state, flow=body["flow"])
    # 選定流程不改變任何紀錄，沿用同一份快照重新判定
    return evaluate(world, state)


def finish(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    """伺服器重新判定，兩段都完成時才進入完整模式，否則 409 guide_incomplete。"""
    _empty_body(body)
    workspace = ctx.require_workspace()
    if ctx.mode == "production":
        ensure(
            production.view(ctx.db, workspace)["stage"] == "done",
            409,
            "guide_incomplete",
            "引導步驟尚未全部完成",
        )
        _touch(ctx, _state(ctx), mode=FULL)
        return production.view(ctx.db, workspace)
    world = snapshot(ctx.db, workspace, ctx.session_row.version)
    state = load_state(ctx.db, workspace)
    ensure(
        evaluate(world, state)["stage"] == "done", 409, "guide_incomplete", "引導步驟尚未全部完成"
    )
    state = state or add_state(ctx, FULL)
    _touch(ctx, state, mode=FULL)
    return evaluate(world, state)
