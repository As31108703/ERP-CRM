/**
 * 介面字型隨前端一起打包（不向外部字型服務請求）：主入口與平台管理後台都在 main.ts
 * 最前面 import 這個檔案。中文用 Noto Sans TC 的可變字重版本（依 unicode-range 分片，瀏覽器只下載
 * 畫面用到的字）；英數的標題與等寬字型只帶拉丁字集與主題用到的字重。
 */
import "@fontsource-variable/noto-sans-tc/wght.css";
import "@fontsource/jetbrains-mono/latin-400.css";
import "@fontsource/jetbrains-mono/latin-600.css";
import "@fontsource/orbitron/latin-500.css";
import "@fontsource/orbitron/latin-700.css";
import "@fontsource/chakra-petch/latin-500.css";
import "@fontsource/chakra-petch/latin-600.css";
import "@fontsource/chakra-petch/latin-700.css";
import "@fontsource/exo-2/latin-500.css";
import "@fontsource/exo-2/latin-600.css";
import "@fontsource/exo-2/latin-700.css";
import "@fontsource/rajdhani/latin-500.css";
import "@fontsource/rajdhani/latin-600.css";
import "@fontsource/rajdhani/latin-700.css";
