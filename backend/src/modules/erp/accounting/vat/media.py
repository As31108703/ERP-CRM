"""進銷項媒體申報檔（每筆 81 位元組固定長度；格式見 `media_layout`，那張欄位表是唯一的格式來源）。

- `input_rows(db, company_id, period) -> list[MediaInput]`：本期計入 401 的進項憑證（與 `compute`
  同一份 `counted_input_docs`，金額扣掉已作廢的來源）。退出折讓（格式 23／24）寫**原發票**的號碼
  （Task 10 偏差 3：`original_doc_id` → 原憑證的號碼），扣抵代號也取原發票的（與 401 歸類相同）。
- `render_media(filer, period, input_docs, output_rows) -> bytes`：先進項、再銷項，各依傳入的順序；
  流水號從 `0000001` 起依序編列。
  - 進項：格式代號取 `acc_input_doc.format_code`；買受人＝本公司統編、銷售人＝賣方統編；課稅別 1；
    扣抵代號依憑證。格式 22 勾了「金額含稅」（`amount_includes_tax`，二聯式收銀機發票、
    交通票根）的寫含稅金額、稅額 0，其他照未稅與稅額寫（Ruling T19-m4，法規待查證）。
  - 銷項：格式代號依 `OUTPUT_FORMAT_CODE` 由發票種類轉換，不在表內時 `MediaError`（不靜默略過）；
    買受人＝買方統編（沒有時空白）、銷售人＝本公司統編；作廢的發票課稅別 `F`，買受人、金額、稅額為
    空白或 0；二聯式收銀機發票（32）與買受人不是營業人（沒有統編）的應稅發票銷售額含稅、稅額
    填 0（`media_layout.inclusive`）；零稅率寫通關方式註記。混合稅別的發票
    由來源拆成多列（號碼相同），每列各寫一筆。
  - 資料所屬年月是憑證開立的年月（第十八點（四）），不是申報期別。
- `parse_media(data) -> list[dict[欄位鍵, 原始文字]]`（測試用）。

資料不能寫進固定格式時（號碼不是字軌號碼、統編不是 8 位數字、金額超過位數、非 ASCII 字元）拋
`MediaError`（白話訊息，下載時回 409）。
"""

import re
import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlmodel import Session

from src.modules.erp.accounting.vat import compute, input_docs
from src.modules.erp.accounting.vat import media_layout as layout
from src.modules.erp.accounting.vat.form401 import Filer
from src.modules.erp.accounting.vat.input_docs import InputDocRow
from src.modules.erp.accounting.vat.media_layout import MediaField
from src.modules.erp.accounting.vat.output_sources import VatDetailRow

ROC_OFFSET = 1911
_TAX_ID = re.compile(r"[0-9]{8}", re.ASCII)
# 發票字軌（2 個英文字）＋號碼（8 位數字）；公用事業載具流水號 BB＋8 位英數字（格式 25）
_INVOICE_NO = re.compile(r"[A-Z]{2}[0-9]{8}", re.ASCII)
_CARRIER_NO = re.compile(r"BB[0-9A-Z]{8}", re.ASCII)
# 可以寫「其他憑證號碼」（10 位文數字）的格式：載有稅額之其他憑證與它的退出折讓
OTHER_DOC_FORMATS = frozenset({"22", "24"})


class MediaError(ValueError):
    """資料寫不進媒體檔的固定格式（訊息是給使用者看的白話）。"""


@dataclass(frozen=True)
class MediaInput:
    format_code: str
    doc_date: date
    seller_tax_id: str
    doc_no: str
    net: int
    tax: int
    deduction_code: str
    # 退出折讓（23／24）自己的證明單號碼（`doc_no` 是原發票號碼）；其他格式 None
    allowance_no: str | None = None


# --- 進項 -------------------------------------------------------------------------------------


def input_rows(db: Session, company_id: uuid.UUID, period: str) -> list[MediaInput]:
    counted, _excluded = compute.counted_input_docs(db, company_id, period)
    wanted = {c.row.original_doc_id for c in counted if c.row.original_doc_id is not None}
    originals: dict[uuid.UUID, InputDocRow] = {}
    if wanted:
        originals = {
            r.id: r
            for r in db.execute(
                select(InputDocRow).where(
                    InputDocRow.company_id == company_id,
                    InputDocRow.id.in_(wanted),  # type: ignore[attr-defined]
                )
            ).scalars()
        }
    out: list[MediaInput] = []
    for c in counted:
        row = c.row
        original = originals.get(row.original_doc_id) if row.original_doc_id else None
        # 格式 22 勾了「金額含稅」（二聯式收銀機發票、交通票根）：寫含稅金額、稅額 0
        # （Ruling T19-m4，法規待查證；401 的可扣抵稅額不受影響）
        inclusive = row.amount_includes_tax and row.format_code == input_docs.TAX_INCLUDED_FORMAT
        out.append(
            MediaInput(
                format_code=row.format_code,
                doc_date=row.doc_date,
                seller_tax_id=row.seller_tax_id,
                doc_no=original.doc_no if original is not None else row.doc_no,
                net=c.net + c.tax if inclusive else c.net,
                tax=0 if inclusive else c.tax,
                deduction_code=(
                    original.deduction_code if original is not None else row.deduction_code
                ),
                allowance_no=row.doc_no if original is not None else None,
            )
        )
    return out


# --- 格式化 -----------------------------------------------------------------------------------


def _field(field: MediaField, value: object, what: str) -> str:
    text = "" if value is None else str(value)
    if not text.isascii():
        raise MediaError(f"{what}的「{field.name}」有中文或全形字，媒體檔只能寫英數字")
    if field.numeric:
        if not text.isdigit():
            raise MediaError(f"{what}的「{field.name}」不能是負數或非數字（{text}）")
        text = text.zfill(field.width)
    else:
        text = text.ljust(field.width)
    if len(text) > field.width:
        raise MediaError(f"{what}的「{field.name}」超過 {field.width} 位（{text.strip()}）")
    return text


def _record(values: dict[str, object], what: str) -> bytes:
    line = "".join(_field(f, values.get(f.key), what) for f in layout.FIELDS)
    assert len(line) == layout.RECORD_LENGTH
    return line.encode(layout.ENCODING)


def _tax_id(value: str | None, what: str, label: str) -> str:
    if value is None or _TAX_ID.fullmatch(value) is None:
        raise MediaError(f"{what}的{label}不是 8 位數字的統一編號（{value or '空白'}）")
    return value


def _doc_no(format_code: str, value: str, what: str) -> str:
    number = value.strip().upper()
    if _INVOICE_NO.fullmatch(number) is not None:
        return number
    if format_code == "25" and _CARRIER_NO.fullmatch(number) is not None:
        return number
    if format_code in OTHER_DOC_FORMATS and number.isascii() and 0 < len(number) <= 10:
        return number
    raise MediaError(
        f"{what}的號碼 {value} 不是發票字軌號碼（2 個英文字加 8 位數字），媒體檔沒辦法寫入；"
        "請更正號碼後重新準備"
    )


def _month(d: date) -> tuple[str, str]:
    return f"{d.year - ROC_OFFSET:03d}", f"{d.month:02d}"


def _input_record(filer: Filer, serial: int, row: MediaInput, our_tax_id: str) -> dict[str, object]:
    what = f"進項憑證 {row.doc_no}"
    if row.deduction_code not in ("1", "2", "3", "4"):
        raise MediaError(f"{what}的扣抵代號不正確（{row.deduction_code}）")
    year, month = _month(row.doc_date)
    return {
        "format_code": row.format_code,
        "tax_registration_no": filer.tax_registration_no,
        "serial": f"{serial:07d}",
        "year": year,
        "month": month,
        "buyer": our_tax_id,
        "seller": _tax_id(row.seller_tax_id, what, "賣方"),
        "doc_no": _doc_no(row.format_code, row.doc_no, what),
        "amount": row.net,
        "tax_category": "1",
        "tax": row.tax,
        "deduction_code": row.deduction_code,
    }


def output_format(kind: str) -> str:
    try:
        return layout.OUTPUT_FORMAT_CODE[kind]
    except KeyError:
        raise MediaError(f"銷項發票種類 {kind} 沒有對應的媒體檔格式代號") from None


def _output_record(
    filer: Filer, serial: int, row: VatDetailRow, our_tax_id: str
) -> dict[str, object]:
    code = output_format(row.invoice_kind)
    what = f"銷項發票 {row.invoice_no}"
    year, month = _month(row.invoice_date)
    values: dict[str, object] = {
        "format_code": code,
        "tax_registration_no": filer.tax_registration_no,
        "serial": f"{serial:07d}",
        "year": year,
        "month": month,
        "seller": our_tax_id,
        "doc_no": _doc_no(code, row.invoice_no, what),
    }
    if row.voided:
        values.update({"tax_category": layout.VOIDED, "amount": 0, "tax": 0})
        return values
    if row.tax_category not in ("1", "2", "3"):
        raise MediaError(f"{what}的課稅別不正確（{row.tax_category}）")
    buyer = row.buyer_tax_id or None
    if buyer is not None:
        _tax_id(buyer, what, "買方")
    amount, tax = row.net, row.tax
    if layout.inclusive(code, row.tax_category, buyer):
        amount, tax = row.net + row.tax, 0
    customs = None
    if row.tax_category == "2" and row.customs is not None:
        if row.customs not in layout.CUSTOMS_MARKS:
            raise MediaError(f"{what}的通關方式不正確（{row.customs}）")
        customs = row.customs
    values.update(
        {
            "buyer": buyer,
            "amount": amount,
            "tax_category": row.tax_category,
            "tax": tax,
            "customs_mark": customs,
        }
    )
    return values


def render_media(
    filer: Filer, period: str, input_docs: list[MediaInput], output_rows: list[VatDetailRow]
) -> bytes:
    """`period` 是申報的期別（契約參數）；每筆記錄的所屬年月取憑證日期，不是期別。"""
    del period
    our = _tax_id(filer.tax_id, "公司", "統一編號")
    lines: list[bytes] = []
    serial = 0
    for row in input_docs:
        serial += 1
        lines.append(_record(_input_record(filer, serial, row, our), f"進項憑證 {row.doc_no}"))
    for out in output_rows:
        serial += 1
        lines.append(_record(_output_record(filer, serial, out, our), f"銷項發票 {out.invoice_no}"))
    return b"".join(line + layout.LINE_END for line in lines)


def parse_media(data: bytes) -> list[dict[str, str]]:
    if not data:
        return []
    if not data.endswith(layout.LINE_END):
        raise ValueError("媒體檔每筆要以 CRLF 結尾")
    out: list[dict[str, str]] = []
    for line in data[: -len(layout.LINE_END)].split(layout.LINE_END):
        if len(line) != layout.RECORD_LENGTH:
            raise ValueError(f"媒體檔每筆要是 {layout.RECORD_LENGTH} 位元組，這筆是 {len(line)}")
        text = line.decode(layout.ENCODING)
        out.append({f.key: text[f.start - 1 : f.end] for f in layout.FIELDS})
    return out
