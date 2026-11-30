import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { compile, computed, createSSRApp, effectScope, reactive, ref, watch } from 'vue';
import { renderToString } from 'vue/server-renderer';
import { ElTag } from 'element-plus';

const source = (await readFile(new URL('../src/pages/ParsingPage.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function page(t, { request = async () => ({ configured: false, dataset_ids: [], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60, next_due_at: null, last_run_id: null, sessions: [] }), confirm = async () => 'confirm', fetchAll = async () => [], instanceId = 'instance/id' } = {}) {
  const calls = [], errors = [], confirmations = [], timers = new Map(), cleanup = [], props = { instanceId: '', connections: [{ id: instanceId, name: '测试实例', type: 'ragflow' }] };
  const bindings = { computed, reactive, ref, watch, onUnmounted: callback => cleanup.push(callback), defineProps: () => props, defineEmits: () => () => {}, api: async (path, options) => { calls.push({ path, options }); return request(path, options); }, allPages: fetchAll, setTimeout: (callback, delay) => { const token = {}; timers.set(token, { callback, delay }); return token; }, clearTimeout: token => timers.delete(token), ElMessage: { success() {}, warning() {} }, ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, notifyError: error => errors.push(error) };
  const scope = effectScope();
  t.after(() => { cleanup.forEach(callback => callback()); scope.stop(); });
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { policy, selectAllPolicyDatasets, selectingDatasets, statuses, status, datasetId, loadDocs, savePolicy, loadPolicy, parseRound, runDialog, run, ...(typeof savedDatasetIds !== 'undefined' ? { savedDatasetIds } : {}), ...(typeof settingsDialog !== 'undefined' ? { settingsDialog } : {}), ...(typeof sessionState !== 'undefined' ? { sessionState } : {}), ...(typeof stopParsing === 'function' ? { stopParsing } : {}), ...(typeof removePolicy === 'function' ? { removePolicy } : {}) }`)(...Object.values(bindings)));
  props.instanceId = instanceId;
  Object.assign(ui.policy, { configured: true, enabled: true, dataset_ids: ['kb'], parse_retry_limit: 2, last_run_id: 'old_run' });
  return { ...ui, calls, errors, confirmations, timers };
}

test('deleting a parse policy confirms its instance and reloads the unconfigured defaults', async t => {
  const ui = page(t);
  await ui.removePolicy?.();
  assert.equal(ui.calls[0]?.path, '/connections/instance%2Fid/parse-policy');
  assert.equal(ui.calls[0]?.options.method, 'DELETE');
  assert.match(ui.confirmations[0][0], /测试实例/);
  assert.equal(ui.calls[1].options, undefined);
  assert.equal(ui.policy.configured, false);
  assert.equal(ui.policy.enabled, false);
  assert.deepEqual(ui.policy.dataset_ids, []);
});

test('parse policy deletion cancellation and busy conflicts preserve the current policy', async t => {
  const canceled = page(t, { confirm: async () => { throw 'close'; } });
  await canceled.removePolicy?.();
  assert.equal(canceled.confirmations.length, 1);
  assert.deepEqual(canceled.calls, []);
  assert.deepEqual(canceled.errors, []);
  assert.equal(canceled.policy.configured, true);
  const conflict = Object.assign(new Error('仍有解析活动'), { status: 409 });
  const busy = page(t, { request: async () => { throw conflict; } });
  await busy.removePolicy?.();
  assert.equal(busy.errors[0], conflict);
  assert.equal(busy.policy.configured, true);
  assert.equal(busy.calls.length, 1);
});

test('clearing or editing candidate datasets cancels a pending select-all response', async t => {
  for (const edited of [[], ['manually-selected']]) {
    let finish;
    const ui = page(t, { fetchAll: () => new Promise(resolve => { finish = resolve; }) });
    const selecting = ui.selectAllPolicyDatasets();
    ui.policy.dataset_ids = edited;
    finish([{ id: 'late-all-selection' }]);
    await selecting;
    assert.deepEqual(ui.policy.dataset_ids, edited);
    assert.equal(ui.selectingDatasets.value, false);
  }
});

test('scheduled documents can be filtered without treating them as unstarted', async t => {
  const ui = page(t, { request: async () => ({ items: [], total: 0, has_more: false }) });
  const queued = Object.entries(ui.statuses).find(([status, label]) => status === 'SCHEDULE' && /排队|调度/.test(label));
  assert.ok(queued, 'the document status filter must offer scheduled documents');
  ui.datasetId.value = 'selected-kb';
  ui.status.value = queued[0];
  await ui.loadDocs();
  const query = ui.calls.find(call => call.path.endsWith('/documents')).options.query;
  assert.equal(query.dataset_id, 'selected-kb');
  assert.equal(query.parse_status, 'SCHEDULE');
});

test('scheduled document badges render as queued work', async () => {
  const { statusNames } = await import('../src/status.mjs');
  const badge = await readFile(new URL('../src/components/StatusBadge.vue', import.meta.url), 'utf8');
  const script = badge.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
  const template = badge.match(/<template>([\s\S]*?)<\/template>/)[1];
  const component = {
    props: { status: String, label: String },
    components: { ElTag },
    setup: props => Function('computed', 'defineProps', 'names', `${script}\nreturn { names, type }`)(computed, () => props, statusNames),
    render: compile(template),
  };
  const html = await renderToString(createSSRApp(component, { status: 'SCHEDULE' }));
  assert.match(html, /el-tag--primary/);
  assert.match(html, /已排队|待调度/);

  const customLabel = await renderToString(createSSRApp(component, { status: 'UNKNOWN', label: '结果确认中' }));
  assert.match(customLabel, /结果确认中/);
});

test('saving the selected knowledge base scope retains the threshold and per-round limit', async t => {
  const ui = page(t);
  ui.policy.dataset_ids = ['new-kb'];
  await ui.savePolicy();
  assert.deepEqual(ui.calls[0].options.body, {
    dataset_ids: ['new-kb'], enabled: true, interval_minutes: 30, running_threshold: 20, round_limit: 60,
    parse_retry_limit: 2,
  });
});

test('saving the parse retry limit sends the configured zero-to-five value', async t => {
  const ui = page(t);
  ui.policy.dataset_ids = ['new-kb'];
  ui.policy.parse_retry_limit = 0;
  await ui.savePolicy();
  assert.equal(ui.calls[0].options.body.parse_retry_limit, 0);
  assert.equal(ui.policy.parse_retry_limit, 0);
});

test('active session refreshes stop in terminal state and preserve unsaved policy edits', async t => {
  let active = true;
  const ui = page(t, { request: async () => ({ configured: true, enabled: true, dataset_ids: ['saved-kb'], interval_minutes: 30, running_threshold: 20, round_limit: 60, next_due_at: active ? '2026-10-26T12:00:00Z' : null, last_run_id: 'session-round', sessions: [{ id: 'session', dataset_ids: ['workflow-kb'], status: active ? 'ACTIVE' : 'COMPLETED', next_due_at: null, last_run_id: 'session-round', error: null }] }) });
  await ui.loadPolicy();
  assert.equal(ui.timers.size, 1);
  const refresh = [...ui.timers.values()][0];
  assert.ok(refresh.delay >= 10000);
  ui.policy.dataset_ids = ['unsaved-kb']; ui.policy.round_limit = 9;
  active = false;
  await refresh.callback();
  assert.deepEqual(ui.policy.dataset_ids, ['unsaved-kb']);
  assert.equal(ui.policy.round_limit, 9);
  assert.equal(ui.policy.sessions[0].status, 'COMPLETED');
  assert.equal(ui.timers.size, 0);
});

test('starting a parse session refreshes its state even when automatic triggering is disabled', async t => {
  const ui = page(t, { request: async (path, options) => path.endsWith('/run') ? { run_id: 'new-round' } : path.endsWith('/parse-policy') ? { configured: true, enabled: false, dataset_ids: ['kb'], sessions: [{ id: 'session', dataset_ids: ['kb'], status: 'ACTIVE', last_run_id: 'new-round', next_due_at: null, error: null }] } : { id: 'new-round', status: 'SUCCEEDED' } });
  ui.policy.enabled = false;
  await ui.parseRound();
  assert.ok(ui.calls.some(call => call.path === '/connections/instance%2Fid/parse-policy' && !call.options));
  assert.equal(ui.policy.sessions[0].status, 'ACTIVE');
  assert.equal(ui.runDialog.value, true);
  assert.equal(ui.policy.enabled, false);
});

test('stopping future submissions leaves accepted operation tracking running', async t => {
  const ui = page(t, { request: async path => path.endsWith('/stop') || path.endsWith('/parse-policy') ? { configured: true, enabled: true, dataset_ids: ['kb'], sessions: [{ id: 'session', dataset_ids: ['kb'], status: 'PAUSED', last_run_id: 'new-round', next_due_at: null, error: null }] } : path.endsWith('/run') ? { run_id: 'new-round' } : { id: 'new-round', status: 'SUCCEEDED' }, fetchAll: async () => [{ id: 'accepted', status: 'RUNNING' }] });
  await ui.parseRound();
  assert.equal(typeof ui.stopParsing, 'function');
  await ui.stopParsing();
  const stopped = ui.calls.find(call => call.path.endsWith('/stop'));
  assert.equal(stopped.options.method, 'POST');
  assert.deepEqual(stopped.options.body, {});
  assert.equal(ui.policy.sessions[0].status, 'PAUSED');
  assert.equal(ui.runDialog.value, true);
  assert.deepEqual([...ui.timers.values()].map(timer => timer.delay), [3000]);
});

test('the session summary uses the latest terminal session while retaining previous errors in history', t => {
  const ui = page(t);
  ui.policy.sessions = [{ id: 'latest', dataset_ids: ['kb'], status: 'COMPLETED', error: null }, { id: 'previous', dataset_ids: ['kb'], status: 'BLOCKED', error: { code: 'OLD_ERROR', message: '历史错误' } }];
  assert.equal(ui.sessionState.value, 'COMPLETED');
  assert.equal(ui.policy.sessions[1].error.code, 'OLD_ERROR');
});

test('the manual start summary retains its saved scope while strategy settings are being edited', async t => {
  const ui = page(t, { request: async () => ({ configured: true, dataset_ids: ['saved-kb'], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60, sessions: [] }) });
  await ui.loadPolicy();
  ui.policy.dataset_ids = ['draft-kb'];
  assert.deepEqual(ui.savedDatasetIds?.value, ['saved-kb']);
});

test('saving strategy settings updates the start scope and closes settings without starting a session', async t => {
  const ui = page(t, { request: async (path, options) => ({ configured: true, ...options.body, sessions: [] }) });
  assert.equal(ui.settingsDialog?.value, false);
  ui.settingsDialog.value = true;
  ui.policy.dataset_ids = ['new-kb'];
  await ui.savePolicy();
  assert.deepEqual(ui.savedDatasetIds.value, ['new-kb']);
  assert.equal(ui.settingsDialog.value, false);
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].options.method, 'PUT');
});
