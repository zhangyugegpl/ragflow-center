<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { api } from '../api.js'
import { allPages, formatBytes, notifyError } from '../utils.js'
import FieldMapping from './FieldMapping.vue'
import Pager from './Pager.vue'

const props = defineProps({ instanceId: String, connections: { type: Array, default: () => [] }, workflow: Object })
const emit = defineEmits(['run'])
const form = reactive({ mode: 'sql', instance_id: '', dataset_ids: [], connection_id: '', sql: '', parameters: '{}', timezone: 'Asia/Shanghai', mapping: { locator: {}, metadata: {} } })
const csv = ref(null), mappingEditor = ref(null), busy = ref(false), error = ref('')
const datasets = ref({ items: [], page: 1, total: null, has_more: false }), datasetSearch = ref(''), datasetBusy = ref(false)
const datasetSize = ref(20), selectingDatasets = ref(false)
let datasetRequest = 0
let datasetSelectionVersion = 0
const sourceConnections = computed(() => props.connections.filter(item => ['mysql', 'postgresql', 'gaussdb'].includes(item.type)))
const frozen = computed(() => Boolean(props.workflow))
const instanceName = computed(() => props.connections.find(item => item.id === form.instance_id)?.name || form.instance_id || '请先选择实例')

async function loadDatasets(page = 1) {
  const request = ++datasetRequest
  if (!form.instance_id) { datasets.value = { items: [], page: 1, total: null, has_more: false }; return }
  datasetBusy.value = true
  try {
    const result = await api(`/connections/${encodeURIComponent(form.instance_id)}/datasets`, { query: { page, page_size: datasetSize.value, name: datasetSearch.value || undefined } })
    if (request === datasetRequest) datasets.value = result
  } catch (cause) { if (request === datasetRequest) notifyError(cause) }
  finally { if (request === datasetRequest) datasetBusy.value = false }
}
async function selectAllDatasets() {
  const token = datasetRequest, selectionToken = ++datasetSelectionVersion
  selectingDatasets.value = true
  try {
    const items = await allPages(`/connections/${encodeURIComponent(form.instance_id)}/datasets`, { name: datasetSearch.value || undefined })
    if (token === datasetRequest && selectionToken === datasetSelectionVersion) form.dataset_ids = items.map(item => item.id)
  } catch (cause) { notifyError(cause) }
  finally { if (selectionToken === datasetSelectionVersion) selectingDatasets.value = false }
}
watch(() => form.dataset_ids, () => { datasetSelectionVersion++; selectingDatasets.value = false }, { deep: true, flush: 'sync' })
watch(datasetSearch, () => { if (!frozen.value) form.dataset_ids = []; datasetRequest++ }, { flush: 'sync' })
watch([() => props.workflow, () => props.instanceId], ([workflow, instanceId]) => {
  error.value = ''; csv.value = null
  if (workflow) {
    const source = workflow.source || {}
    Object.assign(form, {
      mode: source.type === 'metadata_csv' ? 'csv' : 'sql', instance_id: workflow.instance_id,
      dataset_ids: [...(workflow.dataset_ids || [])], connection_id: source.connection_id || '', sql: source.sql || '',
      parameters: JSON.stringify(source.parameters || {}, null, 2), timezone: source.timezone || 'Asia/Shanghai',
      mapping: JSON.parse(JSON.stringify(source.mapping || { locator: {}, metadata: {} })),
    })
  } else {
    form.instance_id = instanceId || ''; form.dataset_ids = []
  }
  datasetSearch.value = ''; loadDatasets()
}, { immediate: true })
function chooseCsv(event) {
  const selected = event.target.files?.[0]
  csv.value = selected || null; error.value = ''
  event.target.value = ''
}
async function preview() {
  busy.value = true; error.value = ''
  try {
    if (!form.instance_id || !form.dataset_ids.length) throw new Error('请选择实例及至少一个知识库。')
    const errors = mappingEditor.value?.validate() || []
    if (errors.length) throw new Error(errors.join('；'))
    if (!['document_id', 'local_file_id', 'file_name'].some(key => form.mapping.locator?.[key]?.trim())) throw new Error('至少配置 document_id、local_file_id 或完整文件名的源列。')
    if (!Object.keys(form.mapping.metadata || {}).length) throw new Error('请至少添加一个元数据字段映射。')
    const input = { instance_id: form.instance_id, dataset_ids: [...form.dataset_ids], mapping: JSON.parse(JSON.stringify(form.mapping)), timezone: form.timezone }
    if (!props.workflow) input.mapping.locator = Object.fromEntries(Object.entries(input.mapping.locator || {}).filter(([, column]) => column?.trim()))
    if (props.workflow) input.workflow_id = props.workflow.id
    let result
    if (form.mode === 'sql') {
      if (!form.connection_id || !form.sql.trim()) throw new Error('请选择只读源连接并填写 SQL。')
      let parameters
      try { parameters = JSON.parse(form.parameters) } catch { throw new Error('SQL 绑定参数必须是有效 JSON 对象。') }
      if (!parameters || Array.isArray(parameters) || typeof parameters !== 'object' || Object.values(parameters).some(value => value !== null && !['string', 'number', 'boolean'].includes(typeof value))) {
        throw new Error('SQL 参数必须是对象，值只允许标量或 null。')
      }
      result = await api('/metadata/previews/sql', { method: 'POST', idempotent: true, body: { ...input, connection_id: form.connection_id, sql: form.sql, parameters } })
    } else {
      if (!csv.value) throw new Error('请选择 UTF-8、有表头的 CSV 文件。')
      if (csv.value.size > 20 * 1024 * 1024) throw new Error('CSV 超过默认 20 MiB 限额，请拆分后再预览。')
      const body = new FormData(); body.append('file', csv.value); body.append('config', JSON.stringify(input))
      result = await api('/metadata/previews/csv', { method: 'POST', idempotent: true, body })
    }
    emit('run', result.run_id)
  } catch (cause) { error.value = cause.message; notifyError(cause) }
  finally { busy.value = false }
}
</script>

<template>
  <div class="metadata-form">
    <el-alert :title="workflow?.execution_mode === 'automatic' ? '按已保存工作流自动校验目标及旧值/新值并执行，可在原运行重试失败项。空值跳过，0 和 false 有效。' : '先生成目标及旧值/新值预览，再在运行详情确认执行。空值跳过，0 和 false 有效；未映射字段保留。'" type="info" :closable="false" />
    <el-alert v-if="workflow" :title="`使用已保存工作流「${workflow.name}」的实例、范围及映射；需要修改时请返回任务配置。`" type="info" :closable="false" />
    <el-form label-position="top" :disabled="busy">
      <div class="form-grid">
        <el-form-item label="来源类型"><el-radio-group v-model="form.mode" :disabled="frozen"><el-radio-button value="sql">独立 SQL</el-radio-button><el-radio-button value="csv">CSV 文件</el-radio-button></el-radio-group></el-form-item>
        <el-form-item label="目标实例"><el-input :model-value="instanceName" disabled /></el-form-item>
      </div>
      <el-form-item label="目标知识库（仅在该范围定位）">
        <el-select v-model="form.dataset_ids" multiple :disabled="frozen" :loading="datasetBusy" placeholder="选择一个或多个知识库" style="width:100%">
          <el-option v-for="item in datasets.items" :key="item.id" :label="`${item.name} · ${item.id}`" :value="item.id" />
          <el-option v-for="id in form.dataset_ids.filter(id => !datasets.items.some(item => item.id === id))" :key="id" :label="id" :value="id" />
        </el-select>
      </el-form-item>
      <div v-if="!frozen" class="toolbar">
        <el-input v-model="datasetSearch" aria-label="搜索知识库" placeholder="知识库名称" clearable @keyup.enter="loadDatasets(1)" />
        <el-button :loading="datasetBusy" @click="loadDatasets(1)">查询知识库</el-button>
        <el-button :loading="selectingDatasets" :disabled="datasetBusy || !form.instance_id" @click="selectAllDatasets">全选所有</el-button><el-button :disabled="!form.dataset_ids.length" @click="form.dataset_ids = []">清空选择</el-button><span class="hint">已选择 {{ form.dataset_ids.length }} 项（跨页）</span>
        <Pager :page="datasets.page" :page-size="datasetSize" :total="datasets.total" :has-more="datasets.has_more" @change="loadDatasets" @size-change="datasetSize = $event; loadDatasets(1)" />
      </div>
      <template v-if="form.mode === 'sql'">
        <el-form-item label="只读源数据库"><el-select v-model="form.connection_id" :disabled="frozen" placeholder="选择源连接" style="width:100%"><el-option v-for="item in sourceConnections" :key="item.id" :label="`${item.name} · ${item.type}`" :value="item.id" /></el-select></el-form-item>
        <el-form-item label="单条只读 SQL"><el-input v-model="form.sql" type="textarea" :rows="6" :disabled="frozen" placeholder="SELECT document_id, filename, title FROM doc_metadata" /></el-form-item>
        <el-form-item label="绑定参数（JSON 对象）"><el-input v-model="form.parameters" type="textarea" :rows="3" :disabled="frozen" placeholder='{"from_date":"2026-01-01"}' /></el-form-item>
        <p class="hint">SQL 参数用 :name，数据库只读权限和服务端校验共同保护源数据。</p>
      </template>
      <div v-else class="csv-picker">
        <label for="metadata-csv">CSV 文件（UTF-8 / BOM、有表头、逗号分隔）</label>
        <input id="metadata-csv" type="file" accept=".csv,text/csv" :disabled="busy" @change="chooseCsv" />
        <span v-if="csv" class="hint">{{ csv.name }} · {{ formatBytes(csv.size) }}</span>
        <p class="hint">按文件表头手输源列名。CSV 值按文本处理，例如 false 不自动转换为布尔。</p>
      </div>
      <el-form-item label="日期时区"><el-input v-model="form.timezone" :disabled="frozen" /></el-form-item>
      <FieldMapping ref="mappingEditor" v-model="form.mapping" mode="metadata" :columns="[]" :disabled="busy || frozen" />
    </el-form>
    <p class="hint">定位优先 document_id，再用本系统 local_file_id 关联，最后是含扩展名的完整文件名唯一精确匹配。无效 ID 不降级猜名称，多库关联需明确拆行。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <div class="toolbar"><el-button type="primary" :loading="busy" :disabled="!form.instance_id" @click="preview">{{ workflow?.execution_mode === 'automatic' ? '自动执行元数据' : '生成元数据预览' }}</el-button></div>
  </div>
</template>

<style scoped>
.metadata-form { display:grid; gap:16px; }
.csv-picker { display:grid; gap:8px; margin-bottom:16px; }
.toolbar :deep(.el-input) { max-width:280px; }
</style>
