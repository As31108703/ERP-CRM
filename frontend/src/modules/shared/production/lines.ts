import type { EditableLine } from "../../../api/types";

let counter = 0;

export function blankLine(): EditableLine {
  counter += 1;
  return { key: `ln-${counter}`, item_id: null, text: "", qty: "", unit_price: "", warehouse_id: "", lot_no: "", note: "", invalid: false };
}
