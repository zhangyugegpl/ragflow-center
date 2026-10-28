<script setup>
import { computed, defineAsyncComponent, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { Connection, SetUp, Files, DocumentChecked, SwitchButton, Menu, Grid, DataAnalysis, Download, Setting, Sunny, Moon, Bell } from '@element-plus/icons-vue'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { api, setCsrfToken, isDemo } from './api.js'
import { allPages, notifyError } from './utils.js'
import { readAppearance, setAppearance } from './appearance.mjs'
const pages = {
  connections: defineAsyncComponent(() => import('./pages/ConnectionsPage.vue')),
  workflows: defineAsyncComponent(() => import('./pages/WorkflowsPage.vue')),
  runs: defineAsyncComponent(() => import('./pages/RunsPage.vue')),
  parsing: defineAsyncComponent(() => import('./pages/ParsingPage.vue')),
  analysis: defineAsyncComponent(() => import('./pages/AnalysisPage.vue')),
  downloads: defineAsyncComponent(() => import('./pages/DownloadsPage.vue')),
  notifications: defineAsyncComponent(() => import('./pages/NotificationsPage.vue')),
}
const nav = [
  { id: 'connections', label: '连接配置', detail: '实例与数据源', icon: Connection },
  { id: 'workflows', label: '任务配置', detail: '步骤与定时调度', icon: SetUp },
  { id: 'parsing', label: '解析管理', detail: '策略与解析作业', icon: DocumentChecked },
  { id: 'runs', label: '运行与文件', detail: '过程与逐项结果', icon: Files },
  { id: 'analysis', label: '错误分析', detail: '错误归因与处理', icon: DataAnalysis },
  { id: 'downloads', label: '下载管理', detail: '本地文件与下载任务', icon: Download },
  { id: 'notifications', label: '通知管理', detail: '推送任务与投递记录', icon: Bell },
]
function parseHash(hash) {
  const [page, query = ''] = hash.replace(/^#/, '').split('?'), params = new URLSearchParams(query)
  return { page: nav.some(x => x.id === page) ? page : 'connections', runId: page === 'runs' ? params.get('run_id') || '' : '', instanceId: params.get('instance_id') || '' }
}
const initialTarget = parseHash(location.hash), pendingTarget = ref(initialTarget.runId ? initialTarget : null)
const current = ref(initialTarget.page)
const session = ref(null), initializing = ref(true), loginBusy = ref(false), error = ref('')
const login = reactive({ username: isDemo ? 'demo' : '', password: isDemo ? 'demo123456' : '' })
const connections = ref([]), instanceId = ref(''), mobileNav = ref(false), main = ref(null)
const appearanceOpen = ref(false), appearance = ref(readAppearance())
const openRunId = ref(''), importWorkflow = ref(null), metadataWorkflow = ref(null), selectorBusy = ref(false)
const instances = computed(() => connections.value.filter(x => x.type === 'ragflow'))
const selected = computed(() => instances.value.find(x => x.id === instanceId.value))
const title = computed(() => nav.find(x => x.id === current.value)?.label)
const pageProps = computed(() => ({ instanceId: instanceId.value, connections: connections.value, ...(current.value === 'runs' ? { openRunId: openRunId.value, importWorkflow: importWorkflow.value, metadataWorkflow: metadataWorkflow.value } : {}) }))
const pageEvents = computed(() => current.value === 'connections' ? { 'connections-changed': connectionsChanged } : current.value === 'workflows' ? { run: showRun, import: showImport, metadata: showMetadata } : current.value === 'downloads' ? {} : { run: showRun })
async function loadConnections(followDefaultChange = false) {
  selectorBusy.value = true
  try {
    const previousDefault = instances.value.find(x => x.config?.is_default === true)?.id
    connections.value = await allPages('/connections')
    const nextDefault = instances.value.find(x => x.config?.is_default === true)?.id
    const targetInstance = pendingTarget.value?.instanceId
    if (targetInstance && instances.value.some(x => x.id === targetInstance)) instanceId.value = targetInstance
    else if ((followDefaultChange && nextDefault && nextDefault !== previousDefault) || !instances.value.some(x => x.id === instanceId.value)) instanceId.value = nextDefault || instances.value[0]?.id || ''
  } catch (e) { notifyError(e) } finally { selectorBusy.value = false }
}
function connectionsChanged() { return loadConnections(true) }
function changeAppearance(value) { appearance.value = setAppearance(value) }
async function signIn() {
  if (!login.username.trim() || !login.password) { error.value = '请输入账号和密码'; return }
  loginBusy.value = true; error.value = ''
  try {
    session.value = await api('/auth/login', { method: 'POST', body: login })
    setCsrfToken(session.value.csrf_token); login.password = ''; await loadConnections(); await restoreTarget()
  } catch (e) { error.value = e.message } finally { loginBusy.value = false }
}
function expired() { session.value = null; connections.value = []; instanceId.value = ''; setCsrfToken(''); error.value = '会话已失效，请重新登录' }
function clearContext() { openRunId.value = ''; importWorkflow.value = null; metadataWorkflow.value = null }
watch(instanceId, clearContext)
watch(session, value => { if (!value) { clearContext(); connections.value = []; instanceId.value = '' } })
watch(current, (value, previous) => { if (previous === 'runs' && value !== 'runs') clearContext() })
async function logout() {
  try { await api('/auth/logout', { method: 'POST' }); session.value = null; setCsrfToken(''); error.value = '' } catch(e) { notifyError(e) }
}
function changePage(id) {
  current.value = id; location.hash = id; mobileNav.value = false
  nextTick(() => main.value?.focus())
}
async function restoreTarget() {
  const target = pendingTarget.value
  if (!target?.runId || !connections.value.length) return
  if (target.instanceId && !instances.value.some(x => x.id === target.instanceId)) { pendingTarget.value = null; notifyError(new Error('通知关联的实例已不存在或不可访问')); return }
  if (target.instanceId) instanceId.value = target.instanceId
  current.value = 'runs'; clearContext(); await nextTick()
  if (pendingTarget.value !== target) return
  openRunId.value = target.runId; pendingTarget.value = null
}
function onHash() {
  if (!nav.some(item => item.id === location.hash.slice(1).split('?')[0])) return
  const target = parseHash(location.hash); current.value = target.page; pendingTarget.value = target.runId ? target : null; if (session.value) restoreTarget()
}
async function showRun(id, targetInstance = '') {
  pendingTarget.value = { page: 'runs', runId: id, instanceId: targetInstance || instanceId.value }
  clearContext(); current.value = 'runs'; mobileNav.value = false
  location.hash = `runs?${new URLSearchParams({ run_id: id, instance_id: pendingTarget.value.instanceId })}`
  await restoreTarget(); nextTick(() => main.value?.focus())
}
function showImport(w) { openRunId.value = ''; metadataWorkflow.value = null; importWorkflow.value = { ...w }; changePage('runs') }
function showMetadata(w) { openRunId.value = ''; importWorkflow.value = null; metadataWorkflow.value = { ...w }; changePage('runs') }
onMounted(async () => {
  window.addEventListener('ops-session-expired', expired); window.addEventListener('hashchange', onHash)
  try { session.value = await api('/auth/session'); setCsrfToken(session.value.csrf_token); await loadConnections(); await restoreTarget() } catch(e) { if (e.code !== 'UNAUTHENTICATED' && e.status !== 401) error.value = e.message } finally { initializing.value = false }
})
onUnmounted(() => { window.removeEventListener('ops-session-expired', expired); window.removeEventListener('hashchange', onHash) })
</script>

<template>
  <el-config-provider :locale="zhCn" :button="{ autoInsertSpace: false }">
    <div v-if="initializing" class="initializing" role="status">正在恢复会话…</div>
    <div v-else-if="!session" class="login-layout">
      <section class="login-intro">
        <div class="brand"><span class="brand-mark"><el-icon><Grid /></el-icon></span><span>RAGFlow <small>知识库运营中心</small></span></div>
        <div class="login-copy"><h1>让知识入库，<br />有序发生。</h1><p>从数据源到知识库，将重复操作收敛为<br />可配置、可追踪的运营流程。</p><div class="login-line"><span>下载</span><i></i><span>上传</span><i></i><span>映射</span><i></i><span>解析</span></div></div>
        <span class="login-foot">RAGFlow v0.24.0 · 单账号运营</span>
      </section>
      <section class="login-form-wrap"><form class="login-form" @submit.prevent="signIn"><span class="muted">欢迎回来</span><h2>登录运营中心</h2><p class="muted">使用部署时配置的运营账号继续。</p><el-alert v-if="isDemo" title="当前为前端演示，不会连接真实服务。" type="info" :closable="false" /><el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
        <label for="username">运营账号</label><el-input id="username" v-model.trim="login.username" autocomplete="username" placeholder="请输入账号" />
        <label for="password">密码</label><el-input id="password" v-model="login.password" type="password" show-password autocomplete="current-password" placeholder="请输入密码" />
        <el-button type="primary" native-type="submit" :loading="loginBusy" class="login-submit">登录</el-button><p v-if="isDemo" class="hint">演示账号 demo / demo123456 · 刷新后演示数据重置</p>
      </form></section>
    </div>
    <div v-else class="app-layout">
      <a class="skip-link" href="#main-content">跳到主要内容</a>
      <aside class="sidebar" :class="{ 'is-open': mobileNav }">
        <a class="brand" href="#connections" @click.prevent="changePage('connections')"><span class="brand-mark"><el-icon><Grid /></el-icon></span><span>RAGFlow<small>知识库运营中心</small></span></a>
        <div class="nav-label">工作空间</div>
        <nav aria-label="业务导航"><button v-for="item in nav" :key="item.id" :class="['nav-item', { active: current === item.id }]" :aria-current="current === item.id ? 'page' : undefined" @click="changePage(item.id)"><el-icon aria-hidden="true"><component :is="item.icon" /></el-icon><span>{{ item.label }}<small>{{ item.detail }}</small></span><span v-if="current === item.id" class="nav-indicator"></span></button></nav>
        <div class="sidebar-bottom"><div class="instance-card"><span class="status-dot"></span><span>RAGFlow v0.24.0</span></div><button class="logout" @click="logout"><el-icon aria-hidden="true"><SwitchButton /></el-icon>退出登录<span>{{ session.username }}</span></button></div>
      </aside>
      <button v-if="mobileNav" class="sidebar-scrim" aria-label="关闭导航" @click="mobileNav = false"></button>
      <div class="workspace"><header class="topbar"><div class="toolbar topbar-leading"><el-button class="mobile-menu" :icon="Menu" aria-label="打开导航" :aria-expanded="mobileNav" @click="mobileNav = !mobileNav" /><span class="breadcrumb">运营中心 <span>/</span> <strong>{{ title }}</strong></span></div><div class="toolbar topbar-actions"><span class="top-label">当前实例</span><el-select v-model="instanceId" :loading="selectorBusy" aria-label="当前 RAGFlow 实例" placeholder="请先添加实例" class="instance-select"><el-option v-for="c in instances" :key="c.id" :label="c.name" :value="c.id" /></el-select><el-button class="appearance-trigger" :icon="Setting" aria-label="外观设置" aria-haspopup="dialog" :aria-expanded="appearanceOpen" @click="appearanceOpen = true"><span>外观设置</span></el-button><span class="user-avatar" :title="session.username">{{ session.username.slice(0,1).toUpperCase() }}</span></div></header>
        <div v-if="isDemo" class="demo-banner" role="status"><span class="demo-badge">演示模式</span> 所有操作仅修改浏览器内存中的样例。真实上传、元数据写入与解析尚需后端联调。</div>
        <main id="main-content" ref="main" tabindex="-1"><component :is="pages[current]" v-bind="pageProps" v-on="pageEvents" /></main>
        <footer class="workspace-footer"><span>RAGFlow 知识库运营中心</span><span>{{ selected?.name || '未选择实例' }}</span></footer>
      </div>
    </div>
    <el-drawer v-model="appearanceOpen" title="外观设置" size="360px" class="appearance-drawer" :close-on-click-modal="true">
      <p class="muted">选择适合当前环境的外观，设置会保存在此浏览器。</p>
      <h3 id="appearance-label">主题模式</h3>
      <el-radio-group :model-value="appearance" aria-labelledby="appearance-label" class="appearance-options" @change="changeAppearance">
        <el-radio-button value="light"><el-icon aria-hidden="true"><Sunny /></el-icon><span>浅色</span></el-radio-button>
        <el-radio-button value="dark"><el-icon aria-hidden="true"><Moon /></el-icon><span>深色</span></el-radio-button>
      </el-radio-group>
      <p class="hint">可随时切换，重新打开页面后继续使用上次的选择。</p>
    </el-drawer>
  </el-config-provider>
</template>
