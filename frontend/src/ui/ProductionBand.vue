<script setup lang="ts">
/** 正式環境色帶：頂端一條紅黃斜紋，與主題無關，任何配色下都看得到。 */
</script>

<template>
  <div class="prod-band" data-testid="env-band" aria-hidden="true" />
</template>

<style scoped>
.prod-band {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 4px;
  z-index: 1;
  pointer-events: none;
  background: repeating-linear-gradient(-45deg, #b3122e 0 12px, #ffcc00 12px 24px);
}
</style>
