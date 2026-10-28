<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { MagicStick, Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { api } from '../api.js'
import { allPages, notifyError, formatTime, formatBytes } from '../utils.js'
import StatusBadge from '../components/StatusBadge.vue'
import Pager from '../components/Pager.vue'
import SelectionTable from '../components/SelectionTable.vue'

const props = defineProps({ instanceId: String, connections: Array })
const emit = defineEmits(['run'])
const datasets = ref([]), datasetId = ref(''), datasetSearch = ref(''), datasetPage = ref(1), datasetSize = ref(20), datasetTotal = ref(null), datasetMore = ref(false), datasetBusy = ref(false), datasetError = ref('')
const name = ref(''), page = ref(1), pageSize = ref(20), list = ref({ items: [], total: null, has_more: false }), loading = ref(false), error = ref(''), selected = ref([]), modelId = ref(''), action = ref('')
const models = computed(() => props.connections?.filter(item => item.type === 'model') || [])
let scopeVersion = 0, docVersion = 0, datasetVersion = 0, disposed = false

async function loadDatasets(requestedPage = datasetPage.value) {
  const scope = scopeVersion, version = ++datasetVersion, instance = props.instanceId
  if (!instance) return
  datasetBusy.value = true; datasetError.value = ''
  try {
    const result = await api(`/connections/${encodeURIComponent(instance)}/datasets`, { query: { page: requestedPage, page_size: datasetSize.value, name: datasetSearch.value || undefined } })
    if (scope !== scopeVersion || version !== datasetVersion || disposed) return
    datasets.value = result.items; datasetPage.value = requestedPage; datasetTotal.value = result.total; datasetMore.value = result.has_more
    if (!datasetId.value) datasetId.value = result.items[0]?.id || ''
  } catch (e) { if (scope === scopeVersion && version === datasetVersion && !disposed) datasetError.value = e.message }
  finally { if (scope === scopeVersion && version === datasetVersion) datasetBusy.value = false }
}

async function loadDocs() {
  const version = ++docVersion
  list.value = { items: [], total: null, has_more: false }; error.value = ''
  if (!props.instanceId || !datasetId.value) { loading.value = false; return }
  loading.value = true
  try {
    const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/documents`, { query: { dataset_id: datasetId.value, page: page.value, page_size: pageSize.value, name: name.value || undefined, parse_status: 'FAIL' } })
    if (version === docVersion && !disposed) list.value = result
  } catch (e) { if (version === docVersion && !disposed) error.value = e.message }
  finally { if (version === docVersion) loading.value = false }
}

async function analyze() {
  if (action.value) return
  if (!modelId.value || !selected.value.length || selected.value.some(row => row.parse_status !== 'FAIL')) { ElMessage.warning('请选择模型服务和解析失败文档'); return }
  action.value = 'analyze'
  const scope = scopeVersion
  try {
    const result = await api('/analyses', { method: 'POST', idempotent: true, body: { instance_id: props.instanceId, model_connection_id: modelId.value, documents: selected.value.map(row => ({ dataset_id: row.dataset_id, document_id: row.document_id })) } })
    if (scope === scopeVersion && !disposed) emit('run', result.run_id)
  } catch (e) { if (scope === scopeVersion && !disposed) notifyError(e) }
  finally { if (scope === scopeVersion) action.value = '' }
}

watch(() => props.instanceId, () => {
  ++scopeVersion; ++docVersion; ++datasetVersion
  datasets.value = []; datasetId.value = ''; datasetPage.value = 1; datasetTotal.value = null; datasetMore.value = false; datasetSearch.value = ''; datasetBusy.value = false; datasetError.value = ''
  selected.value = []; action.value = ''; page.value = 1; name.value = ''; error.value = ''; list.value = { items: [], total: null, has_more: false }
  loadDatasets()
}, { immediate: true })
watch([datasetId, name], () => { selected.value = []; page.value = 1; loadDocs() })
onUnmounted(() => { disposed = true; ++scopeVersion; ++docVersion; ++datasetVersion })
</script>

<template>
  <div class="page-heading"><div><h1>错误分析</h1><p>选择解析失败的文档，让模型解释原因并给出修复建议。</p></div><el-button :icon="Refresh" :disabled="!instanceId || !datasetId" :loading="loading" @click="loadDocs">刷新文档</el-button></div>
  <el-empty v-if="!instanceId" description="先添加 RAGFlow 实例，再分析解析错误"><a href="#connections">前往连接配置</a></el-empty>
  <template v-else>
    <section class="panel analysis-composer" aria-label="分析设置">
      <div class="analysis-summary"><span class="section-eyebrow">模型辅助诊断</span><h2>从失败原因找到下一步</h2><p>分析结果不会自动重试文档。修复后请在 RAGFlow 中重新解析。</p><div class="selection-summary" aria-live="polite">已选择 <strong>{{ selected.length }}</strong> 份失败文档</div></div>
      <div class="analysis-action"><el-form label-position="top"><el-form-item label="分析模型服务"><el-select v-model="modelId" placeholder="选择模型服务" aria-label="分析模型服务" :disabled="!!action"><el-option v-for="model in models" :key="model.id" :label="model.name" :value="model.id"/></el-select></el-form-item></el-form><el-button type="primary" :icon="MagicStick" :loading="action === 'analyze'" :disabled="!selected.length || !modelId || !!action" @click="analyze">分析所选错误</el-button><p class="hint">{{ !models.length ? '尚无模型服务，请先在连接配置中添加。' : !selected.length ? '请先在下方勾选失败文档，支持跨页选择。' : !modelId ? '请选择模型服务后开始分析。' : '模型仅接收脱敏错误摘要和必要属性。' }}</p><a v-if="!models.length" href="#connections">配置模型服务 →</a></div>
    </section>

    <section class="panel" aria-label="失败文档列表">
      <div class="panel-header"><div><h2>失败文档</h2><p class="hint">只列出解析失败文档。可全选当前筛选中的所有文档，支持跨页。</p></div><el-tag type="danger" effect="plain">仅解析失败</el-tag></div>
      <el-form label-position="top" class="analysis-filters"><el-form-item label="知识库"><el-select v-model="datasetId" filterable placeholder="选择知识库" aria-label="分析知识库" :disabled="!!action"><el-option v-for="dataset in datasets" :key="dataset.id" :label="dataset.name" :value="dataset.id"/><el-option v-if="datasetId && !datasets.some(dataset => dataset.id === datasetId)" :label="datasetId" :value="datasetId"/></el-select></el-form-item><el-form-item label="文档名称"><el-input v-model="name" placeholder="搜索失败文档" aria-label="失败文档名称" clearable :disabled="!!action" @keyup.enter="page = 1; loadDocs()"/></el-form-item></el-form>
      <details class="dataset-directory"><summary>查找其他知识库</summary><div class="toolbar"><el-input v-model="datasetSearch" placeholder="按名称搜索知识库" aria-label="分析知识库搜索"/><el-button :loading="datasetBusy" @click="loadDatasets(1)">查询知识库</el-button></div><Pager :page="datasetPage" :page-size="datasetSize" :total="datasetTotal" :has-more="datasetMore" @change="loadDatasets($event)" @size-change="datasetSize = $event; loadDatasets(1)"/></details>
      <el-alert v-if="datasetError" :title="`知识库读取失败：${datasetError}`" type="error" :closable="false"><el-button link @click="loadDatasets()">重试读取知识库</el-button></el-alert>
      <el-alert v-if="error" :title="error" type="error" :closable="false"><el-button link @click="loadDocs">重新加载</el-button></el-alert>
      <SelectionTable v-loading="loading" v-model:selected="selected" :data="list.items" :disabled="!!action" :scope="JSON.stringify([instanceId, datasetId, name])" :load-all="() => allPages(`/connections/${encodeURIComponent(instanceId)}/documents`, { dataset_id: datasetId, parse_status: 'FAIL', name: name || undefined })" :selectable="row => row.parse_status === 'FAIL'" empty-text="所选范围暂无失败文档">
        <el-table-column label="文档" min-width="240"><template #default="{row}"><strong class="document-name">{{ row.name }}</strong><div class="hint code">{{ row.document_id }}</div></template></el-table-column>
        <el-table-column label="大小" width="100"><template #default="{row}">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
        <el-table-column label="解析状态" width="140"><template #default="{row}"><StatusBadge :status="row.parse_status"/></template></el-table-column>
        <el-table-column label="错误消息" min-width="280"><template #default="{row}"><span>{{ row.progress_msg || '远端未提供错误说明' }}</span></template></el-table-column>
        <el-table-column label="观测时间" width="175"><template #default="{row}">{{ formatTime(row.observed_at) }}</template></el-table-column>
      </SelectionTable>
      <Pager :page="page" :page-size="pageSize" :total="list.total" :has-more="list.has_more" @change="page = $event; loadDocs()" @size-change="pageSize = $event; page = 1; loadDocs()"/>
    </section>
  </template>
</template>

<style scoped>
.analysis-composer { display: grid; grid-template-columns: minmax(0,1fr) minmax(260px,340px); gap: 48px; padding: 32px; }.section-eyebrow { display: block; color: var(--primary); font-size: 12px; font-weight: 600; margin-bottom: 12px; }.analysis-summary h2 { margin-bottom: 12px; font-size: 24px; }.analysis-summary > p { color: var(--muted); font-size: 13px; max-width: 54ch; }.selection-summary { font-size: 13px; color: var(--muted); margin-top: 24px; }.selection-summary strong { font-size: 26px; color: var(--text); padding: 0 4px; font-variant-numeric: tabular-nums; }.analysis-action { padding-left: 32px; border-left: 1px solid var(--border); }.analysis-action .el-form-item { margin-bottom: 16px; }.analysis-action > .el-button { width: 100%; min-height: 44px; }.analysis-action > a { font-size: 13px; }.analysis-filters { display: grid; grid-template-columns: 1fr 1fr; gap: 24px; max-width: 800px; }.analysis-filters > * { min-width: 0; }.dataset-directory { padding: 16px; margin-bottom: 24px; background: var(--surface-soft); border-radius: 8px; }.dataset-directory summary { color: var(--muted); cursor: pointer; font-size: 13px; min-height: 24px; }.dataset-directory[open] summary { margin-bottom: 16px; }.dataset-directory .el-input { flex: 1; min-width: 140px; }.document-name { font-size: 13px; font-weight: 500; }
@media(max-width:1000px){.analysis-composer { grid-template-columns: 1fr; gap: 24px; }.analysis-action { border-left: 0; border-top: 1px solid var(--border); padding-left: 0; padding-top: 24px; }}
@media(max-width:767px){.analysis-composer { padding: 24px 16px; }.analysis-summary h2 { font-size: 22px; }.analysis-filters { grid-template-columns: 1fr; gap: 0; }.dataset-directory { padding: 12px; }}
</style>
