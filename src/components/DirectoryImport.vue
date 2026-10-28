<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { api } from '../api.js'
import { formatBytes, notifyError } from '../utils.js'
import { buildManifest, pendingFiles, readManifest, validateLimits } from '../import.mjs'
import StatusBadge from './StatusBadge.vue'
import SelectionTable from './SelectionTable.vue'

const props = defineProps({ workflow: Object, resumeRunId: String })
const emit = defineEmits(['run'])
const files = ref([]), entries = ref([]), manifest = ref([]), summary = ref(null)
const runId = ref(''), busy = ref(false), uploading = ref(false), checked = ref(false)
const error = ref(''), page = ref(1), currentPath = ref('')
const directoryVersion = ref(0)
let controller, stopped = false, mounted = true
const totalBytes = computed(() => entries.value.reduce((sum, item) => sum + item.size_bytes, 0))
const duplicateNames = computed(() => {
  const counts = new Map()
  for (const item of entries.value) {
    const name = item.relative_path.split('/').at(-1)
    counts.set(name, (counts.get(name) || 0) + 1)
  }
  return [...counts].filter(([, count]) => count > 1).map(([name, count]) => `${name}（${count} 份）`).join('、')
})
const allFiles = computed(() => manifest.value.length ? manifest.value : entries.value)
const received = computed(() => manifest.value.filter(item => item.receive_status === 'RECEIVED').length)
const progress = computed(() => manifest.value.length ? Math.floor(received.value / manifest.value.length * 100) : 0)
const validWorkflow = computed(() => props.workflow?.source?.type === 'local_files' && props.workflow?.steps?.[0] === 'upload' && !props.workflow?.steps?.includes('metadata'))

function showError(cause) {
  error.value = cause.code === 'IMPORT_MANIFEST_CHANGED'
    ? '目录清单已变化（409）。不能继续旧导入，请在运行详情放弃旧输入后登记新导入。'
    : cause.message
  notifyError(cause)
}
function choose(event) {
  try {
    const selected = Array.from(event.target.files || [])
    const next = buildManifest(selected)
    files.value = selected; entries.value = next; directoryVersion.value++; checked.value = false; error.value = ''; page.value = 1
    if (!runId.value) manifest.value = []
  } catch (cause) { showError(cause) }
  event.target.value = ''
}
async function refresh(id = runId.value) {
  const [state, items] = await Promise.all([
    api(`/imports/${encodeURIComponent(id)}`),
    readManifest(page => api(`/imports/${encodeURIComponent(id)}/files`, { query: { page, page_size: 100 } })),
  ])
  if (!mounted || id !== runId.value) return
  summary.value = state; manifest.value = items
}
async function register() {
  busy.value = true; error.value = ''; checked.value = false
  try {
    if (!validWorkflow.value && !runId.value) throw new Error('请先保存以上传为首步的 local_files 工作流；新目录没有元数据来源，不能勾选 metadata。')
    if (!entries.value.length) throw new Error('请选择包含文件的完整目录。')
    const state = runId.value
      ? await api(`/imports/${encodeURIComponent(runId.value)}/resume`, { method: 'POST', body: { entries: entries.value }, idempotent: true })
      : await api('/imports', { method: 'POST', body: { workflow_id: props.workflow.id, entries: entries.value }, idempotent: true })
    runId.value = state.run_id; summary.value = state
    validateLimits(entries.value, state.limits)
    await refresh()
    pendingFiles(manifest.value, files.value)
    checked.value = true
  } catch (cause) { showError(cause) }
  finally { busy.value = false }
}
async function transfer() {
  busy.value = true; uploading.value = true; stopped = false; error.value = ''
  controller = new AbortController()
  try {
    await refresh()
    validateLimits(entries.value, summary.value.limits)
    for (const { item, file } of pendingFiles(manifest.value, files.value)) {
      if (stopped || !mounted) return
      currentPath.value = item.relative_path
      const body = new FormData(); body.append('file', file)
      const result = await api(`/imports/${encodeURIComponent(runId.value)}/files/${encodeURIComponent(item.file_id)}/content`, { method: 'PUT', body, signal: controller.signal })
      item.receive_status = result.receive_status; item.received_bytes = result.received_bytes
    }
    if (stopped || !mounted) return
    await refresh()
    if (manifest.value.length !== summary.value.file_count || !manifest.value.length || manifest.value.some(item => item.receive_status !== 'RECEIVED')) {
      throw new Error('清单仍有未完整接收的文件，已停止提交后台。请核对清单后续传。')
    }
    const result = await api(`/imports/${encodeURIComponent(runId.value)}/complete`, { method: 'POST', idempotent: true })
    summary.value = { ...summary.value, status: result.status }; checked.value = false
    emit('run', result.run_id)
  } catch (cause) {
    if (!stopped && mounted) showError(cause)
  } finally {
    busy.value = false; uploading.value = false; currentPath.value = ''
    if (mounted && runId.value) {
      try { await refresh() } catch (cause) { if (!stopped) showError(cause) }
    }
  }
}
function pause() {
  stopped = true; controller?.abort(); checked.value = false
}
watch(() => props.resumeRunId, async id => {
  pause(); runId.value = id || ''; summary.value = null; manifest.value = []; checked.value = false
  if (id) {
    busy.value = true
    try { await refresh(id) } catch (cause) { showError(cause) } finally { busy.value = false }
  }
}, { immediate: true })
onUnmounted(() => { mounted = false; pause() })
</script>

<template>
  <div class="directory-import">
    <el-alert title="目录内含子目录的文件将汇总到一个远端文件夹；原始路径保留，同名上传名由服务端稳定区分。" type="info" :closable="false" />
    <p v-if="workflow" class="muted">工作流：{{ workflow.name }} · {{ workflow.id }}</p>
    <el-alert v-else-if="!runId" title="请在任务配置中保存并选择目录上传工作流。" type="warning" :closable="false" />
    <label class="directory-picker">
      <span>选择完整目录（含子目录）</span>
      <input type="file" webkitdirectory multiple :disabled="busy || (summary && summary.status !== 'RECEIVING')" @change="choose" />
    </label>
    <p class="hint">重选原目录可续传。接收中关闭页面会停止浏览器传输；全部落盘并提交后台后才可关闭页面继续执行。</p>
    <div v-if="entries.length" class="import-counts">
      <strong>{{ entries.length }} 份文件</strong><span>总大小 {{ formatBytes(totalBytes) }}</span>
      <span v-if="duplicateNames">同名：{{ duplicateNames }}</span><span v-else>没有同名文件</span>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <div v-if="summary" class="import-status">
      <StatusBadge :status="summary.status" /> <span class="code">{{ runId }}</span>
      <p>已完整接收 {{ received }} / {{ summary.file_count }} 份 · {{ formatBytes(summary.received_bytes) }} / {{ formatBytes(summary.total_bytes) }}</p>
      <el-progress :percentage="progress" :status="summary.status !== 'RECEIVING' && received === summary.file_count ? 'success' : undefined" />
      <p v-if="summary.limits" class="hint">单文件 {{ formatBytes(summary.limits.max_file_bytes) }} · 单请求 {{ formatBytes(summary.limits.max_request_bytes) }} · 清单最多 {{ summary.limits.max_manifest_entries }} 份 · 默认逐文件串行传输</p>
    </div>
    <SelectionTable :key="`${runId}:${directoryVersion}`" :data="allFiles" paginate empty-text="尚未选择目录" max-height="340">
      <el-table-column prop="relative_path" label="原始相对路径" min-width="220" />
      <el-table-column prop="upload_name" label="稳定上传名" min-width="180"><template #default="{ row }">{{ row.upload_name || '登记后生成' }}</template></el-table-column>
      <el-table-column label="大小" width="100"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
      <el-table-column label="接收状态" width="120"><template #default="{ row }"><StatusBadge :status="row.receive_status || 'PENDING'" /></template></el-table-column>
      <el-table-column label="错误" min-width="170"><template #default="{ row }">{{ row.error?.message || '—' }}</template></el-table-column>
    </SelectionTable>
    <div class="toolbar">
      <el-button :loading="busy && !uploading" :disabled="busy || !entries.length || (summary && summary.status !== 'RECEIVING')" @click="register">{{ runId ? '核对原目录清单' : '登记清单并查看上传名' }}</el-button>
      <el-button type="primary" :loading="uploading" :disabled="busy || !checked || summary?.status !== 'RECEIVING'" @click="transfer">自动传输并提交后台</el-button>
      <el-button v-if="uploading" @click="pause">暂停浏览器传输</el-button>
      <el-button v-if="runId" :disabled="busy" @click="emit('run', runId)">查看运行</el-button>
    </div>
    <p v-if="currentPath" class="hint" aria-live="polite">正在传输：{{ currentPath }}</p>
    <p class="hint">同次导入期间源文件须保持不变；未完整文件重传整个文件。目录属性变化会拒绝续传，需先在运行详情放弃旧输入。</p>
  </div>
</template>

<style scoped>
.directory-import { display: grid; gap: 16px; }
.directory-picker { display: grid; gap: 8px; font-weight: 600; }
.directory-picker input { max-width: 100%; font-weight: 400; }
.import-counts { display: flex; flex-wrap: wrap; gap: 16px; }
.import-status p { margin: 8px 0; }
</style>
