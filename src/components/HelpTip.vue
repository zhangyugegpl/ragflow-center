<script setup>
import { ref } from 'vue'
import { ElTooltip } from 'element-plus'

defineProps({ label: { type: String, default: '注意事项' }, content: { type: String, default: '' } })
const tooltip = ref()
</script>

<template>
  <ElTooltip ref="tooltip" :trigger="['hover', 'focus', 'click']" :trigger-keys="['Enter', 'Space']" effect="light" placement="top" popper-class="help-tip-popper" :show-after="100" enterable>
    <template #content><slot>{{ content }}</slot></template>
    <button type="button" class="help-tip" :aria-label="`查看${label}注意事项`" @keydown.esc.stop="tooltip?.hide()"><span class="help-tip__mark" aria-hidden="true">!</span></button>
  </ElTooltip>
</template>

<style scoped>
.help-tip{display:inline-flex;align-items:center;justify-content:center;flex-shrink:0;min-width:24px;min-height:24px;padding:3px;margin-left:4px;border:0;border-radius:50%;background:transparent;color:var(--muted);line-height:1;vertical-align:.12em;transform:translateY(-2px)}.help-tip__mark{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border:1px solid currentColor;border-radius:50%;background:var(--surface-soft);font-size:12px;font-weight:600;line-height:1}.help-tip:focus-visible{outline:2px solid var(--focus);outline-offset:2px}@media(pointer:coarse){.help-tip{min-width:44px;min-height:44px}}
</style>

<style>
.help-tip-popper.el-popper{max-width:min(360px,calc(100vw - 32px));padding:10px 12px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:13px;font-weight:400;line-height:1.7;white-space:normal;overflow-wrap:anywhere}.help-tip-popper.el-popper .el-popper__arrow::before{background:var(--surface);border-color:var(--border)}.help-tip-popper p{margin:0}.help-tip-popper p+p{margin-top:8px}
</style>
