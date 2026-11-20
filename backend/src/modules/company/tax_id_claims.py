"""統一編號申請（子專案 6 計畫裁定 17，SP1 交接）：統一編號已被別人先建立公司時，真正的公司
（登記的負責人）提出申請，由平台人工核對公司登記資料後釋出（`platform_admin.tax_id_claims`）。

`POST /api/v1/company/tax-id-claims {tax_id, note?}`（帳號層級，`CommandPipeline.auth_write`）：
- 統一編號必須合法，而且已被一家未釋出的公司使用（否則 422 `tax_id_not_taken`，直接建立公司）；
- 同一個帳號對同一個統一編號只能有一筆處理中的申請（409 `tax_id_claim_exists`）；
- 每個帳號每天 3 次（`login_attempt` 範圍 `tax_id_claim`，超過 429 `rate_limit`，不計數）。
回應 202 `{id, status, message}`。平台稽核記一筆 `tax_id_claim.created`（只有申請 id）。
"""

from typing import Any

from sqlalchemy import text

from src.core.problem import Problem, ensure
from src.modules.auth import service as auth_service
from src.modules.auth import throttle
from src.modules.company import tax_id as tax_ids
from src.platform import platform_audit

CLAIM = "company.tax_id_claim"
CREATED = "tax_id_claim.created"
NOTE_MAX = 500
RECEIVED_MESSAGE = "已收到申請。我們會以 email 聯絡您核對公司登記資料"

_HELD = text("SELECT 1 FROM workspace WHERE tax_id = :t AND tax_id_released_at IS NULL LIMIT 1")
_INSERT = text(
    "INSERT INTO tax_id_claim (tax_id, claimant_account_id, note, status, created_at) "
    "VALUES (:t, :a, :note, 'open', :now) "
    "ON CONFLICT (claimant_account_id, tax_id) WHERE status = 'open' DO NOTHING RETURNING id"
)


def claim(ctx: auth_service.AuthContext, body: dict[str, Any]) -> dict[str, Any]:
    account, _session = ctx.require()
    ensure(set(body) <= {"tax_id", "note"} and "tax_id" in body, 422, "payload_invalid", "參數不符")
    tax_id = tax_ids.validate(body["tax_id"])
    raw_note = body.get("note", "")
    ensure(
        isinstance(raw_note, str) and len(raw_note.strip()) <= NOTE_MAX,
        422,
        "payload_invalid",
        f"說明最多 {NOTE_MAX} 字",
    )
    assert isinstance(raw_note, str)
    if ctx.db.execute(_HELD, {"t": tax_id}).first() is None:
        raise Problem(422, "tax_id_not_taken", "這個統一編號目前沒有公司使用，可以直接建立公司")
    throttle.hit_tax_id_claim(ctx.db, account.id, ctx.now)
    claim_id = ctx.db.execute(
        _INSERT, {"t": tax_id, "a": account.id, "note": raw_note.strip(), "now": ctx.now}
    ).scalar()
    if claim_id is None:
        raise Problem(
            409,
            "tax_id_claim_exists",
            "你已經申請過這個統一編號，我們核對後會以 email 通知你",
        )
    platform_audit.record(ctx.db, action=CREATED, detail={"claim_id": claim_id}, at=ctx.now)
    return {"id": claim_id, "status": "open", "message": RECEIVED_MESSAGE}
