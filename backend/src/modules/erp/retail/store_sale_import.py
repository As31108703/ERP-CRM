"""門市銷售匯入（匯入種類 `store_sale`，子專案 2 §5.12、§5.18 第 4 項）。

- 參數 `{warehouse_id, key_type: "code" | "barcode"}`：倉庫必須是這家公司 `kind = store` 的門市，
  否則 422 `payload_invalid`；`key_type` 決定 `item_key` 欄以商品編號或條碼比對（欄位名稱也跟著
  顯示「商品編號」或「條碼」）；
- 商品只用 `inventory.api.match_items` 比對（正規化後完全相符，不做模糊比對、不建別名表）；
  付款方式的寫法由使用者在匯入畫面設定對應（框架的列舉值設定），沒有內建對照表；
- 門市的促銷由收銀機計算，匯入以檔案的含稅金額為準（非整數時四捨五入到元），不套用價格規則；
- 預檢的問題代碼：`item_not_found`（`{key}`）、`qty_invalid`、`amount_invalid`、
  `invoice_no_invalid`（正規化後不是 2 個英文字母＋8 位數字）、`lot_unavailable`、
  單據日期檢查的代碼（`before_opening`、`period_closed` 等）為 error；`duplicate_invoice`、
  `duplicate_txn`、`duplicate_file`（`field: null`）為 existing（確認時略過）；`negative_stock`
  （`{item, warehouse, after}`）為 warning；
- 重複判斷：有 `invoice_no` → `(公司, 發票號碼)`（NFKC、大寫、只留英數字）；否則有 `txn_no` →
  `(公司, 門市, 日期, 交易序號)`；兩者皆無 → `(公司, 檔案 sha256:營業日)`，並在批次加提示；
  鍵寫入 `rtl_store_sale_key`，由該營業日的門市銷售單擁有（作廢時一併刪除）；
- 發票狀態為作廢的列不寫庫存、不計入金額（見 `store_sales`），但照樣寫鍵與發票紀錄；
- 確認：依日期拆成多張門市銷售單（`store_sales.post_sale`）；命令結果是第一張的 id，全部都是
  已匯入過的列時不建立單據、命令結果是空字串；批次的 `result` 是
  `{store_sale_ids, negative_items: [{item_name, warehouse_name, after}]}`；不產生發票請求。

`sample_csv`：以公司前 3 項有條碼的商品產生今天的範例檔（不建立任何資料）。
"""

import csv
import io
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text, tuple_

from src.core.problem import Problem
from src.core.text import digits_only
from src.core.twd import round_half_up
from src.modules.erp import date_guard
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.api import match_items
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.retail import members, store_sales
from src.modules.erp.retail.entity import StoreSaleKeyRow
from src.platform.context import CommandContext
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow
from src.platform.fileimport.kinds import (
    CommitResult,
    FieldDef,
    ImportKind,
    NormalizedRow,
    RowResult,
    register_kind,
    typed_values,
)

KIND = "store_sale"
KEY_TYPES = ("code", "barcode")
AMOUNT_MAX = 10**10
TEXT_MAX = 100
NO_KEYS_NOTICE = "這份檔案沒有發票號碼或交易序號，系統只能防止同一份檔案重複匯入。"
NO_INVOICE_NOTICE = "這份檔案沒有逐張發票資料，請另外用『外部發票登錄』上傳收銀機的發票檔。"
SAMPLE_HEADER = ("日期", "條碼", "數量", "含稅金額", "發票號碼", "付款方式")
SAMPLE_ROWS = 3
_INVOICE_CHARS = re.compile(r"[^0-9A-Z]", re.ASCII)
# 統一發票號碼：2 個英文字母＋8 位數字（正規化之後）
INVOICE_RE = re.compile(r"[A-Z]{2}[0-9]{8}", re.ASCII)


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _params(ctx: CommandContext, body: dict[str, Any]) -> dict[str, Any]:
    if set(body) != {"warehouse_id", "key_type"} or body.get("key_type") not in KEY_TYPES:
        raise _invalid("請選擇門市與商品欄位的種類（商品編號或條碼）")
    try:
        house = dl.warehouse(ctx, body["warehouse_id"])
    except Problem:
        raise _invalid("請選擇門市（倉庫種類要是「門市」）") from None
    if house.kind != "store":
        raise _invalid("請選擇門市（倉庫種類要是「門市」）")
    return {"warehouse_id": str(house.id), "key_type": body["key_type"]}


def _labels(params: Any) -> dict[str, str]:
    return {"item_key": "商品編號" if params.get("key_type") == "code" else "條碼"}


# --- 鍵 ---------------------------------------------------------------------------------


def invoice_key(value: str | None) -> str | None:
    """發票號碼的比對鍵：NFKC、大寫、只留英數字（`ab-1234 5678` → `AB12345678`）。"""
    if not value:
        return None
    key = _INVOICE_CHARS.sub("", unicodedata.normalize("NFKC", value).upper())
    return key or None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s[:TEXT_MAX] if s else None


@dataclass
class _Good:
    """沒有 error、也不是已匯入過的列。"""

    row_no: int
    date: date
    line: store_sales.SaleLine
    # 要寫庫存的 (單品, 數量)；作廢發票的列沒有
    parts: list[tuple[uuid.UUID, Decimal]]
    key: tuple[str, str]


def _row_key(
    batch: ImpBatchRow, invoice_no: str | None, txn_no: str | None, d: date
) -> tuple[str, str]:
    if invoice_no:
        return ("invoice", invoice_no)
    if txn_no:
        return ("txn", f"{batch.params['warehouse_id']}:{d.isoformat()}:{normalize_code(txn_no)}")
    # 沒有發票號碼與交易序號：以檔案 sha256 加營業日為鍵，每張門市銷售單只擁有自己那一天的鍵，
    # 作廢某一天後重新匯入同一份檔案只會重建那一天
    return ("file", f"{batch.file_sha256}:{d.isoformat()}")


DUPLICATE_CODES = {"invoice": "duplicate_invoice", "txn": "duplicate_txn", "file": "duplicate_file"}


# --- 預檢與確認共用的檢查 ------------------------------------------------------------------


def _date_problem(
    ctx: CommandContext, d: date, cache: dict[date, Problem | None]
) -> Problem | None:
    if d not in cache:
        try:
            date_guard.check(ctx, d, store_sales.KIND)
            cache[d] = None
        except Problem as problem:
            cache[d] = problem
    return cache[d]


def _items_by_id(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, ItemRow]:
    if not ids:
        return {}
    company = ctx.require_workspace()
    stmt = select(ItemRow).where(ItemRow.workspace_id == company.id, ItemRow.id.in_(ids))
    return {r.id: r for r in ctx.db.execute(stmt).scalars()}


def _items_with_lots(ctx: CommandContext, ids: set[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        text(
            "SELECT DISTINCT item_id FROM inv_lot WHERE workspace_id = :c AND item_id = ANY(:ids)"
        ),
        {"c": company.id, "ids": list(ids)},
    ).scalars()
    return set(rows)


def _existing_keys(ctx: CommandContext, keys: set[tuple[str, str]]) -> set[tuple[str, str]]:
    if not keys:
        return set()
    company = ctx.require_workspace()
    stmt = select(StoreSaleKeyRow.key_kind, StoreSaleKeyRow.key).where(
        StoreSaleKeyRow.company_id == company.id,
        tuple_(StoreSaleKeyRow.key_kind, StoreSaleKeyRow.key).in_(list(keys)),
    )
    return {(k, v) for k, v in ctx.db.execute(stmt).all()}


def _on_hand(
    ctx: CommandContext, warehouse_id: uuid.UUID, ids: set[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    if not ids:
        return {}
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        text(
            "SELECT item_id, sum(qty) FROM inv_balance WHERE workspace_id = :c "
            "AND warehouse_id = :w AND item_id = ANY(:ids) GROUP BY item_id"
        ),
        {"c": company.id, "w": warehouse_id, "ids": list(ids)},
    ).all()
    return {item_id: Decimal(q) for item_id, q in rows}


def _check(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[tuple[int, dict[str, Any]]]
) -> tuple[list[RowResult], list[_Good]]:
    """(有狀況的列, 可以匯入的列)。`rows` 是 (列號, 型別化的值)。"""
    company = ctx.require_workspace()
    house = dl.warehouse(ctx, batch.params["warehouse_id"], active=False)
    by_code = batch.params["key_type"] == "code"
    keys = {str(v["item_key"]) for _, v in rows}
    found = match_items(ctx, keys if by_code else set(), set() if by_code else keys)
    items = _items_by_id(ctx, {ref.item_id for ref in found.values() if ref is not None})
    member_values = {str(v["member"]).strip() for _, v in rows if v.get("member")}
    member_ids = members.match_members(ctx, member_values) if member_values else {}
    snapshots: dict[uuid.UUID, list[dict[str, Any]]] = {}
    dates: dict[date, Problem | None] = {}

    results: list[RowResult] = []
    candidates: list[_Good] = []
    for row_no, v in rows:
        d: date = v["date"]
        problem = _date_problem(ctx, d, dates)
        if problem is not None:
            params = {
                "field": "date",
                "value": d.isoformat(),
                "month": f"{d.year}/{d.month:02d}",
                "message": problem.message,
            }
            results.append(RowResult(row_no, "error", problem.code, params))
            continue
        key = str(v["item_key"])
        ref = found.get(key)
        item = items.get(ref.item_id) if ref is not None else None
        if item is None:
            params = {"field": "item_key", "key": key, "value": key}
            results.append(RowResult(row_no, "error", "item_not_found", params))
            continue
        try:
            qty = parse_qty(v["qty"], allow_fraction=item.allow_fraction, allow_negative=True)
        except Problem:
            qty = None
        if qty is None:
            params = {"field": "qty", "value": format(v["qty"], "f")}
            results.append(RowResult(row_no, "error", "qty_invalid", params))
            continue
        amount = round_half_up(Decimal(v["amount"]))
        if abs(amount) > AMOUNT_MAX or (qty > 0 and amount < 0) or (qty < 0 and amount > 0):
            params = {"field": "amount", "value": format(v["amount"], "f")}
            results.append(RowResult(row_no, "error", "amount_invalid", params))
            continue
        raw_invoice = _text(v.get("invoice_no"))
        invoice_no = invoice_key(raw_invoice)
        if raw_invoice is not None and (invoice_no is None or not INVOICE_RE.fullmatch(invoice_no)):
            params = {"field": "invoice_no", "value": raw_invoice}
            results.append(RowResult(row_no, "error", "invoice_no_invalid", params))
            continue
        snapshot = None
        if item.item_type == "bundle":
            if item.id not in snapshots:
                snapshots[item.id] = bundles.snapshot(ctx.db, company.id, item.id)
            snapshot = snapshots[item.id]
            if not snapshot:
                # 搬遷先建立、還沒匯入組成的組合商品
                params = {"field": "item_key", "key": key, "value": key}
                results.append(RowResult(row_no, "error", "bundle_empty", params))
                continue
        txn_no = _text(v.get("txn_no"))
        member = str(v["member"]).strip() if v.get("member") else None
        line = store_sales.SaleLine(
            row_no=row_no,
            item=item,
            qty=qty,
            amount=amount,
            invoice_no=invoice_no,
            invoice_date=v.get("invoice_date"),
            txn_no=txn_no,
            member_id=member_ids.get(member) if member else None,
            payment=v.get("payment"),
            buyer_tax_id=(digits_only(str(v["buyer_tax_id"])) or None)
            if v.get("buyer_tax_id")
            else None,
            invoice_voided=v.get("invoice_status") == "voided",
            bundle_snapshot=snapshot,
        )
        # 作廢發票的列不是銷售，不寫庫存
        parts = [] if line.invoice_voided else store_sales.stock_parts(ctx, item, snapshot, qty)
        candidates.append(_Good(row_no, d, line, parts, _row_key(batch, invoice_no, txn_no, d)))

    # 批號商品要至少有一個批號（先賣後補與退貨記在最近的批號）
    part_ids = {pid for g in candidates for pid, _ in g.parts}
    part_items = _items_by_id(ctx, part_ids)
    tracked = {pid for pid, row in part_items.items() if row.lot_tracked}
    with_lots = _items_with_lots(ctx, tracked)
    existing = _existing_keys(ctx, {g.key for g in candidates})
    good: list[_Good] = []
    for g in candidates:
        missing = next((pid for pid, _ in g.parts if pid in tracked and pid not in with_lots), None)
        if missing is not None:
            params = {
                "field": "item_key",
                "value": g.line.item.name,
                "item": part_items[missing].name,
            }
            results.append(RowResult(g.row_no, "error", "lot_unavailable", params))
        elif g.key in existing:
            kind, value = g.key
            fields = {"invoice": "invoice_no", "txn": "txn_no", "file": None}
            dup: dict[str, Any] = {"field": fields[kind]}
            if kind == "invoice":
                dup["invoice_no"] = value
            elif kind == "txn":
                dup["txn_no"] = g.line.txn_no
            results.append(RowResult(g.row_no, "existing", DUPLICATE_CODES[kind], dup))
        else:
            good.append(g)

    # 負庫存：這批賣出後門市的在庫數量（所有批號合計）小於 0 的商品，賣出的列給 warning
    on_hand = _on_hand(ctx, house.id, {pid for g in good for pid, _ in g.parts})
    after = dict(on_hand)
    for g in good:
        for pid, q in g.parts:
            after[pid] = after.get(pid, Decimal(0)) - q
    for g in good:
        negative = next((pid for pid, q in g.parts if q > 0 and after[pid] < 0), None)
        if negative is not None:
            params = {
                "item": part_items[negative].name,
                "warehouse": house.name,
                "after": format_qty(after[negative]),
            }
            results.append(RowResult(g.row_no, "warning", "negative_stock", params))
    return results, good


def _precheck(
    ctx: CommandContext, batch: ImpBatchRow, rows: list[NormalizedRow]
) -> list[RowResult]:
    results, _good = _check(ctx, batch, [(r.row_no, r.values) for r in rows])
    return results


def _negative_items(
    ctx: CommandContext, house: WarehouseRow, ids: set[uuid.UUID]
) -> list[dict[str, Any]]:
    on_hand = _on_hand(ctx, house.id, ids)
    names = _items_by_id(ctx, {i for i, q in on_hand.items() if q < 0})
    rows = sorted(
        ((names[i].seq or 0, names[i].name, q) for i, q in on_hand.items() if q < 0),
        key=lambda r: r[0],
    )
    return [
        {"item_name": name, "warehouse_name": house.name, "after": format_qty(q)}
        for _, name, q in rows
    ]


def _commit(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> CommitResult:
    typed = [(r.row_no, typed_values(STORE_SALE_KIND, r.values)) for r in rows]
    results, good = _check(ctx, batch, typed)
    if any(r.level == "error" for r in results):
        raise RuntimeError("確認時的資料與預檢不同")
    house = dl.warehouse(ctx, batch.params["warehouse_id"], active=False)
    by_date: dict[date, list[_Good]] = {}
    for g in good:
        by_date.setdefault(g.date, []).append(g)
    ids: list[str] = []
    written: set[tuple[str, str]] = set()
    touched: set[uuid.UUID] = set()
    for d in sorted(by_date):
        group = by_date[d]
        doc = store_sales.post_sale(
            ctx,
            warehouse_id=house.id,
            business_date=d,
            batch_id=batch.id,
            lines=[g.line for g in group],
        )
        ids.append(str(doc.id))
        for g in group:
            touched.update(pid for pid, _ in g.parts)
            if g.key in written:
                continue
            written.add(g.key)
            ctx.db.add(
                StoreSaleKeyRow(
                    company_id=doc.workspace_id,
                    key_kind=g.key[0],
                    key=g.key[1],
                    store_sale_id=doc.id,
                )
            )
        ctx.db.flush()
    data = {"store_sale_ids": ids, "negative_items": _negative_items(ctx, house, touched)}
    # 全部都是已匯入過的列時不建立單據，命令結果是空字串（批次的 result 仍有空的 store_sale_ids）
    return CommitResult(ids[0] if ids else "", data)


def _notices(ctx: CommandContext, batch: ImpBatchRow, rows: list[ImpRowRow]) -> list[str]:
    values = [r.values for r in rows if not r.skipped and r.values]
    if not values:
        return []
    has_invoice = any(v.get("invoice_no") for v in values)
    has_txn = any(v.get("txn_no") for v in values)
    out: list[str] = []
    if not has_invoice and not has_txn:
        out.append(NO_KEYS_NOTICE)
    if not has_invoice:
        out.append(NO_INVOICE_NOTICE)
    return out


STORE_SALE_KIND = ImportKind(
    kind=KIND,
    module="retail",
    permission="retail:write",
    read_permission="retail:read",
    label="門市銷售",
    fields=(
        FieldDef("date", "日期", True, "date"),
        FieldDef("item_key", "商品編號或條碼", True, "text"),
        FieldDef("qty", "數量", True, "number"),
        FieldDef("amount", "含稅金額", True, "number"),
        FieldDef("invoice_no", "發票號碼", False, "text"),
        FieldDef("invoice_date", "發票日期", False, "date"),
        FieldDef("txn_no", "交易序號", False, "text"),
        FieldDef("member", "會員編號或手機", False, "text"),
        FieldDef(
            "payment",
            "付款方式",
            False,
            "enum",
            store_sales.PAYMENTS,
            tuple(store_sales.PAYMENT_LABELS[p] for p in store_sales.PAYMENTS),
        ),
        FieldDef("unit_price", "單價", False, "number"),
        FieldDef("discount", "折扣", False, "number"),
        FieldDef("buyer_tax_id", "買方統編", False, "text"),
        FieldDef(
            "invoice_status", "發票狀態", False, "enum", ("valid", "voided"), ("有效", "作廢")
        ),
    ),
    max_rows=50000,
    params=_params,
    precheck=_precheck,
    commit=_commit,
    template_columns=SAMPLE_HEADER,
    messages={
        "item_not_found": "找不到「{key}」這項商品（比對商品編號或條碼，要完全相同）",
        "qty_invalid": "數量「{value}」不正確：不能是 0、最多 4 位小數，不能有小數的商品要填整數",
        "amount_invalid": "含稅金額「{value}」不正確：銷售的金額不能是負數，退貨（數量為負）的金額"
        "要是負數或 0",
        "bundle_empty": "組合商品「{key}」還沒有設定組成，請先到商品頁設定組成的單品",
        "lot_unavailable": "「{item}」要管批號，但還沒有任何批號；請先進貨或期初開帳建立批號",
        "before_opening": "{message}",
        "period_closed": "{message}",
        "period_locked": "{message}",
        "invoice_no_invalid": "發票號碼「{value}」格式不正確：要是 2 個英文字母加 8 位數字，"
        "例如 AB-12345678",
        "duplicate_invoice": "發票 {invoice_no} 已經匯入過了，這次會略過",
        "duplicate_txn": "交易序號 {txn_no} 在同一家門市、同一天已經匯入過了，這次會略過",
        "duplicate_file": "這份檔案已經匯入過了，這次會略過",
        "negative_stock": "匯入後「{warehouse}」的「{item}」庫存會變成 {after}"
        "（門市銷售允許先賣後補，請記得補進貨或盤點）",
    },
    notices=_notices,
    field_labels=_labels,
)

register_kind(STORE_SALE_KIND)


# --- 範例檔 -----------------------------------------------------------------------------


def sample_csv(ctx: CommandContext) -> bytes:
    """表頭「日期,條碼,數量,含稅金額,發票號碼,付款方式」，公司前 3 項有條碼的商品各一列
    今天的資料（UTF-8 BOM）。只讀，不建立任何資料。"""
    company = ctx.require_workspace()
    rows = ctx.db.execute(
        select(ItemRow)
        .where(ItemRow.workspace_id == company.id, ItemRow.archived_at.is_(None))
        .where(ItemRow.barcode.is_not(None), ItemRow.item_type != "service")  # type: ignore[union-attr]
        .order_by(ItemRow.seq)
        .limit(SAMPLE_ROWS)
    ).scalars()
    today = dl.today(ctx)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(SAMPLE_HEADER)
    for item in rows:
        price = round_half_up(Decimal(item.sale_price_minor) / 100)
        writer.writerow([today.strftime("%Y/%m/%d"), item.barcode, "1", str(price), "", "cash"])
    return buf.getvalue().encode("utf-8-sig")
