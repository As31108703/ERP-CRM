"""401 申報書檔（格式見 `form401_layout`，那張欄位表是唯一的格式來源）。

- `amounts(result) -> {401 代號: 金額}`：由 `VatResult` 算出申報書每一個代號的金額（試算表 PDF 也讀
  這份，不在兩處各算一次）。系統沒有的項目（免用發票、特種稅額、購買國外勞務、海關代徵等）為 0。
- `render(filer, period, result) -> bytes`：一筆記錄、112 欄、UTF-8 無 BOM、以「|」分隔、CRLF 結尾；
  數字欄左補 0 到長度，文字欄不補空白（附件六：移除欄位前後的多餘空白），超過長度時 ValueError。
- `parse(data) -> list[str]`：拆回 112 個欄位值（測試用）。

**銷項的歸類**（`VatResult.output.rows` 的鍵 → 401 代號）：`triplicate` → 1／2、`einvoice` → 5／6、
`duplicate`（二聯式，未稅與內含稅額，見 `compute.output_rows`）→ 9／10、`returns` → 17／18、
零稅率非經海關 → 7、經海關 → 15、零稅率退回 → 19、免稅 → 8（未查證：彙總沒有分免稅銷售的發票
種類，第一版都填「收銀機發票（三聯式）及電子發票」）、免稅退回 → 20。

**留抵與退稅**：113（得退稅限額）、114（應退稅額）、115（累積留抵 ＝ 112 − 114）取自 `compute`。
"""

from dataclasses import dataclass
from typing import Any

from src.modules.erp.accounting.settings import MONTHLY
from src.modules.erp.accounting.vat import form401_layout as layout
from src.modules.erp.accounting.vat.compute import FIXED_ASSETS, PURCHASES, VatResult
from src.modules.erp.accounting.vat.form401_layout import FieldSpec

ENCODING = "utf-8"


@dataclass(frozen=True)
class Filer:
    """申報的營業人：統一編號、申報週期與會計設定的申報人資料（沒有填的是空字串）。"""

    tax_id: str
    cycle: str
    tax_registration_no: str = ""
    county_code: str = ""
    filer_mode: str = ""
    filer_id: str = ""
    filer_name: str = ""
    phone_area: str = ""
    phone: str = ""
    phone_ext: str = ""
    agent_registration_no: str = ""


def _sum(codes: dict[str, int], plus: tuple[str, ...], minus: tuple[str, ...] = ()) -> int:
    return sum(codes[c] for c in plus) - sum(codes[c] for c in minus)


def amounts(result: VatResult) -> dict[str, int]:
    """401 每一個代號的金額（元）。"""
    out = {f.code: 0 for f in layout.FIELDS if f.code is not None}
    rows = {r["key"]: r for r in result.output["rows"]}

    def net(key: str) -> int:
        return int(rows[key]["net"])

    def tax(key: str) -> int:
        return int(rows[key]["tax"])

    out.update(
        {
            "1": net("triplicate"),
            "2": tax("triplicate"),
            "5": net("einvoice"),
            "6": tax("einvoice"),
            "9": net("duplicate"),
            "10": tax("duplicate"),
            "17": net("returns"),
            "18": tax("returns"),
            "7": net("zero_rated_non_customs"),
            "15": net("zero_rated_customs"),
            "19": net("zero_rated_returns"),
            "8": net("exempt"),
            "20": net("exempt_returns"),
        }
    )
    out["21"] = _sum(out, ("1", "5", "9", "13"), ("17",))
    out["22"] = _sum(out, ("2", "6", "10", "14"), ("18",))
    out["23"] = _sum(out, ("7", "15"), ("19",))
    out["24"] = _sum(out, ("4", "8", "12", "16"), ("20",))
    out["65"] = _sum(out, ("52", "54", "56", "58", "60", "62"), ("63",))
    out["66"] = _sum(out, ("53", "55", "57", "59", "61"), ("64",))
    out["25"] = _sum(out, ("21", "23", "24", "65"))

    by = result.input["by_category"]
    pairs = {
        "invoice": (("28", "30"), ("29", "31")),
        "einvoice": (("32", "34"), ("33", "35")),
        "other_with_tax": (("36", "38"), ("37", "39")),
        "returns": (("40", "42"), ("41", "43")),
    }
    for category, ((p_net, f_net), (p_tax, f_tax)) in pairs.items():
        cell = by[category]
        out[p_net], out[f_net] = cell[PURCHASES]["net"], cell[FIXED_ASSETS]["net"]
        out[p_tax], out[f_tax] = cell[PURCHASES]["tax"], cell[FIXED_ASSETS]["tax"]
    out["44"] = _sum(out, ("28", "32", "36"), ("40",))
    out["46"] = _sum(out, ("30", "34", "38"), ("42",))
    out["45"] = _sum(out, ("29", "33", "37"), ("41",))
    out["47"] = _sum(out, ("31", "35", "39"), ("43",))
    # 未查證：進項總金額含不得扣抵的憑證；不得扣抵沒有分進貨與固定資產，都放在進貨及費用
    out["48"] = _sum(out, ("28", "32", "36")) + int(result.input["non_deductible"]["net"])
    out["49"] = _sum(out, ("30", "34", "38"))

    out["101"] = int(result.output["total_tax"])
    out["106"] = _sum(out, ("101", "103", "104", "105"))
    out["107"] = int(result.input["deductible_tax"])
    out["108"] = int(result.carry_forward_in)
    out["110"] = _sum(out, ("107", "108", "109"))
    out["111"] = int(result.payable)
    out["112"] = int(result.refundable)
    out["113"] = int(result.refund_limit)
    out["114"] = int(result.refund)
    out["115"] = int(result.carry_forward_out)
    return out


def _numeric(spec: FieldSpec, value: int) -> str:
    if value < 0:
        if spec.attr != "S9":
            raise ValueError(f"401 第 {spec.index} 欄（{spec.name}）不能是負數：{value}")
        # 未查證：附件六沒有說明 S9 的負號表示法
        text = "-" + str(-value).zfill(spec.width - 1)
    else:
        text = str(value).zfill(spec.width)
    if len(text) > spec.width:
        raise ValueError(f"401 第 {spec.index} 欄（{spec.name}）超過 {spec.width} 位：{value}")
    return text


def _text(spec: FieldSpec, value: str) -> str:
    text = value.strip()
    if any(ch in text for ch in ("\r", "\n", layout.SEPARATOR)):
        raise ValueError(f"401 第 {spec.index} 欄（{spec.name}）有不能用的字元")
    if len(text) > spec.width:
        raise ValueError(f"401 第 {spec.index} 欄（{spec.name}）超過 {spec.width} 個字")
    return text


def values(filer: Filer, period: str, result: VatResult) -> list[str]:
    """一筆記錄的 112 個欄位值（已依欄位表格式化）。"""
    codes = amounts(result)
    header: dict[int, Any] = {
        layout.DATA_KIND: "1",
        layout.FILE_NO: "0" * 8,
        layout.TAX_ID: filer.tax_id,
        layout.PERIOD: period,
        layout.FILING_CODE: "1",
        layout.TAX_REG_NO: filer.tax_registration_no,
        layout.CONSOLIDATED: "0",
        layout.INVOICES_USED: int(result.invoices_used),
        layout.FILING_KIND: "2" if filer.cycle == MONTHLY else "1",
        layout.COUNTY: filer.county_code,
        layout.SELF_OR_AGENT: filer.filer_mode,
        layout.FILER_ID: filer.filer_id,
        layout.FILER_NAME: filer.filer_name,
        layout.PHONE_AREA: filer.phone_area,
        layout.PHONE: filer.phone,
        layout.PHONE_EXT: filer.phone_ext,
        # 自行申報者留空白（作業要點第十九點）
        layout.AGENT_NO: filer.agent_registration_no if filer.filer_mode == "2" else "",
    }
    out: list[str] = []
    for spec in layout.FIELDS:
        value = codes[spec.code] if spec.code is not None else header.get(spec.index)
        if spec.numeric:
            out.append(_numeric(spec, int(value or 0)))
        else:
            out.append(_text(spec, "" if value is None else str(value)))
    return out


def render(filer: Filer, period: str, result: VatResult) -> bytes:
    line = layout.SEPARATOR.join(values(filer, period, result)) + layout.LINE_END
    return line.encode(ENCODING)


def parse(data: bytes) -> list[str]:
    """拆回一筆記錄的欄位值；格式不對（有 BOM、不是一行 CRLF、欄數不對）時 ValueError。"""
    if data.startswith(b"\xef\xbb\xbf"):
        raise ValueError("401 申報書檔不能有 BOM")
    text = data.decode(ENCODING)
    if not text.endswith(layout.LINE_END) or text.count("\n") != 1:
        raise ValueError("401 申報書檔要是一行、以 CRLF 結尾")
    fields = text[: -len(layout.LINE_END)].split(layout.SEPARATOR)
    if len(fields) != layout.FIELD_COUNT:
        raise ValueError(f"401 申報書檔要有 {layout.FIELD_COUNT} 欄，這份是 {len(fields)} 欄")
    return fields
