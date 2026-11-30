<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { Download, Folder, Document, Refresh, Search } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api.js'
import { allPages, formatBytes, formatTime, notifyError } from '../utils.js'
import Pager from '../components/Pager.vue'
import SelectionTable from '../components/SelectionTable.vue'
import StatusBadge from '../components/StatusBadge.vue'

const props = defineProps({ instanceId: String, connections: Array })
const folders = ref({ items: [], total: 0, has_more: false }), files = ref({ items: [], total: 0, has_more: false })
const folderId = ref(''), activeFolder = ref(null), selected = ref([])
const folderSearch = ref(''), appliedFolderSearch = ref(''), fileSearch = ref(''), appliedFileSearch = ref('')
const folderPage = ref(1), folderSize = ref(20), filePage = ref(1), fileSize = ref(20)
const folderBusy = ref(false), fileBusy = ref(false), downloading = ref(''), folderError = ref(''), fileError = ref('')
const deleting = ref('')
const inventoryRevision = ref(0)
const selectionScope = computed(() => JSON.stringify([props.instanceId, folderId.value, appliedFileSearch.value, inventoryRevision.value]))
const selectedBytes = computed(() => selected.value.reduce((sum, file) => sum + (file.size_bytes || 0), 0))
let folderVersion = 0, fileVersion = 0, transfer = null, disposed = false

async function loadFolders() {
  const version = ++folderVersion, instance = props.instanceId
  if (!instance) return
  folderBusy.value = true; folderError.value = ''
  try {
    const result = await api('/downloads/folders', { query: { instance_id: instance, page: folderPage.value, page_size: folderSize.value, name: appliedFolderSearch.value || undefined } })
    if (disposed || version !== folderVersion || instance !== props.instanceId) return
    folders.value = result
    const retained = result.items.find(folder => folder.id === folderId.value)
    if (retained) { activeFolder.value = retained; await loadFiles() }
    else if (result.items.length) await selectFolder(result.items[0])
    else { ++fileVersion; folderId.value = ''; activeFolder.value = null; files.value = { items: [], total: 0, has_more: false }; selected.value = [] }
  } catch (error) { if (version === folderVersion && !disposed) folderError.value = error.message }
  finally { if (version === folderVersion) folderBusy.value = false }
}
async function selectFolder(folder) {
  if (folder.id !== folderId.value && transfer) { transfer.abort(); downloading.value = '' }
  folderId.value = folder.id; activeFolder.value = folder; filePage.value = 1
  fileSearch.value = ''; appliedFileSearch.value = ''; selected.value = []
  await loadFiles()
}
async function loadFiles() {
  const version = ++fileVersion, instance = props.instanceId, batch = folderId.value
  files.value = { items: [], total: null, has_more: false }; fileError.value = ''
  if (!instance || !batch) { fileBusy.value = false; return }
  fileBusy.value = true
  try {
    const result = await api(`/downloads/folders/${encodeURIComponent(batch)}/files`, { query: { instance_id: instance, page: filePage.value, page_size: fileSize.value, name: appliedFileSearch.value || undefined } })
    if (!disposed && version === fileVersion && instance === props.instanceId && batch === folderId.value) files.value = result
  } catch (error) { if (version === fileVersion && !disposed) fileError.value = error.message }
  finally { if (version === fileVersion) fileBusy.value = false }
}
function searchFolders() { appliedFolderSearch.value = folderSearch.value.trim(); folderPage.value = 1; selected.value = []; return loadFolders() }
function searchFiles() { appliedFileSearch.value = fileSearch.value.trim(); filePage.value = 1; selected.value = []; return loadFiles() }
function allFiles() { return allPages(`/downloads/folders/${encodeURIComponent(folderId.value)}/files`, { instance_id: props.instanceId, name: appliedFileSearch.value || undefined }) }
function saveFile({ blob, filename }) {
  const url = URL.createObjectURL(blob), anchor = document.createElement('a')
  anchor.href = url; anchor.download = filename; anchor.style.display = 'none'
  document.body.appendChild(anchor); anchor.click(); anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
async function transferFile(path, options, action) {
  if (downloading.value || deleting.value) return
  const instance = props.instanceId, batch = folderId.value
  const controller = new AbortController(); transfer = controller; downloading.value = action
  try {
    const result = await api(path, { ...options, responseType: 'blob', signal: controller.signal })
    if (disposed || controller.signal.aborted || instance !== props.instanceId || batch !== folderId.value) return
    saveFile(result); ElMessage.success('已交给浏览器保存，请查看浏览器下载列表')
  } catch (error) { if (!controller.signal.aborted && !disposed) notifyError(error) }
  finally { if (transfer === controller) { downloading.value = ''; transfer = null } }
}
function exportSelection() {
  if (!selected.value.length || !folderId.value) return
  if (selected.value.some(file => file.available === false)) { ElMessage.warning('所选文件包含缺失或不完整文件，无法下载；仍可删除本地记录。'); return }
  return transferFile(`/downloads/folders/${encodeURIComponent(folderId.value)}/archive`, { method: 'POST', body: { instance_id: props.instanceId, file_ids: selected.value.map(file => file.id) } }, 'selected')
}
function exportAll() {
  if (!folderId.value) return
  return transferFile(`/downloads/folders/${encodeURIComponent(folderId.value)}/archive`, { method: 'POST', body: { instance_id: props.instanceId, all: true } }, 'all')
}
function downloadOne(file) {
  if (file.available === false) return
  return transferFile(`/downloads/files/${encodeURIComponent(file.id)}/content`, { query: { instance_id: props.instanceId }, filename: file.original_name }, file.id)
}
async function removeLocalFiles(action, file) {
  if (deleting.value || downloading.value || !folderId.value) return
  const instance = props.instanceId, batch = folderId.value, folder = activeFolder.value
  const ids = action === 'all' ? null : file ? [file.id] : selected.value.map(item => item.id)
  if (ids && !ids.length) return
  const target = action === 'all' ? `批次「${folder.name}」中的全部 ${folder.file_count ?? '所有'} 个文件及文件夹`
    : file ? `批次「${folder.name}」中的文件「${file.original_name || file.id}」` : `批次「${folder.name}」中选中的 ${ids.length} 个文件（含跨页选择）`
  deleting.value = action
  try {
    await ElMessageBox.confirm(`确认永久删除${target}？仅清理容器内的本地副本，RAGFlow 已上传文件、知识库文档与历史运行记录保留。未上传文件删除后需重新下载，此操作不可撤销。`, '删除本地下载文件', { type: 'warning', confirmButtonText: action === 'all' ? '删除批次' : '删除文件', cancelButtonText: '取消', distinguishCancelAndClose: true, closeOnClickModal: false })
    if (disposed || instance !== props.instanceId || batch !== folderId.value) return
    const response = await api(`/downloads/folders/${encodeURIComponent(batch)}`, { method: 'DELETE', body: { instance_id: instance, ...(ids ? { file_ids: ids } : { all: true }) } })
    if (disposed || instance !== props.instanceId || batch !== folderId.value) return
    const removed = new Set(response.deleted_file_ids)
    if (response.folder_deleted && folders.value.items.length === 1 && folderPage.value > 1) folderPage.value--
    if (files.value.items.length && files.value.items.every(item => removed.has(item.id)) && filePage.value > 1) filePage.value--
    inventoryRevision.value++
    selected.value = []
    ElMessage.success(response.folder_deleted ? '本地批次文件夹已删除' : `已删除 ${response.deleted_count} 个本地文件`)
    await loadFolders()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close' && !disposed) notifyError(error)
  } finally { deleting.value = '' }
}
function deleteBatch() { return removeLocalFiles('all') }
function deleteSelection() { return removeLocalFiles('selected') }
function deleteOne(file) { return removeLocalFiles(file.id, file) }
function cancelDownload() { transfer?.abort(); downloading.value = '' }
function uploadState(file) { return file.step_results?.find(step => step.step === 'upload')?.status || (file.remote_file_id ? 'SUCCEEDED' : 'PENDING') }
watch(() => props.instanceId, () => {
  ++folderVersion; ++fileVersion; transfer?.abort(); downloading.value = ''
  folders.value = { items: [], total: 0, has_more: false }; files.value = { items: [], total: 0, has_more: false }
  folderId.value = ''; activeFolder.value = null; selected.value = []; folderPage.value = 1; filePage.value = 1
  folderSearch.value = ''; appliedFolderSearch.value = ''; fileSearch.value = ''; appliedFileSearch.value = ''
  folderError.value = ''; fileError.value = ''; folderBusy.value = false; fileBusy.value = false
  loadFolders()
}, { immediate: true })
onUnmounted(() => { disposed = true; ++folderVersion; ++fileVersion; transfer?.abort() })
</script>

<template>
  <div class="page-heading"><div><h1>下载管理</h1><p>按批次浏览、下载或删除容器内的本地文件。</p></div><el-button :icon="Refresh" :loading="folderBusy" :disabled="!instanceId || !!downloading || !!deleting" @click="loadFolders">刷新文件</el-button></div>
  <el-empty v-if="!instanceId" description="请先选择一个 RAGFlow 实例"/>
  <template v-else>
    <div class="download-overview" aria-label="下载库存概览">
      <div><span>下载批次</span><strong>{{ folders.total ?? '—' }}</strong></div>
      <div><span>本批次文件</span><strong>{{ activeFolder?.file_count ?? '—' }}</strong></div>
      <div><span>批次大小</span><strong>{{ activeFolder ? formatBytes(activeFolder.total_bytes) : '—' }}</strong></div>
      <div><span>已选文件</span><strong>{{ selected.length }} <small v-if="selected.length">/ {{ formatBytes(selectedBytes) }}</small></strong></div>
    </div>
    <div class="download-layout">
      <aside class="panel batch-panel" aria-label="下载批次文件夹">
        <div class="panel-header"><h2>批次文件夹</h2><el-tag type="info" size="small">当前实例</el-tag></div>
        <div class="batch-search"><el-input v-model="folderSearch" placeholder="搜索批次或工作流" aria-label="搜索下载批次" clearable @keyup.enter="searchFolders"/><el-button :icon="Search" aria-label="查询下载批次" :disabled="!!downloading" @click="searchFolders"/></div>
        <p class="hint">每次下载运行对应一个文件夹。</p>
        <el-alert v-if="folderError" :title="folderError" type="error" :closable="false"><el-button link @click="loadFolders">重试</el-button></el-alert>
        <nav v-loading="folderBusy" class="batch-list" aria-label="选择下载批次">
          <button v-for="folder in folders.items" :key="folder.id" :class="['batch-item', { active: folder.id === folderId }]" :aria-current="folder.id === folderId ? 'true' : undefined" :disabled="!!downloading || !!deleting" @click="selectFolder(folder)">
            <el-icon><Folder/></el-icon><span><strong>{{ folder.workflow_name || folder.name }}</strong><small>{{ formatTime(folder.created_at) }}</small><small>{{ folder.file_count }} 份 · {{ formatBytes(folder.total_bytes) }}</small></span>
          </button>
          <el-empty v-if="!folderBusy && !folderError && !folders.items.length" description="暂无下载批次" :image-size="64"/>
        </nav>
        <Pager :page="folderPage" :page-size="folderSize" :total="folders.total" :has-more="folders.has_more" @change="folderPage = $event; loadFolders()" @size-change="folderSize = $event; folderPage = 1; loadFolders()"/>
      </aside>
      <section class="panel batch-files" aria-label="批次文件列表">
        <el-empty v-if="!activeFolder" description="选择左侧批次，查看已下载的文件"/>
        <template v-else>
          <div class="batch-file-heading"><div><span class="eyebrow">下载批次</span><h2>{{ activeFolder.name }}</h2><p class="hint code">容器内目录：{{ activeFolder.path }}</p></div><div class="batch-actions"><el-button :icon="Download" :loading="downloading === 'all'" :disabled="!!downloading || !!deleting || !activeFolder.file_count" @click="exportAll">下载整批 ZIP</el-button><el-button type="danger" plain :loading="deleting === 'all'" :disabled="!!downloading || !!deleting" @click="deleteBatch">删除批次</el-button></div></div>
          <div class="file-actions"><div class="file-search"><el-input v-model="fileSearch" placeholder="搜索文件名" aria-label="搜索下载文件" clearable @keyup.enter="searchFiles"/><el-button :icon="Search" :disabled="!!downloading || !!deleting" @click="searchFiles">查询</el-button></div><el-button type="primary" :icon="Download" :loading="downloading === 'selected'" :disabled="!selected.length || selected.some(file => file.available === false) || !!downloading || !!deleting" @click="exportSelection">下载所选 {{ selected.length }} 份</el-button><el-button type="danger" plain :loading="deleting === 'selected'" :disabled="!selected.length || !!downloading || !!deleting" @click="deleteSelection">删除所选 {{ selected.length }} 份</el-button></div>
          <p class="hint">“全选所有”覆盖当前文件名筛选的全部页。删除仅清理容器内的本地副本，远端 RAGFlow 文件、文档与历史记录保留。</p>
          <div v-if="downloading" class="transfer-note" role="status"><span>正在准备并传输文件，请稍候…</span><el-button link @click="cancelDownload">取消下载</el-button></div>
          <el-alert v-if="fileError" :title="fileError" type="error" :closable="false"><el-button link @click="loadFiles">重试文件列表</el-button></el-alert>
          <SelectionTable v-loading="fileBusy" v-model:selected="selected" :data="files.items" :scope="selectionScope" :load-all="allFiles" :disabled="!!downloading || !!deleting" empty-text="当前批次没有匹配的文件">
            <el-table-column label="文件" min-width="230"><template #default="{ row }"><div class="download-file-name"><el-icon><Document/></el-icon><div><strong>{{ row.original_name }}</strong><div class="hint">{{ row.extension?.toUpperCase() || '文件' }} <span v-if="row.available === false" class="unavailable-label">· 文件缺失或不完整</span></div></div></div></template></el-table-column>
            <el-table-column label="大小" width="110"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
            <el-table-column label="上传状态" width="115"><template #default="{ row }"><StatusBadge :status="uploadState(row)"/></template></el-table-column>
            <el-table-column label="已关联" width="105"><template #default="{ row }">{{ row.documents?.length || 0 }} 个文档</template></el-table-column>
            <el-table-column label="保存时间" min-width="175"><template #default="{ row }">{{ formatTime(row.created_at) }}</template></el-table-column>
            <el-table-column label="操作" width="140" fixed="right"><template #default="{ row }"><el-button link type="primary" :loading="downloading === row.id" :disabled="!!downloading || !!deleting || row.available === false" @click="downloadOne(row)">下载</el-button><el-button link type="danger" :loading="deleting === row.id" :disabled="!!downloading || !!deleting" @click="deleteOne(row)">删除</el-button></template></el-table-column>
          </SelectionTable>
          <Pager :page="filePage" :page-size="fileSize" :total="files.total" :has-more="files.has_more" @change="filePage = $event; loadFiles()" @size-change="fileSize = $event; filePage = 1; loadFiles()"/>
        </template>
      </section>
    </div>
  </template>
</template>

<style scoped>
.batch-actions{display:flex;gap:8px;flex-wrap:wrap;flex-shrink:0}.batch-actions :deep(.el-button+.el-button){margin-left:0}@media(max-width:440px){.batch-actions{width:100%}.batch-actions>.el-button{width:100%}}
.download-overview { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;margin-bottom:24px; }.download-overview>div { padding:20px 22px;border:1px solid var(--border);border-radius:12px;background:var(--surface); }.download-overview span { display:block;color:var(--muted);font-size:12px; }.download-overview strong { display:block;margin-top:10px;font-size:24px;font-weight:600;font-variant-numeric:tabular-nums; }.download-overview small { font-size:12px;color:var(--muted);font-weight:400; }
.download-layout { display:grid;grid-template-columns:280px minmax(0,1fr);gap:24px;align-items:start; }.batch-panel { padding:20px; }.batch-panel h2 { font-size:16px; }.batch-search,.file-search { display:flex;gap:8px;min-width:0; }.batch-search .el-button { padding:10px; }.batch-list { max-height:570px;overflow:auto;margin:16px -8px;min-height:110px; }.batch-item { display:flex;align-items:flex-start;gap:12px;padding:16px 12px;width:100%;text-align:left;border:1px solid transparent;border-radius:9px;background:transparent;color:var(--el-text-color-primary);margin:4px 0; }.batch-item>.el-icon { margin-top:2px;font-size:20px;color:var(--primary);flex-shrink:0; }.batch-item>span { min-width:0; }.batch-item strong,.batch-item small { display:block;overflow-wrap:anywhere; }.batch-item strong { font-weight:600;font-size:13px;line-height:1.6; }.batch-item small { color:var(--muted);font-size:11px;margin-top:5px; }.batch-item:hover,.batch-item.active { background:var(--surface-soft);border-color:var(--border); }.batch-item.active { box-shadow:inset 3px 0 var(--primary); }.batch-item:disabled { opacity:.6;cursor:wait; }.batch-panel :deep(.pager) { flex-wrap:wrap;gap:12px; }.batch-panel :deep(.el-pagination) { flex-wrap:wrap;max-width:100%; }
.batch-files { min-height:480px; }.batch-file-heading { display:flex;justify-content:space-between;align-items:flex-start;gap:20px;margin-bottom:24px; }.batch-file-heading>div { min-width:0; }.batch-file-heading h2 { font-size:18px;line-height:1.6;margin:7px 0;overflow-wrap:anywhere; }.eyebrow { font-size:11px;color:var(--muted);letter-spacing:1px; }.file-actions { display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap; }.file-search { max-width:390px;flex:1; }.download-file-name { display:flex;align-items:flex-start;gap:10px; }.download-file-name>.el-icon { color:var(--muted);font-size:18px;margin-top:3px; }.download-file-name>div { min-width:0; }.download-file-name strong { font-size:13px;font-weight:500;overflow-wrap:anywhere; }.download-file-name .hint { margin:4px 0 0; }.unavailable-label { color:var(--el-color-danger); }.transfer-note { background:var(--surface-soft);border:1px solid var(--border);border-radius:8px;padding:12px 16px;display:flex;justify-content:space-between;gap:12px;font-size:13px;margin:16px 0; }
@media(max-width:1200px){.download-layout{grid-template-columns:240px minmax(0,1fr);gap:16px;}.batch-panel{padding:16px;}.download-overview{gap:12px;}.download-overview>div{padding:16px;}}
@media(max-width:900px){.download-layout{grid-template-columns:1fr;}.batch-list{max-height:250px;}.download-overview{grid-template-columns:repeat(2,minmax(0,1fr));}.batch-file-heading{flex-wrap:wrap;}.file-actions{align-items:stretch;}.file-search{max-width:none;}.batch-files{min-height:300px;}}
@media(max-width:440px){.download-overview{gap:8px;}.download-overview strong{font-size:21px;}.file-search{flex-basis:100%;}.file-actions>.el-button{width:100%;}.batch-file-heading>.el-button{width:100%;}}
</style>
