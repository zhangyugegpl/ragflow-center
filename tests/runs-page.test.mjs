import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, nextTick, reactive, ref, watch } from 'vue';
import { api } from '../src/api.js';
import { allPages, formatBytes, formatTime } from '../src/utils.js';

const source = (await readFile(new URL('../src/pages/RunsPage.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
const empty = { items: [], page: 1, total: 0, has_more: false };
function page(t, respond = async () => empty, initial = {}, { confirm = async () => true } = {}) {
  const requests = [], copied = [], errors = [], events = [], confirmations = [], timers = [];
  const props = reactive({ instanceId: '', connections: [], openRunId: '', importWorkflow: null, metadataWorkflow: null, ...initial });
  const previousFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const address = new URL(url, 'http://runs.test');
    const request = { path: address.pathname.replace('/ops/api/v1', ''), query: Object.fromEntries(address.searchParams), method: init.method, body: init.body && JSON.parse(init.body), headers: init.headers };
    requests.push(request);
    return new Response(JSON.stringify(await respond(request)), { status: 200, headers: { 'Content-Type': 'application/json' } });
  };
  const bindings = { computed, reactive, ref, watch, api, allPages, formatBytes, formatTime, onUnmounted() {}, setTimeout(callback) { timers.push(callback); return 1; }, clearTimeout() {}, defineExpose() {}, defineProps: () => props, defineEmits: () => (...args) => events.push(args), notifyError: error => errors.push(error), ElMessage: { success() {} }, ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, navigator: { clipboard: { writeText: async text => { copied.push(text); } } } };
  const scope = effectScope();
  t.after(() => { scope.stop(); globalThis.fetch = previousFetch; });
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { tab, runRows, fileRows, runFilters, fileFilters, pageSize, load, loadAllRows, loadWorkflows, importWorkflows, openImport, openMetadata, importVisible, metadataVisible, showFile, fileDetail, openRun, detailId, showDetail, selectedImportWorkflow, runStates, ...(typeof controlRun === 'function' ? { controlRun, controlActions, runDeleted } : {}), ...(typeof loadWorkflowOptions === 'function' ? { loadWorkflowOptions, workflowOptions } : {}), ...(typeof runLabel === 'function' ? { runLabel } : {}), ...(typeof shortId === 'function' ? { shortId, copyRunId } : {}) }`)(...Object.values(bindings)));
  return { ...ui, props, requests, copied, errors, events, confirmations, timers };
}
async function activate(ui, instance = 'instance_a') {
  ui.props.instanceId = instance;
  await nextTick();
  await ui.load();
  await ui.loadWorkflowOptions?.();
}

test('list controls send only server-advertised actions with idempotent writes', async t => {
  const ui = page(t, async request => request.method === 'POST' ? { id: 'run/id', status: 'PAUSING', control_actions: [] } : empty);
  await activate(ui); ui.requests.length = 0;
  const row = { id: 'run/id', status: 'RUNNING', control_actions: ['pause', 'stop', 'unknown'] };
  assert.deepEqual(ui.controlActions?.(row), ['pause', 'stop']);
  await ui.controlRun?.(row, 'start'); assert.deepEqual(ui.requests, []);
  await ui.controlRun?.(row, 'pause');
  assert.equal(ui.requests[0]?.path, '/runs/run%2Fid/control');
  assert.deepEqual(ui.requests[0]?.body, { action: 'pause' });
  assert.ok(ui.requests[0]?.headers['Idempotency-Key']);
  assert.equal(ui.confirmations.length, 0);
});

test('list stop and delete confirmations describe preserved data and successful delete closes its detail', async t => {
  const ui = page(t, async request => request.method === 'DELETE' ? { id: 'run/id', status: 'DELETED', control_actions: [] } : request.method === 'POST' ? { id: 'run/id', status: 'STOPPING', control_actions: [] } : empty);
  await activate(ui);
  await ui.controlRun?.({ id: 'run/id', kind: 'PARSE_ROUND', control_actions: ['stop'] }, 'stop');
  assert.match(ui.confirmations[0]?.[0] || '', /在途请求.*安全收尾/);
  assert.match(ui.confirmations[0]?.[0] || '', /远端已受理.*解析.*继续/);
  ui.openRun('run/id');
  await ui.controlRun?.({ id: 'run/id', status: 'STOPPED', control_actions: ['delete'] }, 'delete');
  assert.match(ui.confirmations[1]?.[0] || '', /隐藏.*保留.*文件.*元数据.*审计/);
  assert.equal(ui.showDetail.value, false);
  assert.equal(ui.requests.some(request => request.path === '/runs/run%2Fid' && request.method === 'DELETE' && !!request.headers['Idempotency-Key']), true);
  ui.openRun('another'); const before = ui.requests.length;
  await ui.runDeleted?.('another');
  assert.equal(ui.showDetail.value, false);
  assert.ok(ui.requests.slice(before).some(request => request.path === '/runs'));
});

test('list deletion cancellation and failure retain the open detail', async t => {
  for (const cancel of [true, false]) {
    const ui = page(t, async request => { if (request.method === 'DELETE') throw Object.assign(new Error('仍有未决请求'), { code: 'RUN_NOT_DELETABLE', status: 409 }); return empty; }, {}, { confirm: async () => { if (cancel) throw 'cancel'; } });
    await activate(ui); ui.openRun('run/id'); ui.requests.length = 0;
    await ui.controlRun?.({ id: 'run/id', control_actions: ['delete'] }, 'delete');
    assert.equal(ui.confirmations.length, 1);
    assert.equal(ui.showDetail.value, true);
    assert.equal(ui.requests.some(request => request.method === 'DELETE'), !cancel);
  }
});

test('list exposes deleted filtering and refreshes transitional controls without starting a paused run', async t => {
  let status = 'PAUSING';
  const ui = page(t, async request => request.path === '/runs' ? { ...empty, items: [{ id: 'run', status }], total: 1 } : empty);
  await activate(ui);
  for (const value of ['PAUSING', 'PAUSED', 'STOPPING', 'STOPPED', 'DELETED']) assert.ok(ui.runStates.includes(value));
  assert.ok(ui.timers.length > 0);
  status = 'PAUSED'; ui.timers.length = 0;
  await ui.load(); assert.equal(ui.timers.length, 0);
  ui.runFilters.status = 'DELETED'; await ui.load();
  assert.equal(ui.requests.at(-1).query.status, 'DELETED');
  assert.equal(ui.requests.every(request => request.method === 'GET'), true);
});

test('workflow names include every API page and outrank snapshot names while deleted and independent runs retain useful labels', async t => {
  const ui = page(t, async request => request.path === '/workflows' ? request.query.page === '1'
    ? { items: [{ id: 'wf_first', name: '第一批任务' }], page: 1, total: 2, has_more: true }
    : { items: [{ id: 'wf_later', name: '第二页任务' }], page: 2, total: 2, has_more: false } : empty);
  await activate(ui);
  assert.deepEqual(ui.workflowOptions?.value.map(item => item.id), ['wf_first', 'wf_later']);
  assert.equal(ui.requests.some(request => request.path === '/workflows' && request.query.page === '2' && request.query.instance_id === 'instance_a'), true);
  assert.equal(ui.runLabel?.({ workflow_id: 'wf_later', workflow_name: '旧名称' }), '第二页任务');
  assert.equal(ui.runLabel?.({ workflow_id: 'deleted', workflow_name: '已删除任务的冻结名称' }), '已删除任务的冻结名称');
  assert.equal(ui.runLabel?.({ workflow_id: 'legacy', config_snapshot: { name: '旧版快照名称' } }), '旧版快照名称');
  assert.equal(ui.runLabel?.({ kind: 'PARSE_ROUND' }), '解析轮次');
  assert.equal(ui.runLabel?.({ kind: 'ANALYSIS' }), '错误分析');
  assert.match(ui.runLabel?.({ workflow_id: 'no_name_history_id_1234567890' }) || '', /^历史工作流/);
});

test('the short displayed run ID still copies the exact complete ID and opens the original run', async t => {
  const ui = page(t);
  const id = 'run_0123456789abcdefghijklmnopqrstuvwxyz';
  const shown = ui.shortId?.(id);
  assert.ok(shown && shown.length <= 22 && shown !== id);
  await ui.copyRunId?.(id);
  assert.deepEqual(ui.copied, [id]);
  ui.openRun(id);
  assert.equal(ui.detailId.value, id);
  assert.deepEqual(ui.events, [['run', id]]);
});

test('run filters preserve API status values, instance scoping and 20/50/100 page sizes', async t => {
  const ui = page(t);
  await activate(ui);
  Object.assign(ui.runFilters, { workflow_id: 'workflow_id', status: 'FAILED' });
  for (const size of [20, 50, 100]) {
    ui.pageSize.value = size;
    await ui.load(2);
    const request = ui.requests.at(-1);
    assert.deepEqual(request.query, { page: '2', page_size: String(size), instance_id: 'instance_a', workflow_id: 'workflow_id', status: 'FAILED' });
  }
  assert.equal(ui.requests.every(request => request.method === 'GET'), true);
});

test('without a current instance the page never fetches unscoped runs or workflows', async t => {
  const ui = page(t);
  await nextTick();
  await ui.load();
  await ui.loadWorkflowOptions?.();
  assert.deepEqual(await ui.loadAllRows(), []);
  ui.tab.value = 'files';
  await nextTick();
  assert.deepEqual(await ui.loadAllRows(), []);
  assert.deepEqual(ui.requests, []);
});

test('late workflow-name and import-picker requests cannot leak the previous instance into the new one', async t => {
  const pending = [];
  const ui = page(t, request => {
    if (request.path === '/workflows' && request.query.instance_id === 'instance_a') return new Promise(resolve => pending.push(resolve));
    return request.path === '/workflows' ? { ...empty, items: [{ id: 'wf_b', name: '实例B任务' }] } : empty;
  });
  ui.props.instanceId = 'instance_a';
  await nextTick();
  const oldNames = ui.loadWorkflowOptions?.();
  const oldPicker = ui.loadWorkflows();
  ui.props.instanceId = 'instance_b';
  await nextTick();
  await ui.loadWorkflowOptions?.();
  pending.forEach(resolve => resolve({ ...empty, items: [{ id: 'wf_a', name: '实例A旧任务' }] }));
  await Promise.all([oldNames, oldPicker]);
  assert.deepEqual(ui.workflowOptions?.value.map(item => item.id), ['wf_b']);
  assert.deepEqual(ui.importWorkflows.value.items, []);
  assert.equal(ui.runFilters.workflow_id, '');
});

test('file browsing, directory imports and metadata entry keep their existing read-only behavior', async t => {
  const ui = page(t, async request => request.path.startsWith('/files/') ? { id: 'file/id', original_name: '文档.pdf' } : empty);
  await activate(ui);
  ui.tab.value = 'files'; await nextTick();
  Object.assign(ui.fileFilters, { workflow_id: 'wf', import_run_id: 'import', receive_status: 'RECEIVED' });
  await ui.load(3);
  assert.equal(ui.requests.at(-1).path, '/files');
  assert.equal(ui.requests.at(-1).query.receive_status, 'RECEIVED');
  await ui.showFile('file/id');
  assert.equal(ui.fileDetail.value.original_name, '文档.pdf');
  const workflow = { id: 'wf', name: '目录任务' };
  ui.openImport(workflow);
  assert.equal(ui.importVisible.value, true);
  assert.equal(ui.selectedImportWorkflow.value.id, 'wf');
  ui.openMetadata(workflow);
  assert.equal(ui.metadataVisible.value, true);
  assert.equal(ui.requests.every(request => request.method === 'GET'), true);
});

test('an existing run requested when the page opens still opens its detail directly', async t => {
  const ui = page(t, undefined, { instanceId: 'instance_a', openRunId: 'previously_selected_run' });
  await nextTick();
  assert.equal(ui.detailId.value, 'previously_selected_run');
});
