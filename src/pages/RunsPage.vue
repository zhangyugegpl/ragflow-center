<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import { CopyDocument } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox, ElTooltip } from 'element-plus'
import { api } from '../api.js'
import { allPages, formatBytes, formatTime, notifyError } from '../utils.js'
import SelectionTable from '../components/SelectionTable.vue'
import StatusBadge from '../components/StatusBadge.vue'
import Pager from '../components/Pager.vue'
import RunDetail from '../components/RunDetail.vue'
import DirectoryImport from '../components/DirectoryImport.vue'
import MetadataForm from '../components/MetadataForm.vue'
import { statusNames } from '../status.mjs'
import { summarizeRun } from '../run-overview.mjs'

const props = defineProps({ instanceId: String, connections: { type: Array, default: () => [] }, openRunId: String, importWorkflow: Object, metadataWorkflow: Object })
const emit = defineEmits(['run'])
const tab = ref('runs'), runRows = ref({ items: [], page: 1, total: null, has_more: false }), fileRows = ref({ items: [], page: 1, total: null, has_more: false })
const busy = ref(false), error = ref(''), detailId = ref(''), showDetail = ref(false)
const controlBusy = ref('')
const importVisible = ref(false), metadataVisible = ref(false), fileVisible = ref(false), fileDetail = ref(null), fileBusy = ref(false)
const selectedImportWorkflow = ref(null), selectedMetadataWorkflow = ref(null), resumeRunId = ref('')
const importWorkflows = ref({ items: [], page: 1, total: null, has_more: false }), workflowBusy = ref(false)
const workflowOptions = ref([]), workflowOptionsBusy = ref(false), workflowOptionsError = ref('')
const runFilters = reactive({ workflow_id: '', kind: '', status: '' })
const pageSize = ref(20), workflowSize = ref(20)
const fileFilters = reactive({ workflow_id: '', import_run_id: '', receive_status: '' })
const runStates = ['RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'PAUSING', 'PAUSED', 'STOPPING', 'STOPPED', 'SUCCEEDED', 'PARTIAL_FAILED', 'FAILED', 'NEEDS_REVIEW', 'SKIPPED', 'DELETED']
const controlNames = { pause: '暂停', start: '启动 / 继续', stop: '停止', delete: '删除记录' }
const kindNames = { WORKFLOW: '工作流', IMPORT: '目录导入', METADATA: '元数据', PARSE_ROUND: '解析轮次', ANALYSIS: '错误分析', RECONCILE: '核对' }
const stepNames = { source_scan: '读取来源', download: '下载', upload: '上传', map: '映射', metadata: '元数据', parse_ready: '候选就绪', parse: '解析', analyze: '错误分析', reconcile: '核对' }
const directoryOptions = computed(() => importWorkflows.value.items.filter(item => item.source?.type === 'local_files' && item.steps?.[0] === 'upload' && !item.steps?.includes('metadata')))
const workflowNames = computed(() => Object.fromEntries(workflowOptions.value.map(item => [item.id, item.name])))
const workflowFilterOptions = computed(() => {
  const options = new Map(workflowOptions.value.map(item => [item.id, { id: item.id, name: item.name }]))
  for (const row of (tab.value === 'runs' ? runRows.value.items : fileRows.value.items)) if (row.workflow_id && !options.has(row.workflow_id)) options.set(row.workflow_id, { id: row.workflow_id, name: runLabel(row) })
  return [...options.values()]
})
let request = 0, workflowRequest = 0, fileRequest = 0, nameRequest = 0, disposed = false, timer

function shortId(value) { return value?.length > 18 ? `${value.slice(0, 8)}…${value.slice(-6)}` : value || '—' }
function runLabel(row) {
  return row.workflow_id ? workflowNames.value[row.workflow_id] || row.workflow_name || row.config_snapshot?.name || `历史工作流 · ${shortId(row.workflow_id)}` : kindNames[row.kind] || '独立操作'
}
async function copyRunId(id) {
  try { await navigator.clipboard.writeText(id); ElMessage.success('已复制完整运行 ID') }
  catch { notifyError(new Error('复制失败，请从完整 ID 提示中手动复制。')) }
}
function loadAllRows() {
  if (!props.instanceId || disposed) return Promise.resolve([])
  return allPages(tab.value === 'runs' ? '/runs' : '/files', { instance_id: props.instanceId, ...(tab.value === 'runs' ? runFilters : fileFilters) })
}
async function loadWorkflowOptions() {
  const token = ++nameRequest, instance = props.instanceId
  workflowOptionsBusy.value = !!instance; workflowOptionsError.value = ''
  if (!instance) { workflowOptions.value = []; return }
  try {
    const rows = await allPages('/workflows', { instance_id: instance })
    if (token === nameRequest && instance === props.instanceId && !disposed) workflowOptions.value = rows
  } catch (cause) { if (token === nameRequest && instance === props.instanceId && !disposed) { workflowOptionsError.value = cause.message; notifyError(cause) } }
  finally { if (token === nameRequest) workflowOptionsBusy.value = false }
}

async function load(page = 1) {
  clearTimeout(timer)
  const token = ++request, activeTab = tab.value, instance = props.instanceId
  error.value = ''
  if (!instance) { busy.value = false; return }
  busy.value = true
  try {
    const result = await api(activeTab === 'runs' ? '/runs' : '/files', { query: { page, page_size: pageSize.value, instance_id: instance, ...(activeTab === 'runs' ? runFilters : fileFilters) } })
    if (token !== request || instance !== props.instanceId || disposed) return
    if (activeTab === 'runs') {
      runRows.value = result
      if (result.items.some(row => ['PAUSING', 'STOPPING'].includes(row.status))) timer = setTimeout(() => load(result.page), 3000)
    }
    else fileRows.value = result
  } catch (cause) { if (token === request) { error.value = cause.message; notifyError(cause) } }
  finally { if (token === request) busy.value = false }
}
function openRun(id) { detailId.value = id; showDetail.value = true; emit('run', id) }
function controlActions(row) { return ['pause', 'start', 'stop', 'delete'].filter(kind => row.control_actions?.includes(kind)) }
async function runDeleted(id) {
  if (detailId.value === id) { showDetail.value = false; detailId.value = '' }
  await load(runRows.value.page)
}
async function controlRun(row, kind) {
  if (busy.value || controlBusy.value || !controlActions(row).includes(kind)) return
  const instance = props.instanceId, id = row.id
  controlBusy.value = id
  try {
    if (kind === 'stop') await ElMessageBox.confirm(`确认停止运行「${runLabel(row)}」（${id}）？不再领取新操作，等待在途请求安全收尾；已有文件和结果保留。${row.kind === 'PARSE_ROUND' ? '远端已受理的解析仍会继续。' : ''}`, '停止运行', { type: 'warning', confirmButtonText: '停止运行', cancelButtonText: '返回' })
    if (kind === 'delete') await ElMessageBox.confirm(`确认删除运行「${runLabel(row)}」（${id}）？只隐藏运行记录，保留已有文件、元数据和审计记录。`, '删除运行记录', { type: 'warning', confirmButtonText: '删除记录', cancelButtonText: '返回' })
    if (disposed || instance !== props.instanceId || !controlActions(row).includes(kind)) return
    await api(`/runs/${encodeURIComponent(id)}${kind === 'delete' ? '' : '/control'}`, kind === 'delete' ? { method: 'DELETE', idempotent: true } : { method: 'POST', body: { action: kind }, idempotent: true })
    if (disposed || instance !== props.instanceId) return
    if (kind === 'delete') await runDeleted(id)
    else await load(runRows.value.page)
  } catch (cause) { if (!['cancel', 'close'].includes(cause)) { error.value = cause.message; notifyError(cause) } }
  finally { controlBusy.value = '' }
}
async function loadWorkflows(page = 1) {
  const token = ++workflowRequest, instance = props.instanceId
  if (!instance) return
  workflowBusy.value = true
  try {
    const rows = await api('/workflows', { query: { page, page_size: workflowSize.value, instance_id: instance } })
    if (token === workflowRequest && instance === props.instanceId && !disposed) importWorkflows.value = rows
  } catch (cause) { if (token === workflowRequest && instance === props.instanceId && !disposed) notifyError(cause) }
  finally { if (token === workflowRequest) workflowBusy.value = false }
}
function openImport(workflow = null, id = '') {
  selectedImportWorkflow.value = workflow; resumeRunId.value = id; importVisible.value = true
  if (!workflow && !id) loadWorkflows()
}
function openMetadata(workflow = null) { selectedMetadataWorkflow.value = workflow; metadataVisible.value = true }
function importRun(id) { importVisible.value = false; openRun(id); load() }
function metadataRun(id) { metadataVisible.value = false; openRun(id); load() }
async function showFile(id) {
  const token = ++fileRequest
  fileDetail.value = null; fileVisible.value = true; fileBusy.value = true
  try {
    const result = await api(`/files/${encodeURIComponent(id)}`)
    if (token === fileRequest) fileDetail.value = result
  } catch (cause) { if (token === fileRequest) notifyError(cause) }
  finally { if (token === fileRequest) fileBusy.value = false }
}
watch([tab, () => props.instanceId], () => {
  runRows.value = { items: [], page: 1, total: null, has_more: false }
  fileRows.value = { items: [], page: 1, total: null, has_more: false }
  Object.assign(runFilters, { workflow_id: '', kind: '', status: '' })
  Object.assign(fileFilters, { workflow_id: '', import_run_id: '', receive_status: '' })
  if (props.instanceId && !resumeRunId.value) selectedImportWorkflow.value = null
  load(1)
}, { immediate: true })
watch(() => props.openRunId, id => { if (id) { detailId.value = id; showDetail.value = true } }, { immediate: true })
watch(() => props.instanceId, () => {
  showDetail.value = false; importVisible.value = false; metadataVisible.value = false; fileVisible.value = false
  detailId.value = ''; resumeRunId.value = ''; selectedImportWorkflow.value = null; selectedMetadataWorkflow.value = null
  fileRequest++; fileDetail.value = null
  workflowRequest++; workflowBusy.value = false; importWorkflows.value = { items: [], page: 1, total: null, has_more: false }
  workflowOptions.value = []
})
watch(() => props.instanceId, loadWorkflowOptions, { immediate: true })
watch(() => props.importWorkflow, workflow => { if (workflow) openImport(workflow) }, { immediate: true })
watch(() => props.metadataWorkflow, workflow => { if (workflow) openMetadata(workflow) }, { immediate: true })
onUnmounted(() => { disposed = true; clearTimeout(timer); request++; workflowRequest++; fileRequest++; nameRequest++ })
defineExpose({ openRun, openImport, openMetadata })
</script>

<template>
  <section>
    <div class="page-heading"><div><h1>运行与文件</h1><p>查看逐项结果，安全恢复失败任务，维护文档元数据。</p></div><div class="toolbar"><el-button :disabled="!instanceId" @click="openImport()">目录导入</el-button><el-button type="primary" :disabled="!instanceId" @click="openMetadata()">SQL / CSV 元数据</el-button></div></div>
    <div class="panel">
      <el-tabs v-model="tab"><el-tab-pane label="运行记录" name="runs" /><el-tab-pane label="文件与逐库结果" name="files" /></el-tabs>
      <div v-if="tab === 'runs'" class="toolbar filters">
        <el-select v-model="runFilters.workflow_id" filterable clearable :loading="workflowOptionsBusy" :disabled="!instanceId" aria-label="筛选工作流名称" placeholder="全部工作流 / 输入名称搜索"><el-option v-for="workflow in workflowFilterOptions" :key="workflow.id" :value="workflow.id" :label="workflow.name"><span>{{ workflow.name }}</span><small class="muted code"> · {{ shortId(workflow.id) }}</small></el-option></el-select>
        <el-select v-model="runFilters.kind" aria-label="筛选运行种类" placeholder="全部种类" clearable><el-option v-for="(label, kind) in kindNames" :key="kind" :value="kind" :label="label" /></el-select>
        <el-select v-model="runFilters.status" aria-label="筛选运行状态" placeholder="全部状态" clearable><el-option v-for="status in runStates" :key="status" :value="status" :label="statusNames[status] || status" /></el-select>
        <el-button :loading="busy" @click="load(1)">查询</el-button>
        <span v-if="workflowOptionsError" class="hint">工作流名称加载失败：{{ workflowOptionsError }}<el-button link @click="loadWorkflowOptions">重新加载名称</el-button></span>
      </div>
      <div v-else class="toolbar filters">
        <el-select v-model="fileFilters.workflow_id" filterable clearable :loading="workflowOptionsBusy" :disabled="!instanceId" aria-label="筛选文件工作流名称" placeholder="全部工作流 / 输入名称搜索"><el-option v-for="workflow in workflowFilterOptions" :key="workflow.id" :value="workflow.id" :label="workflow.name" /></el-select>
        <el-input v-model="fileFilters.import_run_id" aria-label="筛选导入运行 ID" placeholder="导入运行 ID" clearable @keyup.enter="load(1)" />
        <el-select v-model="fileFilters.receive_status" aria-label="筛选接收状态" placeholder="全部接收状态" clearable><el-option v-for="status in ['PENDING','RECEIVING','RECEIVED','FAILED']" :key="status" :value="status" :label="statusNames[status] || status" /></el-select>
        <el-button :loading="busy" @click="load(1)">查询</el-button>
      </div>
      <el-alert v-if="error" :title="error" type="error" :closable="false" style="margin:16px 0" />
      <SelectionTable :scope="JSON.stringify([instanceId, tab, runFilters])" :load-all="loadAllRows" :disabled="!instanceId || busy" v-if="tab === 'runs'" v-loading="busy" :data="runRows.items" empty-text="当前范围没有运行记录">
        <el-table-column label="任务 / 运行" min-width="250"><template #default="{ row }"><el-button class="run-name" link type="primary" :title="row.workflow_id ? `工作流 ID：${row.workflow_id}` : kindNames[row.kind]" @click="openRun(row.id)">{{ runLabel(row) }}</el-button><div><el-tooltip :content="`完整运行 ID：${row.id}`" :trigger="['hover', 'focus']" placement="top"><el-button class="run-id code" link size="small" :icon="CopyDocument" :aria-label="`复制完整运行 ID：${row.id}`" @click="copyRunId(row.id)">{{ shortId(row.id) }}</el-button></el-tooltip></div></template></el-table-column>
        <el-table-column label="种类" width="115"><template #default="{ row }">{{ kindNames[row.kind] || row.kind }}</template></el-table-column>
        <el-table-column label="状态" width="185"><template #default="{ row }"><StatusBadge :status="row.status" /></template></el-table-column>
        <el-table-column label="当前步骤" width="140"><template #default="{ row }">{{ stepNames[row.current_step] || row.current_step || '—' }}</template></el-table-column>
        <el-table-column label="创建时间" width="180"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
        <el-table-column label="错误 / 下一步" min-width="200"><template #default="{ row }"><span v-if="['PAUSING', 'PAUSED', 'STOPPING', 'STOPPED', 'DELETED'].includes(row.status)">{{ summarizeRun(row).message }}</span><span v-else-if="row.error">{{ row.error.code }}：{{ row.error.message }}</span><span v-else-if="row.status === 'RECEIVING'">重选目录继续传输</span><span v-else-if="row.status === 'AWAITING_CONFIRMATION'">查看冻结预览并确认</span><span v-else-if="row.status === 'NEEDS_REVIEW'">选择待核对项只读回查</span><span v-else>查看逐项操作结果</span></template></el-table-column>
        <el-table-column label="运行操作" min-width="220" fixed="right"><template #default="{ row }"><el-button v-for="kind in controlActions(row)" :key="kind" link :type="['stop', 'delete'].includes(kind) ? 'danger' : 'primary'" :disabled="busy || !!controlBusy" @click="controlRun(row, kind)">{{ kind === 'start' && row.status === 'PAUSED' ? '继续' : controlNames[kind] }}</el-button><span v-if="!controlActions(row).length" class="muted">—</span></template></el-table-column>
      </SelectionTable>
      <SelectionTable :scope="JSON.stringify([instanceId, tab, fileFilters])" :load-all="loadAllRows" :disabled="!instanceId || busy" v-else v-loading="busy" :data="fileRows.items" empty-text="当前范围没有文件">
        <el-table-column label="文件 / 原始路径" min-width="250"><template #default="{ row }"><el-button link type="primary" @click="showFile(row.id)">{{ row.original_name || row.relative_path || row.upload_name }}</el-button><div class="muted">{{ row.relative_path || row.business_key || '—' }}</div><div class="code muted">{{ row.id }}</div></template></el-table-column>
        <el-table-column prop="upload_name" label="上传名" min-width="180" /><el-table-column label="下载文件夹" min-width="170"><template #default="{ row }">{{ row.download_folder?.name || '—' }}</template></el-table-column>
        <el-table-column label="大小 / 接收" width="125"><template #default="{ row }"><div>{{ formatBytes(row.size_bytes) }}</div><StatusBadge :status="row.receive_status" /></template></el-table-column>
        <el-table-column label="逐步结果" min-width="250"><template #default="{ row }"><div v-for="(result, index) in row.step_results || []" :key="`${result.step}-${index}`" class="step-result"><span>{{ stepNames[result.step] || result.step }}</span><StatusBadge :status="result.status" :label="result.step === 'parse' && result.status === 'UNKNOWN' ? '结果确认中' : ''" /><span v-if="result.error" class="hint">{{ result.error.message }}</span></div><span v-if="!row.step_results?.length" class="muted">尚无后台步骤</span></template></el-table-column>
        <el-table-column label="远端 file ID / 逐库文档" min-width="210"><template #default="{ row }"><div class="code">{{ row.remote_file_id || '尚未上传' }}</div><div v-for="document in row.documents || []" :key="`${document.dataset_id}:${document.document_id}`" class="code document-id">{{ document.dataset_id }} → {{ document.document_id || '未关联' }}</div></template></el-table-column>
      </SelectionTable>
      <Pager v-if="tab === 'runs'" :page="runRows.page" :page-size="pageSize" :total="runRows.total" :has-more="runRows.has_more" @change="load" @size-change="pageSize = $event; load(1)" />
      <Pager v-else :page="fileRows.page" :page-size="pageSize" :total="fileRows.total" :has-more="fileRows.has_more" @change="load" @size-change="pageSize = $event; load(1)" />
    </div>
    <el-dialog v-model="showDetail" title="运行详情" width="min(1120px, 94vw)" destroy-on-close @closed="load(tab === 'runs' ? runRows.page : fileRows.page)">
      <RunDetail :run-id="detailId" @run="openRun" @resume-import="openImport(null, $event)" @deleted="runDeleted" />
    </el-dialog>
    <el-dialog v-model="importVisible" :title="resumeRunId ? '继续目录导入' : '浏览器目录导入'" width="min(980px, 94vw)" destroy-on-close :close-on-click-modal="false">
      <div v-if="!resumeRunId && !selectedImportWorkflow" class="workflow-picker">
        <el-form label-position="top"><el-form-item label="已保存的目录上传工作流"><el-select :model-value="null" :loading="workflowBusy" placeholder="选择工作流" style="width:100%" @change="selectedImportWorkflow = directoryOptions.find(item => item.id === $event)"><el-option v-for="item in directoryOptions" :key="item.id" :value="item.id" :label="item.name" /></el-select></el-form-item></el-form>
        <Pager :page="importWorkflows.page" :page-size="workflowSize" :total="importWorkflows.total" :has-more="importWorkflows.has_more" @change="loadWorkflows" @size-change="workflowSize = $event; loadWorkflows(1)" />
        <p class="hint">仅列出以 upload 为首步的 local_files 工作流。还没有配置时，请先到任务配置创建。</p>
      </div>
      <DirectoryImport :workflow="selectedImportWorkflow" :resume-run-id="resumeRunId" @run="importRun" />
    </el-dialog>
    <el-dialog v-model="metadataVisible" title="SQL / CSV 批量元数据预览" width="min(900px, 94vw)" destroy-on-close :close-on-click-modal="false"><MetadataForm :instance-id="instanceId" :connections="connections" :workflow="selectedMetadataWorkflow" @run="metadataRun" /></el-dialog>
    <el-dialog v-model="fileVisible" title="文件逐步与逐库结果" width="min(980px, 94vw)" destroy-on-close>
      <div v-loading="fileBusy">
        <template v-if="fileDetail">
          <el-descriptions :column="2" border>
            <el-descriptions-item label="本地 file ID"><span class="code">{{ fileDetail.id }}</span></el-descriptions-item><el-descriptions-item label="目标实例">{{ fileDetail.instance_id }}</el-descriptions-item>
            <el-descriptions-item label="原始路径">{{ fileDetail.relative_path || fileDetail.original_name }}</el-descriptions-item><el-descriptions-item label="上传名">{{ fileDetail.upload_name }}</el-descriptions-item>
            <el-descriptions-item label="远端 file ID"><span class="code">{{ fileDetail.remote_file_id || '未上传' }}</span></el-descriptions-item><el-descriptions-item label="远端文件夹"><span class="code">{{ fileDetail.folder_id || '未创建' }}</span></el-descriptions-item>
            <el-descriptions-item v-if="fileDetail.download_folder" label="下载文件夹">{{ fileDetail.download_folder.name }}</el-descriptions-item><el-descriptions-item label="大小">{{ formatBytes(fileDetail.size_bytes) }}</el-descriptions-item><el-descriptions-item label="接收状态"><StatusBadge :status="fileDetail.receive_status" /></el-descriptions-item>
          </el-descriptions>
          <h3 class="section-title">逐步结果</h3>
          <el-table :data="fileDetail.step_results || []" empty-text="暂无步骤结果"><el-table-column label="步骤" width="160"><template #default="{ row }">{{ stepNames[row.step] || row.step }}</template></el-table-column><el-table-column label="状态" width="140"><template #default="{ row }"><StatusBadge :status="row.status" :label="row.step === 'parse' && row.status === 'UNKNOWN' ? '结果确认中' : ''" /></template></el-table-column><el-table-column label="错误"><template #default="{ row }">{{ row.error ? `${row.error.code}：${row.error.message}` : '—' }}</template></el-table-column></el-table>
          <h3 class="section-title">知识库关联（每库独立 document ID）</h3>
          <SelectionTable :key="fileDetail.id" paginate :data="fileDetail.documents || []" empty-text="尚无知识库关联">
            <el-table-column prop="dataset_id" label="知识库 ID" min-width="130" /><el-table-column prop="document_id" label="document ID" min-width="170" />
            <el-table-column label="映射" width="125"><template #default="{ row }"><StatusBadge :status="row.mapping_status" /></template></el-table-column>
            <el-table-column label="元数据" width="125"><template #default="{ row }"><StatusBadge :status="row.metadata_status" /></template></el-table-column>
            <el-table-column label="解析就绪" width="100"><template #default="{ row }">{{ row.ready_to_parse === true ? '是' : row.ready_to_parse === false ? '否' : '未知' }}</template></el-table-column>
            <el-table-column label="远端解析" width="125"><template #default="{ row }"><StatusBadge :status="row.parse_status" /></template></el-table-column>
          </SelectionTable>
          <p class="hint">上传、映射、元数据和解析分别记账；一个文件映射到多个库时，各库文档结果不会合并。</p>
        </template>
      </div>
    </el-dialog>
  </section>
</template>

<style scoped>
.filters { margin:8px 0 20px; }
.filters :deep(.el-input), .filters :deep(.el-select) { width:200px; }
.step-result { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin:4px 0; }
.document-id { margin-top:6px; font-size:12px; overflow-wrap:anywhere; }
.workflow-picker { margin-bottom:20px; }
.run-name { max-width:100%; height:auto; white-space:normal; text-align:left; line-height:1.5; }
.run-id { color:var(--muted); font-size:12px; }
</style>
