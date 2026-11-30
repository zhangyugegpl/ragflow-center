<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import { api } from '../api.js'
import { allPages, formatTime, notifyError } from '../utils.js'
import Pager from '../components/Pager.vue'
import SelectionTable from '../components/SelectionTable.vue'

const props = defineProps({ instanceId: String, connections: Array })
const emit = defineEmits(['run'])
const tab = ref('channels'), busy = ref(false), editor = ref(''), editingId = ref(''), formError = ref('')
const channels = ref([]), workflows = ref([]), taskOptions = ref([]), detail = ref(null), detailOpen = ref(false), detailBusy = ref(false)
const preview = ref(null), previewBusy = ref(false), previewRunId = ref(''), testDelivery = ref(null), testBusy = ref(false)
const makeList = () => ({ draft: {}, applied: {}, page: 1, size: 20, result: { items: [], total: 0, has_more: false }, selected: [], all: false, busy: false, error: '', version: 0 })
const lists = reactive({ channels: makeList(), tasks: makeList(), deliveries: makeList() })
const active = computed(() => lists[tab.value])
const instanceOptions = computed(() => (props.connections || []).filter(item => item.type === 'ragflow'))
const kinds = { WORKFLOW: '工作流', IMPORT: '目录导入', METADATA: '元数据', PARSE_ROUND: '解析轮次', ANALYSIS: '错误分析', RECONCILE: '结果核对' }
const statuses = { SUCCEEDED: '已完成', PARTIAL_FAILED: '部分失败', FAILED: '失败', NEEDS_REVIEW: '待核对', QUEUED: '排队', RUNNING: '进行中', RECEIVING: '接收中', AWAITING_CONFIRMATION: '待确认', SKIPPED: '跳过', STOPPED: '已停止' }
const deliveryStatuses = { PENDING: '待投递', SENDING: '投递中', SUCCEEDED: '已送达', FAILED: '失败', UNKNOWN: '送达结果不明', CANCELLED: '已取消' }
const variables = { instance_name: '实例名称', run_name: '工作流/用途', run_id: '运行 ID', status: '真实运行状态', event_name: '通知原因', cycle: '执行轮次', trigger: '触发方式', current_step: '当前/最后步骤', succeeded: '完成操作数', failed: '失败操作数', running: '进行中操作数', pending: '待处理操作数', unknown: '待核对操作数', started_at: '开始时间', finished_at: '结束时间', duration: '耗时', event_at: '事件时间', error: '错误摘要', link: '详情链接' }
const fieldOptions = { step_counts: '各步骤数量', error: '简短错误', time: '运行时间', link: '详情链接' }
const channelForm = reactive({ name: '', type: 'wecom', enabled: true, webhook_url: '', verify_tls: true, ca_bundle_name: '', timeout_seconds: 10 })
const taskForm = reactive({})
let disposed = false, previewTimer, testVersion = 0, detailVersion = 0, previewVersion = 0
const plain = value => JSON.parse(JSON.stringify(value))
const clean = value => Object.fromEntries(Object.entries(value).filter(([, v]) => v !== '' && v !== undefined && v !== null))
const scope = type => JSON.stringify(lists[type].applied)
const errorText = value => typeof value === 'string' ? value : value?.message || value?.code || '—'
const retryable = row => ['SUCCEEDED', 'FAILED', 'UNKNOWN', 'CANCELLED'].includes(row.status)
const eventLabel = value => ({ parse_submission: '解析提交结果', parse_final: '最终解析结果', child_anomaly: '子任务异常', test: '渠道测试', TEST: '渠道测试' }[value] || (value?.startsWith('status:') ? `进入${statuses[value.slice(7)] || '订阅状态'}` : '运行事件'))
const selectedCount = type => lists[type].all ? lists[type].result.total : lists[type].selected.length
function selection(type, ids) { const state = lists[type]; return state.all ? { all_matching: true, filters: plain(state.applied) } : { [ids]: state.selected.map(row => row.id) } }
function clearSelection(type) { lists[type].selected = []; lists[type].all = false }
async function loadList(type = tab.value, requestedFilters = null) {
  const state = lists[type], version = ++state.version, filters = plain(requestedFilters || state.applied)
  state.busy = true; state.error = ''
  try {
    const result = await api(`/notifications/${type}`, { query: { ...filters, page: state.page, page_size: state.size } })
    if (!disposed && version === state.version) { state.result = result; state.applied = filters }
  } catch (error) { if (!disposed && version === state.version) state.error = error.message }
  finally { if (version === state.version) state.busy = false }
}
function applyFilters() { const state = active.value; state.page = 1; clearSelection(tab.value); return loadList(tab.value, clean(plain(state.draft))) }
function changePage(page) { active.value.page = page; return loadList() }
function changeSize(size) { active.value.size = size; active.value.page = 1; return loadList() }
async function loadOptions() {
  const results = await Promise.allSettled([allPages('/notifications/channels'), allPages('/workflows'), allPages('/notifications/tasks')])
  for (const [index, result] of results.entries()) if (result.status === 'fulfilled') [channels, workflows, taskOptions][index].value = result.value
}
async function refresh() { await Promise.all([loadList(), loadOptions()]) }
function openChannel(row = null) {
  editingId.value = row?.id || ''; formError.value = ''
  Object.assign(channelForm, { name: row?.name || '', type: 'wecom', enabled: row?.enabled ?? true, webhook_url: '', verify_tls: row?.config?.verify_tls ?? true, ca_bundle_name: row?.config?.ca_bundle_name || '', timeout_seconds: row?.config?.timeout_seconds || 10 })
  editor.value = 'channel'
}
async function saveChannel() {
  if (busy.value) return
  if (!channelForm.name.trim() || (!editingId.value && !channelForm.webhook_url.trim())) { formError.value = '请填写渠道名称和企业微信 Webhook'; return }
  busy.value = true; formError.value = ''
  try {
    const body = { name: channelForm.name.trim(), type: 'wecom', enabled: channelForm.enabled, config: { verify_tls: channelForm.verify_tls, timeout_seconds: channelForm.timeout_seconds, ca_bundle_name: channelForm.ca_bundle_name.trim() || null } }
    if (channelForm.webhook_url.trim()) body.secrets = { webhook_url: channelForm.webhook_url.trim() }
    await api(`/notifications/channels${editingId.value ? `/${encodeURIComponent(editingId.value)}` : ''}`, { method: editingId.value ? 'PATCH' : 'POST', body })
    channelForm.webhook_url = ''; editor.value = ''; ElMessage.success('渠道已保存'); await refresh()
  } catch (error) { formError.value = error.message }
  finally { busy.value = false }
}
function openTask(row = null) {
  ++previewVersion; previewBusy.value = false; editingId.value = row?.id || ''; formError.value = ''; preview.value = null; previewRunId.value = ''
  Object.assign(taskForm, plain({ name: row?.name || '', enabled: row?.enabled ?? true, channel_ids: row?.channel_ids || [], instance_ids: row?.instance_ids || (props.instanceId ? [props.instanceId] : []), workflow_ids: row?.workflow_ids || [], kinds: row?.kinds || ['WORKFLOW'], statuses: row?.statuses || ['SUCCEEDED','PARTIAL_FAILED','FAILED','NEEDS_REVIEW'], child_anomalies: row?.child_anomalies ?? false, parse_mode: row?.parse_mode || 'final', template: row?.template || { title: '{{instance_name}}｜{{run_name}}', body: '通知原因：{{event_name}}', fields: ['step_counts','error','time','link'] }, base_url: row?.base_url || '' }))
  editor.value = 'task'; loadOptions()
}
function taskPayload() { return plain({ ...taskForm, name: taskForm.name.trim(), base_url: taskForm.base_url.trim() }) }
async function saveTask() {
  if (busy.value) return
  if (!taskForm.name.trim() || !taskForm.channel_ids.length || !taskForm.instance_ids.length || !taskForm.kinds.length || (!taskForm.statuses.length && !taskForm.child_anomalies)) { formError.value = '请填写名称、接收群、实例、运行种类和至少一种通知条件'; return }
  busy.value = true; formError.value = ''
  try {
    await api(`/notifications/tasks${editingId.value ? `/${encodeURIComponent(editingId.value)}` : ''}`, { method: editingId.value ? 'PATCH' : 'POST', body: taskPayload() })
    editor.value = ''; ElMessage.success('通知任务已保存；仅接收启用后的新事件'); await refresh()
  } catch (error) { formError.value = error.message }
  finally { busy.value = false }
}
async function previewTask() {
  if (editor.value !== 'task') return
  const version = ++previewVersion; previewBusy.value = false
  if (!taskForm.name.trim() || !taskForm.channel_ids.length || !taskForm.instance_ids.length || !taskForm.kinds.length || (!taskForm.statuses.length && !taskForm.child_anomalies)) { preview.value = { content: '', warnings: ['填写任务名称、接收群和运行范围后显示预览。'] }; return }
  previewBusy.value = true
  try { const value = await api('/notifications/preview', { method: 'POST', body: { task: taskPayload(), ...(previewRunId.value.trim() ? { run_id: previewRunId.value.trim() } : {}) } }); if (version === previewVersion && !disposed) preview.value = value }
  catch (error) { if (version === previewVersion) preview.value = { content: '', warnings: [error.message] } }
  finally { if (version === previewVersion) previewBusy.value = false }
}
function insertVariable(variable, field = 'body') { taskForm.template[field] += `{{${variable}}}` }
async function toggle(type, row) {
  if (busy.value) return
  busy.value = true
  try { await api(`/notifications/${type}/${encodeURIComponent(row.id)}`, { method: 'PATCH', body: { enabled: !row.enabled } }); await refresh() } catch (error) { notifyError(error) } finally { busy.value = false }
}
async function remove(type, row) {
  if (busy.value) return
  try {
    await ElMessageBox.confirm(`确认删除「${row.name}」？${type === 'tasks' ? '未发送的队列将取消，历史投递记录保留。' : '被任务引用的渠道需先调整引用。'}`, '删除通知配置', { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' })
    busy.value = true; await api(`/notifications/${type}/${encodeURIComponent(row.id)}`, { method: 'DELETE' }); clearSelection(type); await refresh()
  } catch (error) { notifyError(error) } finally { busy.value = false }
}
async function bulkTasks(action) {
  if (busy.value || lists.tasks.busy || lists.tasks.error || !selectedCount('tasks')) return
  try {
    if (action === 'delete') await ElMessageBox.confirm('删除已选通知任务？未发送队列会取消，历史记录保留。', '批量删除', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' })
    busy.value = true; const result = await api('/notifications/tasks/bulk', { method: 'POST', body: { action, ...selection('tasks', 'task_ids') } }); clearSelection('tasks'); ElMessage.success(`已处理 ${result.updated_count} 项，跳过 ${result.skipped_count} 项`); await refresh()
  } catch (error) { notifyError(error) } finally { busy.value = false }
}
async function retryDeliveries(row = null) {
  if (busy.value || (!row && (lists.deliveries.busy || lists.deliveries.error || !selectedCount('deliveries')))) return
  try {
    await ElMessageBox.confirm('确认重发？送达结果不明的消息可能已到群中，重发可能重复。仍在排队或发送中的记录将跳过。', '重发通知', { type: 'warning', confirmButtonText: '确认重发', cancelButtonText: '取消' })
    busy.value = true; const result = await api('/notifications/deliveries/retry', { method: 'POST', body: row ? { delivery_ids: [row.id] } : selection('deliveries', 'delivery_ids') }); clearSelection('deliveries'); ElMessage.success(`已重新排队 ${result.updated_count} 项，跳过 ${result.skipped_count} 项`); await loadList('deliveries'); if (detailOpen.value && detail.value) await openDelivery(detail.value)
  } catch (error) { notifyError(error) } finally { busy.value = false }
}
async function sendTest(row) {
  if (testBusy.value) return
  const version = ++testVersion; testBusy.value = true; testDelivery.value = null
  try { const result = await api(`/notifications/channels/${encodeURIComponent(row.id)}/test`, { method: 'POST' }); if (version === testVersion && !disposed) { testDelivery.value = { id: result.delivery_id, status: result.status, channel_name: row.name }; await readTest(version) } }
  catch (error) { notifyError(error) }
  finally { if (version === testVersion) testBusy.value = false }
}
async function readTest(version = testVersion) {
  if (!testDelivery.value?.id) return
  try { const result = await api(`/notifications/deliveries/${encodeURIComponent(testDelivery.value.id)}`); if (version === testVersion && !disposed) testDelivery.value = result }
  catch (error) { notifyError(error) }
}
async function openDelivery(row) {
  const version = ++detailVersion; detailOpen.value = true; detailBusy.value = true; detail.value = null
  try {
    const result = await api(`/notifications/deliveries/${encodeURIComponent(row.id)}`)
    if (version === detailVersion && !disposed) {
      detail.value = result
      for (const item of [...lists.deliveries.result.items, ...lists.deliveries.selected]) if (item.id === result.id) Object.assign(item, result)
    }
  }
  catch (error) { notifyError(error) }
  finally { if (version === detailVersion) detailBusy.value = false }
}
function goRun(row) { if (row.run_id) emit('run', row.run_id, row.instance_id || row.snapshot?.instance_id) }
watch(tab, () => { if (!active.value.busy) loadList() })
watch(() => [taskForm, previewRunId.value], () => { clearTimeout(previewTimer); if (editor.value === 'task') previewTimer = setTimeout(previewTask, 550) }, { deep: true })
watch(editor, value => { if (!value) { channelForm.webhook_url = ''; ++previewVersion; clearTimeout(previewTimer) } })
onMounted(refresh)
onUnmounted(() => { disposed = true; ++previewVersion; ++testVersion; ++detailVersion; clearTimeout(previewTimer); for (const state of Object.values(lists)) ++state.version })
</script>

<template>
  <div class="page-heading"><div><h1>通知管理</h1><p>把运行结果推送到企业微信群，保留每次事件与投递结果。</p></div><div class="toolbar"><el-button :icon="Refresh" :loading="active.busy" :disabled="busy" @click="refresh">刷新</el-button><el-button v-if="tab !== 'deliveries'" type="primary" :icon="Plus" :disabled="busy" @click="tab === 'channels' ? openChannel() : openTask()">{{ tab === 'channels' ? '新增渠道' : '新增通知任务' }}</el-button></div></div>
  <el-tabs v-model="tab" class="notification-tabs"><el-tab-pane label="推送渠道" name="channels"/><el-tab-pane label="通知任务" name="tasks"/><el-tab-pane label="投递记录" name="deliveries"/></el-tabs>
  <section class="panel notification-panel">
    <form class="toolbar notification-filters" @submit.prevent="applyFilters">
      <template v-if="tab !== 'deliveries'"><el-input v-model="active.draft.name" :placeholder="tab === 'channels' ? '搜索渠道名称' : '搜索通知任务'" aria-label="名称筛选" clearable/><el-select v-if="tab === 'tasks'" v-model="active.draft.enabled" placeholder="全部启用状态" aria-label="启用状态筛选" clearable><el-option label="已启用" :value="true"/><el-option label="已停用" :value="false"/></el-select><el-select v-if="tab === 'tasks'" v-model="active.draft.instance_id" placeholder="全部实例" aria-label="实例筛选" clearable><el-option v-for="c in instanceOptions" :key="c.id" :value="c.id" :label="c.name"/></el-select></template>
      <template v-else><el-select v-model="active.draft.task_id" placeholder="全部通知任务" aria-label="通知任务筛选" clearable><el-option v-for="task in taskOptions" :key="task.id" :value="task.id" :label="task.name"/></el-select><el-select v-model="active.draft.channel_id" placeholder="全部接收群" aria-label="接收群筛选" clearable><el-option v-for="c in channels" :key="c.id" :value="c.id" :label="c.name"/></el-select><el-select v-model="active.draft.status" placeholder="全部投递状态" aria-label="投递状态筛选" clearable><el-option v-for="(label,key) in deliveryStatuses" :key="key" :label="label" :value="key"/></el-select><el-input v-model.trim="active.draft.run_id" placeholder="运行 ID" aria-label="运行 ID 筛选" clearable/></template>
      <el-button :icon="Search" native-type="submit" :disabled="busy || active.busy">查询</el-button><span class="hint">批量操作使用已查询范围。</span>
    </form>
    <el-alert v-if="active.error" :title="active.error" type="error" :closable="false"><el-button link @click="loadList()">重试</el-button></el-alert>
    <template v-if="tab === 'channels'">
      <p class="hint">首期支持企业微信群机器人。邮箱、钉钉将在后续扩展；保存后不显示 Webhook。</p>
      <SelectionTable :data="active.result.items" :scope="scope('channels')" :load-all="() => allPages('/notifications/channels', lists.channels.applied)" :disabled="busy || active.busy || !!active.error" v-loading="active.busy" empty-text="暂无渠道，新增企业微信接收群开始使用">
        <el-table-column prop="name" label="渠道名称" min-width="180"/><el-table-column label="渠道类型" width="140"><template #default>企业微信群</template></el-table-column><el-table-column label="凭据" width="100"><template #default="{row}">{{ row.secret_configured ? '已配置' : '未配置' }}</template></el-table-column><el-table-column label="状态" width="100"><template #default="{row}"><el-tag :type="row.enabled ? 'success' : 'info'">{{ row.enabled ? '已启用' : '已停用' }}</el-tag></template></el-table-column><el-table-column label="最近测试" min-width="180"><template #default="{row}">{{ formatTime(row.last_test_at) }}</template></el-table-column><el-table-column label="更新时间" min-width="180"><template #default="{row}">{{ formatTime(row.updated_at) }}</template></el-table-column><el-table-column label="操作" min-width="255" fixed="right"><template #default="{row}"><el-button link :disabled="busy" @click="openChannel(row)">编辑</el-button><el-button link :disabled="busy" @click="toggle('channels',row)">{{ row.enabled ? '停用' : '启用' }}</el-button><el-button link :loading="testBusy" :disabled="busy || testBusy" @click="sendTest(row)">发送测试</el-button><el-button link type="danger" :disabled="busy" @click="remove('channels',row)">删除</el-button></template></el-table-column>
      </SelectionTable>
      <el-alert v-if="testDelivery" type="info" :closable="false" class="notification-notice"><template #title>测试投递：{{ deliveryStatuses[testDelivery.status] || testDelivery.status }}</template><p v-if="['PENDING','SENDING'].includes(testDelivery.status)">已加入队列，尚未确认送达。</p><p v-else-if="testDelivery.status === 'UNKNOWN'">可能已经送达，重发可能重复。</p><p v-else-if="testDelivery.status === 'SUCCEEDED'">企业微信已确认接收，不代表群成员已阅读。</p><p v-if="testDelivery.error">{{ errorText(testDelivery.error) }}</p><el-button :disabled="testBusy" @click="readTest()">读取最新状态</el-button><el-button @click="openDelivery(testDelivery)">查看投递详情</el-button></el-alert>
    </template>
    <template v-if="tab === 'tasks'">
      <div class="toolbar notification-bulk"><el-button :disabled="busy || active.busy || !!active.error || !selectedCount('tasks')" @click="bulkTasks('enable')">批量启用</el-button><el-button :disabled="busy || active.busy || !!active.error || !selectedCount('tasks')" @click="bulkTasks('disable')">批量停用</el-button><el-button type="danger" plain :disabled="busy || active.busy || !!active.error || !selectedCount('tasks')" @click="bulkTasks('delete')">批量删除</el-button><span class="hint">停用/删除会取消未发送队列，历史保留。</span></div>
      <SelectionTable v-model:selected="active.selected" v-model:all-matching="active.all" server-selection :scope="scope('tasks')" :data="active.result.items" :disabled="busy || active.busy || !!active.error" v-loading="active.busy" empty-text="暂无通知任务，新增任务选择触发范围">
        <el-table-column prop="name" label="任务名称" min-width="170"/><el-table-column label="适用范围" min-width="220"><template #default="{row}"><div>{{ row.instance_ids.map(id => instanceOptions.find(c => c.id === id)?.name || id).join('、') || '全部实例' }}</div><small class="muted">{{ row.kinds.map(k => kinds[k] || k).join('、') }}</small></template></el-table-column><el-table-column label="触发条件" min-width="220"><template #default="{row}">{{ row.statuses.map(s => statuses[s] || s).join('、') }}<div v-if="row.child_anomalies" class="hint">含子任务异常</div></template></el-table-column><el-table-column label="接收群" min-width="160"><template #default="{row}">{{ row.channel_ids.map(id => channels.find(c => c.id === id)?.name || id).join('、') }}</template></el-table-column><el-table-column label="状态" width="100"><template #default="{row}"><el-tag :type="row.enabled ? 'success' : 'info'">{{ row.enabled ? '已启用' : '已停用' }}</el-tag></template></el-table-column><el-table-column label="最近送达" min-width="180"><template #default="{row}">{{ formatTime(row.last_sent_at) }}</template></el-table-column><el-table-column label="操作" min-width="190" fixed="right"><template #default="{row}"><el-button link :disabled="busy" @click="openTask(row)">编辑/预览</el-button><el-button link :disabled="busy" @click="toggle('tasks',row)">{{ row.enabled ? '停用' : '启用' }}</el-button><el-button link type="danger" :disabled="busy" @click="remove('tasks',row)">删除</el-button></template></el-table-column>
      </SelectionTable>
    </template>
    <template v-if="tab === 'deliveries'">
      <div class="toolbar notification-bulk"><el-button :disabled="busy || active.busy || !!active.error || !selectedCount('deliveries')" :loading="busy" @click="retryDeliveries()">重发已选</el-button><span class="hint">结果不明可能已送达，重发可能重复；保留原通知编号。</span></div>
      <SelectionTable v-model:selected="active.selected" v-model:all-matching="active.all" server-selection :scope="scope('deliveries')" :data="active.result.items" :selectable="retryable" :disabled="busy || active.busy || !!active.error" v-loading="active.busy" empty-text="暂无投递记录">
        <el-table-column label="通知任务 / 群" min-width="180"><template #default="{row}"><div>{{ row.task_name || '渠道测试' }}</div><small class="muted">{{ row.channel_name || '已删除渠道' }}</small></template></el-table-column><el-table-column label="关联运行" min-width="190"><template #default="{row}"><el-button v-if="row.run_id" link @click="goRun(row)">{{ row.run_name || row.run_id }}</el-button><span v-else>测试消息</span><div v-if="row.run_id" class="hint">第 {{ row.notification_cycle }} 轮 · {{ eventLabel(row.event_type) }}</div></template></el-table-column><el-table-column label="事件 / 送达时间" min-width="190"><template #default="{row}"><div>{{ formatTime(row.event_at) }}</div><small class="muted">送达 {{ formatTime(row.sent_at) }}</small></template></el-table-column><el-table-column label="投递状态" min-width="150"><template #default="{row}"><el-tag :type="row.status === 'SUCCEEDED' ? 'success' : ['FAILED','UNKNOWN'].includes(row.status) ? 'warning' : 'info'">{{ deliveryStatuses[row.status] || row.status }}</el-tag><div class="hint">尝试 {{ row.attempt_count }} 次</div></template></el-table-column><el-table-column label="错误摘要" min-width="200"><template #default="{row}">{{ errorText(row.error) }}</template></el-table-column><el-table-column label="操作" min-width="130" fixed="right"><template #default="{row}"><el-button link @click="openDelivery(row)">详情</el-button><el-button link :disabled="busy || !retryable(row)" @click="retryDeliveries(row)">重发</el-button></template></el-table-column>
      </SelectionTable>
    </template>
    <Pager :page="active.page" :page-size="active.size" :total="active.result.total" :has-more="active.result.has_more" @change="changePage" @size-change="changeSize"/>
  </section>

  <el-drawer :model-value="!!editor" :title="editor === 'channel' ? (editingId ? '编辑推送渠道' : '新增推送渠道') : (editingId ? '编辑通知任务' : '新增通知任务')" size="760px" class="notification-drawer" :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy" @update:model-value="value => { if (!value && !busy) editor = '' }">
    <el-alert v-if="formError" :title="formError" type="error" :closable="false"/>
    <el-form v-if="editor === 'channel'" label-position="top" :disabled="busy" @submit.prevent="saveChannel">
      <el-form-item label="渠道名称" required><el-input v-model="channelForm.name" maxlength="100" placeholder="例如：生产运维群"/></el-form-item><el-form-item label="渠道类型"><el-input model-value="企业微信群机器人" disabled/></el-form-item><el-form-item label="启用渠道"><el-switch v-model="channelForm.enabled"/></el-form-item><el-form-item :label="editingId ? '替换 Webhook（留空保持原凭据）' : '企业微信 Webhook'" :required="!editingId"><el-input v-model="channelForm.webhook_url" type="password" autocomplete="new-password" placeholder="https://qyapi.weixin.qq.com/… 或 http(s)://内网代理/…?key=…"/></el-form-item><p class="hint">支持企业微信官方地址或内网 HTTP/HTTPS 代理地址；地址必须仅包含一个有效 key 参数。凭据保存后不回显；测试发送需点击列表中的“发送测试”。</p>
      <el-collapse><el-collapse-item title="高级：TLS、CA 与连接超时" name="transport"><el-form-item label="验证 TLS 证书"><el-switch v-model="channelForm.verify_tls"/><span class="hint">默认开启</span></el-form-item><el-form-item label="CA 证书名称（可选）"><el-input v-model="channelForm.ca_bundle_name" placeholder="部署目录中的 CA 名称"/></el-form-item><el-form-item label="请求超时（秒）"><el-input-number v-model="channelForm.timeout_seconds" :min="1" :max="120"/></el-form-item></el-collapse-item></el-collapse>
    </el-form>
    <el-form v-if="editor === 'task'" label-position="top" :disabled="busy" @submit.prevent="saveTask">
      <h3>基本信息</h3><el-form-item label="任务名称" required><el-input v-model="taskForm.name" maxlength="100" placeholder="例如：生产工作流结束提醒"/></el-form-item><el-form-item label="启用任务"><el-switch v-model="taskForm.enabled"/><span class="hint">启用后只接收新事件，不补发历史。</span></el-form-item><el-form-item label="接收群（可多选）" required><el-select v-model="taskForm.channel_ids" multiple placeholder="选择推送渠道"><el-option v-for="c in channels" :key="c.id" :label="`${c.name}${c.enabled ? '' : '（停用）'}`" :value="c.id" :disabled="!c.enabled && !taskForm.channel_ids.includes(c.id)"/></el-select><p v-if="!channels.length" class="hint">请先在推送渠道中新增企业微信群。</p></el-form-item>
      <h3>运行范围</h3><el-form-item label="适用实例（可多选）" required><el-select v-model="taskForm.instance_ids" multiple placeholder="选择 RAGFlow 实例"><el-option v-for="c in instanceOptions" :key="c.id" :value="c.id" :label="c.name"/></el-select></el-form-item><el-form-item label="运行种类" required><el-checkbox-group v-model="taskForm.kinds"><el-checkbox v-for="(label,key) in kinds" :key="key" :value="key">{{ label }}</el-checkbox></el-checkbox-group></el-form-item><el-form-item label="指定工作流（可选）"><el-select v-model="taskForm.workflow_ids" multiple clearable placeholder="不限制工作流"><el-option v-for="w in workflows.filter(w => taskForm.instance_ids.includes(w.instance_id))" :key="w.id" :value="w.id" :label="w.name"/></el-select><p class="hint">指定工作流只匹配有关联工作流的运行。独立解析轮次、错误分析等请用实例与种类筛选。</p></el-form-item>
      <h3>通知条件</h3><el-form-item label="运行进入以下状态时"><el-checkbox-group v-model="taskForm.statuses"><el-checkbox v-for="(label,key) in statuses" :key="key" :value="key">{{ label }}</el-checkbox></el-checkbox-group></el-form-item><el-form-item label="子任务异常"><el-checkbox v-model="taskForm.child_anomalies">子任务出现失败或待核对也通知</el-checkbox><p class="hint">与运行状态独立；同一轮首次异常提醒一次，最终结果再汇总。</p></el-form-item><el-form-item v-if="taskForm.kinds.includes('PARSE_ROUND')" label="解析轮次通知"><el-radio-group v-model="taskForm.parse_mode"><el-radio value="final">最终解析结果</el-radio><el-radio value="submission">提交结果</el-radio><el-radio value="both">两者都通知</el-radio></el-radio-group><p class="hint">运行已完成仅代表检查/提交结束。最终结果只覆盖该轮已受理的解析操作。</p></el-form-item>
      <h3>消息内容</h3><el-form-item label="可选摘要字段"><el-checkbox-group v-model="taskForm.template.fields"><el-checkbox v-for="(label,key) in fieldOptions" :key="key" :value="key">{{ label }}</el-checkbox></el-checkbox-group></el-form-item><p class="hint">始终保留运行身份、真实状态、执行轮次及五项操作数量。操作项不等于文件数。</p><el-form-item label="系统访问地址（可选）"><el-input v-model="taskForm.base_url" placeholder="https://ops.example.com"/><p class="hint">填写群成员可访问的系统地址，链接打开后仍需登录。留空保留完整运行 ID；不要填写本机地址。</p></el-form-item>
      <el-collapse><el-collapse-item title="高级：编辑标题、正文与插入变量" name="template"><el-form-item label="消息标题"><el-input v-model="taskForm.template.title"/></el-form-item><el-form-item label="消息正文"><el-input v-model="taskForm.template.body" type="textarea" :rows="4"/></el-form-item><div class="notification-variables"><el-button v-for="(label,key) in variables" :key="key" size="small" @click="insertVariable(key)">{{ label }}</el-button></div><p class="hint">点击将变量插入正文末尾；可复制到标题。</p></el-collapse-item></el-collapse>
      <div class="notification-preview"><div class="toolbar"><h3>消息预览</h3><el-button :loading="previewBusy" :disabled="busy" @click="previewTask">更新预览</el-button></div><el-input v-model="previewRunId" placeholder="可选：使用指定运行 ID 预览" aria-label="预览运行 ID"/><p class="hint">预览不会创建投递记录或发送消息。未指定运行时使用示例数据。</p><template v-if="preview"><el-alert v-for="warning in preview.warnings" :key="warning" :title="warning" type="warning" :closable="false"/><pre>{{ preview.content }}</pre><span v-if="preview.sample" class="hint">当前为示例数据。</span></template></div>
    </el-form>
    <template #footer><div class="toolbar"><el-button :disabled="busy" @click="editor = ''">取消</el-button><el-button type="primary" :loading="busy" @click="editor === 'channel' ? saveChannel() : saveTask()">保存{{ editor === 'channel' ? '渠道' : '任务' }}</el-button></div></template>
  </el-drawer>
  <el-drawer v-model="detailOpen" title="投递详情" size="760px" class="notification-drawer"><div v-loading="detailBusy"><template v-if="detail"><el-tag>{{ deliveryStatuses[detail.status] || detail.status }}</el-tag><p v-if="detail.status === 'UNKNOWN'">发送响应不明，消息可能已经送达。重发可能重复。</p><p class="hint">通知编号：{{ detail.id }} · 第 {{ detail.notification_cycle || 1 }} 轮 · 尝试 {{ detail.attempt_count || 0 }} 次</p><p>事件时间：{{ formatTime(detail.event_at) }}<br/>发送时间：{{ formatTime(detail.sent_at) }}</p><p v-if="detail.error">错误：{{ errorText(detail.error) }}</p><div class="toolbar"><el-button v-if="detail.run_id" @click="goRun(detail)">定位原运行</el-button><el-button :disabled="busy || !retryable(detail)" :loading="busy" @click="retryDeliveries(detail)">重发此通知</el-button><el-button :disabled="detailBusy" @click="openDelivery(detail)">刷新状态</el-button></div><h3>事件发生时的消息</h3><pre class="notification-content">{{ detail.content }}</pre><h3>尝试记录</h3><el-empty v-if="!detail.attempt_log?.length" description="尚无投递尝试"/><div v-for="(attempt,index) in detail.attempt_log" :key="index" class="notification-attempt"><strong>第 {{ index + 1 }} 次 · {{ deliveryStatuses[attempt.status] || attempt.status || '—' }}</strong><p>{{ formatTime(attempt.at || attempt.created_at || attempt.started_at) }} · {{ errorText(attempt.error) }}</p></div></template></div></el-drawer>
</template>

<style scoped>
:global(.notification-drawer){max-width:100vw}.notification-panel{padding:20px}.notification-filters{flex-wrap:wrap;margin-bottom:16px;align-items:center}.notification-filters :deep(.el-input),.notification-filters :deep(.el-select){width:190px}.notification-bulk{flex-wrap:wrap;margin:12px 0}.notification-notice{margin-top:18px}.notification-preview{margin-top:22px;padding:18px;background:var(--el-fill-color-light);border:1px solid var(--el-border-color);border-radius:8px}.notification-preview .toolbar{justify-content:space-between}.notification-variables{display:flex;flex-wrap:wrap;gap:8px}.notification-variables .el-button{margin:0}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.7}.notification-attempt{padding:12px 0;border-bottom:1px solid var(--el-border-color)}.notification-drawer :deep(.el-select){width:100%}.notification-drawer :deep(.el-form-item){margin-bottom:20px}.notification-drawer h3{margin:26px 0 16px}.notification-drawer :deep(.el-checkbox-group){display:flex;flex-wrap:wrap;gap:4px 16px}.notification-drawer :deep(.el-checkbox){margin:0}.notification-drawer :deep(.el-form-item__content)>.hint{margin-left:12px}.notification-drawer .hint{line-height:1.65}.notification-content{padding:16px;background:var(--el-fill-color-light);border:1px solid var(--el-border-color)}
@media(max-width:760px){.notification-panel{padding:12px}.notification-filters :deep(.el-input),.notification-filters :deep(.el-select){width:100%}.notification-filters{align-items:stretch}.notification-bulk .hint{width:100%}.notification-preview{padding:12px}.notification-drawer :deep(.el-drawer__body){padding:16px}.notification-drawer :deep(.el-radio-group){flex-direction:column;align-items:flex-start}}
</style>
