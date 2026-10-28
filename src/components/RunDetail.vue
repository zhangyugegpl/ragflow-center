<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import { api } from '../api.js'
import { allPages, formatTime, notifyError } from '../utils.js'
import { retryBody } from '../selection.mjs'
import SelectionTable from './SelectionTable.vue'
import StatusBadge from './StatusBadge.vue'
import Pager from './Pager.vue'
import RunOverview from './RunOverview.vue'
import { statusNames } from '../status.mjs'

const props = defineProps({ runId: String })
const emit = defineEmits(['run', 'resume-import'])
const run = ref(null), operations = ref({ items: [], page: 1, total: null, has_more: false })
const refreshedAt = ref(''), operationHeading = ref(null), previewBox = ref(null)
const busy = ref(false), actionBusy = ref(false), error = ref(''), selected = ref([]), action = ref('retry'), allMatching = ref(false), pageSize = ref(20)
const filters = reactive({ step: '', status: '', file_id: '', document_id: '' })
const appliedFilters = ref({ step: '', status: '', file_id: '', document_id: '' }), selectionVersion = ref(0)
const states = ['PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN']
const steps = ['download', 'upload', 'map', 'metadata', 'parse_ready', 'parse', 'analyze', 'reconcile']
const stepNames = { download: '下载', upload: '上传', map: '首次映射', metadata: '元数据', parse_ready: '解析候选就绪', parse: '解析', analyze: '错误分析', reconcile: '核对' }
const triggerNames = { MANUAL: '手动触发', CRON: '定时触发', POLL: '自动检查', WORKFLOW: '工作流触发', SCHEDULE: '定时触发' }
let timer, generation = 0, mounted = true
const needsPolling = computed(() => ['QUEUED', 'RUNNING'].includes(run.value?.status) || (run.value?.operation_counts?.RUNNING || 0) > 0 || operations.value.items.some(item => item.step === 'parse' && item.status === 'RUNNING'))
const canExecute = computed(() => run.value?.status === 'AWAITING_CONFIRMATION' && run.value?.preview_summary?.target_count > 0)
const canDiscard = computed(() => ['RECEIVING', 'AWAITING_CONFIRMATION'].includes(run.value?.status))
const automatic = computed(() => (run.value?.execution_mode || run.value?.config_snapshot?.execution_mode) === 'automatic')
const workflowRun = computed(() => !!run.value?.workflow_id && ['WORKFLOW', 'IMPORT', 'METADATA'].includes(run.value?.kind))
const forceMetadata = computed(() => action.value === 'force_metadata_overwrite')
const draftOperationFilters = computed(() => ({ step: forceMetadata.value ? 'metadata' : filters.step || '', status: filters.status || '', file_id: filters.file_id || '', document_id: filters.document_id || '' }))
const operationFilters = computed(() => ({ ...appliedFilters.value }))
const filtersPending = computed(() => JSON.stringify(draftOperationFilters.value) !== JSON.stringify(operationFilters.value))
const selectionDisabled = computed(() => busy.value || actionBusy.value || filtersPending.value || !!error.value)
const selectionScope = computed(() => JSON.stringify([props.runId, action.value, operationFilters.value, selectionVersion.value]))
const canSendSelection = computed(() => !selectionDisabled.value && !['QUEUED', 'RUNNING', 'RECEIVING', 'AWAITING_CONFIRMATION'].includes(run.value?.status) && (allMatching.value || (selected.value.length > 0 && selected.value.every(item => allowed(item, action.value)))))
function allowed(item, kind) {
  if (kind === 'retry') return workflowRun.value && item.retry_allowed === true
  if (kind === 'force_metadata_overwrite') return workflowRun.value && item.step === 'metadata' && item.allowed_actions?.includes(kind)
  return item.allowed_actions?.includes(kind) && (kind !== 'resume' || ['FAILED', 'PENDING'].includes(item.status))
}
function display(value) { return value === undefined ? '—' : JSON.stringify(value) }
function metadataNeedsReview(item) {
  if (item.step !== 'metadata' || !['FAILED', 'UNKNOWN'].includes(item.status) || item.result?.superseded_by) return false
  return item.result?.metadata_read_verified === false || item.result?.requires_metadata_overwrite === true || item.error?.code === 'METADATA_UNVERIFIED' || item.result?.error?.code === 'METADATA_UNVERIFIED'
}
function metadataOldValue(item, value) { return metadataNeedsReview(item) ? '未知 / 待核对' : display(value) }
function stopPoll() { clearTimeout(timer) }
async function load(page = operations.value.page || 1, quiet = false, filterSnapshot) {
  stopPoll()
  if (quiet && (selected.value.length || allMatching.value || actionBusy.value || busy.value)) { timer = setTimeout(() => load(operations.value.page, true), 3000); return }
  const id = props.runId, token = ++generation
  const requestedFilters = { ...(filterSnapshot || operationFilters.value) }
  if (!id) return
  if (!quiet) busy.value = true
  error.value = ''
  try {
    const [detail, rows] = await Promise.all([
      api(`/runs/${encodeURIComponent(id)}`),
      api(`/runs/${encodeURIComponent(id)}/operations`, { query: { page, page_size: pageSize.value, ...requestedFilters } }),
    ])
    if (!mounted || token !== generation) return
    run.value = detail; operations.value = rows; refreshedAt.value = new Date().toISOString()
    if (filterSnapshot) { appliedFilters.value = requestedFilters; selectionVersion.value++ }
    if (!workflowRun.value && action.value === 'retry') action.value = 'resume'
    if (needsPolling.value) timer = setTimeout(() => load(operations.value.page, true), 3000)
  } catch (cause) {
    if (mounted && token === generation) { error.value = cause.message; notifyError(cause) }
  } finally { if (token === generation) busy.value = false }
}
function applyFilters() { return load(1, false, draftOperationFilters.value) }
async function nextAction(next) {
  if (busy.value || actionBusy.value) return
  if (next.target === 'refresh') return load()
  if (next.target === 'import') { emit('resume-import', props.runId); return }
  if (next.target === 'preview') { previewBox.value?.scrollIntoView({ block: 'start' }); return }
  if (next.target === 'operations') {
    action.value = workflowRun.value ? 'retry' : 'resume'
    Object.assign(filters, { step: next.step || '', status: next.status || '', file_id: '', document_id: '' })
    await applyFilters()
    operationHeading.value?.scrollIntoView({ block: 'start' })
  }
}
async function execute() {
  if (!canExecute.value) return
  try {
    await ElMessageBox.confirm(`将按本次冻结预览更新 ${run.value.preview_summary.target_count} 个有效目标，拒绝行不会写入。`, '确认元数据更新', { confirmButtonText: '确认更新', cancelButtonText: '返回检查', type: 'warning' })
    actionBusy.value = true
    const result = await api(`/metadata/previews/${encodeURIComponent(props.runId)}/execute`, { method: 'POST', idempotent: true })
    await load(1); emit('run', result.run_id)
  } catch (cause) { if (!['cancel', 'close'].includes(cause)) { error.value = cause.message; notifyError(cause) } }
  finally { actionBusy.value = false }
}
async function discard() {
  if (!canDiscard.value) return
  try {
    await ElMessageBox.confirm('放弃尚未执行的输入并释放工作流名额，记录和已落盘文件保留。', '放弃输入', { confirmButtonText: '放弃输入', cancelButtonText: '返回', type: 'warning' })
    actionBusy.value = true
    await api(`/runs/${encodeURIComponent(props.runId)}/discard`, { method: 'POST', idempotent: true }); await load(1)
  } catch (cause) { if (!['cancel', 'close'].includes(cause)) { error.value = cause.message; notifyError(cause) } }
  finally { actionBusy.value = false }
}
async function recover() {
  if (actionBusy.value || !canSendSelection.value) return
  const id = props.runId, scope = selectionScope.value, force = forceMetadata.value
  const body = retryBody(selected.value, allMatching.value, operationFilters.value)
  const path = force ? 'retry' : action.value
  actionBusy.value = true; stopPoll()
  try {
    if (force) {
      const targets = allMatching.value ? '当前筛选中所有可覆盖的元数据项（跨页）' : `选中的 ${selected.value.length} 项元数据`
      await ElMessageBox.confirm(`确认对运行「${run.value?.config_snapshot?.name || id}」（${id}）的${targets}强制覆盖？将写入本次冻结 SQL/CSV 映射字段并覆盖同名旧值；未映射的旧字段由远端处理，可能保留或删除。继续原运行，不重新下载、上传或映射。`, '强制覆盖元数据', { type: 'warning', confirmButtonText: '确认覆盖', cancelButtonText: '取消', distinguishCancelAndClose: true })
      if (!mounted || id !== props.runId || scope !== selectionScope.value) return
      Object.assign(body, { force_metadata_overwrite: true, confirm_metadata_overwrite: true })
    }
    const result = await api(`/runs/${encodeURIComponent(id)}/${path}`, { method: 'POST', body, idempotent: true })
    selected.value = []; allMatching.value = false
    await load(1); emit('run', result.run_id)
  } catch (cause) { if (cause !== 'cancel' && cause !== 'close') { error.value = cause.message; notifyError(cause) } }
  finally { actionBusy.value = false }
}
watch([draftOperationFilters, action], () => { selectionVersion.value++ }, { flush: 'sync' })
watch(selectionScope, () => { selected.value = []; allMatching.value = false }, { flush: 'sync' })
watch(action, value => { if (value === 'force_metadata_overwrite') { filters.step = 'metadata'; applyFilters() } }, { flush: 'sync' })
watch(() => props.runId, () => {
  stopPoll(); generation++; run.value = null; refreshedAt.value = ''; selected.value = []; allMatching.value = false; action.value = 'retry'
  Object.assign(filters, { step: '', status: '', file_id: '', document_id: '' })
  appliedFilters.value = { step: '', status: '', file_id: '', document_id: '' }
  operations.value = { items: [], page: 1, total: null, has_more: false }; load(1)
}, { immediate: true })
onUnmounted(() => { mounted = false; generation++; stopPoll() })
</script>

<template>
  <div class="run-detail" v-loading="busy">
    <el-alert v-if="error" :title="`${error}。自动轮询已停止，可手动刷新。`" type="error" :closable="false" />
    <div class="toolbar"><el-button :loading="busy" @click="load()">刷新运行</el-button><span v-if="needsPolling && !error" class="hint">{{ selected.length || allMatching ? '选中操作期间暂停自动轮询' : '每 3 秒更新进度' }}</span></div>
    <template v-if="run">
      <div class="run-title"><strong>{{ run.workflow_name || run.config_snapshot?.name || '运行记录' }}</strong><span class="code">{{ run.id }}</span><span class="muted">{{ triggerNames[run.trigger] || run.trigger }}</span></div>
      <RunOverview :run="run" :refreshed-at="refreshedAt" :disabled="busy || actionBusy" @next="nextAction" />
      <el-descriptions :column="2" border>
        <el-descriptions-item label="目标实例">{{ run.instance_id || '—' }}</el-descriptions-item>
        <el-descriptions-item label="工作流">{{ run.workflow_name || run.config_snapshot?.name || (run.workflow_id ? '历史工作流' : '独立操作') }}<div v-if="run.workflow_id" class="code hint">{{ run.workflow_id }}</div></el-descriptions-item>
        <el-descriptions-item label="执行方式">{{ run.kind === 'PARSE_ROUND' ? '解析策略轮次' : workflowRun ? (automatic ? '自动执行' : '历史手动模式') : '独立操作' }}</el-descriptions-item>
        <el-descriptions-item v-if="run.download_folder" label="下载文件夹">{{ run.download_folder.name }}</el-descriptions-item>
        <el-descriptions-item label="当前步骤">{{ stepNames[run.current_step] || run.current_step || '—' }}</el-descriptions-item>
        <el-descriptions-item label="远端文件夹 ID"><span class="code">{{ run.folder_id || '—' }}</span></el-descriptions-item>
        <el-descriptions-item label="创建 / 开始">{{ formatTime(run.created_at) }} / {{ formatTime(run.started_at) }}</el-descriptions-item>
        <el-descriptions-item label="结束">{{ formatTime(run.finished_at) }}</el-descriptions-item>
      </el-descriptions>
      <el-alert v-if="automatic" title="自动执行：失败和待核对项由后台自动检查；可在当前运行中重试失败项，成功项会保留。" type="info" :closable="false" />
      <div v-if="run.incremental_window" class="summary-box">
        <h3>{{ run.incremental_window.upper_bound_applied === false ? '增量时间参数' : '增量查询范围（左闭右开）' }}</h3>
        <el-descriptions :column="1">
          <el-descriptions-item :label="run.incremental_window.upper_bound_applied === false ? '本轮参数起点' : '起点（包含）'"><span class="code">{{ formatTime(run.incremental_window.start_at) }}</span></el-descriptions-item>
          <el-descriptions-item :label="run.incremental_window.upper_bound_applied === false ? '本轮开始时间（成功后推进水位）' : '终点（不包含）'"><span class="code">{{ formatTime(run.incremental_window.end_at) }}</span></el-descriptions-item>
          <el-descriptions-item label="自动时间参数"><span class="code">:{{ run.incremental_window.parameter }}</span></el-descriptions-item>
        </el-descriptions>
        <p v-if="run.incremental_window.upper_bound_applied === false" class="hint">未映射更新时间列：本轮仅替换时间参数起点，查询范围由 SQL 控制，不额外限制上界。全部成功后以本轮开始时间作为下次水位；恢复沿用相同参数起点，本次补数不推进。</p>
        <p v-else class="hint">本轮查询使用此起点绑定自动时间参数，恢复时沿用相同范围。仅全部成功后推进正常水位；本次补数不推进。</p>
      </div>
      <div v-if="run.round_summary" class="summary-box">
        <h3 class="section-title">本轮解析</h3>
        <el-descriptions :column="2">
          <el-descriptions-item label="可见负载">{{ run.round_summary.load_count ?? '未知（未完整读取）' }}</el-descriptions-item>
          <el-descriptions-item label="候选 / 已提交">{{ run.round_summary.candidate_count ?? '未知' }} / {{ run.round_summary.submitted_count ?? '未知' }}</el-descriptions-item>
          <el-descriptions-item label="阻断原因">{{ run.round_summary.blocked_reason || '无' }}</el-descriptions-item>
          <el-descriptions-item label="观测时间">{{ formatTime(run.round_summary.observed_at) }}</el-descriptions-item>
        </el-descriptions>
        <el-alert v-if="(run.operation_counts?.RUNNING || 0) > 0" title="轮次已受理的解析仍在等待远端终态，将继续追踪操作状态。" type="info" :closable="false" />
      </div>
      <div v-if="run.preview_summary" ref="previewBox" class="summary-box">
        <h3 class="section-title">冻结的元数据预览</h3>
        <el-descriptions :column="3">
          <el-descriptions-item label="源行数">{{ run.preview_summary.total_rows }}</el-descriptions-item>
          <el-descriptions-item label="有效行">{{ run.preview_summary.valid_rows }}</el-descriptions-item>
          <el-descriptions-item label="有效目标">{{ run.preview_summary.target_count }}</el-descriptions-item>
          <el-descriptions-item label="拒绝行">{{ run.preview_summary.rejected_rows }}</el-descriptions-item>
          <el-descriptions-item label="无变化行">{{ run.preview_summary.unchanged_rows }}</el-descriptions-item>
        </el-descriptions>
        <p class="hint">展开下方逐行结果查看知识库/document ID、旧值、新值及拒绝原因。确认只绑定这份已保存预览。</p>
        <el-button v-if="run.status === 'AWAITING_CONFIRMATION'" type="primary" :loading="actionBusy" :disabled="!canExecute" @click="execute">确认 {{ run.preview_summary.target_count }} 个有效目标</el-button>
        <p v-if="run.status === 'AWAITING_CONFIRMATION' && !canExecute" class="hint">没有有效目标可执行，请检查拒绝原因并生成新预览。</p>
      </div>
      <div class="toolbar">
        <el-button v-if="run.status === 'RECEIVING'" type="primary" :disabled="actionBusy" @click="emit('resume-import', run.id)">重选原目录续传</el-button>
        <el-button v-if="canDiscard" type="danger" plain :loading="actionBusy" @click="discard">放弃尚未执行的输入</el-button>
      </div>
      <el-collapse>
        <el-collapse-item title="查看冻结配置及输入范围" name="snapshot"><pre class="code snapshot">{{ JSON.stringify({ config: run.config_snapshot, input: run.input_snapshot }, null, 2) }}</pre></el-collapse-item>
      </el-collapse>
      <h3 ref="operationHeading" class="section-title">逐项操作结果</h3>
      <div class="toolbar operation-filters">
        <el-select v-model="filters.step" aria-label="筛选步骤" placeholder="全部步骤" :clearable="!forceMetadata" :disabled="forceMetadata || actionBusy"><el-option v-for="step in steps" :key="step" :label="stepNames[step]" :value="step" /></el-select>
        <el-select v-model="filters.status" aria-label="筛选操作状态" placeholder="全部状态" clearable :disabled="actionBusy"><el-option v-for="status in states" :key="status" :label="statusNames[status] || status" :value="status" /></el-select>
        <el-input v-model="filters.file_id" aria-label="本地文件 ID" placeholder="本地文件 ID" clearable :disabled="actionBusy" @keyup.enter="applyFilters" />
        <el-input v-model="filters.document_id" aria-label="文档 ID" placeholder="document ID" clearable :disabled="actionBusy" @keyup.enter="applyFilters" />
        <el-button :loading="busy" :disabled="actionBusy" @click="applyFilters">查询</el-button>
      </div>
      <el-alert v-if="filtersPending" title="筛选已修改，查询后才能选择和批量操作。当前列表仍显示已应用的范围。" type="warning" :closable="false" />
      <p class="hint" role="status" aria-live="polite">已应用范围：{{ operationFilters.step ? stepNames[operationFilters.step] || operationFilters.step : '全部步骤' }} · {{ statusNames[operationFilters.status] || '全部状态' }}<template v-if="operationFilters.file_id"> · 本地文件 {{ operationFilters.file_id }}</template><template v-if="operationFilters.document_id"> · 文档 {{ operationFilters.document_id }}</template>。跨页全选和批量提交使用此范围。</p>
      <div class="toolbar">
        <el-radio-group v-model="action" :disabled="actionBusy"><el-radio-button v-if="workflowRun" value="retry">原运行重试</el-radio-button><el-radio-button v-if="workflowRun" value="force_metadata_overwrite">强制覆盖元数据</el-radio-button><template v-if="!automatic"><el-radio-button value="resume">安全恢复</el-radio-button><el-radio-button value="reconcile">只读核对</el-radio-button></template></el-radio-group>
        <el-button :type="forceMetadata ? 'danger' : 'primary'" :loading="actionBusy" :disabled="!canSendSelection" @click="recover">{{ forceMetadata ? (allMatching ? '覆盖当前筛选所有元数据项（跨页）' : `覆盖所选 ${selected.length} 项`) : `${action === 'retry' ? '在本次运行重试' : action === 'resume' ? '恢复' : '核对'}${allMatching ? '当前筛选所有可重试项' : `所选 ${selected.length} 项`}` }}</el-button>
      </div>
      <p v-if="forceMetadata" class="hint">仅选择服务端允许强制覆盖的元数据操作。全选所有覆盖当前筛选的全部可操作项（跨页）；提交前需确认映射字段覆盖，未映射旧字段可能保留或删除。</p>
      <p v-else class="hint">仅重试失败、待处理和待核对的当前操作；后台先核实远端结果，已成功和已替代的尝试不会重放。跨页全选覆盖当前筛选的所有可操作项。</p>
      <SelectionTable :data="operations.items" v-model:selected="selected" v-model:all-matching="allMatching" :scope="selectionScope" :server-selection="action === 'retry' || forceMetadata" :load-all="() => allPages(`/runs/${encodeURIComponent(runId)}/operations`, { ...operationFilters })" :selectable="row => allowed(row, action)" :disabled="selectionDisabled" empty-text="当前范围没有操作">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="operation-expanded">
              <el-descriptions :column="2" border>
                <el-descriptions-item label="操作 ID"><span class="code">{{ row.id }}</span></el-descriptions-item>
                <el-descriptions-item label="尝试">{{ row.attempt }}</el-descriptions-item>
                <el-descriptions-item label="发送 / 受理">{{ formatTime(row.sent_at) }} / {{ formatTime(row.accepted_at) }}</el-descriptions-item>
                <el-descriptions-item label="确认">{{ formatTime(row.confirmed_at) }}</el-descriptions-item>
              </el-descriptions>
              <template v-if="row.result?.row_number != null">
                <h4>源行 {{ row.result.row_number }} · 旧元数据完整读取：{{ row.result.metadata_read_verified ? '已核实' : '未核实' }}</h4>
                <p>知识库 {{ row.result.target?.dataset_id || '未定位' }} · document ID {{ row.result.target?.document_id || '未定位' }}</p>
                <el-alert v-if="row.result.error" :title="`${row.result.error.code}：${row.result.error.message}`" type="error" :closable="false" />
                <SelectionTable :key="row.id" paginate :data="row.result.changes || []" empty-text="没有拟变更字段">
                  <el-table-column prop="field" label="目标字段" width="160" />
                  <el-table-column label="旧值" min-width="180"><template #default="{ row: change }"><span class="code">{{ metadataOldValue(row, change.old_value) }}</span></template></el-table-column>
                  <el-table-column label="新值" min-width="180"><template #default="{ row: change }"><span class="code">{{ display(change.new_value) }}</span></template></el-table-column>
                </SelectionTable>
                <pre class="code snapshot">{{ JSON.stringify(row.result.source_values, null, 2) }}</pre>
              </template>
              <template v-else-if="row.result?.possible_causes">
                <el-alert title="模型结果是辅助建议，需人工判断；不会自动修复或重试。" type="info" :closable="false" />
                <h4>可能原因</h4><ul><li v-for="(cause, index) in row.result.possible_causes" :key="index">{{ cause }}</li></ul>
                <h4>处理建议</h4><ol><li v-for="(suggestion, index) in row.result.suggested_steps" :key="index">{{ suggestion }}</li></ol>
                <p>是否建议修复后重试：{{ row.result.retry_after_fix ? '是' : '否' }}</p>
              </template>
              <pre v-else class="code snapshot">{{ JSON.stringify(row.result, null, 2) || '暂无结果' }}</pre>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="步骤" width="125"><template #default="{ row }">{{ stepNames[row.step] || row.step }}</template></el-table-column>
        <el-table-column label="状态" width="140"><template #default="{ row }"><StatusBadge :status="row.status" /><div v-if="row.step === 'parse' && row.status === 'RUNNING' && row.accepted_at" class="hint">已受理，等待终态</div></template></el-table-column>
        <el-table-column label="文件 / 文档" min-width="190"><template #default="{ row }"><div class="code">{{ row.file_id || '—' }}</div><div class="code">{{ row.document_id || row.result?.target?.document_id || '—' }}</div></template></el-table-column>
        <el-table-column label="知识库" min-width="150"><template #default="{ row }"><span class="code">{{ row.dataset_id || row.result?.target?.dataset_id || '—' }}</span></template></el-table-column>
        <el-table-column label="行 / 错误 / 结果" min-width="230"><template #default="{ row }"><span v-if="metadataNeedsReview(row)">旧值：未知 / 待核对 · </span><span v-if="row.result?.row_number != null">行 {{ row.result.row_number }} · </span><span v-if="row.error || row.result?.error">{{ (row.error || row.result.error).code }}：{{ (row.error || row.result.error).message }}</span><span v-else-if="row.result?.skipped">已跳过：{{ row.result.reason }}</span><span v-else>{{ row.result?.changes ? `${row.result.changes.length} 个拟变更字段` : '展开查看详情' }}</span></template></el-table-column>
      </SelectionTable>
      <Pager :page="operations.page" :page-size="pageSize" :total="operations.total" :has-more="operations.has_more" @change="load" @size-change="pageSize = $event; load(1)" />
    </template>
  </div>
</template>

<style scoped>
.run-detail { display:grid; grid-template-columns:minmax(0,1fr); gap:16px; min-width:0; }
.run-detail > * { min-width:0; }
.run-title { display:flex; flex-wrap:wrap; align-items:center; gap:12px; }
.summary-box { padding:16px; border:1px solid var(--border,#e2e8f0); border-radius:8px; }
.operation-filters :deep(.el-select), .operation-filters :deep(.el-input) { width:170px; }
.operation-expanded { padding:16px 24px; }
.snapshot { white-space:pre-wrap; overflow-wrap:anywhere; font-size:12px; max-height:320px; overflow:auto; }
@media(max-width:700px) { .operation-expanded { padding:12px; } .run-title .code { overflow-wrap:anywhere; } }
</style>
