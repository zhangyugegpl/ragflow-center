<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import { Refresh, VideoPlay, Setting } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api.js'
import { allPages, notifyError, formatTime, formatBytes } from '../utils.js'
import StatusBadge from '../components/StatusBadge.vue'
import Pager from '../components/Pager.vue'
const props = defineProps({ instanceId: String, connections: Array })
const emit = defineEmits(['run'])
const datasets = ref([]), datasetPage = ref(1), datasetMore = ref(false), datasetBusy = ref(false), datasetSearch = ref(''), datasetId = ref(''), status = ref(''), name = ref(''), page = ref(1), list = ref({ items: [], total: null, has_more: false }), loading = ref(false), error = ref(''), action = ref(''), policyLoading = ref(false)
const settingsDialog = ref(false), savedDatasetIds = ref([]), sessionPage = ref(1), sessionSize = ref(20), roundPage = ref(1), roundSize = ref(20)
const pageSize = ref(20), datasetSize = ref(20), datasetTotal = ref(null), selectingDatasets = ref(false)
const policyError = ref(''), automationEnabled = ref(false)
const policy = reactive({ configured: false, dataset_ids: [], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60, parse_retry_limit: 2, next_due_at: null, last_run_id: null, sessions: [] })
const run = ref(null), runDialog = ref(false), parseOperations = ref([]), roundBusy = ref(false)
let scopeVersion = 0, docVersion = 0, roundVersion = 0, timer = null, policyTimer = null, disposed = false
let datasetSelectionVersion = 0
const statuses = { UNSTART: '未解析', SCHEDULE: '已排队', RUNNING: '解析中', DONE: '解析成功', FAIL: '解析失败', CANCEL: '已取消', UNKNOWN: '未知状态' }
const blockedNames = { THRESHOLD_REACHED: '所选知识库负载达到阈值', NO_CANDIDATES: '没有可提交候选', STATE_QUERY_INCOMPLETE: '状态查询不完整', UNKNOWN_REMOTE_STATE: '远端状态未知', INSTANCE_BUSY: '实例正在处理另一轮操作' }
const sessionNames = { ACTIVE: '处理中', DRAINING: '等待解析结束', COMPLETED: '已完成', COMPLETED_WITH_ERRORS: '有失败', PAUSED: '已暂停', BLOCKED: '阻塞' }
const sessionTypes = { ACTIVE: 'primary', DRAINING: 'warning', COMPLETED: 'success', COMPLETED_WITH_ERRORS: 'danger', PAUSED: 'info', BLOCKED: 'danger' }
const activeSessions = computed(() => policy.sessions.filter(session => ['ACTIVE', 'DRAINING'].includes(session.status)))
const sessionState = computed(() => activeSessions.value.find(session => session.status === 'ACTIVE')?.status || activeSessions.value[0]?.status || policy.sessions[0]?.status || '')
const visibleSessions = computed(() => policy.sessions.slice((sessionPage.value - 1) * sessionSize.value, sessionPage.value * sessionSize.value))
const visibleOperations = computed(() => parseOperations.value.slice((roundPage.value - 1) * roundSize.value, roundPage.value * roundSize.value))
const datasetName = id => datasets.value.find(dataset => dataset.id === id)?.name || id
function refreshPolicyLater() {
  clearTimeout(policyTimer)
  if (!disposed && activeSessions.value.length) policyTimer = setTimeout(() => loadPolicy(true), 10000)
}
async function loadDatasets(append = false, requestedPage = datasetPage.value) {
  const version = scopeVersion; const instance = props.instanceId
  if (!instance) return
  datasetBusy.value = true
  try { const result = await api(`/connections/${encodeURIComponent(instance)}/datasets`, { query: { page: requestedPage, page_size: datasetSize.value, name: datasetSearch.value || undefined } }); if (version === scopeVersion) { datasetPage.value = requestedPage; datasets.value = append ? [...datasets.value, ...result.items] : result.items; datasetMore.value = result.has_more; datasetTotal.value = result.total; if (!datasetId.value) datasetId.value = result.items[0]?.id || '' } } catch(e) { if (version === scopeVersion) notifyError(e) } finally { if (version === scopeVersion) datasetBusy.value = false }
}
async function selectAllPolicyDatasets() {
  const scope = scopeVersion, search = datasetSearch.value, token = ++datasetSelectionVersion
  selectingDatasets.value = true
  try { const rows = await allPages(`/connections/${encodeURIComponent(props.instanceId)}/datasets`, { name: search || undefined }); if (token === datasetSelectionVersion && scope === scopeVersion && search === datasetSearch.value && !disposed) policy.dataset_ids = rows.map(row => row.id) } catch(e) { if (token === datasetSelectionVersion && scope === scopeVersion) notifyError(e) } finally { if (token === datasetSelectionVersion) selectingDatasets.value = false }
}
watch(() => policy.dataset_ids, () => { datasetSelectionVersion++; selectingDatasets.value = false }, { deep: true, flush: 'sync' })
async function loadPolicy(background = false) {
  clearTimeout(policyTimer)
  const version = scopeVersion; if (!props.instanceId) return
  if (!background) policyLoading.value = true
  policyError.value = ''
  try { const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/parse-policy`); if (version === scopeVersion && !disposed) { automationEnabled.value = result.enabled; savedDatasetIds.value = [...(result.dataset_ids || [])]; if (background) Object.assign(policy, { sessions: result.sessions || [], next_due_at: result.next_due_at, last_run_id: result.last_run_id }); else Object.assign(policy, result, { sessions: result.sessions || [] }); refreshPolicyLater() } } catch(e) { if (version === scopeVersion && !disposed) { policyError.value = e.message; if (!background) notifyError(e) } } finally { if (version === scopeVersion) policyLoading.value = false }
}
async function loadDocs() {
  const version = ++docVersion; list.value = { items: [], total: null, has_more: false }; error.value = ''
  if (!props.instanceId || !datasetId.value) { loading.value = false; return }
  loading.value = true
  try { const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/documents`, { query: { dataset_id: datasetId.value, page: page.value, page_size: pageSize.value, name: name.value || undefined, parse_status: status.value || undefined } }); if (version === docVersion) list.value = result } catch(e) { if (version === docVersion) error.value = e.message } finally { if (version === docVersion) loading.value = false }
}
async function savePolicy() {
  if (policyError.value || policyLoading.value) return
  if (!policy.dataset_ids.length) { ElMessage.warning('至少选择一个候选知识库'); return }
  if (![policy.interval_minutes,policy.running_threshold,policy.round_limit].every(x => Number.isInteger(x) && x > 0)) { ElMessage.warning('解析参数须为正整数'); return }
  if (!Number.isInteger(policy.parse_retry_limit) || policy.parse_retry_limit < 0 || policy.parse_retry_limit > 5) { ElMessage.warning('解析自动重试次数须为 0～5 的整数'); return }
  action.value = 'save'
  const scope = scopeVersion
  try { const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/parse-policy`, { method: 'PUT', body: { dataset_ids: [...policy.dataset_ids], enabled: policy.enabled, interval_minutes: policy.interval_minutes, running_threshold: policy.running_threshold, round_limit: policy.round_limit, parse_retry_limit: policy.parse_retry_limit } }); if (scope !== scopeVersion || disposed) return; Object.assign(policy,result); savedDatasetIds.value = [...(result.dataset_ids || [])]; automationEnabled.value = result.enabled; settingsDialog.value = false; refreshPolicyLater(); ElMessage.success('解析策略已保存') } catch(e) { if (scope === scopeVersion && !disposed) notifyError(e) } finally { if (scope === scopeVersion) action.value = '' }
}
async function removePolicy() {
  if (!policy.configured || action.value || policyLoading.value || policyError.value) return
  const scope = scopeVersion, instance = props.instanceId
  const instanceName = props.connections?.find(item => item.id === instance)?.name || instance
  try {
    await ElMessageBox.confirm(`确认删除「${instanceName}」的解析策略？后续提交将停止，历史轮次保留，不取消已受理的解析。`, '删除解析策略', { type: 'warning', confirmButtonText: '删除策略', cancelButtonText: '取消', distinguishCancelAndClose: true })
    if (scope !== scopeVersion || disposed) return
    action.value = 'delete'
    await api(`/connections/${encodeURIComponent(instance)}/parse-policy`, { method: 'DELETE' })
    if (scope !== scopeVersion || disposed) return
    await loadPolicy(); ElMessage.success('解析策略已删除')
  } catch(e) { if (scope === scopeVersion && !disposed && e !== 'cancel' && e !== 'close') notifyError(e) }
  finally { if (scope === scopeVersion) action.value = '' }
}
async function parseRound() {
  if (policyError.value || policyLoading.value) return
  action.value = 'round'
  const scope = scopeVersion
  try { const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/parse-policy/run`, { method: 'POST', body: {}, idempotent: true }); if (scope !== scopeVersion || disposed) return; await Promise.all([openRound(result.run_id), loadPolicy(true)]) } catch(e) { if (scope === scopeVersion && !disposed) notifyError(e) } finally { if (scope === scopeVersion) action.value = '' }
}
async function stopParsing() {
  if (action.value || policyError.value || policyLoading.value) return
  action.value = 'stop'; const scope = scopeVersion
  try { await api(`/connections/${encodeURIComponent(props.instanceId)}/parse-policy/stop`, { method: 'POST', body: {}, idempotent: true }); if (scope !== scopeVersion || disposed) return; await loadPolicy(true); ElMessage.success('已停止后续提交，已受理解析继续跟踪') } catch(e) { if (scope === scopeVersion && !disposed) notifyError(e) } finally { if (scope === scopeVersion) action.value = '' }
}
function openRound(id) { run.value = null; parseOperations.value = []; roundPage.value = 1; runDialog.value = true; return loadRound(id) }
async function loadRound(id) {
  clearTimeout(timer); const version = ++roundVersion; roundBusy.value = true
  try {
    const [detail,ops] = await Promise.all([api(`/runs/${encodeURIComponent(id)}`), allPages(`/runs/${encodeURIComponent(id)}/operations`, { step: 'parse' })]); if (disposed || version !== roundVersion || !runDialog.value) return; run.value = detail; parseOperations.value = ops
    if (['QUEUED','RUNNING'].includes(detail.status) || ops.some(x => ['PENDING','RUNNING'].includes(x.status))) timer = setTimeout(() => loadRound(id),3000)
  } catch(e) { if (version === roundVersion && !disposed) notifyError(e) } finally { if (version === roundVersion) roundBusy.value = false }
}
watch(() => props.instanceId, async () => {
  ++scopeVersion; ++docVersion; ++roundVersion; clearTimeout(timer); clearTimeout(policyTimer); runDialog.value = false; run.value = null; settingsDialog.value = false; savedDatasetIds.value = []; sessionPage.value = 1; datasets.value = []; datasetPage.value = 1; datasetMore.value = false; datasetSearch.value = ''; datasetId.value = ''; action.value = ''; datasetBusy.value = false; roundBusy.value = false; policyLoading.value = false; policyError.value = ''; automationEnabled.value = false; page.value = 1; list.value = { items: [], total: null, has_more: false }
  Object.assign(policy,{ configured:false,dataset_ids:[],enabled:false,interval_minutes:30,running_threshold:20,round_limit:60,parse_retry_limit:2,next_due_at:null,last_run_id:null,sessions:[] })
  await Promise.all([loadDatasets(),loadPolicy()])
}, { immediate: true })
watch([datasetId,status,name], () => { page.value = 1; loadDocs() })
watch(datasetSearch, () => { policy.dataset_ids = [] }, { flush: 'sync' })
watch(runDialog, value => { if (!value) { ++roundVersion; clearTimeout(timer); roundBusy.value = false } })
onUnmounted(() => { disposed = true; ++scopeVersion; ++docVersion; ++roundVersion; clearTimeout(timer); clearTimeout(policyTimer) })
</script>
<template>
  <div class="page-heading"><div><h1>解析管理</h1><p>从已保存的知识库范围开始，持续跟踪解析直到完成。</p></div><el-button :icon="Refresh" :disabled="!instanceId" :loading="loading" @click="loadDocs(); loadPolicy(true)">刷新状态</el-button></div>
  <el-empty v-if="!instanceId" description="先添加 RAGFlow 实例，再管理解析任务"><a href="#connections">前往连接配置</a></el-empty>
  <template v-else>
    <section class="panel parsing-control" v-loading="policyLoading" aria-label="解析控制">
      <div class="panel-header"><div><span class="section-eyebrow">解析工作台</span><h2>{{ activeSessions.length ? '解析正在进行' : '准备好后，开始解析' }}</h2></div><el-tag :type="sessionTypes[sessionState] || 'info'" round>{{ sessionNames[sessionState] || '当前空闲' }}</el-tag></div>
      <el-alert v-if="policyError" :title="`策略读取失败：${policyError}`" type="error" :closable="false"><el-button link @click="loadPolicy()">重试读取策略</el-button></el-alert>
      <div class="parse-overview">
        <div><span>手动解析默认范围</span><strong>{{ savedDatasetIds.length }} <small>个知识库</small></strong><p>{{ savedDatasetIds.length ? savedDatasetIds.map(datasetName).join('、') : '还未设置默认范围' }}</p></div>
        <div><span>策略配置</span><strong class="overview-label">{{ policy.configured ? '已保存' : '待设置' }}</strong><p>保存只更新配置，不会启动解析。</p></div>
        <div><span>工作流自动触发</span><strong class="overview-label">{{ automationEnabled ? '已开启' : '已关闭' }}</strong><p>{{ automationEnabled ? '工作流候选就绪后自动提交。' : '关闭时仍可手动开始解析。' }}</p></div>
      </div>
      <div class="parse-actions"><div class="toolbar"><el-button type="primary" :icon="VideoPlay" :loading="action === 'round'" :disabled="!policy.configured || !!action || !!policyError || policyLoading" @click="parseRound">开始解析</el-button><el-button :loading="action === 'stop'" :disabled="!activeSessions.length || !!action || !!policyError || policyLoading" @click="stopParsing">停止后续提交</el-button></div><el-button :icon="Setting" :disabled="!!action" @click="settingsDialog = true">策略设置</el-button></div>
      <p class="control-explanation">{{ !policy.configured ? '请先打开策略设置，选择范围并保存，再开始解析。' : '开始后分批处理候选文档，处理完自动停止。停止后续提交不会取消已受理的解析。' }}</p>
    </section>

    <section class="panel" aria-label="解析会话">
      <div class="panel-header"><div><h2>当前与近期会话</h2><p class="hint">活动会话每 10 秒自动更新，结束后停止刷新。</p></div><el-button v-if="policy.last_run_id" @click="openRound(policy.last_run_id)">查看最近轮次</el-button></div>
      <div v-if="activeSessions.length" class="session-note"><el-tag :type="sessionTypes[sessionState] || 'info'">{{ activeSessions.length }} 个活动会话</el-tag><span>下次检查：{{ formatTime(policy.next_due_at) }}</span></div>
      <el-table v-if="policy.sessions.length" :data="visibleSessions" empty-text="暂无解析会话">
        <el-table-column label="知识库范围" min-width="200"><template #default="{row}"><span>{{ row.dataset_ids.map(datasetName).join('、') }}</span><div class="hint code">{{ row.dataset_ids.join('、') }}</div></template></el-table-column>
        <el-table-column label="会话状态" width="150"><template #default="{row}"><el-tag :type="sessionTypes[row.status] || 'info'">{{ sessionNames[row.status] || row.status }}</el-tag></template></el-table-column>
        <el-table-column label="下次检查" min-width="175"><template #default="{row}">{{ formatTime(row.next_due_at) }}</template></el-table-column>
        <el-table-column label="最后轮次" min-width="190"><template #default="{row}"><el-button v-if="row.last_run_id" link @click="openRound(row.last_run_id)">{{ row.last_run_id }}</el-button><span v-else>—</span></template></el-table-column>
        <el-table-column label="具体错误" min-width="240"><template #default="{row}"><template v-if="row.error"><strong class="code">{{ row.error.code }}</strong><p class="hint">{{ row.error.message }}</p></template><span v-else>—</span></template></el-table-column>
      </el-table>
      <Pager v-if="policy.sessions.length" :page="sessionPage" :page-size="sessionSize" :total="policy.sessions.length" @change="sessionPage = $event" @size-change="sessionSize = $event; sessionPage = 1"/>
      <div v-else class="session-empty"><el-icon aria-hidden="true"><VideoPlay/></el-icon><div><h3>还没有解析会话</h3><p>保存策略后点击“开始解析”，这里会显示执行范围和状态。</p></div></div>
    </section>

    <section class="panel" aria-label="文档状态">
      <div class="panel-header"><div><h2>文档状态</h2><p class="hint">查看所选知识库的解析进度、排队状态和远端消息。</p></div><a class="analysis-link" href="#analysis">前往错误分析 →</a></div>
      <el-form label-position="top" class="document-filters"><el-form-item label="知识库"><el-select v-model="datasetId" filterable placeholder="选择知识库" aria-label="文档知识库"><el-option v-for="d in datasets" :key="d.id" :label="d.name" :value="d.id"/><el-option v-if="datasetId && !datasets.some(d => d.id === datasetId)" :label="datasetId" :value="datasetId"/></el-select></el-form-item><el-form-item label="解析状态"><el-select v-model="status" aria-label="解析状态筛选"><el-option label="全部解析状态" value=""/><el-option v-for="(label,key) in statuses" :key="key" :label="label" :value="key"/></el-select></el-form-item><el-form-item label="文档名称"><el-input v-model="name" placeholder="搜索文档" aria-label="文档名称" clearable @keyup.enter="page = 1; loadDocs()"/></el-form-item></el-form>
      <details class="dataset-directory"><summary>查找其他知识库</summary><div class="toolbar"><el-input v-model="datasetSearch" placeholder="按名称搜索知识库" aria-label="知识库搜索"/><el-button :loading="datasetBusy" @click="loadDatasets(false, 1)">查询知识库</el-button></div><Pager :page="datasetPage" :page-size="datasetSize" :total="datasetTotal" :has-more="datasetMore" @change="loadDatasets(false, $event)" @size-change="datasetSize = $event; loadDatasets(false, 1)"/></details>
      <el-alert v-if="error" :title="error" type="error" :closable="false"><el-button link @click="loadDocs">重新加载</el-button></el-alert>
      <el-table v-loading="loading" :data="list.items" empty-text="所选范围暂无文档">
        <el-table-column label="文档" min-width="240"><template #default="{row}"><strong class="document-name">{{ row.name }}</strong><div class="hint code">{{ row.document_id }}</div></template></el-table-column>
        <el-table-column label="大小" width="100"><template #default="{row}">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
        <el-table-column label="解析状态" width="150"><template #default="{row}"><StatusBadge :status="row.parse_status"/><div v-if="row.parse_status === 'UNKNOWN'" class="hint">远端：{{ row.raw_parse_status ?? '缺失' }}</div></template></el-table-column>
        <el-table-column label="进度 / 消息" min-width="210"><template #default="{row}"><el-progress v-if="row.progress != null" :percentage="Math.min(100,Math.max(0,Math.round(row.progress * 100)))" :stroke-width="5"/><span v-else class="muted">进度未知</span><p v-if="row.progress_msg" class="hint">{{ row.progress_msg }}</p></template></el-table-column>
        <el-table-column label="观测时间" width="175"><template #default="{row}">{{ formatTime(row.observed_at) }}</template></el-table-column>
      </el-table>
      <Pager :page="page" :page-size="pageSize" :total="list.total" :has-more="list.has_more" @change="page = $event; loadDocs()" @size-change="pageSize = $event; page = 1; loadDocs()"/>
    </section>
  </template>

  <el-drawer v-model="settingsDialog" title="策略设置" size="min(640px, 100vw)" class="policy-drawer" :close-on-click-modal="!action" :close-on-press-escape="!action">
    <p class="settings-intro">设置手动解析的默认范围，以及工作流自动触发方式。保存设置不会启动解析。</p>
    <el-alert v-if="policyError" :title="`策略读取失败：${policyError}`" type="error" :closable="false"><el-button link @click="loadPolicy()">重试读取策略</el-button></el-alert>
    <el-form label-position="top" :disabled="policyLoading || !!action || !!policyError">
      <section class="settings-section"><div class="settings-section-heading"><span>01</span><div><h3>手动解析范围</h3><p>点击“开始解析”时，使用这份已保存的知识库列表。</p></div></div>
        <el-form-item label="默认知识库"><el-select v-model="policy.dataset_ids" multiple filterable placeholder="选择知识库" aria-label="候选知识库"><el-option v-for="d in datasets" :key="d.id" :label="d.name" :value="d.id"/><el-option v-for="id in policy.dataset_ids.filter(id => !datasets.some(d => d.id === id))" :key="id" :label="id" :value="id"/></el-select></el-form-item>
        <details class="dataset-directory"><summary>搜索与分页选择</summary><div class="toolbar"><el-input v-model="datasetSearch" placeholder="按名称搜索知识库" aria-label="策略知识库搜索"/><el-button :loading="datasetBusy" @click="loadDatasets(false, 1)">查询</el-button></div><Pager :page="datasetPage" :page-size="datasetSize" :total="datasetTotal" :has-more="datasetMore" @change="loadDatasets(false, $event)" @size-change="datasetSize = $event; loadDatasets(false, 1)"/></details>
        <div class="toolbar"><el-button :loading="selectingDatasets" :disabled="datasetBusy || !!action" @click="selectAllPolicyDatasets">全选所有</el-button><el-button :disabled="!policy.dataset_ids.length || !!action" @click="policy.dataset_ids = []">清空选择</el-button><span class="hint">已选 {{ policy.dataset_ids.length }} 个知识库（跨页）</span></div>
      </section>
      <section class="settings-section"><div class="settings-section-heading"><span>02</span><div><h3>自动触发</h3><p>工作流候选就绪时，使用该次运行的知识库范围。</p></div></div><el-switch v-model="policy.enabled" active-text="工作流自动触发"/><p class="hint">关闭自动触发后，仍可手动开始解析。</p></section>
      <section class="settings-section"><div class="settings-section-heading"><span>03</span><div><h3>执行节奏</h3><p>默认参数适用于日常解析，可按实例负载调整。</p></div></div><el-collapse><el-collapse-item title="高级参数" name="execution"><div class="execution-fields"><el-form-item label="会话检查间隔（分钟）"><el-input-number v-model="policy.interval_minutes" :min="1" :precision="0"/><p class="hint">开始后立即检查，之后按间隔继续检查。</p></el-form-item><el-form-item label="单库触发阈值（份）"><el-input-number v-model="policy.running_threshold" :min="1" :precision="0"/><p class="hint">解析中与排队数量小于此值时，允许提交。</p></el-form-item><el-form-item label="单轮最多提交（份）"><el-input-number v-model="policy.round_limit" :min="1" :precision="0"/><p class="hint">每个知识库独立计数；默认负载 19 份时可再提交最多 60 份。</p></el-form-item><el-form-item label="解析失败自动重试（次）"><el-input-number v-model="policy.parse_retry_limit" :min="0" :max="5" :precision="0"/><p class="hint">0 表示关闭；每个文档独立计算，次数不含首次提交。</p></el-form-item></div></el-collapse-item></el-collapse></section>
    </el-form>
    <section class="danger-zone"><h3>删除策略</h3><p>删除后停止后续提交，保留历史轮次，已受理的解析继续执行。</p><el-button type="danger" plain :loading="action === 'delete'" :disabled="!policy.configured || !!action || !!policyError || policyLoading" @click="removePolicy">删除策略</el-button></section>
    <template #footer><div class="settings-footer"><span>只保存配置，不启动解析</span><div class="toolbar"><el-button :disabled="!!action" @click="settingsDialog = false">关闭</el-button><el-button type="primary" :loading="action === 'save'" :disabled="!!action || !!policyError || policyLoading || !policy.dataset_ids.length" @click="savePolicy">保存策略</el-button></div></div></template>
  </el-drawer>

  <el-dialog v-model="runDialog" title="解析轮次与后续状态" width="850px"><div v-if="run" v-loading="roundBusy"><div class="toolbar"><StatusBadge :status="run.status"/><span class="code">{{ run.id }}</span><el-button link @click="emit('run',run.id)">查看完整运行</el-button><el-button link @click="loadRound(run.id)">刷新</el-button></div><div v-if="run.round_summary" class="summary-row"><div><span>所选知识库负载（解析中及排队）</span><strong>{{ run.round_summary.load_count ?? '未知' }}</strong></div><div><span>所选知识库候选数</span><strong>{{ run.round_summary.candidate_count ?? '未知' }}</strong></div><div><span>本轮已受理</span><strong>{{ run.round_summary.submitted_count ?? '未知' }}</strong></div></div><el-alert v-if="run.round_summary?.blocked_reason" :title="blockedNames[run.round_summary.blocked_reason] || run.round_summary.blocked_reason" type="warning" :closable="false"/><el-alert v-if="run.error" :title="run.error.message" type="error" :closable="false"/><p class="hint">轮次完成只表示检查及提交结束。已受理文档每 3 秒更新，远端 DONE 才表示解析成功。</p><el-table :data="visibleOperations"><el-table-column prop="document_id" label="文档 ID" min-width="180"/><el-table-column label="步骤状态" width="145"><template #default="{row}"><el-tag v-if="row.status === 'UNKNOWN'" type="warning" round>结果确认中</el-tag><StatusBadge v-else :status="row.status"/></template></el-table-column><el-table-column label="尝试" width="80"><template #default="{row}">第 {{ row.attempt }} 次</template></el-table-column><el-table-column label="受理时间" width="180"><template #default="{row}">{{ formatTime(row.accepted_at) }}</template></el-table-column><el-table-column label="错误" min-width="180"><template #default="{row}">{{ row.error?.message || '—' }}</template></el-table-column></el-table><Pager :page="roundPage" :page-size="roundSize" :total="parseOperations.length" @change="roundPage = $event" @size-change="roundSize = $event; roundPage = 1"/></div></el-dialog>
</template>
<style scoped>
.parsing-control { padding: 32px; }.section-eyebrow { display: block; color: var(--primary); font-size: 12px; font-weight: 600; margin-bottom: 8px; }.parse-overview { display: grid; grid-template-columns: 1.4fr 1fr 1fr; gap: 32px; margin: 32px 0; }.parse-overview > div { min-width: 0; }.parse-overview > div + div { border-left: 1px solid var(--border); padding-left: 32px; }.parse-overview span { color: var(--muted); font-size: 13px; }.parse-overview strong { display: block; color: var(--text); font-size: 32px; font-weight: 600; margin-top: 12px; line-height: 1.2; }.parse-overview strong.overview-label { font-size: 23px; padding-top: 7px; }.parse-overview small { font-size: 14px; font-weight: 400; color: var(--muted); }.parse-overview p { font-size: 12px; color: var(--muted); margin: 12px 0 0; overflow-wrap: anywhere; }.parse-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px; padding-top: 24px; border-top: 1px solid var(--border); }.parse-actions .el-button { min-height: 44px; }.control-explanation { color: var(--muted); font-size: 12px; margin: 16px 0 0; max-width: 80ch; }.session-note { display: flex; gap: 16px; align-items: center; flex-wrap: wrap; margin-bottom: 20px; color: var(--muted); font-size: 12px; }.session-empty { display: flex; gap: 20px; align-items: center; padding: 32px 16px; border-radius: 10px; background: var(--surface-soft); }.session-empty > .el-icon { font-size: 24px; color: var(--primary); padding: 14px; box-sizing: content-box; border-radius: 50%; background: var(--surface); }.session-empty h3 { margin-bottom: 8px; }.session-empty p { margin: 0; color: var(--muted); font-size: 13px; }.document-filters { display: grid; grid-template-columns: 1.2fr 1fr 1.2fr; gap: 16px; }.document-filters .el-form-item { min-width: 0; }.analysis-link { font-size: 13px; white-space: nowrap; }.dataset-directory { padding: 16px; margin-bottom: 24px; background: var(--surface-soft); border-radius: 8px; }.dataset-directory summary { color: var(--muted); cursor: pointer; font-size: 13px; min-height: 24px; }.dataset-directory[open] summary { margin-bottom: 16px; }.dataset-directory .el-input { flex: 1; min-width: 140px; }.document-name { font-size: 13px; font-weight: 500; }.settings-intro { color: var(--muted); font-size: 13px; margin-bottom: 32px; }.settings-section { padding-bottom: 32px; margin-bottom: 32px; border-bottom: 1px solid var(--border); }.settings-section-heading { display: flex; gap: 16px; margin-bottom: 24px; }.settings-section-heading > span { color: var(--primary); background: var(--surface-soft); border: 1px solid var(--border); width: 32px; height: 32px; border-radius: 8px; display: grid; place-items: center; flex-shrink: 0; font-size: 12px; }.settings-section-heading h3 { margin: 4px 0 8px; }.settings-section-heading p { margin: 0; color: var(--muted); font-size: 12px; }.execution-fields { padding: 16px 0 0; }.execution-fields .el-input-number { width: 100%; }.execution-fields .hint { width: 100%; }.danger-zone { padding: 24px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-soft); }.danger-zone h3 { font-size: 14px; }.danger-zone p { font-size: 12px; color: var(--muted); }.settings-footer { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }.settings-footer > span { font-size: 12px; color: var(--muted); }
@media(max-width:1100px){.parse-overview { gap: 24px; }.parse-overview > div + div { padding-left: 24px; }}
@media(max-width:767px){.parsing-control { padding: 24px 16px; }.parse-overview { grid-template-columns: 1fr; gap: 20px; margin: 24px 0; }.parse-overview > div + div { border-left: 0; border-top: 1px solid var(--border); padding: 20px 0 0; }.parse-overview strong,.parse-overview strong.overview-label { font-size: 24px; padding-top: 0; margin-top: 8px; }.parse-actions,.parse-actions .toolbar { width: 100%; }.parse-actions > .el-button { width: 100%; margin-left: 0; }.parse-actions .toolbar .el-button { flex: 1; padding-left: 12px; padding-right: 12px; }.document-filters { grid-template-columns: 1fr; gap: 0; }.session-empty { align-items: flex-start; padding: 24px 16px; }.dataset-directory { padding: 12px; }.settings-footer { align-items: flex-start; }.settings-footer .toolbar { width: 100%; }.settings-footer .el-button { flex: 1; }.analysis-link { min-height: 36px; display: inline-flex; align-items: center; }}
</style>
