/**
 * 條款內容（後端的 Markdown）轉成「區塊」，由 `ui/MarkdownText.vue` 以一般的文字插值呈現。
 *
 * 不產生 HTML、不用 `v-html`：所有文字都經 Vue 的文字插值輸出，內容裡的 `<script>`、事件屬性或
 * `javascript:` 連結都只會原樣顯示成文字，沒有注入的可能，也就不需要另外的 HTML 淨化套件。
 * 只支援條款會用到的子集：標題（`#`）、段落（段落內的換行保留）、項目清單（`-`／`*`）、
 * 編號清單（`1.`）與粗體（`**…**`）。連結 `[文字](網址)` 顯示成「文字（網址）」，不做成可點的連結。
 */

export interface InlinePart {
  text: string;
  strong: boolean;
}

export type MarkdownBlock =
  | { type: "heading"; level: number; parts: InlinePart[] }
  | { type: "paragraph"; parts: InlinePart[] }
  | { type: "list"; ordered: boolean; items: InlinePart[][] };

// 所有樣式都是線性時間（沒有可以互相重疊的量詞），很長的空白或括號也不會讓頁面卡住
const HEADING = /^(#{1,6})[ \t]+(.*)$/;
const BULLET = /^\s*[-*+]\s+(.*)$/;
const NUMBERED = /^\s*\d{1,3}[.)]\s+(.*)$/;
const LINK = /\[([^[\]\n]*)\]\(([^()\s]*)\)/g;

/** 標題文字去掉結尾的 `#`（前面要有空白才算結尾標記）與空白；以迴圈處理，不用回溯的樣式。 */
function headingText(raw: string): string {
  let text = raw.trimEnd();
  let end = text.length;
  while (end > 0 && text[end - 1] === "#") end--;
  if (end < text.length && (end === 0 || text[end - 1] === " " || text[end - 1] === "\t")) text = text.slice(0, end).trimEnd();
  return text;
}

/** 行內：連結改成「文字（網址）」，`**粗體**` 分段；其餘照原樣。 */
export function inlineParts(source: string): InlinePart[] {
  const text = source.replace(LINK, (_m, label: string, url: string) => (url ? `${label}（${url}）` : label));
  const parts: InlinePart[] = [];
  const pieces = text.split("**");
  // 成對的 ** 才算粗體；落單的 ** 照原樣保留
  const paired = pieces.length % 2 === 1;
  pieces.forEach((piece, i) => {
    const strong = paired && i % 2 === 1;
    const value = !paired && i > 0 ? `**${piece}` : piece;
    if (value) parts.push({ text: value, strong });
  });
  return parts;
}

/**
 * 把 Markdown 切成區塊。標題的層級加 `shift`（頁面本身已有 h1，文件裡的 `#` 從 h2 開始），最多 h6。
 */
export function markdownBlocks(source: string, shift = 1): MarkdownBlock[] {
  const blocks: MarkdownBlock[] = [];
  let para: string[] = [];
  let list: { ordered: boolean; items: InlinePart[][] } | null = null;

  const flush = () => {
    if (para.length) blocks.push({ type: "paragraph", parts: inlineParts(para.join("\n")) });
    para = [];
    if (list) blocks.push({ type: "list", ...list });
    list = null;
  };

  for (const raw of source.replace(/\r\n?/g, "\n").split("\n")) {
    const line = raw.trimEnd();
    if (!line.trim()) {
      flush();
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      flush();
      blocks.push({ type: "heading", level: Math.min(6, heading[1].length + shift), parts: inlineParts(headingText(heading[2])) });
      continue;
    }
    const bullet = BULLET.exec(line);
    const numbered = bullet ? null : NUMBERED.exec(line);
    const item = bullet ?? numbered;
    if (item) {
      const ordered = numbered !== null;
      if (para.length || (list && list.ordered !== ordered)) flush();
      list ??= { ordered, items: [] };
      list.items.push(inlineParts(item[1]));
      continue;
    }
    if (list) {
      // 清單項目的續行（縮排）併到上一項；沒有縮排就是新段落
      if (/^\s/.test(raw) && list.items.length) {
        const last = list.items[list.items.length - 1];
        last.push(...inlineParts(`\n${line.trim()}`));
        continue;
      }
      flush();
    }
    para.push(line);
  }
  flush();
  return blocks;
}
