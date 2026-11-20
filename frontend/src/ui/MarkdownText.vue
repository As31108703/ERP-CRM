<script setup lang="ts">
import { computed } from "vue";
import { markdownBlocks } from "../lib/markdownBlocks";

/**
 * 顯示後端的 Markdown（條款內容、發布前的預覽）。只以文字插值輸出（見 `lib/markdownBlocks`），
 * 不使用 `v-html`，內容裡的 HTML 一律顯示成文字。
 */
const props = withDefaults(defineProps<{ source: string; headingShift?: number }>(), { headingShift: 1 });
const blocks = computed(() => markdownBlocks(props.source, props.headingShift));
</script>

<template>
  <div class="md">
    <template v-for="(b, i) in blocks" :key="i">
      <component :is="`h${b.level}`" v-if="b.type === 'heading'" class="md__h">
        <template v-for="(p, j) in b.parts" :key="j"><strong v-if="p.strong">{{ p.text }}</strong><template v-else>{{ p.text }}</template></template>
      </component>
      <p v-else-if="b.type === 'paragraph'" class="md__p">
        <template v-for="(p, j) in b.parts" :key="j"><strong v-if="p.strong">{{ p.text }}</strong><template v-else>{{ p.text }}</template></template>
      </p>
      <component :is="b.ordered ? 'ol' : 'ul'" v-else class="md__list">
        <li v-for="(item, k) in b.items" :key="k">
          <template v-for="(p, j) in item" :key="j"><strong v-if="p.strong">{{ p.text }}</strong><template v-else>{{ p.text }}</template></template>
        </li>
      </component>
    </template>
  </div>
</template>

<style scoped>
.md {
  display: grid;
  gap: 10px;
  line-height: 1.75;
  overflow-wrap: anywhere;
}
.md__h {
  margin: 8px 0 0;
  font-size: 1.05rem;
  line-height: 1.4;
}
.md__p {
  margin: 0;
  white-space: pre-line;
}
.md__list {
  margin: 0;
  padding-left: 1.5em;
  display: grid;
  gap: 4px;
  white-space: pre-line;
}
</style>
