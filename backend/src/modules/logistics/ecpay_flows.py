"""綠界超商寄件單的批次建立與列印（細部設計 §5.10，子專案 5 Task 15）。

命令（模組 `logistics`，權限 `logistics:write`）：
- `consignment.create_batch {channel_order_ids, logistics_account_id, service, sub_type?}`
  （create，「建立超商寄件單」）。`POST /api/v1/logistics/consignments/batch`。
  - 物流帳號：別家公司或不存在 404；轉接器沒有建單能力 422 `logistics_capability_missing`；
    已暫停 409 `account_status`；連線方式不是 API、或沒有設定 API 憑證 → 409
    `logistics_not_configured`；帳號沒有開啟這種寄送方式、或寄送方式不是超商 → 422
    `service_unsupported`；B2C 還沒通過測標 409 `cvs_b2c_not_verified`；`sub_type` 與寄送方式
    不符 422 `sub_type_invalid`。
  - 平台訂單：任何一張不存在或屬於別家公司 → 404 `record_missing`（不透露是哪一張）。
  - 逐張檢查（有任何一張不合格整批 422 `payload_invalid`，`detail.rows` 是
    `[{channel_order_id, external_order_id, code, message}]`，只列不合格的）：要有銷售訂單
    （`order_not_accepted`）、銷售訂單還能出貨（`order_not_shippable`）而且還沒有出貨單
    （`already_shipped`）、不是平台物流（`platform_logistics`）、超商要有門市
    （`cvs_store_missing`）、認得超商品牌（`cvs_brand_unknown`；`sub_type` 指定的品牌與門市的
    品牌不同時 `cvs_brand_mismatch`）、商品金額在綠界的範圍內（`goods_amount_invalid`）、
    還沒有建立中或已建立的寄件單（`consignment_exists`；建立失敗或作廢的不算，重送就是新的寄件單）。
  - 每張訂單寫一張 `consignment(provider="ecpay", status="requested", merchant_trade_no=
    merchant_trade_no_for(id))`，連結物流帳號，排入 `logistics.create_consignment`（見
    `create_job`）。回傳以逗號分隔的託運單 id；路由另回 `consignment_ids`。
  - 超商品牌：`sub_type`（綠界的物流子類型）有指定時用它；否則依門市的品牌欄（綠界的物流子類型
    寫法，例如選店工作階段導回的 `brand`）、訂單指定的物流業者（`cvs_*`），或品牌文字
    （`channels.adapters.cvs.cvs_carrier`）判斷，再以寄送方式找出子類型。
- `consignment.print {ids}`（update，「列印託運單」）。`POST /api/v1/logistics/consignments/print`：
  呼叫綠界在取得公司鎖之前（`before_lock`，交易外），之後在命令內寫 `label_printed_at`；回應是
  綠界的 HTML（`Content-Type` 照綠界），加上 `Content-Security-Policy: sandbox`，綠界頁面裡的
  程式不能在本系統的網域執行。同一個 Idempotency-Key 重送時再向綠界取一次。
"""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Engine, select
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.channels.adapters.cvs import cvs_carrier
from src.modules.channels.entity import ChannelOrderRow
from src.modules.erp.common import master
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.orders import OPEN
from src.modules.logistics import accounts, create_job, labels
from src.modules.logistics.adapters.base import (
    LabelDoc,
    find_logistics_adapter,
    has_capability,
)
from src.modules.logistics.consignments import (
    AUDIT_TARGET,
    WRITE,
    _bump,
    consignment_missing,
    cvs_store,
    load_consignment,
)
from src.modules.logistics.entity import MODULE, ConsignmentRow, LogisticsAccountRow
from src.modules.logistics.providers.ecpay import codes
from src.modules.logistics.providers.ecpay.adapter import (
    GOODS_AMOUNT_MAX,
    LABEL_MAX,
    MSG_B2C,
    MSG_LABEL_MIXED,
    EcpayAccount,
    EcpayLogisticsAdapter,
    merchant_trade_no_for,
)
from src.modules.logistics.providers.ecpay.client import EcpayLogisticsError
from src.platform import audit, commands, credentials
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.records import parse_id

CREATE_BATCH = "consignment.create_batch"
PRINT = "consignment.print"
BATCH_KEYS = frozenset({"channel_order_ids", "logistics_account_id", "service", "sub_type"})
PRINT_KEYS = frozenset({"ids"})
BATCH_MAX = 100
CVS_SERVICES = ("cvs_c2c", "cvs_b2c")
# 這些狀態的寄件單還在（建立失敗、作廢的不算；重送是新的寄件單）
_DONE_WITH = frozenset({"failed", "void"})
# 綠界列印頁：瀏覽器以沙箱開啟（不執行程式、不是本系統的來源）
PRINT_HEADERS = {
    "Content-Security-Policy": "sandbox allow-modals; frame-ancestors 'self'",
    "Referrer-Policy": "no-referrer",
}

MSG_NOT_CONFIGURED = (
    "這個物流帳號還沒有設定好 API（連線方式要是 API，並填入特店編號、HashKey 與 HashIV），"
    "請老闆到「物流帳號」完成設定"
)
MSG_SERVICE = "這個物流帳號沒有開啟這種寄送方式，或綠界目前只開放超商取貨的寄件單"
MSG_SUB_TYPE = "超商的物流子類型與寄送方式不符"
MSG_PAUSED = "這個物流帳號已暫停，請先恢復再建立寄件單"
MSG_CAPABILITY = "{provider}目前沒有 API，請在物流商的系統建單後把託運單號帶回"
MSG_ROWS = "有 {n} 張訂單不能建立超商寄件單，請看每一張的說明"
MSG_LABEL_PROVIDER = "只有綠界的超商寄件單可以在這裡列印"
MSG_ECPAY_DOWN = "綠界物流這次沒有回應，請稍後再列印"
ROW_MESSAGES: dict[str, str] = {
    "order_not_accepted": "這張訂單還沒有轉成銷售訂單",
    "order_not_shippable": "這張訂單的銷售訂單已作廢或結案，不能出貨",
    "already_shipped": "這張訂單已經有出貨單",
    "platform_logistics": "這張訂單由平台安排物流，不能建立超商寄件單",
    "cvs_store_missing": "這張訂單沒有取件門市",
    "cvs_brand_unknown": "認不出這張訂單的超商品牌",
    "cvs_brand_mismatch": "這張訂單的取件門市不是指定的超商",
    "goods_amount_invalid": f"超商寄件的商品金額要在 1 到 {GOODS_AMOUNT_MAX} 元之間",
    "consignment_exists": "這張訂單已經有建立中或已建立的寄件單",
}

commands.register_production(
    MODULE,
    Command(CREATE_BATCH, WRITE, "create", label="建立超商寄件單"),
    Command(PRINT, WRITE, "update", label="列印託運單"),
)


# --- 共用 ---------------------------------------------------------------------------------


def _ids(value: object, field: str, limit: int) -> list[uuid.UUID]:
    """id 清單（1 到 `limit` 個，重複的只算一次、保留順序）；格式不對 422 `fields_invalid`。"""
    if not isinstance(value, list) or not value or len(value) > limit:
        raise Problem(422, "fields_invalid", f"請選擇 1 到 {limit} 張", detail={"field": field})
    out: list[uuid.UUID] = []
    for raw in value:
        parsed = parse_id(raw)
        if parsed is None:
            raise Problem(422, "fields_invalid", "id 格式不正確", detail={"field": field})
        if parsed not in out:
            out.append(parsed)
    return out


def not_configured() -> Problem:
    return Problem(409, "logistics_not_configured", MSG_NOT_CONFIGURED)


def credential_ready(db: Session, account: LogisticsAccountRow) -> bool:
    adapter = find_logistics_adapter(account.provider)
    kind = adapter.credential_kind if adapter is not None else None
    if kind is None:
        return False
    return credentials.status(db, account.workspace_id, kind, ref=str(account.id)).configured


def check_account(ctx: CommandContext, account: LogisticsAccountRow, service: str) -> None:
    """建立寄件單前的物流帳號檢查（見模組說明）。"""
    adapter = find_logistics_adapter(account.provider)
    if not has_capability(adapter, "create"):
        raise Problem(
            422,
            "logistics_capability_missing",
            MSG_CAPABILITY.format(
                provider=labels.PROVIDER_LABELS.get(account.provider, account.provider)
            ),
        )
    if account.status != "active":
        raise Problem(409, "account_status", MSG_PAUSED, detail={"status": account.status})
    if account.connection != "api" or not credential_ready(ctx.db, account):
        raise not_configured()
    if service not in CVS_SERVICES or service not in account.services:
        raise Problem(422, "service_unsupported", MSG_SERVICE, detail={"field": "service"})
    if service == "cvs_b2c" and not account.b2c_verified:
        raise Problem(409, "cvs_b2c_not_verified", MSG_B2C)


def order_carrier(unified: dict[str, Any] | None) -> str | None:
    """平台訂單的超商物流業者（`cvs_*`）：門市品牌是綠界的物流子類型時取它的品牌；否則訂單指定的
    `cvs_*` 物流業者；否則以品牌文字判斷。都沒有時 None。"""
    store = cvs_store(unified) or {}
    brand = store.get("brand") or ""
    if brand in codes.SUB_TYPES:
        return codes.SUB_TYPES[brand][0]
    carrier = ((unified or {}).get("fulfillment") or {}).get("carrier")
    if isinstance(carrier, str) and carrier.startswith("cvs_"):
        return carrier
    return cvs_carrier(brand) if brand else None


def _goods_amount(unified: dict[str, Any] | None) -> int | None:
    value = ((unified or {}).get("amounts") or {}).get("order_total")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cod(unified: dict[str, Any] | None) -> int | None:
    value = ((unified or {}).get("fulfillment") or {}).get("cod_amount")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# --- 批次建立 -----------------------------------------------------------------------------


def _open_consignments(ctx: CommandContext, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """這些平台訂單中已有建立中或已建立寄件單的（建立失敗與作廢的不算）。"""
    rows = ctx.db.execute(
        select(ConsignmentRow.channel_order_id).where(
            ConsignmentRow.workspace_id == ctx.require_workspace().id,
            ConsignmentRow.channel_order_id.in_(ids),  # type: ignore[union-attr]
            ConsignmentRow.status.not_in(_DONE_WITH),  # type: ignore[attr-defined]
        )
    ).scalars()
    return {r for r in rows if r is not None}


def _row_problem(
    ctx: CommandContext,
    order: ChannelOrderRow,
    service: str,
    sub_type: str | None,
    taken: set[uuid.UUID],
) -> tuple[str | None, str | None]:
    """一張訂單的檢查：回傳 `(錯誤代碼, 物流業者)`；合格時錯誤代碼是 None。"""
    unified = order.unified or {}
    if order.sales_order_id is None:
        return "order_not_accepted", None
    if (unified.get("fulfillment") or {}).get("kind") == "platform_logistics":
        return "platform_logistics", None
    if order.id in taken:
        return "consignment_exists", None
    view = sales_api.order_view(ctx.db, order.workspace_id, order.sales_order_id)
    if view is not None and any(s.status == "posted" for s in view.shipments):
        return "already_shipped", None
    if view is None or view.status not in OPEN:
        return "order_not_shippable", None
    store = cvs_store(unified)
    if store is None or not store.get("store_id"):
        return "cvs_store_missing", None
    carrier = order_carrier(unified)
    if sub_type is not None:
        wanted = codes.SUB_TYPES[sub_type][0]
        if carrier is not None and carrier != wanted:
            return "cvs_brand_mismatch", None
        carrier = wanted
    if carrier is None or codes.sub_type_for(carrier, service) is None:
        return "cvs_brand_unknown", None
    amount = _goods_amount(unified)
    cod = _cod(unified) or 0
    if amount is None or not 1 <= amount <= GOODS_AMOUNT_MAX or cod > GOODS_AMOUNT_MAX:
        return "goods_amount_invalid", None
    return None, carrier


def create_batch(ctx: CommandContext, _rid: str | None, body: dict[str, Any]) -> str:
    master.only_keys(body, BATCH_KEYS)
    ids = _ids(body.get("channel_order_ids"), "channel_order_ids", BATCH_MAX)
    account = accounts.load_account(ctx, body.get("logistics_account_id"))
    service = body.get("service")
    if service not in ("home", *CVS_SERVICES):
        raise Problem(422, "fields_invalid", "寄送方式不正確", detail={"field": "service"})
    sub_type = body.get("sub_type")
    if sub_type is not None and (
        not isinstance(sub_type, str) or codes.SUB_TYPES.get(sub_type, ("", ""))[1] != service
    ):
        raise Problem(422, "sub_type_invalid", MSG_SUB_TYPE, detail={"field": "sub_type"})
    check_account(ctx, account, str(service))
    company_id = ctx.require_workspace().id
    found = {
        o.id: o
        for o in ctx.db.execute(
            select(ChannelOrderRow)
            .where(
                ChannelOrderRow.workspace_id == company_id,
                ChannelOrderRow.id.in_(ids),  # type: ignore[attr-defined]
            )
            .with_for_update()
        ).scalars()
    }
    if len(found) != len(ids):
        raise Problem(404, "record_missing", "找不到其中一張平台訂單")
    taken = _open_consignments(ctx, ids)
    plans: list[tuple[ChannelOrderRow, str]] = []
    bad: list[dict[str, Any]] = []
    for cid in ids:
        order = found[cid]
        code, carrier = _row_problem(ctx, order, str(service), sub_type, taken)
        if code is not None or carrier is None:
            code = code or "cvs_brand_unknown"
            bad.append(
                {
                    "channel_order_id": str(order.id),
                    "external_order_id": order.external_order_id,
                    "code": code,
                    "message": ROW_MESSAGES[code],
                }
            )
            continue
        plans.append((order, carrier))
    if bad:
        raise Problem(422, "payload_invalid", MSG_ROWS.format(n=len(bad)), detail={"rows": bad})
    created: list[str] = []
    for order, carrier in plans:
        row_id = uuid.uuid4()
        row = ConsignmentRow(
            workspace_id=company_id,
            id=row_id,
            channel_order_id=order.id,
            sales_order_id=order.sales_order_id,
            logistics_account_id=account.id,
            provider=account.provider,
            carrier=carrier,
            service=str(service),
            merchant_trade_no=merchant_trade_no_for(row_id),
            cvs_store=cvs_store(order.unified),
            cod_amount=_cod(order.unified),
            status="requested",
            created_at=ctx.now,
            updated_at=ctx.now,
        )
        ctx.db.add(row)
        ctx.db.flush()
        create_job.enqueue(ctx, row_id)
        audit.note(
            ctx,
            target_kind=AUDIT_TARGET,
            target_id=str(row_id),
            changes={
                "status": {"from": None, "to": "requested"},
                "carrier": {"from": None, "to": carrier},
            },
        )
        created.append(str(row_id))
    return ",".join(created)


# --- 列印 ---------------------------------------------------------------------------------


def print_ids(body: object) -> list[uuid.UUID]:
    if not isinstance(body, dict):
        raise Problem(422, "payload_invalid", "參數不符")
    master.only_keys(body, PRINT_KEYS)
    return _ids(body.get("ids"), "ids", LABEL_MAX)


def fetch_labels(
    engine: Engine, settings: Settings, company_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> LabelDoc:
    """讀出託運單與物流帳號（唯讀、交易在呼叫綠界之前結束），再向綠界取列印頁。別家公司或不存在
    的託運單 404；不是綠界、或不是同一個物流帳號 422。"""
    with Session(engine, expire_on_commit=False) as db:
        rows = {
            r.id: r
            for r in db.execute(
                select(ConsignmentRow).where(
                    ConsignmentRow.workspace_id == company_id,
                    ConsignmentRow.id.in_(ids),  # type: ignore[attr-defined]
                )
            ).scalars()
        }
        if len(rows) != len(ids):
            raise consignment_missing()
        ordered = [rows[i] for i in ids]
        if any(r.provider != "ecpay" for r in ordered):
            raise Problem(422, "label_unsupported", MSG_LABEL_PROVIDER)
        account_ids = {r.logistics_account_id for r in ordered}
        if len(account_ids) != 1 or None in account_ids:
            raise Problem(422, "label_mixed", MSG_LABEL_MIXED)
        account_row = db.get(
            LogisticsAccountRow, {"workspace_id": company_id, "id": account_ids.pop()}
        )
        if account_row is None:
            raise not_configured()
        account = EcpayAccount.load(db, settings, account_row)
        # 讀到的列在交易結束後照樣要用（呼叫綠界），先從 session 拿出來，交易在呼叫前結束
        db.expunge_all()
        db.rollback()
    try:
        return EcpayLogisticsAdapter(settings).print_labels(account, ordered)
    except EcpayLogisticsError as exc:
        if exc.kind == "rejected":
            raise Problem(422, "ecpay_rejected", exc.message) from None
        raise Problem(503, "ecpay_unavailable", MSG_ECPAY_DOWN) from None


def mark_printed(ctx: CommandContext, _rid: str | None, body: dict[str, Any]) -> str:
    """命令 `consignment.print` 的內容：寫 `label_printed_at`。"""
    ids = print_ids(body)
    for cid in ids:
        row = load_consignment(ctx, cid, lock=True)
        row.label_printed_at = ctx.now
        _bump(ctx, row)
    return ",".join(str(i) for i in ids)
