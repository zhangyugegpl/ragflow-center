<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { Plus, Refresh, ArrowLeft, Folder, Document, Link } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api.js'
import { allPages, notifyError, formatTime, formatBytes } from '../utils.js'
import SelectionTable from '../components/SelectionTable.vue'
import Pager from '../components/Pager.vue'
import StatusBadge from '../components/StatusBadge.vue'
const props = defineProps({ instanceId: String, connections: Array })
const emit = defineEmits(['connections-changed'])
const types = { ragflow: 'RAGFlow', mysql: 'MySQL', postgresql: 'PostgreSQL', gaussdb: 'GaussDB', model: '模型服务' }
const tlsModes = { disable: '不启用 TLS/SSL', require: '仅加密，不校验证书', 'verify-ca': '加密并验证 CA', 'verify-full': '加密并验证 CA 和主机名' }
const filter = ref(''), list = ref({ items: [], total: 0, has_more: false }), page = ref(1), busy = ref(false), listError = ref('')
const pageSize = ref(20), resourceSize = ref(20)
const dialog = ref(false), editing = ref(''), saving = ref(false), formRef = ref(null), testing = ref(''), deleting = ref(''), testResult = ref(null), testDialog = ref(false)
const form = reactive({ name: '', type: 'ragflow', base_url: '', model: '', timeout_seconds: 60, host: '', port: 5432, database: '', username: '', secret: '', sslmode: 'disable', verify_tls: true, ca_bundle_name: '', is_default: false })
const isDb = computed(() => ['mysql','postgresql','gaussdb'].includes(form.type))
const isHttps = computed(() => /^https:\/\//i.test(form.base_url))
const verifiesCertificate = computed(() => isDb.value ? ['verify-ca','verify-full'].includes(form.sslmode) : isHttps.value && form.verify_tls)
function tlsLabel(row) {
  if (['mysql','postgresql','gaussdb'].includes(row.type)) return tlsModes[row.config.sslmode || 'verify-full']
  return /^https:\/\//i.test(row.config.base_url) ? (row.config.verify_tls === false ? tlsModes.require : tlsModes['verify-full']) : '未启用 TLS/SSL（HTTP）'
}
let listVersion = 0, resourceVersion = 0
const required = { required: true, message: '请填写此项', trigger: 'blur' }
const rules = computed(() => ({ name: [required], base_url: [{ validator: (_r,value,callback) => { try { const url = new URL(value); if (!['http:','https:'].includes(url.protocol) || url.username || url.password) throw new Error(); callback() } catch { callback(new Error('请输入不含账号密码的 HTTP/HTTPS 地址')) } }, trigger: 'blur' }], host: [required], database: [required], username: [required], model: [required], secret: editing.value ? [] : [required] }))
async function load() {
  const version = ++listVersion; busy.value = true; listError.value = ''
  try { const result = await api('/connections', { query: { type: filter.value || undefined, page: page.value, page_size: pageSize.value } }); if (version === listVersion) list.value = result }
  catch(e) { if (version === listVersion) listError.value = e.message } finally { if (version === listVersion) busy.value = false }
}
function open(row) {
  editing.value = row?.id || ''; Object.assign(form, { name: row?.name || '', type: row?.type || 'ragflow', base_url: '', model: '', timeout_seconds: 60, host: '', port: row?.type === 'mysql' ? 3306 : 5432, database: '', username: '', secret: '', sslmode: row ? 'verify-full' : 'disable', verify_tls: true, ca_bundle_name: '', is_default: false, ...row?.config }); dialog.value = true
}
function changeType() { form.port = form.type === 'mysql' ? 3306 : 5432; formRef.value?.clearValidate() }
async function save() {
  if (!await formRef.value?.validate().catch(() => false)) return
  saving.value = true
  const config = isDb.value ? { host: form.host, port: form.port, database: form.database, username: form.username, sslmode: form.sslmode } : { base_url: form.base_url, verify_tls: form.verify_tls }
  if (form.type === 'ragflow') config.is_default = form.is_default === true
  if (form.type === 'model') Object.assign(config, { model: form.model, timeout_seconds: form.timeout_seconds })
  config.ca_bundle_name = verifiesCertificate.value ? form.ca_bundle_name?.trim() || null : null
  const secrets = form.secret ? { [isDb.value ? 'password' : 'api_key']: form.secret } : {}
  try { await api(editing.value ? `/connections/${encodeURIComponent(editing.value)}` : '/connections', { method: editing.value ? 'PATCH' : 'POST', body: { name: form.name, ...(editing.value ? {} : { type: form.type }), config, secrets } }); dialog.value = false; form.secret = ''; ElMessage.success('连接配置已保存'); await load(); emit('connections-changed') } catch(e) { notifyError(e) } finally { saving.value = false }
}
async function removeConnection(row) {
  try {
    await ElMessageBox.confirm(`确认删除连接「${row.name}」？`, '删除连接', { type: 'warning', confirmButtonText: '删除连接', cancelButtonText: '取消', distinguishCancelAndClose: true })
  } catch(e) { if (e !== 'cancel' && e !== 'close') notifyError(e); return }
  deleting.value = row.id
  try {
    await api(`/connections/${encodeURIComponent(row.id)}`, { method: 'DELETE' })
    if (list.value.items.length === 1 && page.value > 1) page.value--
    ElMessage.success('连接已删除'); await load(); emit('connections-changed')
  } catch(e) { notifyError(e) } finally { deleting.value = '' }
}
async function test(row) {
  testing.value = row.id
  try { testResult.value = { name: row.name, ...await api(`/connections/${encodeURIComponent(row.id)}/test`, { method: 'POST' }) }; testDialog.value = true } catch(e) { notifyError(e) } finally { testing.value = '' }
}
const tab = ref('datasets'), resources = ref({ items: [], total: 0, has_more: false }), resourcePage = ref(1), resourceBusy = ref(false), resourceError = ref(''), search = ref(''), folderPath = ref([]), folderId = ref(''), dataset = ref(null)
async function loadResources() {
  const version = ++resourceVersion; resources.value = { items: [], total: 0, has_more: false }; resourceError.value = ''
  if (!props.instanceId || (tab.value === 'files' && !folderId.value) || (tab.value === 'documents' && !dataset.value)) { resourceBusy.value = false; return }
  resourceBusy.value = true
  const query = { page: resourcePage.value, page_size: resourceSize.value, name: search.value || undefined }
  if (tab.value === 'folders') query.parent_id = folderId.value || undefined
  if (tab.value === 'files') query.folder_id = folderId.value
  if (tab.value === 'documents') query.dataset_id = dataset.value.id
  try { const result = await api(`/connections/${encodeURIComponent(props.instanceId)}/${tab.value}`, { query }); if (version === resourceVersion) resources.value = result } catch(e) { if (version === resourceVersion) resourceError.value = e.message } finally { if (version === resourceVersion) resourceBusy.value = false }
}
function allResources() {
  return allPages(`/connections/${encodeURIComponent(props.instanceId)}/${tab.value}`, { name: search.value || undefined, ...(tab.value === 'folders' ? { parent_id: folderId.value || undefined } : tab.value === 'files' ? { folder_id: folderId.value } : tab.value === 'documents' ? { dataset_id: dataset.value?.id } : {}) })
}
function enterFolder(row) { folderPath.value.push({ id: row.id, name: row.name }); folderId.value = row.id; resourcePage.value = 1; loadResources() }
function parentFolder() { folderPath.value.pop(); folderId.value = folderPath.value.at(-1)?.id || ''; resourcePage.value = 1; loadResources() }
function browseFiles() { tab.value = 'files' }
function browseDocuments(row) { dataset.value = row; tab.value = 'documents' }
watch(filter, () => { page.value = 1; load() })
watch(tab, () => { resourcePage.value = 1; search.value = ''; loadResources() })
watch(() => props.instanceId, () => { ++resourceVersion; folderId.value = ''; folderPath.value = []; dataset.value = null; tab.value = 'datasets'; resourcePage.value = 1; resourceBusy.value = false; loadResources() })
onMounted(() => { load(); loadResources() })
onUnmounted(() => { listVersion++; resourceVersion++ })
</script>
<template>
  <div class="page-heading"><div><h1>连接配置</h1><p>连接知识库、数据源与模型服务，统一管理运营所需的入口。</p></div><el-button type="primary" :icon="Plus" @click="open()">新建连接</el-button></div>
  <section class="panel"><div class="panel-header"><div><h2>服务连接</h2><p class="hint">凭据仅用于提交替换，保存后不回显。</p></div><div class="toolbar"><el-select v-model="filter" aria-label="连接类型筛选" style="width: 155px"><el-option label="全部连接" value=""/><el-option v-for="(label,type) in types" :key="type" :label="label" :value="type"/></el-select><el-button :icon="Refresh" :loading="busy" @click="load">刷新</el-button></div></div>
    <el-alert v-if="listError" :title="listError" type="error" :closable="false"><el-button link @click="load">重新加载</el-button></el-alert>
    <SelectionTable :scope="filter" :load-all="() => allPages('/connections', { type: filter || undefined })" v-loading="busy" :data="list.items" empty-text="暂无连接，请先新建 RAGFlow 实例"><el-table-column label="连接名称" min-width="180"><template #default="{row}"><div class="connection-name"><span class="connection-icon"><el-icon><Link /></el-icon></span><div><div class="connection-title"><strong>{{ row.name }}</strong><el-tag v-if="row.type === 'ragflow' && row.config.is_default === true" size="small" type="success">默认</el-tag></div><small>{{ types[row.type] }}</small></div></div></template></el-table-column><el-table-column label="服务地址" min-width="220"><template #default="{row}"><span class="code">{{ row.config.base_url || `${row.config.host}:${row.config.port}/${row.config.database}` }}</span></template></el-table-column><el-table-column label="TLS/SSL" min-width="210"><template #default="{row}">{{ tlsLabel(row) }}</template></el-table-column><el-table-column label="凭据" width="115"><template #default="{row}"><el-tag :type="Object.values(row.secret_configured || {}).some(Boolean) ? 'success' : 'warning'" round>{{ Object.values(row.secret_configured || {}).some(Boolean) ? '已配置' : '未配置' }}</el-tag></template></el-table-column><el-table-column label="更新时间" width="180"><template #default="{row}">{{ formatTime(row.updated_at) }}</template></el-table-column><el-table-column label="操作" width="205" fixed="right"><template #default="{row}"><el-button link type="primary" @click="open(row)">修改</el-button><el-button link :loading="testing === row.id" @click="test(row)">测试连接</el-button><el-button link type="danger" :loading="deleting === row.id" :disabled="!!deleting" @click="removeConnection(row)">删除</el-button></template></el-table-column></SelectionTable>
    <Pager :page="page" :page-size="pageSize" :total="list.total" :has-more="list.has_more" @change="page = $event; load()" @size-change="pageSize = $event; page = 1; load()" />
  </section>
  <section class="panel"><div class="panel-header"><div><h2>当前实例资源</h2><p class="hint">按需读取远端列表，切换顶部实例可查看其他服务。</p></div><el-button :icon="Refresh" :loading="resourceBusy" :disabled="!instanceId" @click="loadResources">刷新资源</el-button></div>
    <el-empty v-if="!instanceId" description="添加并选择 RAGFlow 实例后查看资源"/>
    <template v-else><el-tabs v-model="tab" class="resource-tabs"><el-tab-pane label="知识库" name="datasets"/><el-tab-pane label="文件夹" name="folders"/><el-tab-pane label="文件" name="files"/><el-tab-pane label="文档" name="documents"/></el-tabs>
      <div class="resource-scope"><el-input v-model="search" placeholder="输入名称搜索" aria-label="资源名称" clearable @keyup.enter="resourcePage = 1; loadResources()" @clear="resourcePage = 1; loadResources()"/><el-button @click="resourcePage = 1; loadResources()">查询</el-button><template v-if="['folders','files'].includes(tab)"><el-button v-if="folderId" :icon="ArrowLeft" @click="tab = 'folders'; parentFolder()">上一级</el-button><span class="hint">{{ folderPath.map(x=>x.name).join(' / ') || '根目录' }}</span><el-button v-if="tab === 'folders' && folderId" link type="primary" @click="browseFiles">查看此目录文件</el-button></template><span v-if="tab === 'documents' && dataset" class="badge">{{ dataset.name }}</span></div>
      <el-alert v-if="resourceError" :title="resourceError" type="error" :closable="false"/>
      <el-empty v-if="tab === 'files' && !folderId" description="请在文件夹页进入一个目录后查看文件"/><el-empty v-else-if="tab === 'documents' && !dataset" description="请在知识库列表中选择「查看文档」"/>
      <SelectionTable v-else :scope="JSON.stringify([instanceId, tab, search, folderId, dataset?.id])" :load-all="allResources" v-loading="resourceBusy" :data="resources.items" empty-text="当前范围暂无资源"><el-table-column label="名称" min-width="230"><template #default="{row}"><div class="toolbar"><el-icon><Folder v-if="tab === 'folders'"/><Document v-else/></el-icon><span>{{ row.name }}</span></div></template></el-table-column><el-table-column v-if="['datasets','folders'].includes(tab)" prop="id" label="远端 ID" min-width="180"/><el-table-column v-else-if="tab === 'files'" label="大小 / 关联" min-width="210"><template #default="{row}"><span>{{ formatBytes(row.size_bytes) }}</span><div class="hint">{{ row.association_verified ? (row.associations.length ? `已关联 ${row.associations.length} 个知识库` : '未关联知识库') : '关联待核实' }}</div><div v-for="a in row.associations" :key="a.dataset_id" class="code">{{ a.dataset_id }} / {{ a.document_id }}</div></template></el-table-column><el-table-column v-if="tab === 'documents'" label="解析状态" width="150"><template #default="{row}"><StatusBadge :status="row.parse_status"/></template></el-table-column><el-table-column v-if="tab === 'documents'" prop="document_id" label="文档 ID" min-width="180"/><el-table-column v-if="['datasets','folders'].includes(tab)" label="操作" width="140"><template #default="{row}"><el-button link type="primary" @click="tab === 'datasets' ? browseDocuments(row) : enterFolder(row)">{{ tab === 'datasets' ? '查看文档' : '进入文件夹' }}</el-button></template></el-table-column></SelectionTable>
      <Pager :page="resourcePage" :page-size="resourceSize" :total="resources.total" :has-more="resources.has_more" @change="resourcePage = $event; loadResources()" @size-change="resourceSize = $event; resourcePage = 1; loadResources()"/>
    </template>
  </section>
  <el-dialog v-model="dialog" :title="editing ? '修改连接' : '新建连接'" width="620px" destroy-on-close @closed="form.secret = ''"><el-form ref="formRef" :model="form" :rules="rules" label-position="top" @submit.prevent="save"><div class="form-grid"><el-form-item label="连接名称" prop="name"><el-input v-model.trim="form.name" placeholder="例如：生产知识库"/></el-form-item><el-form-item label="连接类型"><el-select v-model="form.type" :disabled="!!editing" @change="changeType"><el-option v-for="(label,type) in types" :key="type" :label="label" :value="type"/></el-select></el-form-item><el-form-item v-if="form.type === 'ragflow'" class="full" label="默认实例"><el-switch v-model="form.is_default" active-text="设为默认实例" aria-label="设为默认实例"/><p class="hint default-help">启用后，登录时优先选择此实例，并替换已有默认设置。</p></el-form-item><template v-if="isDb"><el-form-item label="主机" prop="host"><el-input v-model.trim="form.host"/></el-form-item><el-form-item label="端口"><el-input-number v-model="form.port" :min="1" :max="65535" :precision="0"/></el-form-item><el-form-item label="数据库" prop="database"><el-input v-model.trim="form.database"/></el-form-item><el-form-item label="只读账号" prop="username"><el-input v-model.trim="form.username" autocomplete="off"/></el-form-item></template><el-form-item v-else class="full" label="服务 Base URL" prop="base_url"><el-input v-model.trim="form.base_url" :placeholder="form.type === 'model' ? 'https://model.example/v1' : 'http://ragflow.example'"/></el-form-item><template v-if="form.type === 'model'"><el-form-item label="模型名称" prop="model"><el-input v-model.trim="form.model"/></el-form-item><el-form-item label="超时（秒）"><el-input-number v-model="form.timeout_seconds" :min="1" :precision="0"/></el-form-item></template><el-form-item class="full" :label="isDb ? '数据库密码' : 'API Key'" prop="secret"><el-input v-model="form.secret" type="password" show-password autocomplete="new-password" :placeholder="editing ? '留空保留已保存凭据' : '请输入凭据'"/></el-form-item><el-form-item v-if="isDb" class="full" label="TLS/SSL 模式"><el-select v-model="form.sslmode"><el-option v-for="(label,value) in tlsModes" :key="value" :label="label" :value="value"/></el-select></el-form-item><el-form-item v-else-if="isHttps" class="full" label="HTTPS 证书验证"><el-switch v-model="form.verify_tls" active-text="验证服务器证书" inactive-text="仅加密，不校验证书"/></el-form-item><p v-else class="full hint">未启用 TLS/SSL（HTTP），使用 HTTPS 地址可启用加密。</p><el-form-item v-if="verifiesCertificate" class="full" label="自有 CA 名称（可选）"><el-input v-model.trim="form.ca_bundle_name" placeholder="部署管理员预挂载的名称，留空使用系统信任"/></el-form-item></div><el-alert v-if="form.type === 'gaussdb'" title="目标版本为 GaussDB 505.2.1.SPC0800；保存表单不代表驱动、认证与 TLS 联调通过。" type="warning" :closable="false"/><p v-if="editing && form.type === 'ragflow'" class="hint">已有处理记录的服务身份不可替换；更换服务请新建连接。</p></el-form><template #footer><el-button @click="dialog = false">取消</el-button><el-button type="primary" :loading="saving" @click="save">保存连接</el-button></template></el-dialog>
  <el-dialog v-model="testDialog" title="连接测试结果" width="580px"><template v-if="testResult"><el-alert :title="testResult.ok ? `${testResult.name}：验证通过` : `${testResult.name}：验证未通过`" :type="testResult.ok ? 'success' : 'error'" :closable="false"/><p class="hint">检查时间：{{ formatTime(testResult.checked_at) }}</p><pre class="json-view">{{ JSON.stringify({checks:testResult.checks,error:testResult.error},null,2) }}</pre></template></el-dialog>
</template>
<style scoped>
.connection-name { display: flex; align-items: center; gap: 12px; }.connection-name strong { font-size: 13px; font-weight: 600; }.connection-name small { display: block; color: var(--muted); margin-top: 3px; font-size: 11px; }.connection-icon { display: grid; place-items: center; background: var(--accent-soft); color: var(--primary); border: 1px solid var(--border); width: 35px; height: 35px; border-radius: 8px; }.connection-icon .el-icon { font-size: 18px; }.connection-title { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }.default-help { flex-basis: 100%; margin-bottom: 0; }
</style>
