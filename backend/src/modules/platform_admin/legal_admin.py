"""平台後台的條款發布（細部設計 §5.6.7，admin）。規則在 `legal.service`：

- `GET /legal`：每個版本（不含內容）、是否為目前版本、同意人數，與文件種類的選項；
- `GET /legal/{kind}/{version}`：版本的完整內容；
- `POST /legal {kind, content_md, effective_at?, material_change?, summary?}`（reauth）：發布新版本
  （版本自動加 1），重大變更要附差異摘要；
- `PATCH /legal/{kind}/{version}`：已發布的版本不能修改，一律 409 `legal_document_published`
  （資料庫的 trigger 也拒絕 UPDATE／DELETE）。
平台稽核記種類、版本與是否為重大變更，不記內容。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlmodel import Session

from src.core import clock
from src.modules.legal import service as legal_service


def publish(
    db: Session, operator_id: uuid.UUID, body: dict[str, Any], now: datetime
) -> tuple[dict[str, Any], dict[str, Any]]:
    """回傳 (回應的 result, 平台稽核的 detail)。"""
    row = legal_service.publish(db, operator_id, body, now)
    result = {"kind": row.kind, "version": row.version}
    detail = {
        **result,
        "material_change": row.material_change,
        "effective_at": clock.iso(row.effective_at),
    }
    return result, detail


def list_documents(db: Session, now: datetime) -> dict[str, Any]:
    return legal_service.admin_list(db, now)


def get_document(db: Session, kind: str, version: str) -> dict[str, Any]:
    return legal_service.admin_get(db, kind, version)


def refuse_change(db: Session, kind: str, version: str) -> None:
    legal_service.refuse_change(db, kind, version)
