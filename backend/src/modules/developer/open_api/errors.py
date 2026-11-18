"""開放 API 的錯誤代碼表與錯誤格式（子專案 5 §5.11、裁定 R-23、R-25）。

- `ERROR_CODES`：開放 API 會回的錯誤代碼、狀態碼、標題與修正方式（給官網工程師看的白話中文）。
  公開文件頁以 `GET /api/open/v1/errors` 讀取（前端不另存一份），OpenAPI 文件也以
  `x-error-codes` 附上同一份。
- 錯誤格式沿用現有的 `{"error": {"code", "message", "detail"?, "retry_after_ms"?}}`，另加
  `doc_url = f"{APP__PUBLIC_URL or ''}/#/developers?error={code}"`（裁定 R-23：前端是 hash
  路由，文件頁依 `error` 參數捲到 `id="error-<code>"`）。
- 錯誤訊息與 `detail` 一律不帶請求內容的值（可能是個資）。
"""

import json
from dataclasses import asdict, dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.config.settings import Settings
from src.core.problem import Problem
from src.middleware import errors as base_errors


@dataclass(frozen=True)
class ErrorCode:
    code: str
    status: int
    title: str
    fix: str


ERROR_CODES: tuple[ErrorCode, ...] = (
    ErrorCode(
        "api_key_invalid",
        401,
        "API 金鑰無效",
        "確認 Authorization 標頭是「Bearer <金鑰>」，而且金鑰沒有被撤銷或過期；"
        "遺失金鑰時請老闆在「開發者」頁建立一把新的",
    ),
    ErrorCode(
        "api_key_wrong_environment",
        401,
        "金鑰與環境不符",
        "erp_test_ 開頭的金鑰只能呼叫沙盒，erp_live_ 開頭的只能呼叫正式環境",
    ),
    ErrorCode(
        "ip_not_allowed",
        403,
        "來源 IP 不在白名單",
        "從白名單內的伺服器呼叫，或請老闆在金鑰設定加入這個 IP",
    ),
    ErrorCode(
        "scope_missing",
        403,
        "金鑰沒有這個權限範圍",
        "detail.missing 是缺少的權限範圍；請建立一把含有這個權限的新金鑰",
    ),
    ErrorCode(
        "module_disabled",
        403,
        "公司沒有啟用這項功能",
        "請公司老闆在公司設定啟用「通路」模組後再呼叫",
    ),
    ErrorCode(
        "rate_limit",
        429,
        "呼叫太頻繁",
        "依 Retry-After 標頭（或 detail.retry_after_ms）等待後再送",
    ),
    ErrorCode(
        "idempotency_key_required",
        422,
        "缺少 Idempotency-Key",
        "寫入請求一定要帶 Idempotency-Key 標頭（1–100 字元的英數字或 _ . : -），"
        "重送同一個請求時用同一個值",
    ),
    ErrorCode(
        "idempotency_conflict",
        409,
        "同一個 Idempotency-Key 用在不同的請求",
        "每個不同的請求用新的 Idempotency-Key；只有重送一模一樣的請求才沿用",
    ),
    ErrorCode("json_invalid", 422, "本文不是合法的 JSON", "以 UTF-8 送出 JSON 物件"),
    ErrorCode(
        "body_limit",
        413,
        "請求本文太大",
        "建立訂單的本文最多 256 KB、其他請求 32 KB；品項太多時請拆成多張訂單",
    ),
    ErrorCode(
        "payload_invalid",
        422,
        "請求內容格式不正確",
        "detail.field 是第一個不符的欄位位置，請對照 OpenAPI 文件的欄位型別與必填規則",
    ),
    ErrorCode(
        "query_invalid",
        422,
        "查詢參數不正確",
        "檢查 cursor 是否原樣使用上一頁回傳的 next_cursor、時間是否帶時區、limit 是否在範圍內",
    ),
    ErrorCode(
        "payment_unpaid",
        422,
        "訂單還沒有收款",
        "請在收款後再送單（payment.status = paid）；貨到付款、超商取貨付款請用 cod",
    ),
    ErrorCode(
        "quantity_invalid",
        422,
        "數量格式不正確",
        'quantity 用整數或十進位字串（例如 2 或 "1.5"），最多 4 位小數，不要用 JSON 浮點數',
    ),
    ErrorCode(
        "amount_not_integer",
        422,
        "品項金額不是整數元",
        "unit_price_cents × quantity 必須是 100 的倍數（新臺幣整數元）",
    ),
    ErrorCode(
        "amount_mismatch",
        422,
        "訂單金額對不起來",
        "品項金額合計（扣掉 line_discount）要等於 items_total，"
        "items_total + shipping_fee_buyer − seller_discount 要等於 order_total；"
        "detail.computed 是本系統算出來的數字",
    ),
    ErrorCode(
        "product_unknown",
        422,
        "找不到商品編號",
        "detail.codes 是對不上的編號；品項的 code 要填本系統的商品編號"
        "（GET /products 可以查），已封存的商品不能下單",
    ),
    ErrorCode(
        "tax_id_invalid",
        422,
        "買方統一編號不正確",
        "invoice_hint.buyer_tax_id 要是 8 碼數字且檢查碼正確；個人買家不要填",
    ),
    ErrorCode(
        "carrier_type_invalid",
        422,
        "載具類型不正確",
        "invoice_hint.carrier_type 只能是 3J0002（手機條碼）、CQ0001（自然人憑證）或 vendor"
        "（會員載具）；有 carrier_id 時一定要有 carrier_type",
    ),
    ErrorCode(
        "fields_invalid",
        422,
        "欄位太長或格式不正確",
        "detail.field 是不符的欄位；縮短內容後再送",
    ),
    ErrorCode(
        "order_conflict",
        409,
        "訂單已經建立，內容不能用重送修改",
        "同一個 external_order_id 只能建立一次；要修改請先取消再用新的訂單編號送出",
    ),
    ErrorCode(
        "order_missing",
        404,
        "找不到這張訂單",
        "確認 external_order_id 與建立訂單時相同（大小寫有分別），而且是用同一個官網的金鑰查詢",
    ),
    ErrorCode(
        "already_shipped",
        409,
        "訂單已經出貨，不能取消",
        "已出貨的訂單請買家走退貨流程，由店家在本系統開銷貨退回單",
    ),
    ErrorCode(
        "channel_account_required",
        409,
        "金鑰沒有綁定官網",
        "請老闆在「開發者」頁建立綁定自家官網通路帳號的金鑰",
    ),
    ErrorCode(
        "record_archived",
        409,
        "官網通路帳號已封存",
        "封存的官網不再接收訂單；請老闆恢復通路帳號或建立新的官網與金鑰",
    ),
    ErrorCode(
        "warehouse_unknown",
        422,
        "找不到倉庫代號",
        "warehouse_code 要填本系統的倉庫代號；不填時是所有可出貨倉庫的合計",
    ),
    ErrorCode(
        "record_limit",
        422,
        "資料筆數已達這個環境的上限",
        "沙盒最多 500 筆訂單：請建立新的模擬工作區再測試；正式環境請聯絡店家",
    ),
    ErrorCode(
        "return_url_not_allowed",
        422,
        "選店導回網址的網域沒有登記",
        "return_url 要是 http(s) 完整網址，網域要加在金鑰的「選店導回網域」",
    ),
    ErrorCode(
        "logistics_not_configured",
        409,
        "店家還沒有設定超商選店",
        "店家要先在本系統設定綠界物流帳號（API 憑證與超商寄送方式）；請聯絡店家",
    ),
    ErrorCode(
        "public_url_missing",
        409,
        "店家的系統還沒有設定對外網址",
        "超商選店需要店家設定系統的對外網址（APP__PUBLIC_URL）；請聯絡店家",
    ),
    ErrorCode(
        "sub_type_invalid",
        422,
        "這個超商類型目前沒有開放",
        "正式環境的 sub_type 只接受 FAMI、UNIMART、HILIFE、FAMIC2C、UNIMARTC2C、HILIFEC2C、"
        "OKMARTC2C",
    ),
    ErrorCode(
        "cvs_session_expired",
        410,
        "選店連結已經過期或用過",
        "選店連結 30 分鐘內有效、只能用一次；請重新建立選店連結",
    ),
    ErrorCode(
        "sandbox_transition",
        409,
        "沙盒訂單現在不能模擬這個事件",
        "出貨要已接單；送達與退回要已出貨且還沒退回（退回後狀態仍是 shipped）；開立發票只能一次。"
        "detail.allowed 是現在可以模擬的事件",
    ),
    ErrorCode(
        "not_available_in_production",
        404,
        "這項功能在這個環境沒有開放",
        "確認呼叫的是正確的環境（正式或沙盒）；功能尚未開放時請聯絡店家",
    ),
    ErrorCode("not_found", 404, "找不到這個 API", "對照 OpenAPI 文件確認路徑與 /api/open/v1 前綴"),
    ErrorCode("method_invalid", 405, "這個 API 不支援這個方法", "對照 OpenAPI 文件確認 HTTP 方法"),
    ErrorCode(
        "internal_error",
        500,
        "伺服器暫時無法處理",
        "稍後以同一個 Idempotency-Key 重送；持續發生時請聯絡店家",
    ),
)


def catalogue() -> list[dict[str, object]]:
    """`[{code, status, title, fix}]`（`GET /errors` 與 OpenAPI 的 `x-error-codes`）。"""
    return [asdict(e) for e in ERROR_CODES]


def doc_url(settings: Settings, code: str) -> str:
    """文件中這個錯誤的說明（裁定 R-23）。"""
    return f"{settings.app.public_url or ''}/#/developers?error={code}"


def _with_doc_url(request: Request, response: JSONResponse) -> JSONResponse:
    """在既有的錯誤格式加上 `doc_url`（狀態碼與標頭不變）。"""
    body = json.loads(bytes(response.body))
    error = body.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        error["doc_url"] = doc_url(request.app.state.settings, error["code"])
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    return JSONResponse(body, status_code=response.status_code, headers=headers)


async def _problem(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, Problem):
        raise exc
    return _with_doc_url(request, base_errors.problem_response(exc))


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    return _with_doc_url(request, await base_errors._handle_http_error(request, exc))


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    return _with_doc_url(request, await base_errors._handle_validation_error(request, exc))


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    return _with_doc_url(request, await base_errors._handle_unexpected(request, exc))


def register_doc_handlers(app: FastAPI) -> None:
    """先登記與主應用相同的錯誤處理器（裁定 R-22：子應用的例外不會經過主應用的處理器），
    再以加上 `doc_url` 的版本取代。"""
    base_errors.register_error_handlers(app)
    app.add_exception_handler(Problem, _problem)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _unexpected)
