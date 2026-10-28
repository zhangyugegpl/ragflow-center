import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, reactive, ref, watch } from 'vue';

const source = (await readFile(new URL('../src/pages/NotificationsPage.vue', import.meta.url), 'utf8').catch(() => '<script setup></script>')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
const list = items => ({ items, page: 1, page_size: 20, total: items.length, has_more: false });
function page(t, request = async () => list([])) {
  const calls = [], emitted = [], errors = [], scope = effectScope(); t.after(() => scope.stop());
  const bindings = { computed, reactive, ref, watch, defineProps: () => ({ instanceId: 'instance-a', connections: [{ id: 'instance-a', name: 'A', type: 'ragflow' }] }), defineEmits: () => (...args) => emitted.push(args), onMounted() {}, onUnmounted() {}, api: async (path, options = {}) => { calls.push({ path, options }); return request(path, options); }, allPages: async () => [], notifyError: e => errors.push(e), formatTime: v => v || '—', ElMessage: { success() {}, warning() {} }, ElMessageBox: { confirm: async () => true }, setTimeout: () => 1, clearTimeout() {} };
  const names = ['tab','lists','channelForm','taskForm','editor','detail','testDelivery','preview','openChannel','saveChannel','openTask','saveTask','loadList','applyFilters','bulkTasks','retryDeliveries','previewTask','sendTest','readTest','openDelivery','goRun'];
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { ${names.map(name => `${name}: typeof ${name} !== 'undefined' ? ${name} : undefined`).join(',')} }`)(...Object.values(bindings)));
  return { ...ui, calls, emitted, errors };
}

test('new tasks subscribe to the current instance and terminal workflow results', t => {
  const ui = page(t); assert.equal(typeof ui.openTask, 'function'); ui.openTask();
  assert.deepEqual(ui.taskForm.instance_ids, ['instance-a']);
  assert.deepEqual(ui.taskForm.kinds, ['WORKFLOW']);
  assert.deepEqual(ui.taskForm.statuses, ['SUCCEEDED','PARTIAL_FAILED','FAILED','NEEDS_REVIEW']);
  assert.equal(ui.taskForm.parse_mode, 'final');
});

test('editing channels never reuses returned credentials and unchanged secrets are omitted', async t => {
  const ui = page(t); assert.equal(typeof ui.openChannel, 'function');
  ui.openChannel({ id: 'c', name: '群', type: 'wecom', enabled: true, config: { verify_tls: true, timeout_seconds: 10 }, secret_configured: true, secrets: { webhook_url: 'must-not-display' } });
  assert.equal(ui.channelForm.webhook_url, ''); await ui.saveChannel();
  const saved = ui.calls.find(c => c.options.method === 'PATCH');
  assert.equal(saved.options.body.secrets, undefined); assert.equal(saved.options.body.config.verify_tls, true);
});

test('cross-page task bulk actions use the last applied filters, never an unqueried draft', async t => {
  const ui = page(t, async () => list([{ id: 'task-a' }])); assert.equal(typeof ui.bulkTasks, 'function');
  ui.tab.value = 'tasks'; ui.lists.tasks.draft.name = '已查询'; await ui.applyFilters();
  ui.lists.tasks.draft.name = '未查询'; ui.lists.tasks.all = true; await ui.bulkTasks('disable');
  const bulk = ui.calls.find(c => c.path === '/notifications/tasks/bulk');
  assert.deepEqual(bulk.options.body, { action: 'disable', all_matching: true, filters: { name: '已查询' } });
});

test('test send queues once and reads the delivery instead of claiming immediate success', async t => {
  const ui = page(t, async path => path.endsWith('/test') ? { delivery_id: 'd', status: 'PENDING' } : path.endsWith('/d') ? { id: 'd', status: 'UNKNOWN', error: '确认超时' } : list([]));
  assert.equal(typeof ui.sendTest, 'function'); await ui.sendTest({ id: 'c', name: '群' });
  assert.equal(ui.testDelivery.value.status, 'UNKNOWN');
  assert.deepEqual(ui.calls.map(c => c.path), ['/notifications/channels/c/test','/notifications/deliveries/d']);
});

test('delivery details preserve the frozen content and link to its original instance', async t => {
  const ui = page(t, async () => ({ id: 'd', run_id: 'run-a', instance_id: 'instance-b', content: '事件快照', status: 'FAILED', attempt_log: [] }));
  assert.equal(typeof ui.openDelivery, 'function'); await ui.openDelivery({ id: 'd' });
  assert.equal(ui.detail.value.content, '事件快照'); ui.goRun(ui.detail.value);
  assert.deepEqual(ui.emitted, [['run','run-a','instance-b']]);
});

test('an old list response cannot overwrite a newer applied query', async t => {
  let finishOld; const ui = page(t, async (path, options) => options.query.name === 'old' ? new Promise(resolve => { finishOld = resolve; }) : list([{ id: 'new' }]));
  assert.equal(typeof ui.loadList, 'function'); ui.tab.value = 'tasks'; ui.lists.tasks.applied = { name: 'old' };
  const old = ui.loadList('tasks'); ui.lists.tasks.applied = { name: 'new' }; await ui.loadList('tasks');
  finishOld(list([{ id: 'old' }])); await old; assert.equal(ui.lists.tasks.result.items[0].id, 'new');
});

test('live preview waits for the required task scope instead of submitting an invalid draft', async t => {
  const ui = page(t); ui.openTask(); await ui.previewTask();
  assert.equal(ui.calls.length, 0);
});

test('removing required scope invalidates an older in-flight preview', async t => {
  let finish; const ui = page(t, async () => new Promise(resolve => { finish = resolve; }));
  ui.openTask(); ui.taskForm.name = '任务'; ui.taskForm.channel_ids = ['c']; const old = ui.previewTask();
  ui.taskForm.channel_ids = []; await ui.previewTask(); finish({ content: '旧消息', warnings: [] }); await old;
  assert.equal(ui.preview.value.content, ''); assert.equal(ui.preview.value.warnings.length, 1);
});

test('failed queries keep the previous applied scope and block bulk actions on stale rows', async t => {
  const ui = page(t, async (path, options) => { if (options.query?.name === 'new') throw new Error('查询失败'); return list([{id:'old'}]); });
  ui.tab.value = 'tasks'; ui.lists.tasks.applied = { name: 'old' }; await ui.loadList('tasks');
  ui.lists.tasks.draft.name = 'new'; await ui.applyFilters();
  assert.deepEqual(ui.lists.tasks.applied, { name: 'old' });
  ui.lists.tasks.all = true; await ui.bulkTasks('delete');
  assert.equal(ui.calls.some(call => call.options.method === 'POST'), false);
});
