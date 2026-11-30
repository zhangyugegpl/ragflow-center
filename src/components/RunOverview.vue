<script setup>
import { computed } from 'vue'
import { formatTime } from '../utils.js'
import { summarizeRun } from '../run-overview.mjs'
import StatusBadge from './StatusBadge.vue'

const props = defineProps({ run: { type: Object, required: true }, refreshedAt: String, disabled: Boolean })
const emit = defineEmits(['next'])
const view = computed(() => summarizeRun(props.run))
const states = ['PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN']
</script>

<template>
  <section class="run-overview" aria-label="运行概览">
    <div class="overview-heading"><div><span class="hint">当前阶段</span><h2>{{ view.stage }}</h2></div><StatusBadge :status="run.status" /></div>
    <p class="overview-message">{{ view.message }}</p>
    <p v-if="run.retry_summary && !['QUEUED', 'RUNNING'].includes(run.status)" class="hint" role="status">阶段重试结果：自动恢复{{ run.retry_summary.recovered || 0 }}｜重试耗尽{{ run.retry_summary.exhausted || 0 }}｜需人工处理{{ run.retry_summary.manual_review || 0 }}。</p>
    <p class="hint refresh-time">本页最近刷新：<time v-if="refreshedAt" :datetime="refreshedAt">{{ formatTime(refreshedAt) }}</time><span v-else>尚未读取</span></p>
    <el-alert v-if="run.error" :title="`${run.error.code}：${run.error.message}`" type="warning" :closable="false" />
    <div class="operation-counts" aria-label="当前有效操作数量"><div v-for="status in states" :key="status"><StatusBadge :status="status" :label="run.kind === 'PARSE_ROUND' && status === 'UNKNOWN' ? '结果确认中' : ''" /><strong>{{ run.operation_counts?.[status] ?? '—' }}</strong></div></div>
    <p class="hint count-explanation">按步骤统计当前有效操作，包含来源读取；同一文件可产生多项操作。此数量不是文件数或文件完成率。</p>
    <div class="overview-next"><strong>下一步</strong><a v-if="view.next.target === 'parsing'" href="#parsing" class="overview-link">{{ view.next.label }} →</a><el-button v-else :disabled="disabled" @click="emit('next', view.next)">{{ view.next.label }}</el-button></div>
  </section>
</template>

<style scoped>
.run-overview { padding:20px; border:1px solid var(--border); border-radius:10px; background:var(--surface); }
.overview-heading { display:flex; align-items:center; justify-content:space-between; gap:16px; }
.overview-heading h2 { margin:6px 0 0; font-size:22px; line-height:1.4; }
.overview-message { margin:14px 0 8px; line-height:1.7; overflow-wrap:anywhere; }
.refresh-time { margin:0 0 16px; }
.operation-counts { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:8px; margin-top:16px; }
.operation-counts > div { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; padding:12px; border:1px solid var(--border); border-radius:7px; }
.operation-counts strong { font-size:22px; font-variant-numeric:tabular-nums; }
.count-explanation { margin:12px 0 16px; line-height:1.6; }
.overview-next { display:flex; flex-wrap:wrap; align-items:center; gap:12px; padding-top:16px; border-top:1px solid var(--border); }
.overview-next > strong { font-size:13px; }
.overview-link { display:inline-flex; align-items:center; min-height:36px; font-weight:600; }
@media(max-width:700px) { .run-overview { padding:16px; }.overview-heading { align-items:flex-start; }.overview-heading h2 { font-size:20px; }.operation-counts { grid-template-columns:repeat(2,minmax(0,1fr)); }.operation-counts > div:last-child { grid-column:span 2; }.overview-heading :deep(.el-tag) { flex-shrink:0; } }
</style>
