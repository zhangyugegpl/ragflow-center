<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api.js'
import { allPages, notifyError, formatTime } from '../utils.js'
import Pager from '../components/Pager.vue'
import SelectionTable from '../components/SelectionTable.vue'
import FieldMapping from '../components/FieldMapping.vue'
import ScheduleForm from '../components/ScheduleForm.vue'
import HelpTip from '../components/HelpTip.vue'
import { steps, sourceOptions, sourceSteps, parseParameters, validateWorkflow, runInput, fileSelectionIssue } from '../workflow.mjs'

const props = defineProps({ instanceId: { type: String, default: '' }, connections: { type: Array, default: () => [] } })
const emit = defineEmits(['run', 'import', 'metadata'])
const rows = ref([])
const loading = ref(false)
const error = ref('')
const page = ref(1)
const pageSize = ref(20)
const total = ref(null)
const hasMore = ref(false)
let listRequest = 0
let editorRequest = 0
let pickerRequest = 0
let pickerSelectionRequest = 0
let previewRequest = 0
let disposed = false
const editorOpen = ref(false)
const editorBusy = ref(false)
const editorKey = ref(0)
const editing = ref(null)
const form = ref(blankWorkflow())
const parametersText = ref('{}')
const formIssues = ref([])
const validationSummary = ref(null)
const mappingErrors = ref([])
const preview = ref(null)
const previewBusy = ref(false)
const previewError = ref('')
const toggling = ref('')
const deleting = ref('')
const runOpen = ref(false)
const runWorkflow = ref(null)
const runBusy = ref(false)
const runValues = ref({ file_ids: [], remote_file_ids: [], start_at_override: '' })
const runError = ref('')
const pickerOpen = ref(false)
const pickerKind = ref('')
const pickerRows = ref([])
const pickerSelected = ref([])
const pickerPage = ref(1)
const pickerTotal = ref(null)
const pickerHasMore = ref(false)
const pickerBusy = ref(false)
const pickerError = ref('')
const pickerSearch = ref('')
const pickerAllInstances = ref(false)
const pickerSize = ref(20), pickerSelecting = ref(false)
const datasetNoticeBusy = ref(false)
let pickerSession = 0, datasetNoticeAccepted = false
const datasetNotice = '本程序修改知识库范围仅影响首次映射的新文件，不会重新映射已关联文件。\n\n若在 RAGFlow 中重新关联：v0.27.2 之前的默认行为会重建已有文档，需重新解析；v0.27.2 及之后保留仍选中知识库的文档及解析结果。\n\n替换模式下，取消选择的知识库关联仍会删除。'
const localFolders = ref({ items: [], page: 1, total: null, has_more: false }), localFolderId = ref(''), folderSize = ref(20)
let localFolderRequest = 0
const folderTrail = ref([])
const names = ref({})
const sourceType = computed(() => form.value.source.type)
const sqlSource = computed(() => ['sql', 'metadata_sql'].includes(sourceType.value))
const automaticTime = computed(() => sourceType.value === 'sql' && 'time_parameter' in form.value.source)
const timeColumnMapped = computed(() => !!form.value.source.mapping?.updated_at?.trim())
const parametersPlaceholder = computed(() => automaticTime.value ? JSON.stringify({ [form.value.source.time_parameter || 'last_run_time']: '2026-01-01T00:00:00.123456+08:00' }) : '{"start":"2026-01-01"}')
const metadataSource = computed(() => ['metadata_sql', 'metadata_csv'].includes(sourceType.value))
const databases = computed(() => props.connections.filter(item => ['mysql', 'postgresql', 'gaussdb'].includes(item.type)))
const instances = computed(() => props.connections.filter(item => item.type === 'ragflow'))
const scheduleReason = computed(() => sourceType.value === 'metadata_csv' ? 'CSV 需手动上传后预览确认，不能启用定时调度。' : sourceType.value === 'local_files' && !form.value.source.file_ids?.length ? '现场目录导入只能手动执行；保存已落盘文件集合后可启用定时。' : sourceType.value === 'ragflow_files' && form.value.source.selection === 'selected' && !form.value.source.remote_file_ids?.length ? '定时映射须先保存明确的远端文件集合。' : '')
const pickerIsFolder = computed(() => ['folder', 'source-folder'].includes(pickerKind.value))
const pickerIsLocal = computed(() => pickerKind.value.startsWith('local'))
const pickerIsRemote = computed(() => pickerKind.value.startsWith('remote'))
const pickerTitle = computed(() => pickerIsFolder.value ? '选择 RAGFlow 文件夹' : pickerIsLocal.value ? '选择已落盘文件' : pickerIsRemote.value ? '选择明确未关联的远端文件' : '选择目标知识库')
const pickerInstance = computed(() => pickerKind.value.endsWith('run') ? runWorkflow.value?.instance_id : form.value.instance_id)
const pickerFolder = computed(() => pickerKind.value.endsWith('run') ? runWorkflow.value?.source.folder_id : form.value.source.folder_id)

function blankWorkflow() {
  return { name: '', instance_id: props.instanceId, steps: ['download', 'upload', 'map'], stage_retry_limit: 2, source: { type: 'sql', connection_id: '', sql: '', parameters: {}, time_parameter: 'last_run_time', mapping: { business_key: '', file_name: '', file_url: '', updated_at: '', metadata: {} }, start_at: '', timezone: 'Asia/Shanghai' }, folder: { mode: 'existing', folder_id: '', filename_unique: false }, dataset_ids: [], schedule: { enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' } }
}
const idPath = value => encodeURIComponent(value)
function labelFor(type) { return sourceOptions.find(item => item.value === type)?.label || type }
function stepLabel(step) { return steps.find(item => item.value === step)?.label || step }
function fieldError(field) { return formIssues.value.find(item => item.field === field)?.message || '' }
function showIssues(issues) { formIssues.value = issues; if (issues.length) nextTick(() => validationSummary.value?.focus()) }
function remember(items) { for (const item of items) names.value[item.id] = item.name || item.original_name || item.relative_path || item.id }
function nameFor(id) { return names.value[id] || id }
function errorMessage(value) { return value?.message || '请求失败，请重试。' }

async function loadList() {
  const request = ++listRequest
  rows.value = []; error.value = ''; total.value = null; hasMore.value = false
  if (!props.instanceId) return
  loading.value = true
  try {
    const result = await api('/workflows', { query: { instance_id: props.instanceId, page: page.value, page_size: pageSize.value } })
    if (request !== listRequest || disposed) return
    rows.value = result.items; total.value = result.total; hasMore.value = result.has_more
  } catch (value) { if (request === listRequest && !disposed) { error.value = errorMessage(value); notifyError(value) } }
  finally { if (request === listRequest) loading.value = false }
}
function changePage(value) { page.value = value; loadList() }
watch(() => props.instanceId, () => {
  editorRequest++; pickerRequest++; previewRequest++; editorOpen.value = false; pickerOpen.value = false; runOpen.value = false
  editorBusy.value = false; pickerBusy.value = false; previewBusy.value = false; runBusy.value = false
  names.value = {}; page.value = 1; loading.value = false; loadList()
}, { immediate: true })
onBeforeUnmount(() => { disposed = true; listRequest++; editorRequest++; pickerRequest++; previewRequest++ })
watch(() => [form.value.source.connection_id, form.value.source.sql, parametersText.value, form.value.source.time_parameter, form.value.source.timezone], () => {
  previewRequest++; preview.value = null; previewError.value = ''; previewBusy.value = false
})

async function openEditor(row) {
  const request = ++editorRequest
  editorBusy.value = true; formIssues.value = []; mappingErrors.value = []; preview.value = null; previewError.value = ''; previewRequest++
  try {
    const value = row ? await api(`/workflows/${idPath(row.id)}`) : blankWorkflow()
    if (request !== editorRequest || disposed) return
    editing.value = row ? value : null
    form.value = structuredClone(value)
    form.value.stage_retry_limit ??= 0
    form.value.schedule ||= { enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' }
    form.value.folder ||= { mode: 'existing', folder_id: '' }
    form.value.folder.filename_unique ??= false
    form.value.dataset_ids ||= []
    parametersText.value = JSON.stringify(form.value.source.parameters || {}, null, 2)
    editorKey.value++; editorOpen.value = true
  } catch (value) { notifyError(value) }
  finally { if (request === editorRequest) editorBusy.value = false }
}
function changeSource(type) {
  previewRequest++; preview.value = null; previewError.value = ''; formIssues.value = []; mappingErrors.value = []; parametersText.value = '{}'
  const source = { type }
  if (type === 'sql') Object.assign(source, blankWorkflow().source)
  if (type === 'local_files') source.file_ids = []
  if (type === 'ragflow_files') Object.assign(source, { folder_id: '', selection: 'selected', remote_file_ids: [] })
  if (['metadata_sql', 'metadata_csv'].includes(type)) source.mapping = { locator: {}, metadata: {} }
  if (type === 'metadata_sql') Object.assign(source, { connection_id: '', sql: '', parameters: {}, timezone: 'Asia/Shanghai' })
  form.value.source = source
  form.value.steps = type === 'sql' ? ['download', 'upload', 'map'] : type === 'local_files' ? ['upload', 'map'] : type === 'ragflow_files' ? ['map'] : type === 'datasets' ? ['parse_ready'] : ['metadata']
  if (['local_files', 'metadata_csv', 'ragflow_files'].includes(type)) form.value.schedule.enabled = false
  editorKey.value++
}
function changeSteps(value) {
  form.value.steps = steps.map(item => item.value).filter(step => value.includes(step))
}
function changeIncrementalMode(enabled) {
  if (editing.value?.identity_locked) return
  if (enabled) form.value.source.time_parameter = 'last_run_time'
  else delete form.value.source.time_parameter
}
function changeInstance() {
  form.value.dataset_ids = []; form.value.folder = { mode: 'existing', folder_id: '', filename_unique: false }
  if (sourceType.value === 'ragflow_files') { form.value.source.folder_id = ''; form.value.source.remote_file_ids = [] }
  if (sourceType.value === 'local_files') form.value.source.file_ids = []
  names.value = {}; preview.value = null; previewRequest++
}
function payload() {
  const value = { name: form.value.name.trim(), instance_id: form.value.instance_id, steps: [...form.value.steps], stage_retry_limit: form.value.stage_retry_limit, source: JSON.parse(JSON.stringify(form.value.source)), schedule: { ...form.value.schedule } }
  if (sqlSource.value) value.source.parameters = parseParameters(parametersText.value)
  if (sourceType.value === 'sql' && (automaticTime.value || !timeColumnMapped.value)) delete value.source.start_at
  if (value.steps.includes('upload')) value.folder = { ...(form.value.folder.mode === 'create' ? { mode: 'create', name: form.value.folder.name } : { mode: 'existing', folder_id: form.value.folder.folder_id }), filename_unique: form.value.folder.filename_unique === true }
  if (sourceType.value === 'ragflow_files' && value.source.selection !== 'selected') delete value.source.remote_file_ids
  if (value.steps.includes('map') || metadataSource.value || sourceType.value === 'datasets') value.dataset_ids = [...form.value.dataset_ids]
  return value
}
async function saveWorkflow() {
  let body
  try { body = payload() } catch (value) { showIssues([{ field: 'source.parameters', message: value.message }]); return }
  showIssues([...validateWorkflow(body), ...mappingErrors.value.map(message => ({ field: 'source.mapping', message }))])
  if (formIssues.value.length) return
  editorBusy.value = true
  const instance = props.instanceId
  try {
    await api(editing.value ? `/workflows/${idPath(editing.value.id)}` : '/workflows', { method: editing.value ? 'PATCH' : 'POST', body })
    if (instance !== props.instanceId || disposed) return
    editorOpen.value = false; ElMessage.success('工作流已保存'); await loadList()
  } catch (value) { notifyError(value); showIssues(value.fields?.length ? value.fields : [{ field: 'save', message: errorMessage(value) }]) }
  finally { editorBusy.value = false }
}
async function previewSQL() {
  const request = ++previewRequest
  previewError.value = ''; preview.value = null
  let parameters
  try { parameters = parseParameters(parametersText.value) } catch (value) { previewError.value = value.message; return }
  if (!form.value.source.connection_id || !form.value.source.sql.trim()) { previewError.value = '请先选择源库并填写只读 SQL。'; return }
  previewBusy.value = true
  try {
    const mapping = JSON.parse(JSON.stringify(form.value.source.mapping))
    const result = await api('/sql/preview', { method: 'POST', body: { connection_id: form.value.source.connection_id, sql: form.value.source.sql, parameters, mapping, purpose: sourceType.value === 'sql' ? 'download' : 'metadata', limit: 100, ...(automaticTime.value ? { time_parameter: form.value.source.time_parameter, timezone: form.value.source.timezone } : {}) } })
    if (request !== previewRequest || disposed) return
    preview.value = result
  } catch (value) { if (request === previewRequest && !disposed) { previewError.value = errorMessage(value); notifyError(value) } }
  finally { if (request === previewRequest) previewBusy.value = false }
}
async function toggleSchedule(row) {
  toggling.value = row.id
  const instance = props.instanceId
  try {
    const full = await api(`/workflows/${idPath(row.id)}`)
    if (instance !== props.instanceId || disposed) return
    const schedule = { ...(full.schedule || { cron: '0 2 * * *', timezone: 'Asia/Shanghai' }), enabled: !full.schedule?.enabled }
    const issues = validateWorkflow({ ...full, schedule }).filter(issue => issue.field === 'schedule')
    if (issues.length) { ElMessage.warning(issues[0].message); return }
    await api(`/workflows/${idPath(row.id)}`, { method: 'PATCH', body: { schedule } })
    if (instance !== props.instanceId || disposed) return
    ElMessage.success(schedule.enabled ? '已启用定时调度' : '已暂停后续调度'); await loadList()
  } catch (value) { notifyError(value) }
  finally { toggling.value = '' }
}
async function removeWorkflow(row) {
  const instance = props.instanceId
  try {
    await ElMessageBox.confirm(`确认删除工作流「${row.name}」？将停止后续调度并隐藏配置，历史运行和文件记录保留。`, '删除工作流', { type: 'warning', confirmButtonText: '删除工作流', cancelButtonText: '取消', distinguishCancelAndClose: true })
    if (instance !== props.instanceId || disposed) return
    deleting.value = row.id
    await api(`/workflows/${idPath(row.id)}`, { method: 'DELETE' })
    if (instance !== props.instanceId || disposed) return
    if (rows.value.length === 1 && page.value > 1) page.value--
    ElMessage.success('工作流已删除'); await loadList()
  } catch (value) { if (value !== 'cancel' && value !== 'close') notifyError(value) }
  finally { deleting.value = '' }
}
async function openRun(row) {
  runError.value = ''; runBusy.value = true
  const instance = props.instanceId
  try {
    const value = await api(`/workflows/${idPath(row.id)}`)
    if (instance !== props.instanceId || disposed) return
    if (value.source.type === 'metadata_csv' || (value.source.type === 'metadata_sql' && value.execution_mode !== 'automatic')) { emit('metadata', value); return }
    runWorkflow.value = value
    runValues.value = { file_ids: [...(value.source.file_ids || [])], remote_file_ids: [...(value.source.remote_file_ids || [])], start_at_override: '' }
    runOpen.value = true
  } catch (value) { notifyError(value) }
  finally { runBusy.value = false }
}
async function startRun() {
  const workflow = runWorkflow.value
  const body = runInput(workflow.source.type, runValues.value)
  if (workflow.source.type === 'local_files' && !body.file_ids?.length) { runError.value = '请选择已落盘文件，或使用目录导入入口。'; return }
  if (workflow.source.type === 'ragflow_files' && workflow.source.selection === 'selected' && !body.remote_file_ids?.length) { runError.value = '请选择本次明确未关联的远端文件。'; return }
  runBusy.value = true; runError.value = ''
  try {
    const result = await api(`/workflows/${idPath(workflow.id)}/runs`, { method: 'POST', body, idempotent: true })
    runOpen.value = false; emit('run', result.run_id)
  } catch (value) { runError.value = errorMessage(value); notifyError(value) }
  finally { runBusy.value = false }
}
async function beginImport(row) {
  const instance = props.instanceId
  try {
    const workflow = await api(`/workflows/${idPath(row.id)}`)
    if (instance !== props.instanceId || disposed) return
    if (workflow.steps.includes('metadata')) { ElMessage.warning('现场目录没有来源元数据。请编辑工作流移除元数据步骤，再导入目录。'); return }
    emit('import', workflow)
  } catch (value) { notifyError(value) }
}

function openPicker(kind) {
  pickerSession++; datasetNoticeAccepted = false; pickerSelecting.value = false
  pickerSelectionRequest++
  pickerKind.value = kind; pickerPage.value = 1; pickerSearch.value = ''; pickerAllInstances.value = false; folderTrail.value = []
  pickerSelected.value = [...(kind === 'datasets' ? form.value.dataset_ids : kind === 'local-config' ? form.value.source.file_ids || [] : kind === 'remote-config' ? form.value.source.remote_file_ids || [] : kind === 'local-run' ? runValues.value.file_ids : kind === 'remote-run' ? runValues.value.remote_file_ids : [])]
  pickerOpen.value = true
  if (pickerIsLocal.value) { localFolderId.value = ''; loadLocalFolders() } else loadPicker()
}
function pickerResource() {
  let path = `/connections/${idPath(pickerInstance.value)}/${pickerIsFolder.value ? 'folders' : pickerIsRemote.value ? 'files' : 'datasets'}`
  const query = { page: pickerPage.value, page_size: pickerSize.value }
  if (pickerIsFolder.value && folderTrail.value.length) query.parent_id = folderTrail.value.at(-1).id
  if (pickerIsRemote.value) query.folder_id = pickerFolder.value
  if ((pickerIsRemote.value || pickerKind.value === 'datasets') && pickerSearch.value.trim()) query.name = pickerSearch.value.trim()
  if (pickerIsLocal.value) {
    path = `/local-folders/${idPath(localFolderId.value)}/files`
    if (!pickerAllInstances.value) query.instance_id = pickerInstance.value
  }
  return { path, query }
}
async function loadLocalFolders(page = 1) {
  const token = ++localFolderRequest
  clearPickerSelection(); pickerRequest++
  pickerBusy.value = true; pickerError.value = ''
  try {
    const result = await api('/local-folders', { query: { instance_id: pickerAllInstances.value ? undefined : pickerInstance.value, page, page_size: folderSize.value } })
    if (token !== localFolderRequest || !pickerOpen.value || disposed) return
    localFolders.value = result
    if (!result.items.some(item => item.id === localFolderId.value)) localFolderId.value = result.items[0]?.id || ''
    pickerPage.value = 1; await loadPicker()
  } catch (value) { if (token === localFolderRequest) { pickerError.value = errorMessage(value); notifyError(value) } }
  finally { if (token === localFolderRequest) pickerBusy.value = false }
}
function clearPickerSelection() {
  if (pickerKind.value === 'datasets' && pickerSelected.value.length) return updatePickerSelection([])
  pickerSelectionRequest++; pickerSelected.value = []; pickerSelecting.value = false
}
function changeLocalFolder() { clearPickerSelection(); pickerPage.value = 1; loadPicker() }
async function selectAllPicker() {
  const token = pickerRequest, selectionToken = ++pickerSelectionRequest
  pickerSelecting.value = true
  try {
    if (pickerKind.value === 'datasets' && !await confirmDatasetChange(true, selectionToken)) return
    if (token !== pickerRequest || selectionToken !== pickerSelectionRequest || !pickerOpen.value || disposed) return
    const { path, query } = pickerResource()
    const items = await allPages(path, query)
    if (token !== pickerRequest || selectionToken !== pickerSelectionRequest || !pickerOpen.value || disposed) return
    remember(items); pickerSelected.value = items.filter(item => !rowRestriction(item)).map(item => item.id)
  } catch (value) { if (token === pickerRequest && selectionToken === pickerSelectionRequest) notifyError(value) }
  finally { if (selectionToken === pickerSelectionRequest) pickerSelecting.value = false }
}
async function loadPicker() {
  const request = ++pickerRequest
  pickerBusy.value = true; pickerError.value = ''; pickerRows.value = []; pickerTotal.value = null; pickerHasMore.value = false
  if (pickerIsLocal.value && !localFolderId.value) { pickerBusy.value = false; return }
  const { path, query } = pickerResource()
  try {
    const result = await api(path, { query })
    if (request !== pickerRequest || disposed) return
    pickerRows.value = result.items; pickerTotal.value = result.total; pickerHasMore.value = result.has_more; remember(result.items)
  } catch (value) { if (request === pickerRequest && !disposed) { pickerError.value = errorMessage(value); notifyError(value) } }
  finally { if (request === pickerRequest) pickerBusy.value = false }
}
function pickerChangePage(value) { pickerPage.value = value; loadPicker() }
watch(pickerSearch, () => { pickerSelected.value = []; pickerRequest++; pickerSelectionRequest++; pickerSelecting.value = false }, { flush: 'sync' })
watch(pickerAllInstances, () => { pickerSelected.value = []; pickerRequest++; localFolderId.value = '' }, { flush: 'sync' })
watch(pickerOpen, value => { if (!value) { pickerSession++; pickerSelectionRequest++; pickerRequest++; pickerSelecting.value = false } }, { flush: 'sync' })
function selectedPicker(id) { return pickerSelected.value.includes(id) }
async function selectPicker(id, selected, event) {
  await updatePickerSelection(selected ? [...new Set([...pickerSelected.value, id])] : pickerSelected.value.filter(value => value !== id))
  // An unchanged model does not reset the native checkbox after a canceled async confirmation.
  if (event?.target?.type === 'checkbox') event.target.checked = selectedPicker(id)
}
async function confirmDatasetChange(inPicker = true, selectionToken = pickerSelectionRequest) {
  if (!form.value.steps.includes('map') || inPicker && datasetNoticeAccepted) return true
  if (datasetNoticeBusy.value) return false
  const owner = form.value, instance = owner.instance_id, session = pickerSession
  datasetNoticeBusy.value = true
  try {
    await ElMessageBox.confirm(datasetNotice, '知识库范围注意事项', { type: 'warning', confirmButtonText: '我已了解，继续选择', cancelButtonText: '取消本次变更', distinguishCancelAndClose: true, closeOnClickModal: false, customClass: 'dataset-scope-message' })
    if (disposed || form.value !== owner || form.value.instance_id !== instance ||
        inPicker && (!pickerOpen.value || pickerKind.value !== 'datasets' || session !== pickerSession || selectionToken !== pickerSelectionRequest)) return false
    if (inPicker) datasetNoticeAccepted = true
    return true
  } catch (value) {
    if (value !== 'cancel' && value !== 'close') notifyError(value)
    return false
  } finally { datasetNoticeBusy.value = false }
}
async function updatePickerSelection(next) {
  if (next.length === pickerSelected.value.length && next.every(id => pickerSelected.value.includes(id))) return
  const token = ++pickerSelectionRequest
  pickerSelecting.value = false
  if (pickerKind.value === 'datasets' && !await confirmDatasetChange(true, token)) return
  if (token !== pickerSelectionRequest || disposed) return
  pickerSelected.value = next
}
async function removeDataset(id) {
  if (await confirmDatasetChange(false)) form.value.dataset_ids = form.value.dataset_ids.filter(value => value !== id)
}
function rowRestriction(row) {
  if (pickerIsRemote.value) return fileSelectionIssue(row, null, 'remote')
  if (!pickerIsLocal.value) return ''
  const workflow = pickerKind.value.endsWith('run') ? runWorkflow.value : form.value
  return fileSelectionIssue(row, workflow, 'local')
}
function chooseFolder(row) {
  if (pickerKind.value === 'folder') form.value.folder.folder_id = row.id
  else { form.value.source.folder_id = row.id; form.value.source.remote_file_ids = [] }
  pickerOpen.value = false
}
function browseFolder(row) { pickerSelected.value = []; folderTrail.value.push({ id: row.id, name: row.name }); pickerPage.value = 1; loadPicker() }
function folderBack(index) { pickerSelected.value = []; folderTrail.value = folderTrail.value.slice(0, index); pickerPage.value = 1; loadPicker() }
async function applyPicker() {
  if (pickerKind.value === 'datasets') {
    const changed = pickerSelected.value.length !== form.value.dataset_ids.length || pickerSelected.value.some(id => !form.value.dataset_ids.includes(id))
    if (changed && !await confirmDatasetChange()) return
    form.value.dataset_ids = [...pickerSelected.value]
  }
  if (pickerKind.value === 'local-config') form.value.source.file_ids = [...pickerSelected.value]
  if (pickerKind.value === 'remote-config') form.value.source.remote_file_ids = [...pickerSelected.value]
  if (pickerKind.value === 'local-run') runValues.value.file_ids = [...pickerSelected.value]
  if (pickerKind.value === 'remote-run') runValues.value.remote_file_ids = [...pickerSelected.value]
  pickerOpen.value = false
}
</script>

<template>
  <section class="workflows-page">
    <div class="page-heading"><div><h1>任务配置</h1><p class="muted">组合运营步骤，保存输入与调度；也可单独执行一个步骤。</p></div><el-button type="primary" :disabled="!instanceId" :loading="editorBusy" @click="openEditor()">新建工作流</el-button></div>
    <el-alert v-if="!instanceId" title="请先选择一个 RAGFlow 实例，再配置或运行工作流。" type="info" :closable="false" />
    <div v-else class="panel">
      <div class="toolbar"><span class="section-title">工作流列表</span><el-button :loading="loading" @click="loadList">刷新</el-button></div>
      <el-alert v-if="error" :title="error" type="error" :closable="false"><el-button size="small" @click="loadList">重试</el-button></el-alert>
      <SelectionTable :scope="instanceId" :load-all="() => allPages('/workflows', { instance_id: instanceId })" v-loading="loading" :data="rows" empty-text="暂无工作流，创建一个 SQL 下载或目录上传任务。">
        <el-table-column label="工作流" min-width="200"><template #default="{ row }"><strong>{{ row.name }}</strong><p class="table-note">{{ labelFor(row.source?.type) }} · {{ row.execution_mode === 'automatic' ? '自动执行' : '历史手动模式' }}</p></template></el-table-column>
        <el-table-column label="步骤" min-width="220"><template #default="{ row }"><div class="step-tags"><el-tag v-for="step in row.steps" :key="step" type="info" size="small">{{ stepLabel(step) }}</el-tag></div></template></el-table-column>
        <el-table-column label="调度" min-width="210"><template #default="{ row }"><el-tag :type="row.schedule?.enabled ? 'success' : 'info'" size="small">{{ row.schedule?.enabled ? '已启用' : '已暂停' }}</el-tag><p class="table-note code">{{ row.schedule?.cron || '未设置' }}</p><p class="table-note">下次：{{ formatTime(row.next_due_at) }}</p></template></el-table-column>
        <el-table-column label="操作" min-width="290"><template #default="{ row }"><div class="row-actions"><el-button size="small" @click="openEditor(row)">编辑</el-button><el-button size="small" :loading="runBusy" @click="openRun(row)">{{ row.source?.type === 'metadata_csv' || (row.source?.type === 'metadata_sql' && row.execution_mode !== 'automatic') ? '预览元数据' : '运行' }}</el-button><el-button v-if="row.source?.type === 'local_files' && row.steps?.[0] === 'upload'" size="small" @click="beginImport(row)">导入目录</el-button><el-button size="small" :loading="toggling === row.id" @click="toggleSchedule(row)">{{ row.schedule?.enabled ? '暂停定时' : '启用定时' }}</el-button><el-button size="small" type="danger" :loading="deleting === row.id" :disabled="!!deleting" @click="removeWorkflow(row)">删除</el-button></div></template></el-table-column>
      </SelectionTable>
      <Pager :page="page" :page-size="pageSize" :total="total" :has-more="hasMore" @change="changePage" @size-change="pageSize = $event; changePage(1)" />
    </div>

    <el-drawer v-model="editorOpen" :title="editing ? '编辑工作流' : '新建工作流'" size="min(860px, 100vw)" :close-on-click-modal="false" :before-close="done => { if (!editorBusy) done() }">
      <el-form label-position="top" class="workflow-form" @submit.prevent="saveWorkflow">
        <el-alert v-if="editing?.identity_locked" title="已有处理记录：目标实例、来源类型、源连接、文件标识与时间列映射已锁定。更换身份条件请新建工作流。" type="info" :closable="false" />
        <div class="form-grid"><el-form-item label="工作流名称" :error="fieldError('name')"><el-input v-model="form.name" placeholder="如 公文增量入库" /></el-form-item><el-form-item label="目标实例" :error="fieldError('instance_id')"><el-select v-model="form.instance_id" :disabled="editing?.identity_locked" @change="changeInstance"><el-option v-for="instance in instances" :key="instance.id" :label="instance.name" :value="instance.id" /></el-select></el-form-item></div>
        <el-form-item label="输入来源" :error="fieldError('source.type')"><el-select :model-value="sourceType" :disabled="editing?.identity_locked" @change="changeSource"><el-option v-for="source in sourceOptions" :key="source.value" :label="source.label" :value="source.value" /></el-select></el-form-item>
        <el-form-item label="执行步骤（固定依赖顺序）" :error="fieldError('steps')"><template #label><span class="section-heading">执行步骤（固定依赖顺序）<HelpTip label="执行步骤" content="每一步只放行成功项。解析候选就绪后工作流结束；自动触发开启时，按本次运行快照的知识库范围启动解析会话，持续分批至完成。未配置策略时使用默认 30 分钟 / 负载 20 / 每轮 60；显式关闭后可到解析页手动开始。" /></span></template><el-checkbox-group :model-value="form.steps" class="step-checkboxes" @update:model-value="changeSteps"><el-checkbox v-for="step in steps" :key="step.value" :value="step.value" :disabled="!sourceSteps[sourceType]?.includes(step.value)">{{ step.label }}</el-checkbox></el-checkbox-group></el-form-item>

        <el-form-item label="阶段自动重试次数" :error="fieldError('stage_retry_limit')"><el-input-number v-model="form.stage_retry_limit" :min="0" :max="5" :precision="0" :step="1" step-strictly aria-label="阶段自动重试次数" /><p class="hint">每个阶段首次执行后，最多额外重试此次数；0 表示不自动重试。只处理失败项，已成功项保留；结果未确认时先核实，需人工决定的元数据不会自动覆盖。配置在启动运行时冻结。</p></el-form-item>
        <div v-if="sqlSource" class="form-section">
          <h2 class="section-heading">只读 SQL 与字段映射<HelpTip label="只读 SQL 与字段映射" content="后端会检查只读 SQL、字段与文件 URL 允许范围。时间以源字符串保存，不转换浏览器 Date；同一文件标识不重复上传或替换正文，补数可在运行时指定本次起始时间。" /></h2>
          <template v-if="sourceType === 'sql'">
            <el-form-item label="增量方式"><template #label><span class="section-heading">增量方式<HelpTip label="增量方式" :content="automaticTime ? '在绑定参数 JSON 中为自动时间参数填写一次日期时间初值；后续用上次成功运行的开始时间替换，其他参数保持固定。更新时间列可在下方选择。已有运行记录后，增量方式、自动参数名与更新时间映射锁定；按任务开始时间推进时源时区也锁定。' : (timeColumnMapped ? '当前沿用旧的更新时间游标。' : '未映射更新时间，将查询全部 SQL 结果并按文件标识去重。') + '可开启按任务开始时间推进；已有运行记录时须新建工作流。'" /></span></template><el-switch :model-value="automaticTime" :disabled="editing?.identity_locked" active-text="按任务开始时间推进" inactive-text="不自动替换时间参数" @change="changeIncrementalMode" /></el-form-item>
            <el-form-item v-if="automaticTime" label="自动时间参数名" :error="fieldError('source.time_parameter')"><el-input v-model.trim="form.source.time_parameter" :disabled="editing?.identity_locked" placeholder="last_run_time" /></el-form-item>
          </template>
          <el-form-item label="源数据库连接" :error="fieldError('source.connection_id')"><el-select v-model="form.source.connection_id" :disabled="editing?.identity_locked" placeholder="选择 MySQL / PostgreSQL / GaussDB"><el-option v-for="connection in databases" :key="connection.id" :label="`${connection.name} · ${connection.type}`" :value="connection.id" /></el-select></el-form-item>
          <el-form-item label="单条只读 SQL" :error="fieldError('source.sql')"><el-input v-model="form.source.sql" type="textarea" :rows="5" class="code" placeholder="SELECT id, filename, url, updated_at, title FROM source_docs" /></el-form-item>
          <el-form-item label="绑定参数（JSON 标量对象）" :error="fieldError('source.parameters')"><template #label><span class="section-heading">绑定参数（JSON 标量对象）<HelpTip label="SQL 绑定参数" content="SQL 参数写作 :name，绑定参数使用 JSON 对象，只允许标量或 null。开启自动时间参数时，请在这里填写首次运行的日期时间初值。" /></span></template><el-input v-model="parametersText" type="textarea" :rows="2" class="code" :placeholder="parametersPlaceholder" /></el-form-item>
          <p v-if="automaticTime" class="hint">SQL 示例：<span class="code">WHERE {{ form.source.mapping.updated_at || 'updated_at' }} &gt;= :{{ form.source.time_parameter || 'last_run_time' }}</span>。<template v-if="timeColumnMapped">后台同时限定更新时间早于本轮运行开始时间，范围为左闭右开。</template><template v-else>未映射更新时间：仅自动替换参数起点，查询范围由 SQL 条件控制，不额外限制本轮上界。</template></p>
          <div class="toolbar"><el-button :loading="previewBusy" @click="previewSQL">预览 SQL（最多 100 行）</el-button><span v-if="preview" class="muted">{{ preview.rows.length }} 行样例{{ preview.truncated ? '，结果已截断' : '' }}</span></div>
          <el-alert v-if="previewError" :title="previewError" type="error" :closable="false"><el-button size="small" @click="previewSQL">重试预览</el-button></el-alert>
          <template v-if="preview"><div class="preview-table"><SelectionTable :key="previewRequest" paginate :data="preview.rows" max-height="250" size="small"><el-table-column v-for="column in preview.columns" :key="column.name" :prop="column.name" :label="`${column.name} · ${column.type}`" min-width="150"><template #default="{ row }">{{ row[column.name] === null ? 'null' : String(row[column.name]) }}</template></el-table-column></SelectionTable></div></template>
          <FieldMapping :key="editorKey" v-model="form.source.mapping" :mode="sourceType === 'sql' ? 'download' : 'metadata'" :columns="preview?.columns || []" :lock-business-key="!!editing?.identity_locked" :lock-updated-at="!!editing?.identity_locked" :lock-file-url="!!editing?.identity_locked && !editing.source.mapping?.business_key?.trim()" @validation="mappingErrors = $event" />
          <div v-if="sourceType === 'sql'" class="form-grid"><el-form-item v-if="!automaticTime && timeColumnMapped" label="初始源时间（原始字符串）" :error="fieldError('source.start_at')"><el-input v-model="form.source.start_at" class="code" placeholder="2026-01-01T00:00:00.123456+08:00" /></el-form-item><el-form-item label="源时间时区" :error="fieldError('source.timezone')"><el-input v-model="form.source.timezone" :disabled="!!editing?.identity_locked && automaticTime" placeholder="Asia/Shanghai" /></el-form-item></div>
        </div>

        <div v-if="sourceType === 'local_files'" class="form-section"><h2 class="section-heading">已落盘文件<HelpTip label="已落盘文件" content="现场新目录请先保存工作流，再点“导入目录”；目录展平到一个远端文件夹，不保留多级结构。省略上传须已有该实例的远端文件 ID；省略映射须已有文档关联。跨实例复用文件需重新上传，后端保留独立处理记录。" /></h2><el-button :disabled="!form.instance_id" @click="openPicker('local-config')">选择已落盘文件</el-button><div class="selected-tags"><el-tag v-for="id in form.source.file_ids" :key="id" closable @close="form.source.file_ids = form.source.file_ids.filter(value => value !== id)">{{ nameFor(id) }}</el-tag></div><p class="hint">已选 {{ form.source.file_ids.length }} 个文件</p><el-alert v-if="form.steps.includes('metadata')" title="元数据步骤仅适用于具有已保存来源元数据的本地文件。现场目录无元数据来源，导入前请移除此步骤；后端会逐项校验。" type="warning" :closable="false" /></div>

        <div v-if="sourceType === 'ragflow_files'" class="form-section"><h2>远端未关联文件</h2><el-form-item label="输入文件夹" :error="fieldError('source.folder_id')"><div class="resource-line"><span>{{ form.source.folder_id ? nameFor(form.source.folder_id) : '尚未选择' }}</span><el-button :disabled="!form.instance_id" @click="openPicker('source-folder')">选择文件夹</el-button></div></el-form-item><el-form-item label="文件范围"><el-radio-group v-model="form.source.selection"><el-radio value="selected">明确选择文件</el-radio><el-radio value="unmapped_in_folder">文件夹内尚未关联的文件</el-radio></el-radio-group></el-form-item><template v-if="form.source.selection === 'selected'"><el-button :disabled="!form.source.folder_id" @click="openPicker('remote-config')">选择远端文件</el-button><div class="selected-tags"><el-tag v-for="id in form.source.remote_file_ids" :key="id" closable @close="form.source.remote_file_ids = form.source.remote_file_ids.filter(value => value !== id)">{{ nameFor(id) }}</el-tag></div></template><p class="hint">关联信息未核实或已有任意知识库关联的文件不能再次映射。目标集合只影响首次映射的新文件。</p></div>
        <div v-if="sourceType === 'metadata_csv'" class="form-section"><h2>CSV 元数据映射</h2><FieldMapping :key="editorKey" v-model="form.source.mapping" mode="metadata" @validation="mappingErrors = $event" /><p class="hint">保存后通过“预览元数据”上传 UTF-8 CSV，确认目标数与样例后执行，不通过普通运行入口。</p></div>
        <el-alert v-if="sourceType === 'metadata_sql'" :title="!editing || editing.execution_mode === 'automatic' ? '自动执行按已保存 SQL、映射与范围校验并写入；失败项可在原运行重试。启用 Cron 后按计划执行。' : '历史手动模式先生成目标和变更预览，再确认写入。启用 Cron 即授权按已保存配置执行。'" type="info" :closable="false" />

        <div v-if="form.steps.includes('upload')" class="form-section">
          <h2 class="section-heading">上传目标文件夹<HelpTip label="上传目标文件夹" content="选择现有 RAGFlow 文件夹，或每次运行创建一个文件夹。同一批次文件集中上传，重试继续使用原运行的目标文件夹。" /></h2>
          <el-form-item label="文件夹方式" :error="fieldError('folder')"><el-radio-group v-model="form.folder.mode"><el-radio value="existing">已有文件夹</el-radio><el-radio value="create">每次运行创建文件夹</el-radio></el-radio-group></el-form-item>
          <el-form-item label="文件名唯一标识" :error="fieldError('folder.filename_unique')"><template #label><span class="section-heading">文件名唯一标识<HelpTip label="文件名唯一标识" content="关闭时按原文件名上传，开启后追加系统唯一标记；重名由 RAGFlow 处理。容器落盘名称不受影响。" /></span></template><el-switch v-model="form.folder.filename_unique" aria-label="文件名唯一标识" active-text="开启" inactive-text="关闭" /></el-form-item>
          <el-form-item v-if="form.folder.mode === 'existing'" label="目标文件夹"><div class="resource-line"><span>{{ form.folder.folder_id ? nameFor(form.folder.folder_id) : '尚未选择' }}</span><el-button :disabled="!form.instance_id" @click="openPicker('folder')">选择文件夹</el-button></div></el-form-item>
          <el-form-item v-else label="新文件夹名称"><el-input v-model="form.folder.name" placeholder="如 公文导入" /></el-form-item>
        </div>
        <div v-if="form.steps.includes('map') || metadataSource || sourceType === 'datasets'" class="form-section"><h2 class="section-heading">目标知识库<HelpTip label="知识库范围" :content="form.steps.includes('map') ? datasetNotice : '可选多个知识库，仅在所选范围中定位和处理文档。'" /></h2><el-form-item label="知识库范围" :error="fieldError('dataset_ids')"><el-button :disabled="!form.instance_id || datasetNoticeBusy" @click="openPicker('datasets')">选择知识库</el-button></el-form-item><div class="selected-tags"><el-tag v-for="id in form.dataset_ids" :key="id" closable @close="removeDataset(id)">{{ nameFor(id) }}</el-tag></div><p class="hint">{{ form.steps.includes('map') ? '可选多个知识库；范围变更仅影响首次映射的新文件。' : '可选多个知识库，仅处理所选范围。' }}</p></div>
        <div class="form-section"><h2>定时调度</h2><ScheduleForm :key="editorKey" v-model="form.schedule" :disabled-reason="scheduleReason" /><el-form-item :error="fieldError('schedule')" /><p v-if="editing?.next_due_at" class="hint">当前下次触发：{{ formatTime(editing.next_due_at) }}</p></div>
        <div v-if="editing?.cursor" class="cursor-box"><strong>{{ editing.cursor.last_run_at ? '下次增量起点' : '当前增量游标' }}</strong><p v-if="editing.cursor.last_run_at" class="code">{{ formatTime(editing.cursor.last_run_at) }}</p><p v-else class="code">更新时间：{{ formatTime(editing.cursor.updated_at) }}<br>业务主键：{{ editing.cursor.business_key }}</p><span class="hint">进度只读；本次补数不推进正常增量水位。</span></div>
        <div v-if="formIssues.length" ref="validationSummary" tabindex="-1" role="alert"><el-alert type="error" :closable="false" title="请完善以下配置后保存"><ul class="validation-list"><li v-for="(issue, index) in formIssues" :key="index">{{ issue.message }}</li></ul></el-alert></div>
      </el-form>
      <template #footer><div class="row-actions"><el-button :disabled="editorBusy" @click="editorOpen = false">取消</el-button><el-button type="primary" :loading="editorBusy" @click="saveWorkflow">保存工作流</el-button></div></template>
    </el-drawer>

    <el-dialog v-model="runOpen" title="运行工作流" width="min(640px, 94vw)" :close-on-click-modal="false" :before-close="done => { if (!runBusy) done() }">
      <template v-if="runWorkflow"><p><strong>{{ runWorkflow.name }}</strong></p><p class="hint">本次运行会冻结配置与输入。后台受理后可在运行详情跟踪逐项结果。</p><el-form label-position="top"><el-form-item v-if="runWorkflow.source.type === 'sql' && (runWorkflow.source.time_parameter || runWorkflow.source.mapping?.updated_at)" label="本次补数起始时间（可选，源时间原字符串）"><el-input v-model="runValues.start_at_override" class="code" placeholder="2026-10-01 00:00:00" /><p class="hint">仅本次重读；保留源精度，不倒退正常游标，不替换已成功正文。</p></el-form-item><p v-if="runWorkflow.source.type === 'sql' && !runWorkflow.source.time_parameter && !runWorkflow.source.mapping?.updated_at" class="hint">未设置时间参数和更新时间列，本次查询全部 SQL 结果并按文件标识去重，不使用补数起点。</p><template v-if="runWorkflow.source.type === 'local_files'"><el-form-item label="本次已落盘文件"><el-button @click="openPicker('local-run')">选择 / 替换本次输入</el-button></el-form-item><div class="selected-tags"><el-tag v-for="id in runValues.file_ids" :key="id" closable @close="runValues.file_ids = runValues.file_ids.filter(value => value !== id)">{{ nameFor(id) }}</el-tag></div><el-button v-if="runWorkflow.steps[0] === 'upload'" @click="beginImport(runWorkflow)">改为导入新目录</el-button></template><template v-if="runWorkflow.source.type === 'ragflow_files' && runWorkflow.source.selection === 'selected'"><el-form-item label="本次远端文件"><el-button @click="openPicker('remote-run')">选择 / 替换本次输入</el-button></el-form-item><div class="selected-tags"><el-tag v-for="id in runValues.remote_file_ids" :key="id" closable @close="runValues.remote_file_ids = runValues.remote_file_ids.filter(value => value !== id)">{{ nameFor(id) }}</el-tag></div></template><el-alert v-if="runError" :title="runError" type="error" :closable="false" /></el-form></template>
      <template #footer><el-button :disabled="runBusy" @click="runOpen = false">取消</el-button><el-button type="primary" :loading="runBusy" @click="startRun">启动后台运行</el-button></template>
    </el-dialog>

    <el-dialog v-model="pickerOpen" :title="pickerTitle" width="min(800px, 94vw)" :close-on-click-modal="false" append-to-body>
      <el-alert v-if="pickerKind === 'datasets' && form.steps.includes('map')" title="知识库范围仅影响首次映射的新文件；首次变更选择时请阅读版本注意事项。" type="warning" :closable="false" />
      <div class="toolbar"><template v-if="pickerIsFolder"><el-button size="small" @click="folderBack(0)">根目录</el-button><el-button v-for="(folder, index) in folderTrail" :key="folder.id" size="small" @click="folderBack(index + 1)">{{ folder.name }}</el-button></template><template v-else-if="!pickerIsLocal"><el-input v-model="pickerSearch" clearable placeholder="按名称搜索" aria-label="搜索资源名称" @keyup.enter="pickerPage = 1; loadPicker()" /><el-button @click="pickerPage = 1; loadPicker()">搜索</el-button></template><template v-else><el-checkbox v-model="pickerAllInstances" @change="loadLocalFolders(1)">包含其他实例的已落盘文件</el-checkbox><span class="hint">跨实例复用字节需先上传。</span></template></div>
      <div v-if="pickerIsLocal" class="local-folder-picker">
        <el-select v-model="localFolderId" aria-label="本地文件夹" placeholder="选择本地文件夹" style="width:100%" @change="changeLocalFolder"><el-option v-for="folder in localFolders.items" :key="folder.id" :label="`${folder.name}（${folder.file_count} 份）`" :value="folder.id" /></el-select>
        <Pager :page="localFolders.page" :page-size="folderSize" :total="localFolders.total" :has-more="localFolders.has_more" @change="clearPickerSelection(); loadLocalFolders($event)" @size-change="folderSize = $event; clearPickerSelection(); loadLocalFolders(1)" />
      </div>
      <div v-if="!pickerIsFolder" class="toolbar"><el-button :loading="pickerSelecting" :disabled="datasetNoticeBusy || pickerBusy || (pickerIsLocal && !localFolderId)" @click="selectAllPicker">全选所有</el-button><el-button :disabled="datasetNoticeBusy || !pickerSelected.length" @click="clearPickerSelection">清空选择</el-button><span class="hint">已选择 {{ pickerSelected.length }} 项（跨页）{{ pickerIsLocal ? ' · 当前文件夹' : ' · 当前筛选' }}</span></div>
      <el-alert v-if="pickerError" :title="pickerError" type="error" :closable="false"><el-button size="small" @click="loadPicker">重试</el-button></el-alert>
      <el-table v-loading="pickerBusy" :data="pickerRows" empty-text="当前页无可用资源">
        <el-table-column v-if="!pickerIsFolder" label="选择" width="60"><template #default="{ row }"><el-checkbox :model-value="selectedPicker(row.id)" :disabled="datasetNoticeBusy || !!rowRestriction(row)" :aria-label="`选择 ${row.name || row.original_name || row.id}`" @change="(selected, event) => selectPicker(row.id, selected, event)" /></template></el-table-column>
        <el-table-column label="名称" min-width="220"><template #default="{ row }">{{ row.name || row.original_name || row.relative_path || row.id }}<p class="table-note code">{{ row.id }}</p><p v-if="rowRestriction(row)" class="table-note">{{ rowRestriction(row) }}</p></template></el-table-column>
        <el-table-column v-if="pickerIsLocal" label="已保存关联" min-width="140"><template #default="{ row }">{{ row.remote_file_id ? '已上传' : '未上传' }} · {{ row.documents?.length || 0 }} 个文档<p class="table-note">实例：{{ row.instance_id }}</p></template></el-table-column>
        <el-table-column v-if="pickerIsFolder" label="操作" width="170"><template #default="{ row }"><el-button size="small" @click="browseFolder(row)">进入</el-button><el-button size="small" type="primary" @click="chooseFolder(row)">使用</el-button></template></el-table-column>
      </el-table>
      <Pager :page="pickerPage" :page-size="pickerSize" :total="pickerTotal" :has-more="pickerHasMore" @change="pickerChangePage" @size-change="pickerSize = $event; pickerChangePage(1)" />
      <div v-if="!pickerIsFolder" class="selected-tags"><el-tag v-for="id in pickerSelected" :key="id" closable @close="selectPicker(id, false)">{{ nameFor(id) }}</el-tag></div>
      <template #footer><el-button @click="pickerOpen = false">取消</el-button><el-button v-if="!pickerIsFolder" type="primary" :disabled="datasetNoticeBusy || pickerSelecting || pickerBusy" @click="applyPicker">使用所选 {{ pickerSelected.length }} 项</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.section-heading{display:inline-flex;align-items:center;gap:6px;max-width:100%}.section-heading :deep(.help-tip){align-self:flex-start}
:global(.dataset-scope-message .el-message-box__message){white-space:pre-line;line-height:1.8}
.step-tags,.row-actions,.selected-tags{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.row-actions :deep(.el-button+.el-button){margin-left:0}.table-note{font-size:12px;margin:7px 0 0;color:var(--text-muted,#64748b);overflow-wrap:anywhere}.pagination{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:20px;flex-wrap:wrap}.step-checkboxes{display:flex;flex-wrap:wrap;gap:4px 16px}.step-checkboxes :deep(.el-checkbox){margin-right:0}.workflow-form :deep(.el-select){width:100%}.workflow-form>.el-alert{margin-bottom:20px}.form-section{border-top:1px solid var(--border,#e2e8f0);padding-top:22px;margin-top:24px}.form-section h2{font-size:16px;margin:0 0 18px;font-weight:650}.selected-tags{margin:12px 0;max-height:180px;overflow:auto}.selected-tags :deep(.el-tag){height:auto;min-height:26px;white-space:normal;overflow-wrap:anywhere}.resource-line{display:flex;gap:14px;align-items:center;flex-wrap:wrap;overflow-wrap:anywhere}.preview-table{margin:12px 0 20px}.preview-issue{color:var(--el-color-warning-dark-2);font-size:13px}.cursor-box{padding:16px;background:var(--surface-alt,#f8fafc);border:1px solid var(--border,#e2e8f0);border-radius:8px;margin:20px 0}.cursor-box p{overflow-wrap:anywhere}.validation-list{padding-left:18px;margin:8px 0 0}.toolbar :deep(.el-input){max-width:350px}@media(max-width:640px){.page-heading{align-items:flex-start}.page-heading>.el-button{flex-shrink:0}.pagination :deep(.el-pagination){max-width:100%;overflow:auto}.workflow-form :deep(.form-grid){grid-template-columns:1fr}.toolbar{flex-wrap:wrap}}
</style>
