import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, nextTick, reactive, ref, watch } from 'vue';

const file = await readFile(new URL('../src/pages/AnalysisPage.vue', import.meta.url), 'utf8').catch(() => '');
const source = (file.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || '').replace(/^import .+$/gm, '');
function page(t, { request = async () => ({ items: [], total: 0, has_more: false }) } = {}) {
  const calls = [], events = [], errors = [], cleanup = [];
  const props = reactive({ instanceId: '', connections: [{ id: 'model', name: '分析模型', type: 'model' }] });
  const bindings = { computed, reactive, ref, watch, onUnmounted: fn => cleanup.push(fn), defineProps: () => props, defineEmits: () => (...args) => events.push(args), api: async (path, options) => { calls.push({ path, options }); return request(path, options); }, allPages: async () => [], notifyError: error => errors.push(error), ElMessage: { warning() {} } };
  const scope = effectScope();
  t.after(() => { cleanup.forEach(fn => fn()); scope.stop(); });
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { ...(typeof loadDocs === 'function' ? { loadDocs, datasetId, page, pageSize, selected, modelId, analyze, list } : {}) }`)(...Object.values(bindings)));
  return { ...ui, props, calls, events, errors };
}

test('error analysis only queries failed documents and retains document pagination', async t => {
  const ui = page(t);
  assert.equal(typeof ui.loadDocs, 'function');
  ui.props.instanceId = 'instance/id';
  await nextTick();
  ui.datasetId.value = 'kb';
  await nextTick();
  ui.page.value = 3;
  ui.pageSize.value = 50;
  await ui.loadDocs();
  const docs = ui.calls.filter(call => call.path.endsWith('/documents')).at(-1);
  assert.equal(docs.path, '/connections/instance%2Fid/documents');
  assert.deepEqual(docs.options.query, { dataset_id: 'kb', page: 3, page_size: 50, name: undefined, parse_status: 'FAIL' });
});

test('analysis submits the selected failures to the model and opens the returned run', async t => {
  const ui = page(t, { request: async path => path === '/analyses' ? { run_id: 'analysis-run' } : { items: [], total: 0, has_more: false } });
  assert.equal(typeof ui.analyze, 'function');
  ui.props.instanceId = 'instance';
  await nextTick();
  ui.selected.value = [{ dataset_id: 'kb-one', document_id: 'one', parse_status: 'FAIL' }, { dataset_id: 'kb-two', document_id: 'two', parse_status: 'FAIL' }];
  ui.modelId.value = 'model';
  await ui.analyze();
  const analysis = ui.calls.find(call => call.path === '/analyses');
  assert.deepEqual(analysis.options.body, { instance_id: 'instance', model_connection_id: 'model', documents: [{ dataset_id: 'kb-one', document_id: 'one' }, { dataset_id: 'kb-two', document_id: 'two' }] });
  assert.equal(analysis.options.idempotent, true);
  assert.deepEqual(ui.events, [['run', 'analysis-run']]);
});

test('switching instances clears failed selection and rejects late analysis results', async t => {
  let finish;
  const ui = page(t, { request: async path => path === '/analyses' ? new Promise(resolve => { finish = resolve; }) : { items: [], total: 0, has_more: false } });
  assert.equal(typeof ui.analyze, 'function');
  ui.props.instanceId = 'first';
  await nextTick();
  ui.selected.value = [{ dataset_id: 'kb', document_id: 'one', parse_status: 'FAIL' }];
  ui.modelId.value = 'model';
  const pending = ui.analyze();
  ui.props.instanceId = 'second';
  await nextTick();
  finish({ run_id: 'stale-analysis' });
  await pending;
  assert.deepEqual(ui.selected.value, []);
  assert.deepEqual(ui.events, []);
});
